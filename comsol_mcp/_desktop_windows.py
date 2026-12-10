"""Windows COMSOL window observer and selector-profile-gated UI Automation.

The observer binds top-level COMSOL windows to process creation time, the
process token user SID, interactive session, and executable version.  The
control adapter uses only exact host-observed UIA selectors from a protected
profile; it never falls back to titles, coordinates, global input, or
managed-server Java calls.
"""
from __future__ import annotations

from collections.abc import Sequence
import ctypes
from ctypes import wintypes
import hashlib
import json
import ntpath
import os
from pathlib import Path
import platform
import posixpath
import sys
import threading
from typing import Any

from ._desktop_service import (
    BLOCKED_PERMISSION,
    UNSUPPORTED_CONTROL,
    DesktopOperationError,
    MetadataOnlyDesktopAdapter,
    SavedCopy,
    WindowIdentity,
    WindowObservation,
)
from ._desktop_platforms import versioned_native_profile
from ._desktop_win32_identity import observe_process_birth_and_session
from ._desktop_selector_profile import load_selector_profile
from ._desktop_uia import WindowsUIAutomationGateway


# pywin32 312 does not export ``win32process.QueryFullProcessImageName``
# (W15d observation on pywin32 312), so the image path is read through
# kernel32 directly and the legacy pywin32 wrapper is only a fallback when
# the installed build still provides it.
# 32767 characters covers Windows extended-length paths, so a long image
# path is never truncated into a wrong identity.
_FULL_IMAGE_NAME_LIMIT_CHARS = 32767


#: The COMSOL process-launch option that disables WPF hardware acceleration.
#: On a non-switched private desktop, hardware-accelerated COMSOL WPF content
#: can be blank even when the capture itself succeeds; launching with this
#: option produced rendered content for capture_windows_window on the observed
#: COMSOL 6.3.0.290 and 6.4.0.293 private-desktop hosts.
COMSOL_WPF_HWACCELERATION_DISABLE_FLAG = "-disablehwacceleration"

#: Windows images that render the COMSOL desktop UI.  On the observed 6.3
#: host comsol.exe starts comsolmphclient.exe; on 6.4 it starts ComsolUI.exe.
#: All three image names belong to the private-desktop WPF launch tree.
#: The w26 field evidence launched comsol.exe directly with the option below;
#: launching either UI child directly with that option has not been
#: field-verified, and this set only classifies which image names the
#: desktop-side argv enforcement governs.  Headless or batch images such as
#: comsolmphserver.exe and comsolbatch.exe render no WPF window, their argv is
#: pinned by the trusted startup profile digests elsewhere, and this
#: desktop-side enforcement must not rewrite them.
WPF_DESKTOP_COMSOL_IMAGE_NAMES = frozenset({"comsol.exe", "comsolmphclient.exe", "comsolui.exe"})


def wpf_desktop_tree_allowed_images(launcher_image_path: str) -> tuple[str, ...]:
    """Return the launcher and observed UI children in its own directory."""
    path = ntpath if "\\" in launcher_image_path or "/" not in launcher_image_path else posixpath
    directory = path.dirname(launcher_image_path)
    return (launcher_image_path, path.join(directory, "comsolmphclient.exe"),
            path.join(directory, "ComsolUI.exe"))


