"""Session-1 private-desktop owner for the Windows COMSOL GUI process.

The product is attach-first for the COMSOL Desktop GUI: until now no
desktop-side launch owner existed, and the Session-1 private desktop was
created only by the pinned W26 task harness.  This module is the product
launch owner for exactly one GUI tree.  It reproduces the field-verified
harness shape and nothing more:

DEPLOYMENT PRECONDITION (open architectural gap, stated rather than papered
over): the A1 control daemon is normally the Session-0 SCM service.  A
Session-0 process owns a Service-0 window station, which is never the
interactive Session-1 WinSta0, so this owner refuses such a caller before it
creates any desktop, Job, or process.  This build therefore ships NO
authorized Session-0 to Session-1 owner handoff or relay: the GUI launch only
works when the process hosting the control daemon runs inside the interactive Session-1
user session.  Wiring a Session-0 service to a Session-1 owner is NOT
implemented here and must not be inferred from this source path.

* the owning process must itself run in interactive Session 1
  (ProcessIdToSessionId of the owner equals 1); the Session-0 service
  window station is never treated as the Session-1 WinSta0, and no desktop,
  Job, or process is ever created when the session check fails;
* exactly one private desktop named from the durable operation identity plus
  a per-launch random nonce and one unnamed kill-on-close Job; the desktop is on the owner's
  (Session-1) window station, whose name is read back rather than assumed;
* the launch argv is the measured comsol.exe launcher form only: the pinned
  image, the shared enforce_comsol_wpf_launch_command enforcement that pins
  -disablehwacceleration at the first token after the image, and the
  owner-managed -prefsdir/-tmpdir redirections.  Callers supply no argv,
  environment, desktop, or Job input at any layer;
* the enforced argv is digested together with an image sha256 and the
  exact ProductVersion gate before the launch permission grant is
  re-checked, and that grant re-check runs immediately before the OS
  Process Create call;
* CreateProcess runs CREATE_SUSPENDED on the private desktop, the child is
  assigned to the Job before it can run, and the returned PID is then
  proven (Job membership, Session 1, token user SID equal to the owner's,
  PID birth read from the handle the owner holds) before any window is
  accepted; visible windows are matched only against Job members on this
  launch's own desktop.
* the pinned image chain is object-pinned before its digest is bound: every
  ancestor directory is retained top-down (drive root first, each further
  component opened relative to the retained parent with OBJ_DONT_REPARSE)
  through NtCreateFile with FILE_TRAVERSE and a share mode that omits
  FILE_SHARE_DELETE, and the image leaf is opened relative to the deepest
  pin.  While those pins are held the OS refuses any rename or delete of a
  pinned directory object, so a process able to rename an ancestor cannot
  swap the name CreateProcess resolves between the digest read and the OS
  image open and swap it back before the post-create checks; the workspace
  root's own ancestors receive the same traversal pins.  A metadata-only
  open never enters the share-access table and is never used for a pin.

Unknown states are pinned by this owner.  Once Process Create has returned,
every failure path preserves the raw desktop/Job/process handles, moves the
owner to HELD, and refuses any further launch until the owning process
restarts; the durable coordinator additionally fences the attempt as
UNKNOWN with safe_retry=false, and its idempotency store replays that
fencing instead of launching a second GUI.  Before Process Create the
outcome is determinate (nothing was created), handles created so far are
closed with the desktop re-open verified absent, and the owner stays IDLE.
Native evidence for this source path remains NOT_RUN until a real Session-1
Windows acceptance is recorded; nothing here performs one.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json
import ntpath
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from typing import Any

from ._desktop_service import MODEL_BINDING_UNKNOWN, DesktopOperationError
from ._desktop_windows import (
    COMSOL_WPF_HWACCELERATION_DISABLE_FLAG,
    WPF_DESKTOP_COMSOL_IMAGE_NAMES,
    enforce_comsol_wpf_launch_command,
    wpf_desktop_tree_allowed_images,
)
from ._desktop_windows_workspace import WindowsGuiImageAncestorPins


#: Environment variable naming the protected JSON launch profile.  The profile
#: is verified with the host private-path security helper before it is parsed.
GUI_LAUNCH_PROFILE_ENV = "COMSOL_MCP_WINDOWS_GUI_LAUNCH_PROFILE"

#: Only the field-verified launcher image may be started by the product.  The
#: comsolmphclient.exe (6.3) and ComsolUI.exe (6.4) UI images belong to the
#: same WPF tree as Job-inherited children, never directly launched here.
WINDOWS_GUI_LAUNCHER_IMAGE = "comsol.exe"

_PROFILE_SCHEMA = "comsol-mcp.windows-gui-launch-profile/v1"
_PROFILE_REQUIRED_KEYS = frozenset({
    "schema", "image_path", "expected_product_version", "expected_image_sha256", "workspace_root",
})
_PROFILE_ALLOWED_KEYS = _PROFILE_REQUIRED_KEYS | frozenset(
    {"window_needle", "window_wait_s", "release_wait_s"})
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PRODUCT_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}")
#: Window titles matching this are never surfaced (W26 harness privacy guard).
_FORBIDDEN_WINDOW_TITLE = re.compile(
    r"(?i)licenseinfo|license\.dat|unknown_frozen|\.(lic|key|pem|p12|pfx)(\b|$)"
)
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_-]+")
_DEFAULT_WINDOW_NEEDLE = "COMSOL Multiphysics"
_DEFAULT_WINDOW_WAIT_S = 240.0
_MAX_WINDOW_WAIT_S = 600.0
#: Bounded natural-exit wait used only by the release/reconcile path; a timeout
#: there is a hold, never permission to terminate or close a Job handle.
_DEFAULT_RELEASE_WAIT_S = 300.0
_MAX_RELEASE_WAIT_S = 1800.0

#: Right the owner grants its own token user on the private desktop, and the
#: only ACE the created desktop's DACL may carry (desktop all-access, read
#: back and compared after CreateDesktopW).
DESKTOP_RIGHTS_MASK = 0x000F01FF

#: The system environment variables the measured private-desktop launch kept;
#: everything else is withheld and TEMP/USERPROFILE-style locations are
#: redirected into the owner-managed launch workspace (W26 mph_env shape).
_INHERITED_ENV_KEYS = (
    "SystemRoot", "SystemDrive", "windir", "COMSPEC", "PATHEXT", "PATH", "Path",
    "COMPUTERNAME", "USERDOMAIN", "USERNAME", "ProgramFiles", "ProgramFiles(x86)",
    "ProgramW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)


def _refusal(code: str, message: str, *, safe_retry: bool) -> DesktopOperationError:
    return DesktopOperationError(code, message, safe_retry=safe_retry)


def _held_refusal(stage: str, cause: str) -> DesktopOperationError:
    """Unresolved owner states are UNKNOWN, never replayed, always handle-holding."""
    return DesktopOperationError(
        "DESKTOP_LAUNCH_STATE_UNKNOWN",
        f"the private-desktop GUI {stage} outcome is unresolved; cause: {cause}; "
        "remaining desktop, Job, child, and image handles and ownership records are retained "
        "and this owner replays no launch",
        category=MODEL_BINDING_UNKNOWN,
        side_effect_started=True,
        safe_retry=False,
    )


class DesktopNativeCallUnknown(RuntimeError):
    """An ambiguous desktop call retains any returned handles and allocations."""

    def __init__(self, message: str, *, handle: int | None = None,
                 allocations: tuple[tuple[str, int], ...] = ()):
        super().__init__(message)
        self.handle = int(handle) if handle else None
        self.allocations = allocations


class DesktopExistingHandleUnknown(DesktopNativeCallUnknown):
    """CreateDesktop returned a handle for a name that was already present."""

    def __init__(self, handle: int):
        super().__init__("the desktop name was already present; its handle is retained",
                         handle=handle)


@dataclass(frozen=True, slots=True)
class WindowsGuiLaunchPolicy:
    """Frozen pinned shape for one Session-1 private-desktop GUI launch."""

    image_path: str
    expected_product_version: str
    expected_image_sha256: str
    workspace_root: str
    window_needle: str
    window_wait_s: float
    release_wait_s: float


def load_windows_gui_launch_profile(path: str | os.PathLike[str]) -> WindowsGuiLaunchPolicy:
    """Parse a profile document without conferring production authority."""
    profile_path = Path(os.fspath(path))
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _refusal("DESKTOP_LAUNCH_PROFILE_UNAVAILABLE",
                       f"the Windows GUI launch profile could not be read: {type(exc).__name__}",
                       safe_retry=True) from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "the Windows GUI launch profile is not valid JSON",
                       safe_retry=True) from exc
    return _parse_windows_gui_launch_profile(raw)


def load_trusted_windows_gui_launch_profile(path: str | os.PathLike[str]) -> WindowsGuiLaunchPolicy:
    """Parse bytes read through the existing private-file identity and ACL fence."""
    from ._desktop_selector_profile import _read_private_profile

    raw, _digest = _read_private_profile(path)
    return _parse_windows_gui_launch_profile(raw)


def _parse_windows_gui_launch_profile(raw: Any) -> WindowsGuiLaunchPolicy:
    if not isinstance(raw, dict):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "the Windows GUI launch profile must be a JSON object",
                       safe_retry=True)
    if set(raw) - _PROFILE_ALLOWED_KEYS:
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID",
                       "the Windows GUI launch profile contains fields outside the closed schema",
                       safe_retry=True)
    if raw.get("schema") != _PROFILE_SCHEMA:
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "the Windows GUI launch profile schema is not recognized",
                       safe_retry=True)
    image_path = raw.get("image_path")
    if (not isinstance(image_path, str) or not os.path.isabs(image_path)
            or image_path.replace("/", "\\").rsplit("\\", 1)[-1].lower() != WINDOWS_GUI_LAUNCHER_IMAGE):
        raise _refusal("DESKTOP_LAUNCH_NOT_WPF_DESKTOP",
                       "the pinned GUI launch image must be an absolute path to the field-verified comsol.exe launcher",
                       safe_retry=False)
    version = raw.get("expected_product_version")
    if not isinstance(version, str) or not _PRODUCT_VERSION.fullmatch(version):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "expected_product_version must be a dotted product version",
                       safe_retry=True)
    digest = raw.get("expected_image_sha256")
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "expected_image_sha256 must be a lowercase sha256 hex digest",
                       safe_retry=True)
    workspace_root = raw.get("workspace_root")
    if not isinstance(workspace_root, str) or not os.path.isabs(workspace_root):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "workspace_root must be an absolute owner-managed path",
                       safe_retry=True)
    needle = raw.get("window_needle", _DEFAULT_WINDOW_NEEDLE)
    if not isinstance(needle, str) or not needle or _FORBIDDEN_WINDOW_TITLE.search(needle):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID", "window_needle must be a non-empty safe window needle",
                       safe_retry=True)
    wait_s = raw.get("window_wait_s", _DEFAULT_WINDOW_WAIT_S)
    if isinstance(wait_s, bool) or not isinstance(wait_s, (int, float)) or not 0 < wait_s <= _MAX_WINDOW_WAIT_S:
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID",
                       f"window_wait_s must be between 0 and {_MAX_WINDOW_WAIT_S} seconds",
                       safe_retry=True)
    release_wait_s = raw.get("release_wait_s", _DEFAULT_RELEASE_WAIT_S)
    if (isinstance(release_wait_s, bool) or not isinstance(release_wait_s, (int, float))
            or not 0 < release_wait_s <= _MAX_RELEASE_WAIT_S):
        raise _refusal("DESKTOP_LAUNCH_PROFILE_INVALID",
                       f"release_wait_s must be between 0 and {_MAX_RELEASE_WAIT_S} seconds",
                       safe_retry=True)
    return WindowsGuiLaunchPolicy(
        image_path=image_path, expected_product_version=version, expected_image_sha256=digest,
        workspace_root=workspace_root, window_needle=needle, window_wait_s=float(wait_s),
        release_wait_s=float(release_wait_s),
    )


def build_private_desktop_launch_argv(policy: WindowsGuiLaunchPolicy, launch_root: Path) -> list[str]:
    """Return the enforced measured argv: pinned image, enforced WPF flag, private dirs.

    The -prefsdir/-tmpdir redirections are the other half of the field-verified
    start; they always point into this launch's owner-managed workspace, so no
    caller or environment value can enter the argv.  The enforcement call is the
    only producer of the WPF flag token, and it runs before any digest is bound.
    """
    unenforced = [
        policy.image_path,
        "-prefsdir", str(launch_root / "prefs"),
        "-tmpdir", str(launch_root / "tmp"),
    ]
    return enforce_comsol_wpf_launch_command(unenforced)


def build_private_desktop_launch_environment(launch_root: Path,
                                             base_environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Rebuild the W26 mph_env shape: minimal system keys plus redirected private dirs."""
    source = base_environ if base_environ is not None else os.environ
    env = {key: source[key] for key in _INHERITED_ENV_KEYS if key in source}
    env.update({
        "TEMP": str(launch_root / "tmp"),
        "TMP": str(launch_root / "tmp"),
        "USERPROFILE": str(launch_root / "profile"),
        "APPDATA": str(launch_root / "profile" / "Roaming"),
        "LOCALAPPDATA": str(launch_root / "profile" / "Local"),
    })
    return env


def _digest_argv(argv: list[str]) -> str:
    encoded = json.dumps(argv, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


#: Written as chr(92) so no source-level escape can corrupt a path comparison.
_BACKSLASH = chr(92)


def _normalize_path(value: str) -> str:
    """Case- and separator-insensitive form for comparing OS-reported paths."""
    return str(value).replace("/", _BACKSLASH).casefold().rstrip(_BACKSLASH)


def _image_name(path: str) -> str:
    """Basename of a Windows image path, accepting either separator."""
    return str(path).replace("/", _BACKSLASH).rsplit(_BACKSLASH, 1)[-1]


def _file_identity_key(identity: Mapping[str, Any]) -> tuple:
    """Comparable (volume serial, file index, size) key for one image file.

    A missing field is never treated as equal to another missing field: it is
    reported as unreadable and refuses the binding.
    """
    values = []
    for field in ("volume_serial", "file_index", "size"):
        value = identity.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            return ("unreadable", field)
        values.append(int(value))
    return tuple(values)


def _utc_text_to_unix(text: str) -> float:
    """Seconds since the epoch for the "UTC:...Z" birth encoding used here."""
    from datetime import datetime, timezone

    value = str(text)
    if not value.startswith("UTC:"):
        raise ValueError("birth text is not a UTC-encoded timestamp")
    parsed = datetime.fromisoformat(value[4:].replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("birth timestamp is not timezone-aware")
    return parsed.astimezone(timezone.utc).timestamp()


def _split_os_command_line(command_line: str) -> list[str]:
    """Split a Windows process command line the way the C runtime argv parser does.

    Only used to compare the OS-read PEB command line against the pinned launch
    shape; an unexpected line is a failed readback, never a pass.
    """
    tokens: list[str] = []
    index = 0
    length = len(command_line)
    while index < length:
        while index < length and command_line[index] == " ":
            index += 1
        if index >= length:
            break
        token: list[str] = []
        in_quotes = False
        while index < length and (command_line[index] != " " or in_quotes):
            char = command_line[index]
            if char == _BACKSLASH:
                backslashes = 0
                while index < length and command_line[index] == _BACKSLASH:
                    backslashes += 1
                    index += 1
                if index < length and command_line[index] == '"':
                    token.append(_BACKSLASH * (backslashes // 2))
                    if backslashes % 2 == 0:
                        in_quotes = not in_quotes
                    else:
                        token.append('"')
                    index += 1
                else:
                    token.append(_BACKSLASH * backslashes)
            elif char == '"':
                in_quotes = not in_quotes
                index += 1
            else:
                token.append(char)
                index += 1
        tokens.append("".join(token))
    return tokens


def _reparse_free(path: Path) -> str | None:
    """Return the reason this path is not a plain, non-reparse chain, or None.

    The launch workspace and the pinned image are walked component by component:
    a symlink or NTFS reparse point anywhere in the chain could redirect the
    pinned path between the digest read and the OS CreateProcess call, so the
    launch is refused rather than resolved through it.
    """
    candidate = Path(path)
    for component in [candidate, *candidate.parents]:
        try:
            info = os.lstat(component)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return type(exc).__name__
        if _is_reparse_stat(info):
            return str(component)
    return None


def _is_reparse_stat(info: os.stat_result) -> bool:
    import stat as _stat

    if _stat.S_ISLNK(info.st_mode):
        return True
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    return bool(attributes & 0x00000400)  # FILE_ATTRIBUTE_REPARSE_POINT


#: Rights kept on every image-ancestor directory object for the whole launch.
#: The pin requests FILE_TRAVERSE (0x20) -- a file-access right that enters
#: the object's share-access table -- together with the attribute reads the
#: identity readback needs.  A handle without any file-access right (for
#: example a metadata-only or READ_CONTROL-only open) never enters that
#: table, so it never blocks a rename and is never used for a pin here.
IMAGE_ANCESTOR_PIN_ACCESS = 0x001000A0 | 0x00000020
#: FILE_SHARE_READ|FILE_SHARE_WRITE with FILE_SHARE_DELETE omitted: while a
#: pin is held the OS refuses every later open that requests DELETE on that
#: directory object, which is what blocks rename/delete of a pinned ancestor.
IMAGE_ANCESTOR_PIN_SHARE = 0x00000003
#: FILE_DIRECTORY_FILE|FILE_SYNCHRONOUS_IO_NONALERT for ancestor pins and
#: FILE_NON_DIRECTORY_FILE|FILE_SYNCHRONOUS_IO_NONALERT for the image leaf.
IMAGE_ANCESTOR_PIN_OPTIONS = 0x00000001 | 0x00000020
IMAGE_LEAF_PIN_OPTIONS = 0x00000040 | 0x00000020
#: SYNCHRONIZE|READ_ATTRIBUTES|FILE_READ_DATA for the image leaf pin.
IMAGE_LEAF_PIN_ACCESS = 0x00100081
#: OBJ_CASE_INSENSITIVE|OBJ_DONT_REPARSE: name parsing that meets a reparse
#: point fails the open instead of following it.  This applies only to
#: handle-relative component opens; the DOS drive letter itself is an
#: object-manager symlink and is opened through documented CreateFileW.
_PIN_OBJECT_ATTRIBUTES = 0x00000040 | 0x00001000
#: FILE_FLAG_BACKUP_SEMANTICS for the CreateFileW drive-root pin.
_DRIVE_ROOT_PIN_FLAGS = 0x02000000
_DRIVE_LETTER = re.compile(r"[A-Za-z]:")
_RESERVED_COMPONENTS = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_RESERVED_COMPONENTS.update(
    f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789")


def _ordinary_component(part: str) -> bool:
    """True only for a plain Windows name, mirroring the publication validator."""
    if not part or part in {".", ".."} or part[-1] in " .":
        return False
    if part.split(".", 1)[0].upper() in _RESERVED_COMPONENTS:
        return False
    return not any(ord(char) < 32 or char in '<>:"|?*~' for char in part)





class WindowsGuiNativeGateway:
    """Win32 boundary mirroring the reviewed W26 harness primitives.

    Every method imports and calls lazily so this module stays importable off
    Windows; the desktop path is composed from the window-station name the
    owner read back, never a hardcoded assumption that this process's station
    is the Session-1 console station.
    """

    def workspace_pins(self, root: str):
        from ._desktop_windows_workspace import new_workspace_pins

        return new_workspace_pins(root)

    def self_session_id(self) -> int:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel32.ProcessIdToSessionId.restype = ctypes.wintypes.BOOL
        session = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
            raise OSError(f"ProcessIdToSessionId(self) failed: {ctypes.get_last_error()}")
        return int(session.value)

    def process_session_id(self, pid: int) -> int:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel32.ProcessIdToSessionId.restype = ctypes.wintypes.BOOL
        session = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(session)):
            raise OSError(f"ProcessIdToSessionId({pid}) failed: {ctypes.get_last_error()}")
        return int(session.value)

    def window_station_name(self) -> str:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetProcessWindowStation.restype = wintypes.HWINSTA
        # GetProcessWindowStation returns a borrowed handle to the process's
        # window station; Microsoft documents "Do not close the handle returned
        # by this function", and _windows_t037_desktop pins the same rule, so
        # this reader never calls CloseWindowStation on it.
        station = int(user32.GetProcessWindowStation())
        return self._user_object_name(station)

    @staticmethod
    def _user_object_name(handle: int) -> str:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        user32.GetUserObjectInformationW.restype = ctypes.wintypes.BOOL
        buffer = ctypes.create_unicode_buffer(260)
        used = wintypes.DWORD(0)
        if not user32.GetUserObjectInformationW(handle, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(used)):
            raise OSError("GetUserObjectInformationW(UOI_NAME) failed: " + str(ctypes.get_last_error()))
        if not buffer.value:
            raise OSError("GetUserObjectInformationW(UOI_NAME) returned an empty name")
        return buffer.value

    def file_product_version(self, path: str) -> str:
        import win32api

        info = win32api.GetFileVersionInfo(path, "\\")
        product_ms = int(info.get("ProductVersionMS", 0))
        product_ls = int(info.get("ProductVersionLS", 0))
        if not (product_ms or product_ls):
            raise OSError("GetFileVersionInfo reported no ProductVersion for the pinned image")
        return ".".join(str(part) for part in (
            product_ms >> 16, product_ms & 0xFFFF, product_ls >> 16, product_ls & 0xFFFF,
        ))

    def open_image(self, path: str) -> int:
        """Open the pinned image once and keep the handle for the whole launch.

        Every later image measurement (digest, file identity, reparse state) is
        taken through this same handle, so the digest cannot describe a different
        file than the one whose identity is later compared against the child.
        """
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        ctypes.set_last_error(0)
        # Keep the admitted executable readable by the loader while refusing
        # concurrent opens for write or delete through this pinned file.
        handle = kernel32.CreateFileW(path, 0x80000000, 0x00000001, None, 3, 0x00000080, None)
        if handle is None:
            raise OSError("CreateFileW for the pinned image failed: " + str(ctypes.get_last_error()))
        as_unsigned = int(handle) & 0xFFFFFFFFFFFFFFFF
        if as_unsigned == 0xFFFFFFFFFFFFFFFF:  # INVALID_HANDLE_VALUE
            raise OSError("CreateFileW for the pinned image failed: " + str(ctypes.get_last_error()))
        return int(handle)

    def image_sha256_from_handle(self, handle) -> str:
        """Hash the pinned image through the handle returned by open_image."""
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        kernel32.ReadFile.restype = ctypes.wintypes.BOOL
        digest = sha256()
        buffer = ctypes.create_string_buffer(1024 * 1024)
        while True:
            read = wintypes.DWORD(0)
            if not kernel32.ReadFile(int(handle), buffer, len(buffer), ctypes.byref(read), None):
                error = ctypes.get_last_error()
                if error == 38:  # ERROR_HANDLE_EOF
                    break
                raise OSError("ReadFile for the pinned image failed: " + str(error))
            if not read.value:
                break
            digest.update(buffer.raw[:int(read.value)])
        return digest.hexdigest()

    def file_identity(self, handle) -> dict:
        """Volume serial, 128-bit file index, size, and attributes of one handle.

        The reparse bit is reported here so the caller rejects a reparse point
        using the handle it actually hashed, not a separate path query.
        """
        import ctypes
        from ctypes import wintypes

        class ByHandleFileInformation(ctypes.Structure):
            _fields_ = [("dwFileAttributes", wintypes.DWORD),
                        ("ftCreationTime", wintypes.FILETIME),
                        ("ftLastAccessTime", wintypes.FILETIME),
                        ("ftLastWriteTime", wintypes.FILETIME),
                        ("dwVolumeSerialNumber", wintypes.DWORD),
                        ("nFileSizeHigh", wintypes.DWORD), ("nFileSizeLow", wintypes.DWORD),
                        ("nNumberOfLinks", wintypes.DWORD),
                        ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE,
                                                        ctypes.POINTER(ByHandleFileInformation)]
        kernel32.GetFileInformationByHandle.restype = ctypes.wintypes.BOOL
        information = ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(int(handle), ctypes.byref(information)):
            raise OSError("GetFileInformationByHandle failed: " + str(ctypes.get_last_error()))
        return {
            "volume_serial": int(information.dwVolumeSerialNumber),
            "file_index": (int(information.nFileIndexHigh) << 32) | int(information.nFileIndexLow),
            "size": (int(information.nFileSizeHigh) << 32) | int(information.nFileSizeLow),
            "attributes": int(information.dwFileAttributes),
            "reparse_point": bool(int(information.dwFileAttributes) & 0x00000400),
        }

    def _pin_open(self, name_text: str, root_handle, *, access: int, share: int,
                  options: int) -> int:
        """One NtCreateFile open bound to a retained parent object.

        The open is relative to a handle the caller already retains, so no
        name component is resolved through unretained state.
        OBJ_DONT_REPARSE fails an open whose parsing meets a reparse point.
        An error status that still returned an output handle is ambiguous and
        raises DesktopNativeCallUnknown with that exact handle.
        """
        import ctypes
        from ctypes import wintypes

        class UnicodeString(ctypes.Structure):
            _fields_ = [("length", wintypes.WORD), ("maximum_length", wintypes.WORD),
                        ("buffer", ctypes.POINTER(ctypes.c_wchar))]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [("length", wintypes.ULONG), ("root_directory", ctypes.c_void_p),
                        ("object_name", ctypes.POINTER(UnicodeString)),
                        ("attributes", wintypes.ULONG), ("security_descriptor", ctypes.c_void_p),
                        ("security_quality_of_service", ctypes.c_void_p)]

        class IoStatusBlock(ctypes.Structure):
            _fields_ = [("status", ctypes.c_long), ("information", ctypes.c_void_p)]

        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                       ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatusBlock),
                                       ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.c_void_p, wintypes.DWORD]
        ntdll.NtCreateFile.restype = ctypes.c_long
        encoded = name_text.encode("utf-16-le")
        name_buffer = ctypes.create_unicode_buffer(name_text)
        name = UnicodeString(len(encoded), len(encoded) + 2,
                             ctypes.cast(name_buffer, ctypes.POINTER(ctypes.c_wchar)))
        # A structure POINTER(...) field takes ctypes.pointer(), not byref():
        # ctypes rejects the byref CArgObject here.  name_buffer and name stay
        # bound in these locals until the native call has returned.
        attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), root_handle,
                                      ctypes.pointer(name), _PIN_OBJECT_ATTRIBUTES, None, None)
        output = wintypes.HANDLE()
        io_status = IoStatusBlock()
        # FILE_OPEN disposition, no allocation, no EA, no context.
        status = int(ntdll.NtCreateFile(ctypes.byref(output), access, ctypes.byref(attributes),
                                        ctypes.byref(io_status), None, 0, share, 1, options, None, 0))
        value = int(output.value or 0)
        if status < 0:
            if value:
                raise DesktopNativeCallUnknown(
                    f"NtCreateFile pin open status 0x{(status & 0xFFFFFFFF):08X} returned a handle",
                    handle=value)
            raise OSError(f"NtCreateFile pin open failed with status "
                          f"0x{(status & 0xFFFFFFFF):08X}")
        if int(io_status.information or 0) != 1:  # FILE_OPENED
            # The call "succeeded" without reporting FILE_OPENED; close the
            # handle exactly once and refuse, never returning an unverified pin.
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            try:
                closed = kernel32.CloseHandle(value)
            except BaseException as exc:
                raise DesktopNativeCallUnknown(
                    "a non-FILE_OPENED pin completion left an unconfirmed close",
                    handle=value) from exc
            if not closed:
                raise DesktopNativeCallUnknown(
                    "a non-FILE_OPENED pin completion left an unconfirmed handle", handle=value)
            raise OSError("NtCreateFile pin completion did not report FILE_OPENED")
        return value

    def _open_drive_root_pin(self, drive: str) -> int:
        """Open the drive root for pinning through documented CreateFileW.

        The DOS drive letter is an object-manager symlink, so
        OBJ_DONT_REPARSE is deliberately not applied to it (matching the
        established _API.open_security_path pattern); the handle-relative
        component opens above are the ones that refuse reparse points.  The
        pin still requests the share-checked FILE_TRAVERSE right with a share
        mode that omits FILE_SHARE_DELETE, and the caller verifies directory
        and volume identity through the returned handle.
        """
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        ctypes.set_last_error(0)
        handle = kernel32.CreateFileW(drive + _BACKSLASH, IMAGE_ANCESTOR_PIN_ACCESS,
                                      IMAGE_ANCESTOR_PIN_SHARE, None, 3, _DRIVE_ROOT_PIN_FLAGS,
                                      None)
        if handle is None:
            raise OSError("CreateFileW for the image drive root pin failed: "
                          + str(ctypes.get_last_error()))
        as_unsigned = int(handle) & 0xFFFFFFFFFFFFFFFF
        if as_unsigned == 0xFFFFFFFFFFFFFFFF:  # INVALID_HANDLE_VALUE
            raise OSError("CreateFileW for the image drive root pin failed: "
                          + str(ctypes.get_last_error()))
        return int(handle)

    def open_image_ancestor_pins(self, image_path: str) -> tuple[list[int], list[dict]]:
        """Pin every ancestor directory object of the pinned image.

        The drive root is opened first through CreateFileW, then each
        intermediate component is opened relative to the retained parent pin
        with OBJ_DONT_REPARSE.  Every pin requests FILE_TRAVERSE and shares
        READ|WRITE only, so while the pin lives the OS refuses rename and
        delete of that directory object; this is what keeps CreateProcess
        path resolution on exactly these objects.  On any failure every
        already-opened pin is closed exactly once here; an unconfirmed close
        or ambiguous output is raised as DesktopNativeCallUnknown so the
        owner retains the originals.
        """
        normalized = str(image_path).replace("/", _BACKSLASH)
        if normalized.startswith(_BACKSLASH + _BACKSLASH) or len(normalized) >= 240:
            raise OSError("the pinned image path is not an ordinary absolute drive path")
        drive, tail = ntpath.splitdrive(normalized)
        if (not drive or not _DRIVE_LETTER.fullmatch(drive)
                or not tail.startswith(_BACKSLASH) or ":" in tail):
            raise OSError("the pinned image path is not an ordinary absolute drive path")
        parts = [part for part in tail[1:].split(_BACKSLASH) if part]
        if not parts or len(parts) > 128 or any(not _ordinary_component(part) for part in parts):
            raise OSError("the pinned image path has an unsupported component shape")
        handles: list[int] = []
        identities: list[dict] = []
        try:
            handles.append(self._open_drive_root_pin(drive))
            for part in parts[:-1]:
                handles.append(self._pin_open(part, handles[-1],
                                              access=IMAGE_ANCESTOR_PIN_ACCESS,
                                              share=IMAGE_ANCESTOR_PIN_SHARE,
                                              options=IMAGE_ANCESTOR_PIN_OPTIONS))
            for handle in handles:
                identity = dict(self.file_identity(handle))
                if identity.get("reparse_point") or not int(identity.get("attributes", 0)) & 0x10:
                    raise OSError("an image ancestor pin is not an ordinary directory")
                identities.append(identity)
        except BaseException as primary:
            ambiguous = [primary.handle] if (isinstance(primary, DesktopNativeCallUnknown)
                                             and primary.handle) else []
            retained: list[int] = []
            for index in reversed(range(len(handles))):
                try:
                    self.close_file_handle(handles[index])
                except BaseException:
                    retained.append(handles[index])
            retained.extend(ambiguous)
            if retained:
                raise DesktopNativeCallUnknown(
                    "image ancestor pin unwind left original handles",
                    allocations=tuple(("image_ancestor_pin", value) for value in retained),
                ) from primary
            raise
        return handles, identities

    def open_image_relative_to_pin(self, parent_pin, leaf: str) -> int:
        """Open the image leaf relative to its retained parent pin.

        OBJ_DONT_REPARSE refuses a reparse leaf instead of silently opening a
        target, and the share mode is FILE_SHARE_READ only: while this handle
        lives the image file itself cannot be written, renamed, or deleted,
        so CreateProcess maps exactly the file object whose digest was bound.
        """
        if not _ordinary_component(leaf):
            raise OSError("the pinned image leaf is not an ordinary name")
        return self._pin_open(leaf, int(parent_pin), access=IMAGE_LEAF_PIN_ACCESS,
                              share=0x00000001, options=IMAGE_LEAF_PIN_OPTIONS)

    def close_image_pins(self, handles: list) -> None:
        """Close each ancestor pin exactly once in reverse order, draining the list.

        The first unconfirmed close raises and stops, so the caller keeps the
        remaining original handles and no closed numeric value is retried.
        """
        while handles:
            self.close_file_handle(handles[-1])
            handles.pop()

    def close_file_handle(self, handle) -> None:
        import win32api

        win32api.CloseHandle(int(handle))

    def self_token_user_sid(self) -> str:
        import win32api
        import win32con
        import win32security

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            token_user = win32security.GetTokenInformation(token, win32security.TokenUser)
            return str(win32security.ConvertSidToStringSid(token_user[0]))
        finally:
            win32api.CloseHandle(token)

    def process_token_user_sid(self, pid: int) -> str:
        import win32api
        import win32con
        import win32security

        process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        token = None
        try:
            token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
            token_user = win32security.GetTokenInformation(token, win32security.TokenUser)
            return str(win32security.ConvertSidToStringSid(token_user[0]))
        finally:
            if token is not None:
                try:
                    win32api.CloseHandle(token)
                except Exception:
                    pass
            try:
                win32api.CloseHandle(process)
            except Exception:
                pass

    def desktop_exists(self, name: str) -> bool:
        """True only when an existing desktop of this exact name can be opened.

        CreateDesktopW silently returns a handle to an existing desktop, so the
        name is probed first; an unexpected OpenDesktopW error is raised instead
        of being read as absence.
        """
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenDesktopW.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        handle = user32.OpenDesktopW(name, 0, False, 0x0001)  # DESKTOP_READOBJECTS
        if handle:
            self._close_desktop_probe(user32, handle)
            return True
        error = ctypes.get_last_error()
        if error == 2:  # ERROR_FILE_NOT_FOUND
            return False
        raise OSError("OpenDesktopW probe failed: " + str(error))

    def create_desktop(self, name: str, owner_sid: str) -> int:
        """Create the desktop on a joined, short-lived native calling thread.

        CreateDesktopW assigns the new desktop to its calling thread. The
        owning process retains the returned handle, while joining and retiring
        the creator thread prevents that thread's association from blocking a
        later CloseDesktop. A stuck native call is never retried or killed.
        """
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="comsol-desktop-create") as pool:
            return pool.submit(self._create_desktop_on_calling_thread, name, owner_sid).result()

    def _create_desktop_on_calling_thread(self, name: str, owner_sid: str) -> int:
        """Create one fresh private desktop whose DACL is exactly this owner's ACE.

        The harness shape (lpSecurityAttributes NULL, i.e. the window station's
        inherited default) is not treated as a production security boundary.
        Here an explicit, non-inherited primary DACL is built for the owner's own
        token-user SID with DESKTOP_RIGHTS_MASK, marked protected so nothing is
        inherited, with bInheritHandle FALSE; desktop_security() then reads the
        DACL and owner back and the owner compares every field.
        """
        import ctypes
        from ctypes import wintypes

        class Trustee(ctypes.Structure):
            _fields_ = [("MultipleTrustee", ctypes.c_void_p),
                        ("MultipleTrusteeOperation", wintypes.DWORD),
                        ("TrusteeForm", wintypes.DWORD), ("TrusteeType", wintypes.DWORD),
                        ("Name", ctypes.c_void_p)]

        class ExplicitAccessW(ctypes.Structure):
            _fields_ = [("grfAccessPermissions", wintypes.DWORD),
                        ("grfAccessMode", wintypes.DWORD), ("grfInheritance", wintypes.DWORD),
                        ("Trustee", Trustee)]

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("nLength", wintypes.DWORD),
                        ("lpSecurityDescriptor", ctypes.c_void_p),
                        ("bInheritHandle", ctypes.wintypes.BOOL)]

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.ConvertStringSidToSidW.restype = ctypes.wintypes.BOOL
        advapi32.SetEntriesInAclW.argtypes = [wintypes.ULONG, ctypes.POINTER(ExplicitAccessW),
                                             ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.SetEntriesInAclW.restype = wintypes.LONG
        advapi32.InitializeSecurityDescriptor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        advapi32.InitializeSecurityDescriptor.restype = ctypes.wintypes.BOOL
        advapi32.SetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL,
                                                       ctypes.c_void_p, ctypes.wintypes.BOOL]
        advapi32.SetSecurityDescriptorDacl.restype = ctypes.wintypes.BOOL
        advapi32.SetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, wintypes.WORD, wintypes.WORD]
        advapi32.SetSecurityDescriptorControl.restype = ctypes.wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                                          wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        user32.CreateDesktopW.restype = wintypes.HANDLE

        sid = ctypes.c_void_p()
        if not advapi32.ConvertStringSidToSidW(owner_sid, ctypes.byref(sid)):
            raise OSError("ConvertStringSidToSidW failed: " + str(ctypes.get_last_error()))
        trustee = Trustee()
        trustee.MultipleTrustee = None
        trustee.MultipleTrusteeOperation = 0
        trustee.TrusteeForm = 0x0000  # TRUSTEE_IS_SID
        trustee.TrusteeType = 0x0001  # TRUSTEE_IS_USER
        trustee.Name = sid
        access = ExplicitAccessW()
        access.grfAccessPermissions = DESKTOP_RIGHTS_MASK
        access.grfAccessMode = 2  # SET_ACCESS
        access.grfInheritance = 0  # NO_INHERITANCE
        access.Trustee = trustee
        dacl = ctypes.c_void_p()
        status = int(advapi32.SetEntriesInAclW(1, ctypes.byref(access), None, ctypes.byref(dacl)))
        if status != 0:
            kernel32.LocalFree(sid)
            raise OSError("SetEntriesInAclW failed: " + str(status))
        descriptor = ctypes.create_string_buffer(40)
        if not advapi32.InitializeSecurityDescriptor(descriptor, 1):
            kernel32.LocalFree(sid)
            kernel32.LocalFree(dacl)
            raise OSError("InitializeSecurityDescriptor failed: " + str(ctypes.get_last_error()))
        if not advapi32.SetSecurityDescriptorDacl(descriptor, True, dacl, False):
            kernel32.LocalFree(sid)
            kernel32.LocalFree(dacl)
            raise OSError("SetSecurityDescriptorDacl failed: " + str(ctypes.get_last_error()))
        # SetSecurityDescriptorDacl's final argument is "defaulted", not
        # "protected". Set the protection control bit explicitly.
        if not advapi32.SetSecurityDescriptorControl(descriptor, 0x1000, 0x1000):
            kernel32.LocalFree(sid)
            kernel32.LocalFree(dacl)
            raise OSError("SetSecurityDescriptorControl failed: " + str(ctypes.get_last_error()))
        attributes = SecurityAttributes()
        attributes.nLength = ctypes.sizeof(SecurityAttributes)
        attributes.lpSecurityDescriptor = ctypes.addressof(descriptor)
        attributes.bInheritHandle = False
        handle = None
        create_error = None
        call_error = None
        try:
            ctypes.set_last_error(0)
            handle = user32.CreateDesktopW(name, None, None, 0, DESKTOP_RIGHTS_MASK,
                                           ctypes.byref(attributes))
            create_error = ctypes.get_last_error()
        except BaseException as exc:
            call_error = exc
        pending = []
        for label, allocation in (("sid", sid), ("dacl", dacl)):
            try:
                result = kernel32.LocalFree(allocation)
                if result:
                    pending.append((label, int(allocation.value or 0)))
            except BaseException:
                pending.append((label, int(allocation.value or 0)))
        if call_error is not None or pending:
            raise DesktopNativeCallUnknown(
                "desktop creation or security allocation cleanup is unconfirmed",
                handle=int(handle) if handle else None, allocations=tuple(pending)) from call_error
        if not handle:
            raise OSError("CreateDesktopW failed: " + str(create_error))
        if create_error == 183:  # ERROR_ALREADY_EXISTS; never adopt by name.
            raise DesktopExistingHandleUnknown(int(handle))
        return int(handle)

    def desktop_security(self, handle: int) -> dict:
        """Read the desktop object's own name, owner, and DACL back from the OS."""
        import ctypes
        from ctypes import wintypes

        class AclSizeInformation(ctypes.Structure):
            _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                        ("AclBytesFree", wintypes.DWORD)]

        class AceHeader(ctypes.Structure):
            _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte),
                        ("AceSize", wintypes.WORD)]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetUserObjectSecurity.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                                                 ctypes.c_void_p, wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD)]
        user32.GetUserObjectSecurity.restype = ctypes.wintypes.BOOL
        advapi32.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p,
                                                          ctypes.POINTER(wintypes.WORD),
                                                          ctypes.POINTER(wintypes.DWORD)]
        advapi32.GetSecurityDescriptorControl.restype = ctypes.wintypes.BOOL
        advapi32.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p,
                                                       ctypes.POINTER(ctypes.wintypes.BOOL),
                                                       ctypes.POINTER(ctypes.c_void_p),
                                                       ctypes.POINTER(ctypes.wintypes.BOOL)]
        advapi32.GetSecurityDescriptorDacl.restype = ctypes.wintypes.BOOL
        advapi32.GetSecurityDescriptorOwner.argtypes = [ctypes.c_void_p,
                                                        ctypes.POINTER(ctypes.c_void_p),
                                                        ctypes.POINTER(ctypes.wintypes.BOOL)]
        advapi32.GetSecurityDescriptorOwner.restype = ctypes.wintypes.BOOL
        advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                               wintypes.DWORD]
        advapi32.GetAclInformation.restype = ctypes.wintypes.BOOL
        advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.GetAce.restype = ctypes.wintypes.BOOL
        advapi32.IsValidSid.argtypes = [ctypes.c_void_p]
        advapi32.IsValidSid.restype = ctypes.wintypes.BOOL
        advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
        advapi32.GetLengthSid.restype = wintypes.DWORD
        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        advapi32.ConvertSidToStringSidW.restype = ctypes.wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        owner_and_dacl = 0x00000001 | 0x00000004  # OWNER_SECURITY | DACL_SECURITY; never SACL
        # GetUserObjectSecurity is (HANDLE, PSECURITY_INFORMATION in/out, caller
        # buffer, buffer length, LPDWORD needed) and writes the descriptor into
        # caller memory: probe the required size with a zero-length bounded call,
        # then read once more into a caller-owned buffer that is never LocalFree'd.
        information = wintypes.DWORD(owner_and_dacl)
        needed = wintypes.DWORD(0)
        ctypes.set_last_error(0)
        if user32.GetUserObjectSecurity(int(handle), ctypes.byref(information), None, 0,
                                        ctypes.byref(needed)):
            raise OSError("GetUserObjectSecurity size probe unexpectedly succeeded")
        probe_error = ctypes.get_last_error()
        if probe_error != 122 or not 0 < int(needed.value) <= 1 << 20:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError("GetUserObjectSecurity size probe failed: " + str(probe_error))
        security_descriptor = ctypes.create_string_buffer(int(needed.value))
        information = wintypes.DWORD(owner_and_dacl)
        returned = wintypes.DWORD(0)
        ctypes.set_last_error(0)
        if not user32.GetUserObjectSecurity(int(handle), ctypes.byref(information),
                                            security_descriptor, ctypes.sizeof(security_descriptor),
                                            ctypes.byref(returned)):
            raise OSError("GetUserObjectSecurity failed: " + str(ctypes.get_last_error()))
        if int(information.value) & owner_and_dacl != owner_and_dacl:
            raise OSError("GetUserObjectSecurity did not return both the requested owner "
                          "and DACL information: " + hex(int(information.value)))
        flags = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        if not advapi32.GetSecurityDescriptorControl(security_descriptor, ctypes.byref(flags),
                                                     ctypes.byref(revision)):
            raise OSError("GetSecurityDescriptorControl failed: " + str(ctypes.get_last_error()))
        present = ctypes.wintypes.BOOL(0)
        defaulted = ctypes.wintypes.BOOL(0)
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(security_descriptor, ctypes.byref(present),
                                                  ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise OSError("GetSecurityDescriptorDacl failed: " + str(ctypes.get_last_error()))
        owner_sid_value = ctypes.c_void_p()
        owner_defaulted = ctypes.wintypes.BOOL(0)
        if not advapi32.GetSecurityDescriptorOwner(security_descriptor, ctypes.byref(owner_sid_value),
                                                   ctypes.byref(owner_defaulted)):
            raise OSError("GetSecurityDescriptorOwner failed: " + str(ctypes.get_last_error()))
        owner_sid = self._sid_to_string(advapi32, kernel32, owner_sid_value)
        aces: list[dict] = []
        ace_count = 0
        if present:
            size_information = AclSizeInformation()
            if not advapi32.GetAclInformation(dacl, ctypes.byref(size_information),
                                              ctypes.sizeof(size_information), 2):
                raise OSError("GetAclInformation failed: " + str(ctypes.get_last_error()))
            ace_count = int(size_information.AceCount)
            if ace_count > 4096:
                raise OSError("GetAclInformation reported an implausible ACE "
                              "count: " + str(ace_count))
            acl_start = int(dacl.value or 0)
            acl_end = acl_start + int(size_information.AclBytesInUse)
            if not acl_start or acl_end <= acl_start:
                raise OSError("GetAclInformation reported an empty ACL while the DACL is present")
            for index in range(ace_count):
                ace = ctypes.c_void_p()
                if not advapi32.GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
                    raise OSError("GetAce failed: " + str(ctypes.get_last_error()))
                address = int(ace.value)
                # The ACE must start inside the ACL header and its header must
                # fit inside the used ACL bytes before anything is read.
                if address < acl_start + 8 or address + 4 > acl_end:
                    raise OSError("GetAce returned an address outside the ACL at index "
                                  + str(index))
                header = ctypes.cast(ctypes.c_void_p(address), ctypes.POINTER(AceHeader)).contents
                ace_type = int(header.AceType)
                ace_flags = int(header.AceFlags)
                ace_size = int(header.AceSize)
                # Every basic ACE encoding is at least 16 bytes (4 header +
                # 4 mask + 8 SID header) and must fit the used ACL bytes.
                if ace_size < 16 or address + ace_size > acl_end:
                    raise OSError("ACE is truncated or exceeds the ACL at index " + str(index))
                # ACCESS_ALLOWED_ACE / ACCESS_DENIED_ACE: the 4-byte ACE_HEADER
                # occupies offset 0, AccessMask sits at offset 4, and the SID
                # starts at offset 8; any other ACE type is reported without a
                # SID so verification rejects it.
                mask = ctypes.cast(ctypes.c_void_p(address + 4),
                                   ctypes.POINTER(wintypes.DWORD)).contents.value
                sid_text = ""
                if ace_type in (0, 1):
                    sid_address = ctypes.c_void_p(address + 8)
                    if not advapi32.IsValidSid(sid_address):
                        raise OSError("ACE SID is invalid at index " + str(index))
                    sid_size = int(advapi32.GetLengthSid(sid_address))
                    # A basic ACE is canonically exactly header+mask+SID.
                    if 8 + sid_size != ace_size:
                        raise OSError("ACE SID does not fit its ACE at index " + str(index))
                    sid_text = self._sid_to_string(advapi32, kernel32,
                                                   sid_address)
                aces.append({"ace_type": ace_type, "ace_flags": ace_flags,
                             "mask": int(mask), "sid": sid_text})
        return {
            "name": self._user_object_name(int(handle)),
            "owner_sid": owner_sid,
            "dacl_present": bool(present.value),
            "dacl_defaulted": bool(defaulted.value),
            "dacl_protected": bool(int(flags.value) & 0x1000),  # SE_DACL_PROTECTED
            "ace_count": ace_count,
            "aces": aces,
        }

    @staticmethod
    def _sid_to_string(advapi32, kernel32, sid) -> str:
        import ctypes

        text = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise OSError("ConvertSidToStringSidW failed: " + str(ctypes.get_last_error()))
        # ConvertSidToStringSidW hands back a LocalAlloc-allocated string the
        # caller owns; release it with kernel32 LocalFree and treat an
        # unconfirmed release as UNKNOWN instead of a completed read.
        address = ctypes.cast(text, ctypes.c_void_p).value or 0
        value = str(text.value or "")
        if address:
            remaining = kernel32.LocalFree(ctypes.c_void_p(address))
            if remaining:
                raise DesktopNativeCallUnknown(
                    "the ConvertSidToStringSidW string release is unconfirmed",
                    allocations=(("sid_string", address),))
        return value

    def close_desktop(self, handle: int) -> bool:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = ctypes.wintypes.BOOL
        return bool(user32.CloseDesktop(int(handle)))

    def desktop_absent(self, name: str) -> bool:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenDesktopW.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        handle = user32.OpenDesktopW(name, 0, False, 0x0001)
        if handle:
            self._close_desktop_probe(user32, handle)
            return False
        return ctypes.get_last_error() == 2  # ERROR_FILE_NOT_FOUND

    @staticmethod
    def _close_desktop_probe(user32, handle) -> None:
        """Close the exact OpenDesktop probe once, retaining any ambiguity."""
        from ctypes import wintypes

        # Without this prototype ctypes can truncate a 64-bit HANDLE to int.
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL
        try:
            closed = bool(user32.CloseDesktop(int(handle)))
        except BaseException as exc:
            raise DesktopNativeCallUnknown(
                "the OpenDesktop probe handle close is unconfirmed", handle=int(handle)) from exc
        if not closed:
            raise DesktopNativeCallUnknown(
                "CloseDesktop did not confirm the OpenDesktop probe handle closed", handle=int(handle))

    def create_kill_on_close_job(self, name: str | None):
        if name is not None:
            raise ValueError("the GUI owner requires a fresh unnamed Job")
        import win32job

        job = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        return job

    def close_job(self, job) -> None:
        import win32api

        # Pass the PyHANDLE itself so pywin32 invalidates its owned value.
        win32api.CloseHandle(job)

    def job_kill_on_close_verified(self, job) -> bool:
        """Read the Job's own KILL_ON_JOB_CLOSE limit flag back from the OS.

        The owner only treats its Job handle as a guaranteed process boundary
        when the OS reports that flag on this very handle.
        """
        import ctypes
        from ctypes import wintypes

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                       wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryInformationJobObject.restype = ctypes.wintypes.BOOL
        information = BasicLimitInformation()
        used = wintypes.DWORD(0)
        # Public JOBOBJECTINFOCLASS: JobObjectBasicLimitInformation is 2;
        # class 0 is not a valid query class and a real Server rejects it.
        if not kernel32.QueryInformationJobObject(int(job), 2, ctypes.byref(information),
                                                  ctypes.sizeof(information), ctypes.byref(used)):
            raise OSError("QueryInformationJobObject(basic limits) failed: "
                          + str(ctypes.get_last_error()))
        # A success that does not report exactly the fixed structure size
        # leaves LimitFlags partially unbacked, so the flag answer would be
        # ambiguous: fail closed like the Job membership census does.
        if int(used.value) != ctypes.sizeof(information):
            raise OSError("QueryInformationJobObject(basic limits) returned an incomplete "
                          "structure: " + str(int(used.value)))
        return bool(int(information.LimitFlags) & 0x00002000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

    def job_member_pids(self, job) -> set[int]:
        import ctypes
        from ctypes import wintypes

        class IdList(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                        ("pids", ctypes.c_size_t * 512)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                       wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryInformationJobObject.restype = ctypes.wintypes.BOOL
        data = IdList()
        used = wintypes.DWORD(0)
        # JobObjectBasicProcessIdList is 3; the IdList shape matches
        # JOBOBJECT_BASIC_PROCESS_ID_LIST (two DWORD counts then ULONG_PTR pids).
        if not kernel32.QueryInformationJobObject(int(job), 3, ctypes.byref(data),
                                                  ctypes.sizeof(data), ctypes.byref(used)):
            raise OSError("QueryInformationJobObject(process id list) failed: " + str(ctypes.get_last_error()))
        assigned, count = int(data.assigned), int(data.count)
        required = IdList.pids.offset + count * ctypes.sizeof(ctypes.c_size_t)
        if (count > 512 or assigned != count or int(used.value) < required
                or int(used.value) > ctypes.sizeof(data)):
            raise OSError("Job membership readback is incomplete or exceeds its buffer")
        pids = tuple(int(pid) for pid in data.pids[:count])
        if any(not 0 < pid <= 0xFFFFFFFF for pid in pids) or len(set(pids)) != count:
            raise OSError("Job membership readback contains an invalid or duplicate PID")
        return set(pids)

    def create_process(self, image_path: str, argv: list[str], env: Mapping[str, str],
                       cwd: str, desktop_path: str) -> dict[str, Any]:
        """CreateProcess suspended on the private desktop; the caller assigns and resumes."""
        import win32process

        startup = win32process.STARTUPINFO()
        startup.lpDesktop = desktop_path
        # lpApplicationName is the pinned image and, by the Win32 command-line
        # convention, the executable is also the first lpCommandLine token;
        # omitting that token let .NET consume the first option as argv[0].
        process, thread, pid, _threads = win32process.CreateProcess(
            image_path, subprocess.list2cmdline([image_path] + argv[1:]),
            None, None, False,
            win32process.CREATE_SUSPENDED | win32process.CREATE_UNICODE_ENVIRONMENT
            | win32process.CREATE_NO_WINDOW,
            dict(env), cwd, startup,
        )
        return {"pid": int(pid), "process_handle": process, "thread_handle": thread}

    def assign_to_job(self, job, process_handle) -> None:
        import win32job

        win32job.AssignProcessToJobObject(job, process_handle)

    def resume_thread(self, thread_handle) -> int:
        import win32process

        return win32process.ResumeThread(thread_handle)

    def close_thread_handle(self, thread_handle) -> None:
        import win32api

        win32api.CloseHandle(thread_handle)

    def process_birth(self, process_handle) -> str:
        import win32process

        from ._desktop_win32_identity import encode_creation_time_utc

        return encode_creation_time_utc(win32process.GetProcessTimes(process_handle))

    def close_process_handle(self, process_handle) -> None:
        import win32api

        win32api.CloseHandle(process_handle)

    def pin_member_process(self, pid: int):
        """Keep a Job member's process object alive until window signalling ends."""
        import win32api
        import win32con

        return win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))

    def close_member_process(self, handle) -> None:
        # Close the PyHANDLE itself, not just its numeric value.  Otherwise its
        # destructor could close the same, subsequently reused handle again.
        close = getattr(handle, "Close", None)
        if not callable(close):
            raise OSError("member pin is not an owned process handle")
        close()

    def child_image_path(self, process_handle) -> str:
        """Read the loaded image path from the process handle the owner holds."""
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                        wintypes.LPWSTR,
                                                        ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
        buffer = ctypes.create_unicode_buffer(32767)
        size = wintypes.DWORD(32767)
        if not kernel32.QueryFullProcessImageNameW(int(process_handle), 0, buffer, ctypes.byref(size)):
            raise OSError("QueryFullProcessImageNameW failed: " + str(ctypes.get_last_error()))
        if not buffer.value:
            raise OSError("QueryFullProcessImageNameW returned an empty image path")
        return str(buffer.value)

    def process_command_line(self, process_handle) -> str:
        """Read the command line the OS actually started this process with.

        This is the W26 harness PEB readback on the handle the owner already
        holds (PROCESS_QUERY_LIMITED_INFORMATION plus VM_READ only): the intended
        argv is never treated as the OS receipt.  Read handles only; the process
        is never signalled.
        """
        import ctypes
        from ctypes import wintypes

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("the private-desktop launch owner supports x64 Windows hosts only")
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                    ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                               ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        kernel32.ReadProcessMemory.restype = ctypes.wintypes.BOOL
        handle = int(process_handle)
        basic = ctypes.create_string_buffer(48)
        used = ctypes.c_ulong(0)
        status = int(ntdll.NtQueryInformationProcess(handle, 0, basic, 48, ctypes.byref(used)))
        if status != 0:
            raise OSError("NtQueryInformationProcess(ProcessBasicInformation) status 0x%08x"
                          % (status & 0xFFFFFFFF))

        def read(address: int, size: int) -> bytes:
            buffer = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t(0)
            if not kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), buffer, size,
                                              ctypes.byref(got)) or int(got.value) != size:
                raise OSError("ReadProcessMemory failed for the launched process")
            return bytes(buffer.raw[:size])

        peb = int.from_bytes(read(int.from_bytes(bytes(basic[8:16]), "little") + 0x20, 8), "little")
        length = int.from_bytes(read(peb + 0x70, 2), "little")
        pointer = int.from_bytes(read(peb + 0x78, 8), "little")
        if not 0 < length <= 32767:
            raise OSError("the launched process command line length is out of range")
        return read(pointer, length).decode("utf-16le", "replace")

    def process_exit_state(self, process_handle) -> dict:
        """Non-signalling exit check: is the held process handle signaled, and why."""
        import win32event
        import win32process

        signaled = win32event.WaitForSingleObject(process_handle, 0) == win32event.WAIT_OBJECT_0
        if not signaled:
            return {"exited": False, "exit_code": None}
        try:
            code = int(win32process.GetExitCodeProcess(process_handle))
        except Exception:
            return {"exited": False, "exit_code": None}
        # 259 is STILL_ACTIVE: a handle that is not yet reported signaled by the OS.
        if code == 259:
            return {"exited": False, "exit_code": None}
        return {"exited": True, "exit_code": code}

    def member_proof(self, pid: int, allowed_images, session_id: int,
                     min_birth_unix: float | None = None,
                     expected_owner_sid: str | None = None) -> dict:
        """Read-only identity proof for one Job member (W26 teardown shape).

        A member is proven only when its exact image path is readable, sits in
        this session, matches the launch tree's image allowlist, and was created
        at or after this launch's own PID birth window.  An unreadable image or
        birth time is UNKNOWN, never assumed safe.
        """
        import ctypes
        from ctypes import wintypes

        import win32api
        import win32con
        import win32process
        import win32security

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        row: dict[str, Any] = {"pid": int(pid)}
        handle = None
        token = None
        try:
            if not isinstance(expected_owner_sid, str) or not expected_owner_sid:
                row.update(proven=False, reason="owner_sid_missing")
                return row
            handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            row["image"] = self.child_image_path(handle)
            session = wintypes.DWORD()
            session_ok = bool(kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(session)))
            if not session_ok or int(session.value) != int(session_id):
                row.update(proven=False, reason="session_mismatch_or_unreadable")
                return row
            row["session"] = int(session.value)
            try:
                times = win32process.GetProcessTimes(handle)
                from ._desktop_win32_identity import encode_creation_time_utc

                birth_utc = encode_creation_time_utc(times)
                row["birth_utc"] = birth_utc
                row["birth_unix"] = _utc_text_to_unix(birth_utc)
                if min_birth_unix is not None and row["birth_unix"] < float(min_birth_unix):
                    row.update(proven=False, reason="birth_before_launch")
                    return row
            except Exception as exc:
                row["birth_utc"] = "UNKNOWN:" + type(exc).__name__
                row.update(proven=False, reason="birth_query_failed")
                return row
            if _normalize_path(row["image"]) not in {_normalize_path(item) for item in allowed_images}:
                row.update(proven=False, reason="image_not_in_launch_tree_allowlist")
                return row
            token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
            token_user = win32security.GetTokenInformation(token, win32security.TokenUser)
            row["token_user_sid"] = str(win32security.ConvertSidToStringSid(token_user[0]))
            if row["token_user_sid"] != expected_owner_sid:
                row.update(proven=False, reason="owner_sid_mismatch")
                return row
            row["proven"] = True
            return row
        except Exception as exc:
            row.update(proven=False, reason="open_failed_" + type(exc).__name__)
            return row
        finally:
            if token is not None:
                try:
                    win32api.CloseHandle(token)
                except Exception:
                    row.update(proven=False, reason="token_close_unknown")
            if handle is not None:
                try:
                    win32api.CloseHandle(handle)
                except Exception:
                    row.update(proven=False, reason="process_close_unknown")

    @staticmethod
    def _enum_desktop_windows(user32, desktop_handle, visit, callback_errors, callback_message):
        import ctypes

        ctypes.set_last_error(0)
        enumerated = user32.EnumDesktopWindows(int(desktop_handle), visit, 0)
        err = ctypes.get_last_error()
        if callback_errors:
            raise OSError(callback_message) from callback_errors[0]
        if not enumerated and err != 0:
            raise OSError("EnumDesktopWindows failed: " + str(err))

    def post_close_windows(self, desktop_handle, pids) -> int:
        """Post WM_CLOSE to every window of these pids on this private desktop only."""
        import ctypes
        from ctypes import wintypes

        import win32con
        import win32gui
        import win32process

        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, enum_proc, wintypes.LPARAM]
        user32.EnumDesktopWindows.restype = ctypes.wintypes.BOOL
        wanted = {int(pid) for pid in pids}
        posted = 0
        callback_errors: list[BaseException] = []

        @enum_proc
        def visit(hwnd, _):
            nonlocal posted
            try:
                pid = int(win32process.GetWindowThreadProcessId(hwnd)[1] or 0)
                if pid in wanted and win32gui.IsWindow(hwnd):
                    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                    posted += 1
                return True
            except BaseException as exc:
                # Exceptions must not escape a ctypes callback: ctypes would
                # otherwise discard them and the caller could mistake a
                # partially delivered WM_CLOSE sequence for success.
                callback_errors.append(exc)
                return False

        self._enum_desktop_windows(user32, desktop_handle, visit, callback_errors,
                                   "private desktop close callback failed")
        return posted

    def enumerate_desktop_windows(self, desktop_handle, pids) -> list[dict[str, Any]]:
        import ctypes
        from ctypes import wintypes

        import win32gui
        import win32process

        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, enum_proc, wintypes.LPARAM]
        user32.EnumDesktopWindows.restype = ctypes.wintypes.BOOL
        wanted = {int(pid) for pid in pids}
        rows: list[dict[str, Any]] = []
        callback_errors: list[BaseException] = []

        @enum_proc
        def visit(hwnd, _):
            try:
                pid = int(win32process.GetWindowThreadProcessId(hwnd)[1] or 0)
                if pid in wanted and win32gui.IsWindowVisible(hwnd):
                    title = win32gui.GetWindowText(hwnd) or ""
                    if not _FORBIDDEN_WINDOW_TITLE.search(title):
                        rows.append({"hwnd": int(hwnd), "pid": pid, "title": title[:300]})
                return True
            except BaseException as exc:
                callback_errors.append(exc)
                return False

        self._enum_desktop_windows(user32, desktop_handle, visit, callback_errors,
                                   "private desktop observation callback failed")
        return rows