def enforce_comsol_wpf_launch_command(command: Sequence[str]) -> list[str]:
    """Return the canonical Windows private-desktop COMSOL WPF launch argv.

    The returned argv carries COMSOL_WPF_HWACCELERATION_DISABLE_FLAG exactly
    once as its own argument, positioned as the first token after the image.
    That token position is the exact launch shape verified by the w26
    private-desktop captures, which started comsol.exe with the option
    immediately after the launcher through the pinned host launch harness.
    It is not a documented ordering requirement: the COMSOL command syntax
    also admits options after the target, and the effect of this option in a
    later position was never field-verified on the private desktop.  An
    existing case-insensitive occurrence at any position is therefore moved
    to the first token after the image, and every other token keeps its
    relative order.  Re-applying the result to itself changes nothing, so a
    private-desktop launch path may pass through this enforcement repeatedly
    without duplicating or dropping the token.  Malformed argv, and
    executables that are not observed WPF desktop COMSOL images, are refused
    without any modification.

    The product Session-1 launch owner in comsol_mcp._desktop_windows_launch
    passes the launch argv through this enforcement before it binds image or
    argv digests, before the launch permission grant is re-checked, and before
    the OS process-creation call; no other Windows COMSOL GUI launch path is
    authorized in the product.
    """
    if (isinstance(command, (str, bytes, bytearray))
            or not isinstance(command, Sequence) or not len(command)):
        raise DesktopOperationError(
            "DESKTOP_LAUNCH_COMMAND_INVALID",
            "a Windows private-desktop COMSOL launch requires a nonempty string argv sequence",
            safe_retry=True,
        )
    argv = list(command)
    if any(not isinstance(value, str) or "\x00" in value for value in argv):
        raise DesktopOperationError(
            "DESKTOP_LAUNCH_COMMAND_INVALID",
            "a Windows private-desktop COMSOL launch requires NUL-free string arguments",
            safe_retry=True,
        )
    launcher_name = argv[0].replace("/", "\\").rsplit("\\", 1)[-1].lower()
    if launcher_name not in WPF_DESKTOP_COMSOL_IMAGE_NAMES:
        raise DesktopOperationError(
            "DESKTOP_LAUNCH_NOT_WPF_DESKTOP",
            "the Windows COMSOL launch executable is not an observed WPF desktop image; "
            "headless Server and batch images keep their profile-pinned argv",
            safe_retry=True,
        )
    positions = [index for index, token in enumerate(argv)
                 if index > 0 and token.lower() == COMSOL_WPF_HWACCELERATION_DISABLE_FLAG]
    if len(positions) > 1:
        raise DesktopOperationError(
            "DESKTOP_LAUNCH_COMMAND_INVALID",
            "the launch argv already repeats the WPF hardware-acceleration option",
            safe_retry=True,
        )
    if positions:
        del argv[positions[0]]
    argv.insert(1, COMSOL_WPF_HWACCELERATION_DISABLE_FLAG)
    return argv