class WindowsSessionOneGuiLaunchOwner:
    """Single-shot Session-1 GUI launch owner with held-handle UNKNOWN fencing.

    States are IDLE, ACTIVE (one verified launch), HELD (an OS object existed
    and the outcome could not be proven), and RELEASED (terminal).  ACTIVE,
    HELD, and RELEASED all refuse a new launch; HELD is only ever resolved by
    release(), which proves every Job member and the original child's exit
    before it closes any handle.
    """

    #: Job members this launch tree may contain, taken from the shared
    #: desktop-side enforcement module so the allowlist has one owner.
    _MEMBER_IMAGE_ALLOWLIST = WPF_DESKTOP_COMSOL_IMAGE_NAMES

    def __init__(self, policy: WindowsGuiLaunchPolicy, gateway: WindowsGuiNativeGateway, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.policy = policy
        self.gateway = gateway
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._phase = "IDLE"
        self._hold_reason: str | None = None
        self._window_key: tuple[int, int, str] | None = None
        self._active: Mapping[str, Any] | None = None
        self._release_receipt: Mapping[str, Any] | None = None
        # Raw image-file, desktop, Job, and child-process handles from Process
        # Create onward are retained for the owner's whole lifetime.  A pywin32
        # handle closes on garbage collection, which for the kill-on-close Job
        # would terminate the GUI tree, so dropping them is never allowed while
        # ACTIVE or HELD; they close only inside a proven release().
        self._handles: dict[str, Any] = {}
        self._workspace_pins = None
        self._image_ancestor_pins: WindowsGuiImageAncestorPins | None = None
        self._launch_identity: dict[str, Any] = {}
        self._launch_unix: float | None = None
        self._owner_project_id: str | None = None
        self._owner_lock = threading.RLock()
        self._release_signal_started = False
        self._release_signal_unknown = False
        self._release_windows_posted: int | None = None
        self._release_disposal_started = False
        self._release_member_pins: list[tuple[int, Any]] = []
        self._release_member_pin_close_unknown = False
        self._child_image_pin_close_unknown = False
        self._launcher_thread_close_unknown = False

    def state(self) -> dict[str, Any]:
        return {
            "phase": self._phase,
            "hold_reason": self._hold_reason,
            "handles_retained": sorted(self._handles),
            "workspace_pins_retained": self._workspace_pins is not None,
            "image_ancestor_pins_retained": (self._image_ancestor_pins is not None
                                             and not self._image_ancestor_pins.closed),
            "release_member_pins_retained": len(self._release_member_pins),
            "launch": dict(self._active) if self._active else None,
            "release": dict(self._release_receipt) if self._release_receipt else None,
        }

    @staticmethod
    def _request_project(request: Mapping[str, Any]) -> str:
        project = request.get("project_id") if isinstance(request, Mapping) else None
        if (not isinstance(project, str) or not project or len(project) > 128
                or any(ord(char) < 32 for char in project)):
            raise _refusal("INVALID_REQUEST", "a bounded project identity is required",
                           safe_retry=False)
        return project

    def _require_project(self, project: str) -> None:
        if self._owner_project_id is not None and self._owner_project_id != project:
            raise _refusal("DESKTOP_LAUNCH_PROJECT_MISMATCH",
                           "the GUI owner is bound to a different project",
                           safe_retry=False)

    def launch(self, request: Mapping[str, Any], before_process_create: Callable[[], None]) -> dict[str, Any]:
        with self._owner_lock:
            project = self._request_project(request)
            self._require_project(project)
            return self._launch(request, before_process_create, project)

    def _launch(self, request: Mapping[str, Any], before_process_create: Callable[[], None],
                project: str) -> dict[str, Any]:
        """Run one complete enforced launch; before_process_create reauthorizes and marks.

        The ordering is part of the contract: the WPF launch argv is enforced and
        the image/argv identity pinned against the protected profile first, then
        the coordinator marks the durable effect before workspace creation and
        reauthorizes before process creation and before resuming it. Each OS
        object is afterwards verified by reading it back, because nothing the
        owner constructed counts as an OS receipt.
        """
        if self._phase == "HELD":
            raise _refusal(
                "DESKTOP_LAUNCH_STATE_UNKNOWN",
                "a previous private-desktop GUI launch ended unresolved with its handles held; "
                "this owner refuses every further launch until release() proves the held GUI tree "
                "gone or the process restarts",
                safe_retry=False,
            )
        if self._phase == "ACTIVE":
            raise _refusal(
                "DESKTOP_LAUNCH_ALREADY_ACTIVE",
                "this owner already holds one active private-desktop COMSOL GUI launch; "
                "a second GUI tree is not started",
                safe_retry=False,
            )
        if self._phase == "RELEASED":
            raise _refusal(
                "DESKTOP_LAUNCH_ALREADY_RELEASED",
                "this owner already released its single private-desktop GUI launch and is "
                "terminal; it starts no further GUI tree",
                safe_retry=False,
            )
        launch_id = str(request.get("operation_id") or "")
        if not launch_id:
            raise _refusal("INVALID_REQUEST", "the GUI launch owner requires the durable operation identity",
                           safe_retry=True)

        # Session-1 gate first: a Session-0 process owns a service window
        # station, never the interactive Session-1 WinSta0, so no desktop, Job,
        # or process may be created from here.  This is the documented
        # deployment precondition, not a transient probe.
        try:
            self_session = int(self.gateway.self_session_id())
        except Exception as exc:
            raise _refusal("DESKTOP_LAUNCH_SESSION_UNKNOWN",
                           f"the owning process session could not be read: {type(exc).__name__}",
                           safe_retry=True) from exc
        if self_session != 1:
            raise _refusal(
                "DESKTOP_LAUNCH_SESSION_MISMATCH",
                "the Session-1 private-desktop GUI launch owner must run inside the interactive "
                f"Session-1 user session (this process session is {self_session}); this build has no "
                "authorized Session-0 to Session-1 owner relay, so a Session-0 service host is "
                "never a GUI launch host",
                safe_retry=False,
            )
        try:
            station = str(self.gateway.window_station_name())
        except Exception as exc:
            raise _refusal("DESKTOP_LAUNCH_STATION_UNKNOWN",
                           f"the owning window station name could not be read: {type(exc).__name__}",
                           safe_retry=True) from exc
        if not station:
            raise _refusal("DESKTOP_LAUNCH_STATION_UNKNOWN", "the owning window station name is empty",
                           safe_retry=True)
        if station.casefold() != "winsta0":
            raise _refusal("DESKTOP_LAUNCH_STATION_MISMATCH",
                           "the measured Session-1 launch requires its interactive WinSta0 station",
                           safe_retry=False)
        try:
            owner_sid = str(self.gateway.self_token_user_sid())
        except Exception as exc:
            raise _refusal("DESKTOP_LAUNCH_OWNER_IDENTITY_UNKNOWN",
                           f"the owning token user SID could not be read: {type(exc).__name__}",
                           safe_retry=True) from exc
        if not owner_sid:
            raise _refusal("DESKTOP_LAUNCH_OWNER_IDENTITY_UNKNOWN", "the owning token user SID is empty",
                           safe_retry=True)

        name_tail = _NAME_SAFE.sub("_", launch_id)[:32]
        try:
            desktop_nonce = secrets.token_hex(16)
        except Exception as exc:
            raise _refusal("DESKTOP_LAUNCH_ENTROPY_UNAVAILABLE",
                           "a fresh private-desktop name could not be generated",
                           safe_retry=False) from exc
        if len(desktop_nonce) != 32 or any(ch not in "0123456789abcdef" for ch in desktop_nonce):
            raise _refusal("DESKTOP_LAUNCH_ENTROPY_UNAVAILABLE",
                           "the private-desktop name nonce is malformed", safe_retry=False)
        launch_root = Path(self.policy.workspace_root) / ("launch_"
                                                         + sha256(launch_id.encode("utf-8")).hexdigest()[:16])
        # No symlink or reparse point may sit anywhere in the pinned image or
        # launch workspace chain, and the workspace is created exclusively, so a
        # pre-existing or redirected directory can never stand in for this run's.
        blocked = _reparse_free(Path(self.policy.image_path)) or _reparse_free(launch_root)
        if blocked:
            raise _refusal("DESKTOP_LAUNCH_PATH_REPARSE",
                           "the pinned image or launch workspace path contains a symlink or reparse "
                           f"point ({blocked}); nothing was created",
                           safe_retry=False)
        # Refuse a previously occupied name before admission.  The subsequent
        # exclusive mkdir is still required because this observation can race.
        try:
            launch_root.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise _refusal("DESKTOP_LAUNCH_WORKSPACE_FAILED",
                           f"the launch workspace could not be inspected: {type(exc).__name__}",
                           safe_retry=False) from exc
        else:
            raise _refusal("DESKTOP_LAUNCH_WORKSPACE_TAKEN",
                           "the owner-managed launch workspace for this durable identity already "
                           "exists; nothing was created and the attempt is not replayed",
                           safe_retry=False)

        # 1. Enforce the measured WPF launch argv before any digest is bound.
        argv = build_private_desktop_launch_argv(self.policy, launch_root)
        if argv[1] != COMSOL_WPF_HWACCELERATION_DISABLE_FLAG:
            raise _refusal(
                "DESKTOP_LAUNCH_ENFORCEMENT_INVARIANT",
                "the enforced launch argv lost its verified WPF flag position",
                safe_retry=False,
            )
        # 2. Object-pin the image chain before any digest is bound.  Every
        #    ancestor directory is retained top-down with a share-checked,
        #    delete-denying pin and the image leaf is opened relative to the
        #    deepest pin, so the file identity, digest, and reparse state
        #    below describe the exact object whose name CreateProcess will
        #    resolve.  A name-based check alone cannot close that window: a
        #    process able to rename an unpinned ancestor could swap the path
        #    for the OS image open and CreateProcess and swap it back before
        #    any later named check, and re-opening the name would then name
        #    the pinned original again without identifying the child's real
        #    image.  Opens create no OS objects, so these refusals stay
        #    effect-free.
        try:
            image_ancestor_pins = WindowsGuiImageAncestorPins(self.policy.image_path,
                                                              gateway=self.gateway)
            self._image_ancestor_pins = image_ancestor_pins
            image_ancestor_pins.prepare()
        except DesktopNativeCallUnknown as exc:
            retained = [exc.handle] if exc.handle is not None else []
            retained.extend(int(value) for _label, value in exc.allocations)
            if retained:
                image_ancestor_pins.handles = retained
            self._hold_after_os_object("image_ancestor_pin_unconfirmed_" + type(exc).__name__)
        except Exception as exc:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_PIN_UNAVAILABLE",
                           f"the pinned image ancestors could not be retained: {type(exc).__name__}",
                           safe_retry=True) from exc
        pin_serials = image_ancestor_pins.volume_serials()
        if not pin_serials or len(set(pin_serials)) != 1:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_PIN_UNAVAILABLE",
                           "the image ancestor pins do not all name one volume; nothing was created",
                           safe_retry=False)
        try:
            image_handle = self.gateway.open_image_relative_to_pin(
                image_ancestor_pins.last_pin(), _image_name(self.policy.image_path))
        except DesktopNativeCallUnknown as exc:
            if exc.handle is not None:
                self._handles["image_file"] = exc.handle
            self._hold_after_os_object("image_pin_open_unconfirmed")
        except Exception as exc:
            # A leaf open that fails determinately unwinds every pin opened
            # so far; the pins below this image are never left behind.
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_UNREADABLE",
                           f"the pinned GUI image could not be opened: {type(exc).__name__}",
                           safe_retry=True) from exc
        self._handles["image_file"] = image_handle
        try:
            pinned_identity = dict(self.gateway.file_identity(image_handle))
            image_sha256 = str(self.gateway.image_sha256_from_handle(image_handle))
            # The version read opens the pinned name; that resolution is only
            # sound because the ancestor pins above are still held.
            observed_version = str(self.gateway.file_product_version(self.policy.image_path))
        except Exception as exc:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_UNREADABLE",
                           f"the pinned GUI image could not be measured: {type(exc).__name__}",
                           safe_retry=True) from exc
        if pinned_identity.get("reparse_point"):
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_PATH_REPARSE",
                           "the pinned GUI image handle itself names a reparse point",
                           safe_retry=False)
        if observed_version != self.policy.expected_product_version:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_VERSION_MISMATCH",
                           "the pinned GUI image ProductVersion does not match the launch profile",
                           safe_retry=False)
        if image_sha256 != self.policy.expected_image_sha256:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_IMAGE_DIGEST_MISMATCH",
                           "the pinned GUI image sha256 does not match the launch profile",
                           safe_retry=False)
        argv_sha256 = _digest_argv(argv)

        # 3. Mark before creating the workspace as well as the desktop and Job.
        # A failed mkdir can have created parents or some leaves, so any such
        # exception is fenced rather than reported as an effect-free retry.
        self._owner_project_id = project
        try:
            pins = self.gateway.workspace_pins(self.policy.workspace_root)
            self._workspace_pins = pins
            pins.prepare()
        except BaseException as exc:
            self._hold_after_os_object("workspace_pin_unconfirmed_" + type(exc).__name__)
        try:
            before_process_create()
        except BaseException as exc:
            self._hold_after_os_object("launch_admission_unconfirmed_" + type(exc).__name__)
        try:
            pins.create(launch_root.name)
        except BaseException as exc:
            self._hold_after_os_object("workspace_creation_unconfirmed_" + type(exc).__name__)

        # CreateDesktopW can return an existing object and does not document a
        # create-only flag. Keep this 128-bit nonce private until the call to
        # reduce pre-creation/name-prediction races; it does not turn the API
        # into an atomic create-only primitive.
        desktop_name = "COMSOLMCP_GUI_D_" + name_tail + "_" + desktop_nonce
        # An unnamed Job cannot accidentally open and modify another process's
        # same-name Job before freshness checks are possible.
        job_name = None
        try:
            existing = bool(self.gateway.desktop_exists(desktop_name))
        except DesktopNativeCallUnknown as exc:
            if exc.handle is not None:
                self._handles["desktop_probe"] = exc.handle
            self._hold_after_os_object("desktop_existence_probe_close_unconfirmed")
        except Exception as exc:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_DESKTOP_STATE_UNKNOWN",
                           f"the desktop namespace could not be probed: {type(exc).__name__}",
                           safe_retry=True) from exc
        if existing:
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_DESKTOP_NAME_TAKEN",
                           "a desktop with this launch's name already exists on this window station; "
                           "CreateDesktopW would silently reuse it, so the launch is refused",
                           safe_retry=False)
        try:
            desktop = int(self.gateway.create_desktop(desktop_name, owner_sid))
        except DesktopNativeCallUnknown as exc:
            if exc.handle is not None:
                self._handles["desktop"] = exc.handle
            if exc.allocations:
                self._handles["desktop_security_allocations"] = exc.allocations
            self._hold_after_os_object("desktop_native_call_unconfirmed")
        except Exception as exc:
            self._hold_after_os_object("desktop_create_unconfirmed_" + type(exc).__name__)
        self._handles["desktop"] = desktop
        # The desktop's security is read back from the OS: an inherited default
        # DACL is not accepted as the production boundary.
        try:
            security = dict(self.gateway.desktop_security(desktop))
        except Exception as exc:
            if isinstance(exc, DesktopNativeCallUnknown) and exc.allocations:
                # An unreadable read-back with unconfirmed native allocations keeps
                # those addresses pinned in the held set beside the desktop handle.
                self._handles["desktop_security_allocations"] = exc.allocations
            self._hold_after_os_object("desktop_security_unreadable_" + type(exc).__name__)
        self._verify_desktop_security(security, desktop_name, owner_sid)

        try:
            job = self.gateway.create_kill_on_close_job(job_name)
        except Exception as exc:
            if not self._close_created_desktop(desktop, desktop_name):
                self._hold_after_os_object("desktop_close_unproven_after_job_create_failure")
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_JOB_FAILED",
                           f"the kill-on-close Job could not be created: {type(exc).__name__}",
                           safe_retry=True) from exc
        self._handles["job"] = job
        try:
            kill_on_close = bool(self.gateway.job_kill_on_close_verified(job))
            members_at_create = {int(value) for value in self.gateway.job_member_pids(job)}
        except Exception as exc:
            # Limits and membership cannot be read back, so closing this Job
            # handle cannot be proven safe; retain it and fence the state.
            self._hold_after_os_object("job_readback_failed_" + type(exc).__name__)
        if members_at_create:
            # An unnamed fresh Job should have no members. A contrary or
            # corrupted observation is unresolved, so retain the handle.
            self._hold_after_os_object("job_not_fresh_at_create")
        if not kill_on_close:
            # Membership was just read back empty, so closing our own handle
            # cannot terminate anything; the refusal stays determinate.
            if not self._close_created_desktop(desktop, desktop_name):
                self._hold_after_os_object("desktop_close_unproven_after_job_limit_failure")
            try:
                self.gateway.close_job(job)
            except Exception:
                self._hold_after_os_object("job_close_unproven")
            self._drop_determinate_handles()
            raise _refusal("DESKTOP_LAUNCH_JOB_NOT_KILL_ON_CLOSE",
                           "the created Job does not report KILL_ON_JOB_CLOSE on readback, so this "
                           "launch would leave an unbounded GUI tree; no process was created",
                           safe_retry=False)

        image_path = self.policy.image_path
        self._launch_identity = {
            "launch_id": launch_id, "project_id": project, "station": station, "desktop_name": desktop_name,
            "job_name": job_name, "owner_sid": owner_sid, "image_path": image_path,
            "image_sha256": image_sha256, "argv": list(argv), "argv_sha256": argv_sha256,
            "launch_root": str(launch_root),
            "image_ancestor_volume_serial": pin_serials[0],
        }
        # The first check marked workspace/desktop effects. Recheck the grant
        # after preparing those objects and immediately before process birth.
        try:
            pins.recheck()
            before_process_create()
        except BaseException as exc:
            self._hold_after_os_object("launch_authority_recheck_" + type(exc).__name__)
        self._launch_unix = float(self._wall_clock())
        try:
            created = self.gateway.create_process(
                image_path, argv,
                build_private_desktop_launch_environment(launch_root),
                str(launch_root / "cwd"), station + _BACKSLASH + desktop_name,
            )
        except Exception as exc:
            # A wrapper around CreateProcess can raise after the OS call already
            # created the process, so no exception here proves absence.  Every
            # handle stays open, the owner is HELD, and the durable attempt is
            # fenced UNKNOWN instead of replayed.
            self._hold_after_os_object("process_create_wrapper_" + type(exc).__name__)
        if not isinstance(created, Mapping):
            self._hold_after_os_object("process_create_result_not_mapping")
        process_handle, thread_handle = created.get("process_handle"), created.get("thread_handle")
        if process_handle is not None:
            self._handles["launcher_process"] = process_handle
        if thread_handle is not None:
            self._handles["launcher_thread"] = thread_handle
        try:
            pid = int(created["pid"])
        except (KeyError, TypeError, ValueError, OverflowError):
            self._hold_after_os_object("process_create_pid_unconfirmed")
        if not process_handle or not thread_handle or pid <= 0:
            self._hold_after_os_object("process_create_handles_unconfirmed")
        self._launch_identity["launcher_pid"] = pid

        # Past this point OS objects exist: every failure keeps the raw handles
        # open, moves the owner to HELD, and the coordinator fences UNKNOWN.
        try:
            self.gateway.assign_to_job(job, process_handle)
            birth = str(self.gateway.process_birth(process_handle))
            if not birth or birth.upper().startswith("UNKNOWN"):
                raise _held_refusal("launch", "process_birth_unreadable")
            child_session = int(self.gateway.process_session_id(pid))
            if child_session != 1:
                raise _held_refusal("launch", "child_session_mismatch_" + str(child_session))
            child_sid = str(self.gateway.process_token_user_sid(pid))
            if not owner_sid or owner_sid != child_sid:
                raise _held_refusal("launch", "token_user_sid_mismatch")
            members = {int(value) for value in self.gateway.job_member_pids(job)}
            if pid not in members:
                raise _held_refusal("launch", "launcher_not_a_job_member")
            observed_image_path = str(self.gateway.child_image_path(process_handle))
            if _normalize_path(observed_image_path) != _normalize_path(image_path):
                raise _held_refusal("launch", "child_image_path_mismatch")
            # The identity probe opens the observed leaf relative to the same
            # retained ancestor pin, not by re-resolving the name from the
            # root: while the pins are held that name can only resolve to the
            # pinned objects, so a matching identity proves the child was
            # created from the file whose digest was bound.
            child_file_handle = self.gateway.open_image_relative_to_pin(
                image_ancestor_pins.last_pin(), _image_name(observed_image_path))
            self._handles["child_image_file"] = child_file_handle
            try:
                child_identity = dict(self.gateway.file_identity(child_file_handle))
            finally:
                try:
                    self.gateway.close_file_handle(child_file_handle)
                except BaseException as exc:
                    # The close may have completed despite the exception. Keep
                    # the original handle value, fence both launch and release,
                    # and never retry a potentially recycled native handle.
                    self._child_image_pin_close_unknown = True
                    self._hold_after_os_object("child_image_close_unconfirmed_" + type(exc).__name__)
                else:
                    self._handles.pop("child_image_file")
            if _file_identity_key(child_identity) != _file_identity_key(pinned_identity):
                raise _held_refusal("launch", "child_image_file_identity_mismatch")
            os_command_line = str(self.gateway.process_command_line(process_handle))
            self._verify_os_command_line(os_command_line, image_path, argv, launch_root)
            # All identity and workspace checks finish while the process is
            # suspended; an unverified image must never execute briefly.
            pins.recheck()
            before_process_create()
            previous_count = self.gateway.resume_thread(thread_handle)
            if type(previous_count) is not int or previous_count != 1:
                # Exactly one proves this call transitioned our newly created
                # suspended thread to runnable. Zero, a larger count or an
                # unreadable result leaves its execution state unresolved.
                raise _held_refusal("launch", "resume_suspend_count_unproven")
            try:
                self.gateway.close_thread_handle(thread_handle)
            except BaseException as exc:
                # The original PyHANDLE might already have been closed. Keep
                # it held and never let release retry the ambiguous close.
                self._launcher_thread_close_unknown = True
                self._hold_after_os_object("launcher_thread_close_unconfirmed_" + type(exc).__name__)
            self._handles.pop("launcher_thread", None)
            members = {int(value) for value in self.gateway.job_member_pids(job)}
            window = self._await_window(desktop, job)
        except DesktopOperationError as exc:
            if exc.code != "DESKTOP_LAUNCH_STATE_UNKNOWN":
                exc = _held_refusal("launch", type(exc).__name__)
            self._phase, self._hold_reason = "HELD", str(exc)
            raise exc
        except Exception as exc:
            held = _held_refusal("launch", type(exc).__name__)
            self._phase, self._hold_reason = "HELD", str(held)
            raise held

        receipt = {
            "verified": True,
            "launch_state": "ACTIVE",
            "launch_id": launch_id,
            "platform": "windows",
            "session_id": 1,
            "window_station": station,
            "desktop_name": desktop_name,
            "job_name": job_name,
            "kill_on_job_close": True,
            "kill_on_job_close_read_back": kill_on_close,
            "desktop_security": security,
            "launcher_pid": pid,
            "process_birth": birth,
            "launch_unix": self._launch_unix,
            "token_user_sid": child_sid,
            "job_member_pids_at_launch": sorted(members),
            "image_path": image_path,
            "image_path_observed": observed_image_path,
            "image_file_identity": _file_identity_key(child_identity),
            "product_version": observed_version,
            "image_sha256": image_sha256,
            "argv": argv,
            "argv_sha256": argv_sha256,
            "os_command_line": os_command_line,
            "window": dict(window),
            "handle_holds": {"image_file": True, "desktop": True, "job": True,
                             "launcher_process": True, "workspace_pins": True,
                             "image_ancestor_pins": True},
        }
        self._phase, self._active = "ACTIVE", receipt
        return dict(receipt)

    def release(self, request: Mapping[str, Any], before_close: Callable[[], None]) -> dict[str, Any]:
        with self._owner_lock:
            project = self._request_project(request)
            self._require_project(project)
            return self._release(request, before_close)

    def _signal_proven_members(self, job, desktop, members, allowed_images, min_birth,
                               owner_sid, before_close):
        """Hold each original process object across proof and window signalling."""
        try:
            try:
                for pid in sorted(members):
                    if pid <= 0:
                        raise ValueError("invalid Job member PID")
                    handle = self.gateway.pin_member_process(pid)
                    if not handle:
                        raise OSError("empty process pin")
                    self._release_member_pins.append((pid, handle))
                proofs = [dict(self.gateway.member_proof(pid, allowed_images, 1, min_birth, owner_sid))
                          for pid in sorted(members)]
            except BaseException as exc:
                self._phase, self._hold_reason = "HELD", "release_member_proof_" + type(exc).__name__
                raise _held_refusal("release", "member_proof_unavailable") from exc
            allowed_keys = {_normalize_path(value) for value in allowed_images}
            unproven = [row for pid, row in zip(sorted(members), proofs)
                        if row.get("proven") is not True or row.get("pid") != pid
                        or row.get("session") != 1 or row.get("token_user_sid") != owner_sid
                        or not isinstance(row.get("birth_utc"), str)
                        or row["birth_utc"].startswith("UNKNOWN")
                        or _normalize_path(str(row.get("image") or "")) not in allowed_keys]
            if unproven:
                self._phase, self._hold_reason = "HELD", "release_unproven_member"
                raise DesktopOperationError(
                    "DESKTOP_RELEASE_MEMBER_UNPROVEN",
                    "a Job member of the private-desktop GUI tree could not be proven to belong to this "
                    "launch; no window was signalled",
                    category=MODEL_BINDING_UNKNOWN, side_effect_started=True, safe_retry=False,
                    diagnostics={"unproven_members": unproven, "member_pids": sorted(members)},
                )
            before_close()
            try:
                current = {int(value) for value in self.gateway.job_member_pids(job)}
            except BaseException as exc:
                self._phase, self._hold_reason = "HELD", "release_membership_recheck_unknown"
                raise _held_refusal("release", "job_membership_recheck_unavailable") from exc
            if current != members:
                self._phase, self._hold_reason = "HELD", "release_membership_changed"
                raise _held_refusal("release", "job_membership_changed_before_signal")
            if not self._release_signal_started:
                # A callback failure may follow a delivered message: never replay it.
                self._release_signal_started = True
                try:
                    posted = int(self.gateway.post_close_windows(desktop, members))
                    if posted < 0:
                        raise ValueError("negative close-message count")
                    self._release_windows_posted = posted
                except BaseException as exc:
                    self._release_signal_unknown = True
                    self._phase, self._hold_reason = "HELD", "release_window_close_unknown"
                    raise _held_refusal("release", "window_close_unknown_" + type(exc).__name__) from exc
            else:
                # Observe a previous close request; never send it twice.
                posted = self._release_windows_posted
            return proofs, posted
        finally:
            while self._release_member_pins:
                _pid, handle = self._release_member_pins[-1]
                try:
                    self.gateway.close_member_process(handle)
                except BaseException as exc:
                    # Retain even the ambiguous handle object; never close the
                    # same numeric value again after a possibly successful call.
                    self._release_member_pin_close_unknown = True
                    self._phase, self._hold_reason = "HELD", "release_member_pin_close_unknown"
                    raise _held_refusal("release", "member_pin_close_unknown") from exc
                self._release_member_pins.pop()

    def _release(self, request: Mapping[str, Any], before_close: Callable[[], None]) -> dict[str, Any]:
        """Close the held GUI tree only after every member and exit is proven.

        KILL_ON_JOB_CLOSE means closing the last Job handle terminates any
        member still inside, so this path never terminates anything: it proves
        each member belongs to this launch (image on the WPF allowlist, Session
        1, PID birth inside this launch window), posts WM_CLOSE only to windows
        on this private desktop, then waits a bounded time for natural exit.
        Any unproven member, failed query, or timeout keeps every handle open
        and leaves the owner HELD; a timeout is never permission to close.
        """
        if self._phase == "IDLE":
            raise _refusal("DESKTOP_RELEASE_NOT_ACTIVE",
                           "this owner holds no private-desktop GUI launch to release",
                           safe_retry=True)
        if self._phase == "RELEASED":
            return dict(self._release_receipt or {"verified": True, "release_state": "RELEASED"})
        if self._release_signal_unknown:
            raise _held_refusal("release", "prior_window_close_outcome_unknown")
        if self._release_disposal_started:
            raise _held_refusal("release", "prior_handle_close_outcome_unknown")
        if self._release_member_pin_close_unknown:
            raise _held_refusal("release", "prior_member_pin_close_outcome_unknown")
        if self._child_image_pin_close_unknown:
            raise _held_refusal("release", "prior_child_image_pin_close_outcome_unknown")
        if self._launcher_thread_close_unknown:
            raise _held_refusal("release", "prior_launcher_thread_close_outcome_unknown")
        identity = self._launch_identity
        job = self._handles.get("job")
        desktop = self._handles.get("desktop")
        process_handle = self._handles.get("launcher_process")
        if job is None or desktop is None or process_handle is None:
            self._phase, self._hold_reason = "HELD", "release_without_every_held_handle"
            raise _held_refusal("release", "a_held_handle_is_missing")
        try:
            members = {int(value) for value in self.gateway.job_member_pids(job)}
        except Exception as exc:
            self._phase, self._hold_reason = "HELD", "release_membership_query_" + type(exc).__name__
            raise _held_refusal("release", "job_membership_unreadable")
        min_birth = (float(self._launch_unix) - 5.0) if self._launch_unix is not None else None
        image_path = str(identity.get("image_path") or "")
        owner_sid = str(identity.get("owner_sid") or "")
        if not image_path or not owner_sid:
            self._phase, self._hold_reason = "HELD", "release_original_identity_missing"
            raise _held_refusal("release", "original_image_or_owner_sid_missing")
        allowed_images = wpf_desktop_tree_allowed_images(image_path)
        proofs, posted = self._signal_proven_members(
            job, desktop, members, allowed_images, min_birth, owner_sid, before_close)
        deadline = self._clock() + self.policy.release_wait_s
        remaining = set(members)
        while remaining and self._clock() < deadline:
            self._sleep(1.0)
            try:
                remaining = {int(value) for value in self.gateway.job_member_pids(job)}
            except Exception as exc:
                self._phase, self._hold_reason = "HELD", "release_membership_query_" + type(exc).__name__
                raise _held_refusal("release", "job_membership_unreadable_after_close_request")
        if remaining:
            self._phase, self._hold_reason = "HELD", "release_job_not_empty"
            raise _held_refusal("release", "job_still_has_members_after_close_request")
        try:
            exit_state = dict(self.gateway.process_exit_state(process_handle))
        except BaseException as exc:
            self._phase, self._hold_reason = "HELD", "release_exit_query_" + type(exc).__name__
            raise _held_refusal("release", "launcher_exit_unreadable") from exc
        if exit_state.get("exited") is not True:
            self._phase, self._hold_reason = "HELD", "release_launcher_exit_unproven"
            raise _held_refusal("release", "launcher_exit_unproven")
        closed: list[str] = []
        # Any close may have succeeded despite an exception.  Once entered,
        # never re-close a stale numeric handle after a partial/unknown result.
        self._release_disposal_started = True
        try:
            if self._workspace_pins is not None:
                self._workspace_pins.close()
                self._workspace_pins = None
                closed.append("workspace_pins")
            if "image_file" in self._handles:
                self.gateway.close_file_handle(self._handles["image_file"])
                closed.append("image_file")
                self._handles.pop("image_file")
            if self._image_ancestor_pins is not None:
                # The image leaf is already closed above; each ancestor pin
                # closes exactly once, and any unconfirmed close leaves the
                # remaining originals retained with this owner HELD.
                self._image_ancestor_pins.close()
                self._image_ancestor_pins = None
                closed.append("image_ancestor_pins")
            if "launcher_thread" in self._handles:
                # A pre-close launch refusal can leave the original thread
                # handle held. Its process exit is proven above, so close that
                # handle exactly once before releasing the process and Job.
                self.gateway.close_thread_handle(self._handles["launcher_thread"])
                closed.append("launcher_thread")
                self._handles.pop("launcher_thread")
            self.gateway.close_process_handle(process_handle)
            closed.append("launcher_process")
            self._handles.pop("launcher_process")
            self.gateway.close_job(job)
            closed.append("job")
            self._handles.pop("job")
            if self.gateway.close_desktop(desktop) is not True:
                raise OSError("CloseDesktop did not confirm the original desktop handle closed")
            closed.append("desktop")
            self._handles.pop("desktop")
        except BaseException as exc:
            self._phase, self._hold_reason = "HELD", "release_close_partial_after_" + ",".join(closed)
            raise _held_refusal("release", "handle_close_failed_" + type(exc).__name__)
        try:
            absent = bool(self.gateway.desktop_absent(str(identity.get("desktop_name") or "")))
        except DesktopNativeCallUnknown as exc:
            if exc.handle is not None:
                self._handles["desktop_probe"] = exc.handle
            absent = False
        except Exception:
            absent = False
        if not absent:
            # The desktop object is still observable after its last known handle
            # closed, so its absence cannot be reported as proven.
            self._phase, self._hold_reason = "HELD", "release_desktop_still_present"
            raise _held_refusal("release", "desktop_still_present_after_close")
        receipt = {
            "verified": True,
            "release_state": "RELEASED",
            "launch_id": str(identity.get("launch_id") or ""),
            "released_pids": sorted(members),
            "member_proofs": proofs,
            "close_windows_posted": posted,
            "launcher_exit_code": exit_state.get("exit_code"),
            "desktop_absent_after_close": True,
            "handles_closed": closed,
            "handles_retained": [],
            "owner_phase": "RELEASED",
        }
        self._handles = {}
        self._phase, self._release_receipt = "RELEASED", receipt
        return dict(receipt)

    def _verify_desktop_security(self, security: Mapping[str, Any], desktop_name: str,
                                 owner_sid: str) -> None:
        """Require the created desktop's own read-back DACL to be this owner's single ACE."""
        aces = list(security.get("aces") or [])
        problems: list[str] = []
        if str(security.get("name") or "") != desktop_name:
            problems.append("name")
        if str(security.get("owner_sid") or "") != owner_sid:
            problems.append("owner_sid")
        if security.get("dacl_present") is not True or security.get("dacl_defaulted") is not False:
            problems.append("dacl_defaulted")
        if security.get("dacl_protected") is not True:
            problems.append("dacl_not_protected")
        if len(aces) != 1 or int(security.get("ace_count") or 0) != 1:
            problems.append("ace_count")
        else:
            ace = aces[0]
            if int(ace.get("ace_type", -1)) != 0:  # ACCESS_ALLOWED_ACE_TYPE
                problems.append("ace_type")
            # The pinned owner ACE is created with no ACE flags at all; the real
            # INHERITED_ACE bit is 0x10 and any nonzero flag is refused here.
            if int(ace.get("ace_flags", 0) or 0) != 0:
                problems.append("ace_flags")
            if int(ace.get("mask", 0) or 0) != DESKTOP_RIGHTS_MASK:
                problems.append("ace_mask")
            if str(ace.get("sid") or "") != owner_sid:
                problems.append("ace_sid")
        if not problems:
            return
        # Closing our own desktop handle is safe (no process exists yet and this
        # owner created the object), but only a verified re-open absence keeps
        # the refusal determinate.
        if self._close_created_desktop(self._handles["desktop"], desktop_name):
            self._drop_determinate_handles()
            raise _refusal(
                "DESKTOP_LAUNCH_DESKTOP_UNVERIFIED",
                "the created private desktop's read-back security descriptor does not match the "
                "owner-pinned minimal DACL (" + ", ".join(problems) + "); this owner's desktop "
                "handle was closed and the desktop re-opened absent, so no process was created",
                safe_retry=False,
            )
        self._hold_after_os_object("desktop_unverified_close_unproven_" + ",".join(problems))

    def _verify_os_command_line(self, command_line: str, image_path: str, argv: list[str],
                                launch_root: Path) -> None:
        """Bind the OS-read PEB command line to the pinned, enforced launch shape."""
        tokens = _split_os_command_line(command_line)
        if not tokens or _normalize_path(tokens[0]) != _normalize_path(image_path):
            raise _held_refusal("launch", "os_command_line_image_token_mismatch")
        if len(tokens) < 2 or tokens[1] != COMSOL_WPF_HWACCELERATION_DISABLE_FLAG:
            raise _held_refusal("launch", "os_command_line_flag_position_mismatch")
        for option, leaf in (("-prefsdir", "prefs"), ("-tmpdir", "tmp")):
            if option not in tokens:
                raise _held_refusal("launch", "os_command_line_missing_" + option)
            expected = _normalize_path(str(launch_root / leaf))
            if not any(_normalize_path(token) == expected for token in tokens[2:]):
                raise _held_refusal("launch", "os_command_line_" + option + "_path_mismatch")

    def _await_window(self, desktop: int, job) -> dict[str, Any]:
        """Find one visible window owned by a current Job member on this desktop.

        The window may belong to the launcher PID or to the Job-inherited
        comsolmphclient.exe or ComsolUI.exe child, so membership is re-read
        each poll; a window is never accepted outside this launch's desktop or Job.
        """
        deadline = self._clock() + self.policy.window_wait_s
        while True:
            members = {int(value) for value in self.gateway.job_member_pids(job)}
            if members:
                def matches():
                    return [(int(row["pid"]), int(row["hwnd"]))
                            for row in self.gateway.enumerate_desktop_windows(desktop, members)
                            if self.policy.window_needle in str(row.get("title", ""))]

                rows = matches()
                if rows:
                    if len(rows) != 1:
                        raise _held_refusal("launch", "window_ambiguous")
                    pid, hwnd = rows[0]
                    if pid not in members or pid <= 0 or hwnd <= 0:
                        raise _held_refusal("launch", "window_ownership_mismatch")
                    source = self._launch_identity
                    allowed = wpf_desktop_tree_allowed_images(source["image_path"])
                    sid = source["owner_sid"]
                    minimum = float(self._launch_unix) - 5.0

                    def proof():
                        row = self.gateway.member_proof(pid, allowed, 1, minimum, sid)
                        image = _normalize_path(str(row.get("image") or ""))
                        birth = row.get("birth_utc")
                        if (row.get("proven") is not True or row.get("pid") != pid
                                or row.get("session") != 1 or row.get("token_user_sid") != sid
                                or image not in {_normalize_path(path) for path in allowed}
                                or not isinstance(birth, str) or _utc_text_to_unix(birth) < minimum):
                            raise _held_refusal("launch", "window_process_unproven")
                        return image, birth

                    first = proof()
                    if (matches() != rows or proof() != first
                            or {int(value) for value in self.gateway.job_member_pids(job)} != members):
                        raise _held_refusal("launch", "window_changed")
                    self._window_key = pid, hwnd, first[1]
                    return {"pid": pid, "hwnd": hwnd}
            if self._clock() >= deadline:
                if not members:
                    raise _held_refusal("launch", "target_tree_exited_before_window")
                raise _held_refusal("launch", "window_wait_expired")
            self._sleep(1.0)

    def _hold_after_os_object(self, reason: str) -> None:
        """An OS object exists and its state is unproven: hold every handle."""
        held = _held_refusal("launch", reason)
        self._phase, self._hold_reason = "HELD", str(held)
        raise held

    def _close_created_desktop(self, desktop, desktop_name: str) -> bool:
        """Close this launch's own desktop handle and prove the object is gone."""
        try:
            if self.gateway.close_desktop(desktop) is not True:
                return False
        except BaseException:
            return False
        # A successful CloseDesktop invalidates this HANDLE even if the
        # later namespace absence query is inconclusive. Do not retain or
        # retry that now potentially recycled numeric handle.
        self._handles.pop("desktop", None)
        try:
            return self.gateway.desktop_absent(desktop_name) is True
        except DesktopNativeCallUnknown as exc:
            if exc.handle is not None:
                self._handles["desktop_probe"] = exc.handle
            return False
        except BaseException:
            return False

    def _close_image_handle(self, handle) -> None:
        try:
            self.gateway.close_file_handle(handle)
        except Exception as exc:
            self._handles["image_file"] = handle
            self._hold_after_os_object("image_close_unconfirmed_" + type(exc).__name__)

    def _drop_determinate_handles(self) -> None:
        """Close owner-created read-only handles for a determinate pre-Create refusal.

        Reached only when no process was created and every OS object created
        here was verified gone; HELD paths never call this.
        """
        if "image_file" in self._handles:
            self._close_image_handle(self._handles["image_file"])
        if self._image_ancestor_pins is not None:
            # Close each ancestor pin exactly once.  An unconfirmed close
            # holds the remaining original handles; a closed numeric value is
            # never retried.
            try:
                self._image_ancestor_pins.close()
            except Exception as exc:
                self._hold_after_os_object("image_ancestor_pin_close_unconfirmed_"
                                           + type(exc).__name__)
            self._image_ancestor_pins = None
        if self._workspace_pins is not None:
            try:
                self._workspace_pins.close()
            except Exception as exc:
                self._hold_after_os_object("workspace_close_unconfirmed_" + type(exc).__name__)
            self._workspace_pins = None
        self._handles = {}