def _query_full_process_image_name_via_kernel32(process_handle: Any) -> str:
    """Read the process image path through kernel32.QueryFullProcessImageNameW."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    query_image_name = kernel32.QueryFullProcessImageNameW
    query_image_name.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    query_image_name.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(_FULL_IMAGE_NAME_LIMIT_CHARS)
    buffer_chars = wintypes.DWORD(_FULL_IMAGE_NAME_LIMIT_CHARS)
    # Recent pywin32 builds return a PyHANDLE object from OpenProcess; ctypes
    # marshals only plain integers for HANDLE, so convert before the call.
    if not query_image_name(int(process_handle), 0, buffer, ctypes.byref(buffer_chars)):
        raise ctypes.WinError(ctypes.get_last_error())
    image_path = buffer.value
    if not image_path:
        raise OSError("QueryFullProcessImageNameW returned an empty image path")
    return image_path


def _query_full_process_image_name(win32process_module: Any, process_handle: Any) -> str:
    """Prefer kernel32; use the legacy pywin32 wrapper only when it exists."""
    try:
        return _query_full_process_image_name_via_kernel32(process_handle)
    except (AttributeError, OSError, TypeError):
        # ``AttributeError`` covers ctypes without WinDLL (non-Windows) or a
        # kernel32 without the export; ``OSError`` covers WinDLL load failure
        # and a FALSE return from QueryFullProcessImageNameW; ``TypeError``
        # covers a handle that cannot be converted for the ctypes call.
        legacy_query = getattr(win32process_module, "QueryFullProcessImageName", None)
        if not callable(legacy_query):
            raise
        return legacy_query(process_handle, 0)


class WindowsMetadataAdapter(MetadataOnlyDesktopAdapter):
    """Read process/window birth identity using pywin32 and kernel32 on Windows only."""

    def status(self, runtime_id: str | None = None) -> dict[str, Any]:
        profile = versioned_native_profile("windows")
        if __import__("sys").platform != "win32":
            return {"platform": "windows", "permission_status": "UNKNOWN", "control_status": UNSUPPORTED_CONTROL,
                    "metadata_status": "WRONG_PLATFORM", **profile}
        return {"platform": "windows", "permission_status": "AVAILABLE", "control_status": UNSUPPORTED_CONTROL,
                "metadata_status": "AVAILABLE", "control_note": "metadata observer only; window controls are not implemented",
                **profile}

    def enumerate_windows(self, runtime_id: str | None = None) -> list[WindowObservation]:
        if __import__("sys").platform != "win32":
            raise DesktopOperationError("UNSUPPORTED_PLATFORM", "Windows Desktop metadata is available only on Windows", category=UNSUPPORTED_CONTROL)
        try:
            import win32api
            import win32con
            import win32gui
            import win32process
            import win32security
            import win32ts
        except ImportError as exc:
            raise DesktopOperationError("WINDOW_METADATA_UNAVAILABLE", "pywin32 is required for Windows process/window identity", category=UNSUPPORTED_CONTROL) from exc

        rows: list[WindowObservation] = []

        def visit(hwnd: int, _context: object) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if not pid:
                return True
            process = None
            token = None
            try:
                process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                executable = _query_full_process_image_name(win32process, process)
                basename = executable.replace("/", "\\").rsplit("\\", 1)[-1].lower()
                if not basename.startswith("comsol") or "mphserver" in basename or basename == "comsolmphserver.exe":
                    return True
                process_birth, session_number = observe_process_birth_and_session(
                    win32process, win32ts, process, int(pid),
                )
                token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
                # ``TokenUser`` yields the account SID that owns the process
                # (``S-1-5-21-...-1001`` on the W15d host), which is distinct
                # from that token's logon SID (``S-1-5-5-...``); both were
                # observed on the same process token there.  ``login_id``
                # intentionally records the token user SID by design.
                token_user = win32security.GetTokenInformation(token, win32security.TokenUser)
                login_id = win32security.ConvertSidToStringSid(token_user[0])
                version_info = win32api.GetFileVersionInfo(executable, "\\")
                product_ms = int(version_info.get("ProductVersionMS", 0))
                product_ls = int(version_info.get("ProductVersionLS", 0))
                if product_ms or product_ls:
                    version = ".".join(str(part) for part in (
                        product_ms >> 16, product_ms & 0xFFFF, product_ls >> 16, product_ls & 0xFFFF,
                    ))
                else:
                    version = "UNVERIFIED"
                identity = WindowIdentity(
                    platform="windows",
                    native_window_id=f"HWND:{int(hwnd):x}",
                    process_id=int(pid),
                    process_birth=process_birth,
                    login_id=str(login_id),
                    desktop_session_id=f"WTS:{session_number}",
                    comsol_version=version,
                )
                rows.append(WindowObservation(
                    identity=identity,
                    title=win32gui.GetWindowText(hwnd) or "",
                    control_status=UNSUPPORTED_CONTROL,
                ))
            except Exception:
                # Incomplete process identity is not upgraded to a caller handle.
                return True
            finally:
                if token is not None:
                    try:
                        win32api.CloseHandle(token)
                    except Exception:
                        pass
                if process is not None:
                    try:
                        win32api.CloseHandle(process)
                    except Exception:
                        pass
            return True

        try:
            win32gui.EnumWindows(visit, None)
        except Exception as exc:
            raise DesktopOperationError("WINDOW_ENUMERATION_FAILED", f"Windows window enumeration failed: {type(exc).__name__}", category=UNSUPPORTED_CONTROL) from exc
        return rows


class WindowsDesktopAdapter(WindowsMetadataAdapter):
    """Profile-gated native controls using the OS UI Automation client API."""

    def __init__(self, *, profile_path: str | os.PathLike[str] | None = None, gateway=None,
                 capture_fn=None):
        self.profile_path = os.fspath(profile_path) if profile_path is not None else os.environ.get("COMSOL_MCP_DESKTOP_SELECTOR_PROFILE")
        self.gateway = gateway or WindowsUIAutomationGateway()
        self._capture_fn = capture_fn
        self._gui_launch_owner = None
        self._gui_launch_owner_guard = threading.Lock()

    @staticmethod
    def _os_build() -> str:
        if sys.platform != "win32":
            raise DesktopOperationError("UNSUPPORTED_PLATFORM", "Windows UI Automation is only available on Windows", safe_retry=True)
        try:
            return str(int(sys.getwindowsversion().build))
        except Exception as exc:
            raise DesktopOperationError("DESKTOP_PROFILE_UNAVAILABLE", "Windows build identity is unavailable", safe_retry=True) from exc

    def _profile(self, identity: WindowIdentity) -> dict[str, Any]:
        return load_selector_profile(self.profile_path, identity, os_build=self._os_build())

    def status(self, runtime_id: str | None = None) -> dict[str, Any]:
        base = super().status(runtime_id)
        if sys.platform != "win32":
            return base
        if not self.profile_path:
            return {**base, "control_status": UNSUPPORTED_CONTROL,
                    "selector_profile": "UNAVAILABLE", "control_note": "no host-observed protected selector profile is installed"}
        try:
            from ._host_scoped_provider import verify_private_path_security
            evidence = verify_private_path_security(self.profile_path, directory=False)
        except Exception as exc:
            return {**base, "control_status": UNSUPPORTED_CONTROL,
                    "selector_profile": "UNTRUSTED", "control_note": getattr(exc, "code", type(exc).__name__)}
        return {**base, "control_status": "AVAILABLE", "selector_profile": "INSTALLED_REQUIRES_EXACT_HOST_MATCH",
                "profile_security": evidence, "control_note": "each window is separately checked against exact product/build and observed selectors"}

    def enumerate_windows(self, runtime_id: str | None = None) -> list[WindowObservation]:
        return self._decorate_windows(super().enumerate_windows(runtime_id))

    def _decorate_windows(self, rows: Sequence[WindowObservation]) -> list[WindowObservation]:
        result = []
        for row in rows:
            try:
                profile = self._profile(row.identity)
                if "active_model_label" not in profile["selectors"]:
                    raise DesktopOperationError("DESKTOP_PROFILE_INVALID", "profile lacks the active-model label observation required for binding", safe_retry=True)
                result.append(WindowObservation(row.identity, row.title, "AVAILABLE", row.owner_project_id))
            except DesktopOperationError:
                result.append(WindowObservation(row.identity, row.title, UNSUPPORTED_CONTROL, row.owner_project_id))
        return result

    def enumerate_windows_for_project(self, project_id: str,
                                      runtime_id: str | None = None) -> list[WindowObservation]:
        """Include this project's retained private desktop, with ordinary observations."""
        rows = list(super().enumerate_windows(runtime_id))
        rows.extend(self._owned_private_windows(project_id))
        return self._decorate_windows(rows)

    def revalidate_window(self, identity: WindowIdentity) -> WindowObservation | None:
        normal = super().revalidate_window(identity)
        if normal is not None:
            return normal
        # The coordinator binds the window lease to its originating project.
        # Revalidation still repeats Job, desktop, birth and token checks.
        return next((row for row in self._decorate_windows(self._owned_private_windows(None))
                     if row.identity == identity), None)

    def _owned_private_windows(self, project_id: str | None) -> list[WindowObservation]:
        """Observe only current Job members on our retained private desktop.

        Process handles remain open until the private desktop has been
        enumerated and each HWND's creation-time identity has been compared.
        Unreadable or changing membership yields no private observation.
        """
        with self._gui_launch_owner_guard:
            owner = self._gui_launch_owner
        if owner is None:
            return []
        try:
            import win32api
            import win32con
            from ._desktop_capture import _observe_hwnd
            from ._desktop_windows_launch import _normalize_path

            with owner._owner_lock:
                if (owner._phase != "ACTIVE" or not owner._owner_project_id
                        or (project_id is not None and owner._owner_project_id != project_id)):
                    return []
                desktop, job = owner._handles.get("desktop"), owner._handles.get("job")
                source = owner._launch_identity
                image, sid = source.get("image_path"), source.get("owner_sid")
                if not desktop or not job or not image or not sid or owner._launch_unix is None:
                    return []
                allowed = wpf_desktop_tree_allowed_images(str(image))
                allowed_keys = {_normalize_path(value) for value in allowed}
                members = {int(pid) for pid in owner.gateway.job_member_pids(job)}
                if not members or len(members) > 512 or any(pid <= 0 for pid in members):
                    return []
                handles = []
                try:
                    for pid in sorted(members):
                        handles.append(win32api.OpenProcess(
                            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid))
                    proofs = {pid: dict(owner.gateway.member_proof(
                        pid, allowed, 1, float(owner._launch_unix) - 5.0, sid))
                              for pid in members}
                    if any(row.get("proven") is not True or row.get("pid") != pid
                           or row.get("session") != 1 or row.get("token_user_sid") != sid
                           or not isinstance(row.get("birth_utc"), str)
                           or _normalize_path(str(row.get("image") or "")) not in allowed_keys
                           for pid, row in proofs.items()):
                        return []
                    candidates = owner.gateway.enumerate_desktop_windows(desktop, members)
                    observations = []
                    for row in candidates:
                        pid, hwnd = int(row.get("pid") or 0), int(row.get("hwnd") or 0)
                        if pid not in members or hwnd <= 0:
                            continue
                        identity = _observe_hwnd(hwnd)
                        if (identity.platform != "windows" or identity.native_window_id != f"HWND:{hwnd:x}"
                                or identity.process_id != pid or identity.process_birth != proofs[pid]["birth_utc"]
                                or identity.login_id != sid or identity.desktop_session_id != "WTS:1"):
                            continue
                        observations.append(WindowObservation(identity, str(row.get("title") or ""),
                                                              UNSUPPORTED_CONTROL, owner._owner_project_id))
                    if {int(pid) for pid in owner.gateway.job_member_pids(job)} != members:
                        return []
                    fresh = {(int(row.get("hwnd") or 0), int(row.get("pid") or 0))
                             for row in owner.gateway.enumerate_desktop_windows(desktop, members)}
                    if any((int(row.identity.native_window_id[5:], 16), row.identity.process_id) not in fresh
                           for row in observations):
                        return []
                    return observations
                finally:
                    for handle in reversed(handles):
                        win32api.CloseHandle(handle)
        except Exception:
            # No identity or window lease is minted from a partial proof.
            return []

    def _selector(self, identity: WindowIdentity, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        profile = self._profile(identity)
        try:
            return profile, profile["selectors"][name]
        except KeyError as exc:
            raise DesktopOperationError("DESKTOP_SELECTOR_UNAVAILABLE", f"no observed exact UIA selector is installed for {name}", safe_retry=True) from exc

    def observe_model(self, identity: WindowIdentity):
        from ._desktop_service import DesktopModelObservation
        profile, label_selector = self._selector(identity, "active_model_label")
        label = self.gateway.read(identity, label_selector)
        if not label:
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "active model label readback is empty", safe_retry=True)
        selectors = profile["selectors"]
        endpoint = self.gateway.read(identity, selectors["active_server_endpoint"]) if "active_server_endpoint" in selectors else None
        standalone_id = self.gateway.read(identity, selectors["standalone_model_id"]) if "standalone_model_id" in selectors else None
        fingerprint = self.gateway.read(identity, selectors["model_fingerprint"]) if "model_fingerprint" in selectors else None
        dirty = None
        if "model_dirty" in selectors:
            raw_dirty = self.gateway.read(identity, selectors["model_dirty"])
            states = selectors["model_dirty"].get("states", {})
            if raw_dirty == states.get("dirty"):
                dirty = True
            elif raw_dirty == states.get("clean"):
                dirty = False
            else:
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "model dirty selector returned an unrecognized observed state", safe_retry=True)
        if endpoint:
            mode = "UNVERIFIED"
        elif standalone_id and fingerprint and dirty is not None:
            mode = "STANDALONE"
        else:
            mode = "UNVERIFIED"
        return DesktopModelObservation(mode, server_endpoint=endpoint or None,
                                       standalone_model_id=standalone_id or None,
                                       fingerprint=fingerprint or None, dirty=dirty,
                                       active_model_label=label)

    def show_model(self, identity: WindowIdentity, snapshot):
        _profile, selector = self._selector(identity, "show_model")
        result = self.gateway.invoke(identity, selector, selection=selector["pattern"] == "selection")
        return {"verified": True, "selector_id": result["selector_id"],
                "target_model_ref": snapshot.model_ref.as_dict(), "profile_sha256": _profile["profile_sha256"]}

    @staticmethod
    def _node_digest(path: Any) -> str:
        try:
            raw = json.dumps(path, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                             allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise DesktopOperationError("INVALID_REQUEST", "NodePath is not canonical finite JSON", safe_retry=True) from exc
        return hashlib.sha256(raw).hexdigest()

    def select_node(self, identity: WindowIdentity, path: Any):
        profile = self._profile(identity)
        digest = self._node_digest(path)
        selector_id = profile.get("node_paths", {}).get(digest)
        selector = profile["selectors"].get(selector_id) if selector_id else None
        if selector is None:
            raise DesktopOperationError("DESKTOP_SELECTOR_UNAVAILABLE", "NodePath has no exact host-observed UIA mapping", safe_retry=True)
        result = self.gateway.invoke(identity, selector, selection=selector["pattern"] == "selection")
        return {"verified": True, "selected_path": path, "selector_id": result["selector_id"],
                "profile_sha256": profile["profile_sha256"]}

    def perform_action(self, identity: WindowIdentity, plan):
        profile = self._profile(identity)
        descriptor = profile.get("actions", {}).get(plan.action_id)
        if (not isinstance(descriptor, dict)
                or plan.arguments != {"profile_sha256": profile["profile_sha256"], "descriptor": descriptor}
                or plan.mutates_model is not descriptor.get("mutates_model")):
            raise DesktopOperationError("ACTION_PROFILE_MISMATCH", "action plan is not the exact host-observed profile descriptor", safe_retry=True)
        before = descriptor["before"]
        before_selector = profile["selectors"][before["selector_id"]]
        if self.gateway.read(identity, before_selector) != before["value"]:
            raise DesktopOperationError("ACTION_PRECONDITION_CHANGED", "the observed action precondition changed before UIA invocation", side_effect_started=True, safe_retry=False)
        selector = profile["selectors"][descriptor["selector_id"]]
        result = self.gateway.invoke(identity, selector, selection=selector["pattern"] == "selection")
        after = descriptor["after"]
        after_selector = profile["selectors"][after["selector_id"]]
        try:
            after_value = self.gateway.read(identity, after_selector)
        except DesktopOperationError as exc:
            exc.side_effect_started = True
            exc.safe_retry = False
            raise
        if after_value != after["value"]:
            raise DesktopOperationError("ACTION_POSTCONDITION_UNKNOWN", "UIA action did not produce its exact observed readback", side_effect_started=True, safe_retry=False)
        return {"verified": True, "action_id": plan.action_id, "selector_id": result["selector_id"],
                "precondition": "MATCHED", "postcondition": "MATCHED",
                "profile_sha256": profile["profile_sha256"]}

    def resolve_action(self, identity: WindowIdentity, action):
        from ._desktop_service import DesktopActionPlan
        if not isinstance(action, dict) or set(action) - {"action_id", "target", "arguments"}:
            raise DesktopOperationError("ACTION_NOT_AUTHORIZED", "Desktop action request contains fields outside the observed host profile", safe_retry=True)
        action_id = action.get("action_id")
        if (not isinstance(action_id, str) or action.get("target") != "window"
                or ("arguments" in action and (not isinstance(action["arguments"], dict) or action["arguments"]))):
            raise DesktopOperationError("ACTION_NOT_AUTHORIZED", "profile-gated actions accept only an exact window action with no unobserved arguments", safe_retry=True)
        profile = self._profile(identity)
        descriptor = profile.get("actions", {}).get(action_id)
        if not isinstance(descriptor, dict):
            raise DesktopOperationError("DESKTOP_SELECTOR_UNAVAILABLE", "action ID has no exact host-observed UIA policy", safe_retry=True)
        before = descriptor["before"]
        actual = self.gateway.read(identity, profile["selectors"][before["selector_id"]])
        if actual != before["value"]:
            raise DesktopOperationError("ACTION_PRECONDITION_FAILED", "observed action precondition does not match the current window", safe_retry=True)
        return DesktopActionPlan(action_id, descriptor["mutates_model"],
                                 {"profile_sha256": profile["profile_sha256"], "descriptor": descriptor})

    def shell_execute(self, identity: WindowIdentity, artifact):
        profile = self._profile(identity)
        shell_names = {"shell_input", "shell_run", "shell_output", "shell_busy"}
        if not shell_names <= set(profile["selectors"]):
            raise DesktopOperationError("DESKTOP_SELECTOR_UNAVAILABLE", "profile lacks the complete observed Java Shell control set", safe_retry=True)
        if artifact.content is None or len(artifact.content) != artifact.size:
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "immutable registered source bytes are unavailable", safe_retry=True)
        result = self.gateway.execute_shell(identity, {name: profile["selectors"][name] for name in shell_names},
                                            artifact.content, artifact.sha256)
        return {**result, "artifact_id": artifact.artifact_id,
                "profile_sha256": profile["profile_sha256"],
                "window_identity_fingerprint": identity.fingerprint()}

    def capture(self, identity: WindowIdentity, region: str):
        if region != "window":
            raise DesktopOperationError("CAPTURE_SCOPE_REJECTED", "Windows capture currently supports only the exact observed window region", safe_retry=True)
        if self._capture_fn is None:
            from ._desktop_capture import capture_windows_window
            capture = capture_windows_window(identity)
        else:
            capture = self._capture_fn(identity)
        if capture.target_identity_fingerprint != identity.fingerprint() or capture.region != "window" or capture.scope != "target_window":
            raise DesktopOperationError("CAPTURE_UNVERIFIED", "window capture identity or scope does not match the observed HWND", side_effect_started=True, safe_retry=False)
        return {"verified": True, "region": "window", "scope": "target_window",
                "format": capture.format, "width": capture.width, "height": capture.height,
                "sha256": capture.sha256, "size": len(capture.data), "image_bytes": capture.data,
                "target_identity_fingerprint": identity.fingerprint(),
                "profile_id": "comsol-mcp.windows-window-capture/v1"}

    def launch_session1_gui(self, request, before_process_create):
        """Start the pinned COMSOL GUI on one fresh Session-1 private desktop.

        This is the product launch owner behind desktop.launch_session1_gui.
        The trusted launch profile names the exact pinned comsol.exe launcher,
        its ProductVersion, its image sha256, and the owner-managed workspace;
        it is verified with the host private-path security helper before it is
        parsed, and the owner then enforces the WPF launch argv, pins the
        image/argv digests, and calls back into the coordinator to reauthorize
        and mark the effect immediately before Process Create.  The owner is
        cached for the process lifetime so its ACTIVE/HELD handle-holding state
        survives across coordinator dispatches.

        Deployment precondition: the owner only proceeds when the process
        hosting this adapter (i.e. the control daemon itself) runs inside the
        interactive Session-1 user session.  When the control daemon is the
        Session-0 SCM service, this route is refused before any desktop, Job, or
        process is created, because a Session-0 service station is never the
        Session-1 WinSta0 and this build ships no authorized Session-0 to
        Session-1 owner relay.
        """
        if sys.platform != "win32":
            raise DesktopOperationError(
                "UNSUPPORTED_CONTROL",
                "the Session-1 private-desktop COMSOL GUI launch owner is Windows-only; "
                "the GUI stays attach-first here and no process was created",
                category=UNSUPPORTED_CONTROL, safe_retry=True,
            )
        from ._desktop_windows_launch import (
            GUI_LAUNCH_PROFILE_ENV,
            WindowsGuiNativeGateway,
            WindowsSessionOneGuiLaunchOwner,
            load_trusted_windows_gui_launch_profile,
        )
        profile_path = os.environ.get(GUI_LAUNCH_PROFILE_ENV)
        if not profile_path:
            raise DesktopOperationError(
                "DESKTOP_LAUNCH_NOT_CONFIGURED",
                "no trusted Windows GUI launch profile is installed "
                f"({GUI_LAUNCH_PROFILE_ENV} is unset); the GUI stays attach-first and nothing was created",
                safe_retry=False,
            )
        try:
            from ._host_scoped_provider import verify_private_path_security
            verify_private_path_security(profile_path, directory=False)
        except Exception as exc:
            raise DesktopOperationError(
                "DESKTOP_LAUNCH_PROFILE_UNTRUSTED",
                f"the GUI launch profile failed private-path security: {getattr(exc, 'code', type(exc).__name__)}",
                safe_retry=False,
            ) from exc
        with self._gui_launch_owner_guard:
            if self._gui_launch_owner is None:
                policy = load_trusted_windows_gui_launch_profile(profile_path)
                self._gui_launch_owner = WindowsSessionOneGuiLaunchOwner(policy, WindowsGuiNativeGateway())
            owner = self._gui_launch_owner
        return owner.launch(request, before_process_create)

    def release_session1_gui(self, request, before_close):
        """Release the private-desktop GUI tree this adapter's owner holds.

        The same owner instance that performed the launch reconciles it: member
        and exit proofs first, then the coordinator reauthorizes and marks the
        effect through before_close, then WM_CLOSE plus a bounded natural-exit
        wait, and only then the handle closes with the desktop absence re-checked.
        Nothing here terminates a process or a Job.
        """
        if sys.platform != "win32":
            raise DesktopOperationError(
                "UNSUPPORTED_CONTROL",
                "the Session-1 private-desktop COMSOL GUI release owner is Windows-only; "
                "no handle was closed",
                category=UNSUPPORTED_CONTROL, safe_retry=True,
            )
        with self._gui_launch_owner_guard:
            owner = self._gui_launch_owner
        if owner is None:
            raise DesktopOperationError(
                "DESKTOP_RELEASE_NOT_ACTIVE",
                "this adapter never launched a Session-1 private-desktop GUI tree, so it holds "
                "no desktop, Job, or child handle to release",
                safe_retry=True,
            )
        return owner.release(request, before_close)

    def save_copy(self, identity: WindowIdentity, destination: Path, source=None):
        profile = self._profile(identity)
        required = {"save_copy", "save_path", "save_confirm", "save_complete"}
        if not required <= set(profile["selectors"]):
            raise DesktopOperationError("DESKTOP_SELECTOR_UNAVAILABLE", "profile lacks exact observed Save Copy and completion selectors", safe_retry=True)
        from ._desktop_service import DesktopModelObservation
        if (not isinstance(source, DesktopModelObservation) or source.mode != "STANDALONE"
                or not isinstance(source.standalone_model_id, str) or not source.standalone_model_id
                or not isinstance(source.active_model_label, str) or not source.active_model_label
                or not isinstance(source.fingerprint, str) or not source.fingerprint
                or type(source.dirty) is not bool):
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "Save Copy requires a complete standalone source baseline before UI effects", safe_retry=True)
        before = self.observe_model(identity)
        if (before.mode != source.mode or before.standalone_model_id != source.standalone_model_id
                or before.active_model_label != source.active_model_label
                or before.fingerprint != source.fingerprint or before.dirty != source.dirty):
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "standalone source changed before Save Copy", safe_retry=True)
        if self.save_copy_completion_state(identity, side_effect_started=False) != "idle":
            raise DesktopOperationError("SAVE_COPY_NOT_IDLE", "profiled Save Copy control is not in its observed idle state", safe_retry=True)
        selectors = {name: profile["selectors"][name] for name in required}
        self.gateway.save_copy(identity, selectors, str(destination))
        after = self.observe_model(identity)
        if (after.mode != source.mode or after.standalone_model_id != source.standalone_model_id
                or after.active_model_label != source.active_model_label or after.dirty != source.dirty
                or after.fingerprint != source.fingerprint):
            raise DesktopOperationError("SOURCE_MODEL_NOT_PRESERVED", "source signal changed or lacks an exact preservation baseline", side_effect_started=True, safe_retry=False)
        # Completion, ownership and hash are established by the coordinator's
        # pinned host-private staging verifier after UIA returns. Hashing a
        # caller path here would race an unfinished or replaced Save Copy.
        return SavedCopy(str(destination), None, True, bool(after.dirty), str(after.fingerprint), None)

    def save_copy_completion_state(self, identity: WindowIdentity, *, side_effect_started: bool = False) -> str:
        from ._desktop_service import UNSUPPORTED_CONTROL
        try:
            profile = self._profile(identity)
            selector = profile["selectors"].get("save_complete")
            states = selector.get("states") if isinstance(selector, dict) else None
            if not isinstance(states, dict) or set(states) != {"idle", "busy", "complete"}:
                raise DesktopOperationError(
                    "SAVE_COPY_COMPLETION_UNAVAILABLE",
                    "profile lacks a distinct observed idle/busy/complete selector",
                    category=UNSUPPORTED_CONTROL, side_effect_started=side_effect_started,
                    safe_retry=not side_effect_started,
                )
            observed = self.gateway.read(identity, selector)
            for state, expected in states.items():
                if observed == expected:
                    return state
            raise DesktopOperationError(
                "SAVE_COPY_COMPLETION_UNKNOWN", "UIA completion selector returned an unrecognized state",
                category=UNSUPPORTED_CONTROL if not side_effect_started else "MODEL_BINDING_UNKNOWN",
                side_effect_started=side_effect_started, safe_retry=not side_effect_started,
            )
        except DesktopOperationError as exc:
            if side_effect_started:
                exc.side_effect_started = True
                exc.safe_retry = False
                exc.category = "MODEL_BINDING_UNKNOWN"
            raise

    def verify_source_preserved(self, identity: WindowIdentity, source):
        from ._desktop_service import SourcePreservation
        current = self.observe_model(identity)
        return SourcePreservation(
            current.mode == source.mode and current.active_model_label == source.active_model_label
            and current.standalone_model_id == source.standalone_model_id
            and current.fingerprint == source.fingerprint and current.dirty == source.dirty,
            current.standalone_model_id or "", current.fingerprint or "", bool(current.dirty),
        )

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
