"""Private Session-0 window station + desktop for the T037 AppContainer child.

This module creates exactly one short-named private window station and one
desktop in the current (Session-0 service) namespace behind a pinned closed
DACL, restores the calling process's previous window station on every path,
and pins the full 'station\\desktop' lpDesktop text that the launch path
writes into STARTUPINFOEXW.

The native semantics this implementation is bound to (winuser.h):

* CreateDesktopW takes six arguments - (lpszDesktop, lpszDevice, pDevmode,
  dwFlags, dwDesiredAccess, lpsa).  lpszDevice and pDevmode are reserved and
  must be NULL; the pinned DACL travels in the SECURITY_ATTRIBUTES pointer, and
  dwDesiredAccess must include DESKTOP_CREATEWINDOW.
* GetProcessWindowStation returns a borrowed handle that Microsoft documents as
  "Do not close the handle returned by this function."  It is never registered
  as an owned resource and never passed to CloseWindowStation: only its exact
  value is pinned, so the very same object is handed back to
  SetProcessWindowStation during restore.
* CreateWindowStationW uses CWF_CREATE_ONLY, so an existing station name
  fails atomically rather than returning a handle to somebody else's station.
  Its initial SYSTEM-only DACL is read back before CreateDesktopW; after the
  new desktop is owned, the final pinned DACL is installed and read back.

Every owned object HANDLE is held by the api's NativeOwnedRegistry with its
exact object closer (CloseWindowStation/CloseDesktop/LocalFree); nothing here
closes a station/desktop through CloseHandle, and no UNKNOWN handle is ever
retried or reconstructed.

SetProcessWindowStation mutates process-global state, so one module-level lock
serializes every station get/create/switch/desktop/restore sequence in the
process, and a restore that is not confirmed latches a module-level fence: the
still-held handles stay fenced UNKNOWN and no later private-desktop sequence
runs anywhere in the process.

Importing this module on non-Windows hosts is safe.  The user32/advapi32
binding only happens inside the native _Win32LaunchApi constructor, so a
software fixture cannot obtain a partial native desktop surface.
"""
from __future__ import annotations

import re
import struct
import threading
import uuid
from typing import Any

from ._execution_contract import ExecutionContractError
from ._windows_sid import is_canonical_sid
from ._windows_t037_primary import LOW_SID

_DESKTOP_SEAL = object()

ERROR_DESKTOP_FAILED = "T037_PRIVATE_DESKTOP_FAILED"
ERROR_DESKTOP_RESTORE_UNKNOWN = "T037_PRIVATE_WINDOW_STATION_RESTORE_UNKNOWN"
ERROR_LP_DESKTOP_STORAGE = "T037_LP_DESKTOP_STORAGE_UNKNOWN"

# Object-specific rights plus STANDARD_RIGHTS_REQUIRED.  Neither window
# stations nor desktops support SYNCHRONIZE, and 0x80 is not a documented
# window-station right (WINSTA_ALL_ACCESS is 0x37f in winuser.h).
WINSTA_ALL_ACCESS = 0x000F037F
# GENERIC_ALL for a *noninteractive* window station excludes READSCREEN
# (0x200) and WRITEATTRIBUTES (0x10).  Session 0 uses that mapping; requesting
# the interactive superset against the SYSTEM-only GENERIC_ALL DACL can deny
# creation even for the legitimate broker.
WINSTA_NONINTERACTIVE_ACCESS = 0x000F016F
DESKTOP_ALL_ACCESS = 0x000F01FF
DESKTOP_CREATEWINDOW = 0x0002
ALL_APPLICATION_PACKAGES_SID = "S-1-15-2-1"
ERROR_ALREADY_EXISTS = 183

# Pinned closed DACL: owner/group SYSTEM, protected (no inheritance), and only
# SYSTEM, BUILTIN\\Administrators, all-Application-Containers, the explicit Low
# integrity label SID (S-1-16-4096, which is what the measured desktop SDDL
# carries; the two-letter "LD" alias is the dispersed-label alias, not Low) and
# the exact profile AppContainer SID hold GENERIC_ALL.  The text is written
# without spaces so it matches the measured SDDL byte for byte.
_DESKTOP_SDDL = ("O:SYG:SYD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;"
                 + ALL_APPLICATION_PACKAGES_SID + ")(A;;GA;;;" + LOW_SID + ")(A;;GA;;;{app})")
_INITIAL_STATION_SDDL = "O:SYG:SYD:P(A;;GA;;;SY)"
_SDDL_SHAPE = re.compile(r"O:SYG:SYD:P(?:\(A;;GA;;;[A-Z0-9-]+\)){5}")
_APPCONTAINER_SID = re.compile(r"^S-1-15-2-\d{1,10}(-\d{1,10})*$")
_STATION_NAME = re.compile(r"^cmcp0-[0-9a-f]{12}$")
DESKTOP_NAME = "cmcpmain"
CWF_CREATE_ONLY = 0x00000001  # winuser.h
_MAX_LP_DESKTOP = 256

# SetProcessWindowStation is process-global: one lock serializes the whole
# switch sequence, and a failed restore permanently fences later sequences.
_STATION_SWITCH_LOCK = threading.Lock()
_SWITCH_FENCE: ExecutionContractError | None = None
_CLAIMED_STATION_NAMES: set[str] = set()


class PrivateDesktopError(ExecutionContractError):
    """A typed, fail-closed private-desktop lifecycle refusal."""


def _fail(code: str, message: str, **details: Any) -> None:
    raise PrivateDesktopError(code, message, safe_retry=False,
                              stage="pre_dispatch", details=details or None)


def _last_error(C) -> int | None:
    """ctypes GetLastError reader when this build exposes one (Windows only)."""
    reader = getattr(C, "get_last_error", None)
    if not callable(reader):
        return None
    try:
        value = reader()
    except Exception:
        return None
    return None if value is None else int(value)


def pinned_desktop_sddl(appcontainer_sid: str) -> str:
    """The one closed-DACL SDDL text admitted for a private desktop."""
    if (not is_canonical_sid(appcontainer_sid)
            or not _APPCONTAINER_SID.fullmatch(appcontainer_sid or "")
            or appcontainer_sid in {ALL_APPLICATION_PACKAGES_SID, LOW_SID}):
        _fail(ERROR_DESKTOP_FAILED, "private desktop requires a distinct exact canonical AppContainer SID")
    sddl = _DESKTOP_SDDL.format(app=appcontainer_sid)
    if not _SDDL_SHAPE.fullmatch(sddl) or sddl.count("(A;;GA;;;") != 5:
        _fail(ERROR_DESKTOP_FAILED, "pinned private desktop SDDL does not match its closed-DACL shape")
    return sddl


def bind_user32_desktop_exports(api) -> None:
    """Bind the exact user32 station/desktop ABI onto a native launch api.

    Called only by the native _Win32LaunchApi constructor: a native api
    either owns every private-desktop export or cannot be constructed at all.
    """
    from ._windows_t037 import ERROR_UNSUPPORTED, WindowsT037Error
    C, W = api.C, api.W
    try:
        u = C.WinDLL("user32", use_last_error=True)
        u.GetProcessWindowStation.argtypes = []
        u.GetProcessWindowStation.restype = W.HANDLE
        u.CreateWindowStationW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p]
        u.CreateWindowStationW.restype = W.HANDLE
        u.SetProcessWindowStation.argtypes = [W.HANDLE]
        u.SetProcessWindowStation.restype = W.BOOL
        # HDESK CreateDesktopW(LPCWSTR, LPCWSTR, DEVMODEW*, DWORD, ACCESS_MASK,
        # LPSECURITY_ATTRIBUTES): the two reserved pointer arguments are NULL.
        u.CreateDesktopW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.c_void_p,
                                     W.DWORD, W.DWORD, C.c_void_p]
        u.CreateDesktopW.restype = W.HANDLE
        u.CloseWindowStation.argtypes = [W.HANDLE]
        u.CloseWindowStation.restype = W.BOOL
        u.CloseDesktop.argtypes = [W.HANDLE]
        u.CloseDesktop.restype = W.BOOL
        u.SetUserObjectSecurity.argtypes = [W.HANDLE, C.POINTER(W.DWORD), C.c_void_p]
        u.SetUserObjectSecurity.restype = W.BOOL
        u.GetUserObjectSecurity.argtypes = [W.HANDLE, C.POINTER(W.DWORD), C.c_void_p,
                                           W.DWORD, C.POINTER(W.DWORD)]
        u.GetUserObjectSecurity.restype = W.BOOL
        api.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            W.LPCWSTR, W.DWORD, C.POINTER(C.c_void_p), C.POINTER(W.DWORD)]
        api.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = W.BOOL
    except Exception as error:
        raise WindowsT037Error(ERROR_UNSUPPORTED,
                               "required private desktop Win32 export is unavailable") from error
    api.u = u


class PrivateSession0Desktop:
    """One owned private station/desktop pair and its pinned lpDesktop text.

    Ownership and lifetime only: this object cannot create, resume, poll or
    otherwise affect a process.  The previous process window station it pins is
    a borrowed handle kept only so the same exact value can be restored.
    """
    _FIXED = frozenset({"_seal", "_api", "_profile", "_station_name", "_desktop_name",
        "_lp_desktop", "_buffer", "_station_entry", "_desktop_entry", "_sd_entry",
        "_previous_station", "_previous_value", "_created_thread"})

    def __setattr__(self, name, value):
        if name in self._FIXED and hasattr(self, name):
            raise AttributeError("private desktop acquisition binding is immutable")
        object.__setattr__(self, name, value)

    def __init__(self, *, seal, api, profile, station_name, buffer,
                 station_entry, desktop_entry, sd_entry, previous_station, previous_value):
        if seal is not _DESKTOP_SEAL:
            _fail(ERROR_DESKTOP_FAILED, "private desktop requires its private constructor seal")
        self._seal = seal
        self._api, self._profile = api, profile
        self._station_name, self._desktop_name = station_name, DESKTOP_NAME
        self._buffer = buffer
        self._lp_desktop = buffer.value
        self._station_entry, self._desktop_entry = station_entry, desktop_entry
        self._sd_entry = sd_entry
        self._previous_station, self._previous_value = previous_station, previous_value
        self._created_thread = threading.get_ident()
        self.state = "PINNED"
        self._child = None
        self._fence_error = None

    @property
    def lp_desktop(self) -> str:
        return self._lp_desktop

    @property
    def api(self):
        return self._api

    @property
    def station_name(self) -> str:
        return self._station_name

    @property
    def buffer(self):
        return self._buffer

    @property
    def borrowed_previous_station_value(self) -> int:
        """The pinned borrowed HWINSTA value: never owned, never closed."""
        return self._previous_value

    @property
    def child_bound(self) -> bool:
        return self._child is not None

    def native_entries(self) -> tuple:
        return (self._station_entry, self._desktop_entry)

    def apply_lp_desktop(self, startup) -> None:
        """Write the pinned buffer address into STARTUPINFOEXW.lpDesktop."""
        if self.state != "PINNED" or self._child is not None:
            _fail(ERROR_DESKTOP_FAILED, "lpDesktop may only be pinned once from the ready private desktop")
        startup.StartupInfo.lpDesktop = self._api.C.addressof(self._buffer)

    def bind_child(self, child) -> None:
        if self.state != "PINNED" or self._child is not None:
            _fail(ERROR_DESKTOP_FAILED, "private desktop cannot change child ownership")
        if getattr(child, "_desktop_owner", None) is not self or self._api is not getattr(child, "_api", None):
            _fail(ERROR_DESKTOP_FAILED, "private desktop cannot bind a child that does not retain it")
        self._child = child
        self.state = "BOUND"

    def settle_owned(self) -> None:
        """Release CloseDesktop then CloseWindowStation, in that order, once.

        Any unconfirmed release fences both entries UNKNOWN: the registry
        keeps the real handles, no later birth/retirement may proceed, and no
        closer is ever re-issued for an UNKNOWN result.  The borrowed previous
        station handle is not part of this object's ownership and is never
        closed here or anywhere else.
        """
        from ._windows_owned_resources import registry_for
        if self.state == "SETTLED":
            return
        if self.state == "FENCED":
            raise self._fence_error
        if self.state not in {"PINNED", "BOUND"}:
            _fail(ERROR_DESKTOP_FAILED, "private desktop is not in a settleable state")
        registry = registry_for(self._api)
        entries = (self._desktop_entry, self._station_entry)
        for index, entry in enumerate(entries):
            if entry.state == "RELEASED":
                continue
            try:
                entry.release_owned(registry.owner)
            except BaseException as error:
                # A parent station must remain held if closing its desktop was
                # not confirmed.  Fence the still-owned parent without issuing
                # another closer; released entries remain released.
                for pending in entries[index + 1:]:
                    if pending.state not in {"RELEASED", "UNKNOWN"}:
                        pending.state, pending.error = "UNKNOWN", error
                self._fence_error = error
                self.state = "FENCED"
                raise
        self.state = "SETTLED"


class BrokerPrivateSession0Desktop:
    """Client-side view of a broker-owned private station/desktop pair.

    The station/desktop HANDLEs are owned by the companion broker process
    through the same NativeOwnedRegistry rules as the in-process variant;
    nothing here can close or duplicate them. Only the pinned lpDesktop text
    lives in this process (a ctypes buffer for STARTUPINFOEXW), and release is
    a single authenticated broker operation. An unconfirmed or effect-unknown
    settle fences this object: no closer is re-issued and no later launch may
    reuse the descriptor.

    The two release outcomes stay apart: SETTLED with
    ORIGINAL_CHILD_EXIT_ON_ORIGINAL_HANDLE only when the broker proved the
    bound child's exit on its own original handle, and CLOSED_NO_CHILD with
    NO_CHILD_EVER_BOUND when no child was ever bound.  The second is a
    zero-effect cleanup, never an exit proof, and the broker picks it from its
    own record state rather than from any boolean on the wire.
    """
    _FIXED = frozenset({"_seal", "_client", "_api", "_descriptor", "_buffer",
                        "_binding", "_lp_desktop"})

    def __setattr__(self, name, value):
        if name in self._FIXED and hasattr(self, name):
            raise AttributeError("broker desktop binding is immutable")
        object.__setattr__(self, name, value)

    def __init__(self, *, seal, client, api, descriptor, buffer, binding):
        if seal is not _BROKER_DESKTOP_SEAL:
            _fail(ERROR_DESKTOP_FAILED, "broker desktop requires its private constructor seal")
        self._seal = seal
        self._client, self._api = client, api
        self._descriptor, self._buffer, self._binding = descriptor, buffer, binding
        self._lp_desktop = descriptor["lp_desktop"]
        self.state = "PINNED"
        self._child = None
        self._child_exit_confirmed = False
        self._fence_error = None
        self._release_proof = None

    @property
    def lp_desktop(self) -> str:
        return self._lp_desktop

    @property
    def api(self):
        return self._api

    @property
    def station_name(self) -> str:
        return self._descriptor["station_name"]

    @property
    def buffer(self):
        return self._buffer

    def descriptor_id(self) -> str:
        """The broker-issued desktop id used for launch/settle binding."""
        return self._descriptor["desktop_id"]

    @property
    def child_bound(self) -> bool:
        return self._child is not None

    def native_entries(self) -> tuple:
        """No client-side kernel entries exist for a broker-owned desktop.

        The real station/desktop NativeOwnedRegistry entries live in the
        broker process and are enforced there by the desktop.settle state
        machine.  The launch cleanup sweep in this process therefore has
        nothing of this object to skip (there is nothing to release either);
        returning an empty tuple is the truthful answer, and any code that
        tried to close a stand-in handle here would be inventing one.
        """
        return ()

    def apply_lp_desktop(self, startup) -> None:
        """Write the pinned client-side buffer address into STARTUPINFOEXW."""
        if self.state != "PINNED" or self._child is not None:
            _fail(ERROR_DESKTOP_FAILED,
                  "lpDesktop may only be pinned once from the ready broker desktop")
        startup.StartupInfo.lpDesktop = self._api.C.addressof(self._buffer)

    def bind_child(self, child) -> None:
        if self.state != "PINNED" or self._child is not None:
            _fail(ERROR_DESKTOP_FAILED, "broker desktop cannot change child ownership")
        if getattr(child, "_desktop_owner", None) is not self:
            _fail(ERROR_DESKTOP_FAILED, "broker desktop cannot bind a child that does not retain it")
        self._child = child
        self.state = "BOUND"

    def confirm_child_exit(self, child) -> None:
        """The bound child's locally confirmed exit, attested for settle.

        This is only the client-side half of the lifecycle contract: the
        broker independently proves the same child exit on its own original
        process handle before releasing any desktop handle.  Attesting here
        cannot release anything by itself.
        """
        if self._child is not child:
            _fail(ERROR_DESKTOP_FAILED, "only the bound child may attest the desktop child exit")
        if self.state != "BOUND":
            _fail(ERROR_DESKTOP_FAILED, "child-exit attestation requires the bound desktop state")
        self._child_exit_confirmed = True

    def record_broker_launch_effect(self, *, application_path: str,
                                    command_line_sha256: str, command_line: str,
                                    environment: list[str], creation_flags: int,
                                    stdio_handles: list[int], token_handle: int,
                                    working_directory: str) -> None:
        """Persist the exact desktop.launch_create effect this birth will run.

        The broker only dispatches a mutation named in its admission ledger;
        this row carries the identical resource digest the broker recomputes
        from the wire request (desktop id, application path, command line
        digest, working directory and the stdio count).  The handle integers
        name objects in this process only: the broker resolves each one in the
        handle table of the process it authenticated, so the digest binds how
        many of them must resolve, never which ones.  Any drifted image, argv,
        working directory or handle count is refused before dispatch.
        """
        from ._windows_t037_privileged_broker import effect_resource_sha
        launch_resource = effect_resource_sha("desktop.launch_create", {
            "desktop_id": self._descriptor["desktop_id"],
            "application_path": application_path,
            "command_line": command_line, "command_line_sha256": command_line_sha256,
            "environment": list(environment), "creation_flags": int(creation_flags),
            "working_directory": working_directory,
            "stdio_handles": [int(value) for value in stdio_handles],
            "token_handle": int(token_handle)})
        self._client.record_launch_authority(
            self._descriptor["birth_binding_sha256"],
            effects=({"op": "desktop.launch_create", "resource_sha256": launch_resource},))

    def settle_owned(self) -> None:
        """One authenticated broker release; ambiguity fences permanently."""
        if self.state in {"SETTLED", "CLOSED_NO_CHILD"}:
            return
        if self.state == "FENCED":
            raise self._fence_error
        if self.state not in {"PINNED", "BOUND"}:
            _fail(ERROR_DESKTOP_FAILED, "broker desktop is not in a settleable state")
        if self._child is not None and not self._child_exit_confirmed:
            _fail(ERROR_DESKTOP_FAILED,
                  "broker desktop settle requires the bound child's confirmed exit attestation")
        # The wire boolean only states what this side locally confirmed; it is
        # never the release justification.  With a bound child the broker must
        # prove the exit on its own original handle and answers SETTLED; with
        # no child ever bound there is nothing to prove and the broker answers
        # CLOSED_NO_CHILD.  The two outcomes are checked separately here so an
        # OPEN cleanup can never be recorded as a proven child exit.
        expected = "SETTLED" if self._child is not None else "CLOSED_NO_CHILD"
        proof = ("ORIGINAL_CHILD_EXIT_ON_ORIGINAL_HANDLE" if self._child is not None
                 else "NO_CHILD_EVER_BOUND")
        try:
            # The release owns its own authenticated session, exactly like
            # desktop.create: it is never dispatched over a session another
            # admitted operation established, and the single-instance pipe is
            # not parked between birth steps.  An unresolved open or close
            # fences this object, so no settle is ever re-issued.
            with self._client.session_scope(self._binding["admission_id"]):
                result = self._client.call(
                    "desktop.settle", {"desktop_id": self._descriptor["desktop_id"],
                                       "child_exit_attested": self._child_exit_confirmed},
                    phase=self._binding["phase"], plan_sha256=self._binding["plan_sha256"],
                    admission_id=self._binding["admission_id"])
        except BaseException as error:
            self._fence_error = error
            self.state = "FENCED"
            raise
        if (not isinstance(result, dict) or result.get("state") != expected
                or result.get("exit_proof") != proof):
            error = PrivateDesktopError(
                ERROR_DESKTOP_FAILED,
                "the broker desktop settle response did not confirm both releases"
                " as " + expected,
                safe_retry=False, stage="execution")
            self._fence_error = error
            self.state = "FENCED"
            raise error
        self._release_proof = proof
        self.state = expected


_BROKER_DESKTOP_SEAL = object()


def create_private_session0_desktop_via_broker(client, api, *,
                                               birth_admission_sha256: str) -> BrokerPrivateSession0Desktop:
    """Create the private station/desktop inside the companion broker process.

    The returned object pins the exact station/desktop text on this side for
    STARTUPINFOEXW; every kernel handle stays broker-owned and release goes
    through the single desktop.settle broker operation.  These calls only note
    the birth-derived binding on the wire: the broker executes a desktop
    operation only against a persisted launch authority it reads back itself,
    and refuses fail closed until one is wired.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", birth_admission_sha256 or ""):
        _fail(ERROR_DESKTOP_FAILED, "broker desktop creation requires a bounded birth digest")
    from ._windows_t037_privileged_broker import (effect_resource_sha,
                                                  validate_launch_birth_admission)
    # The profile digest repeats for every child of a profile: it binds no
    # operation and is not single-use, so it cannot stand in for a birth
    # admission here either.
    validate_launch_birth_admission(birth_admission_sha256,
                                    profile_sha256=client.profile.sha256)
    create_resource = effect_resource_sha("desktop.create",
                                          {"birth_binding_sha256": birth_admission_sha256})
    # The step owns its authenticated IPC lifecycle: the broker serves one
    # instance whose pipe carries one connection, so this route opens the
    # session it needs here instead of assuming some earlier operation's
    # session is still live, and closes it before returning.  The admission
    # note and the dispatch must sit inside one session, because close()
    # drops the note; a foreign or unbound live session is refused before any
    # request leaves, and an unresolved close leaves the client fenced.
    session_owner = client.launch_admission_id(birth_admission_sha256)
    with client.session_scope(session_owner):
        client.record_launch_authority(
            birth_admission_sha256,
            effects=({"op": "desktop.create", "resource_sha256": create_resource},))
        descriptor = client.desktop_create(birth_admission_sha256=birth_admission_sha256)
        station_name, lp_desktop = descriptor["station_name"], descriptor["lp_desktop"]
        if (not isinstance(station_name, str) or not _STATION_NAME.fullmatch(station_name)
                or lp_desktop != station_name + "\\" + DESKTOP_NAME
                or len(lp_desktop) > _MAX_LP_DESKTOP):
            # The broker answered, so its station/desktop creation may already be a
            # committed effect this side cannot name.  That is an execution-stage,
            # never-safely-retryable fault carrying the desktop id the broker
            # actually issued, so the caller fences the birth instead of treating
            # the birth as "no effect".  Nothing here re-issues desktop.create or
            # tries to release the broker's objects on its own.
            raise PrivateDesktopError(
                ERROR_DESKTOP_FAILED,
                "broker desktop descriptor differs from the pinned station/desktop naming",
                safe_retry=False, stage="execution",
                details={"birth_binding_sha256": birth_admission_sha256,
                         "broker_desktop_id": (descriptor.get("desktop_id")
                                               if isinstance(descriptor, dict) else None)})
        descriptor["birth_binding_sha256"] = birth_admission_sha256
        # The settle binding is noted for this desktop id right away: a launch
        # that fails before any child exists must still be able to release the
        # broker-owned pair through the same authenticated birth admission.
        settle_resource = effect_resource_sha("desktop.settle", {
            "desktop_id": descriptor["desktop_id"], "child_exit_attested": True})
        client.record_launch_authority(
            birth_admission_sha256,
            effects=({"op": "desktop.settle", "resource_sha256": settle_resource},))
    buffer = api.C.create_unicode_buffer(lp_desktop)
    binding = {"phase": "LAUNCH", "plan_sha256": client.profile.sha256,
               "admission_id": session_owner}
    return BrokerPrivateSession0Desktop(seal=_BROKER_DESKTOP_SEAL, client=client, api=api,
                                        descriptor=descriptor, buffer=buffer, binding=binding)


def _fence_process_switch(error: ExecutionContractError) -> None:
    """Latch the process-wide fence after an unclassified window-station switch."""
    global _SWITCH_FENCE
    if _SWITCH_FENCE is None:
        _SWITCH_FENCE = error


def _fence_entries(entries, error: ExecutionContractError) -> None:
    for entry in entries:
        if entry is not None and entry.state != "UNKNOWN":
            entry.state, entry.error = "UNKNOWN", error


def _claim_station_name() -> str:
    """One never-reused private station name, claimed for the process lifetime.

    Even with CWF_CREATE_ONLY refusing an existing object, a name this process
    already used may never be re-requested.
    """
    station_name = "cmcp0-" + uuid.uuid4().hex[:12]
    if not _STATION_NAME.fullmatch(station_name):
        _fail(ERROR_DESKTOP_FAILED, "generated private window-station name is malformed")
    if station_name in _CLAIMED_STATION_NAMES:
        _fail(ERROR_DESKTOP_FAILED, "private window-station name was already claimed in this process")
    _CLAIMED_STATION_NAMES.add(station_name)
    return station_name


def _require_newly_created(entry, kind: str, taken_values: set[int],
                           created_last_error: int | None) -> None:
    """Refuse any object that is not the freshly created private one.

    A duplicated handle value means the code can no longer tell which object a
    closer would release, so the entry is fenced instead of closed.
    """
    value = entry.value
    if value in taken_values or value is None:
        error = PrivateDesktopError(ERROR_DESKTOP_FAILED,
            f"created private {kind} handle value is not a distinct new object",
            safe_retry=False, stage="pre_dispatch", details={"handle": value})
        entry.state, entry.error = "UNKNOWN", error
        _fence_process_switch(error)
        raise error
    if created_last_error == ERROR_ALREADY_EXISTS:
        # The name already existed: this handle refers to a pre-existing object
        # and must never be switched into or keep an owned lifecycle.  The
        # registry still holds it, so the normal closer releases this process's
        # own handle exactly once.
        _fail(ERROR_DESKTOP_FAILED, f"private {kind} name already existed and was refused",
              winerror=ERROR_ALREADY_EXISTS, handle=value)


def _require_station_security(api, station, expected_address, expected_size) -> None:
    """Read and compare the station's actual owner, group and protected DACL.

    Windows may map a GENERIC_ALL ACE to its object-specific equivalent when
    attaching a descriptor.  Both encodings grant the same documented station
    rights; no other mask, ACE, owner, group, or descriptor flag is accepted.
    """
    from ._windows_t037_native import canonical_security_descriptor
    C, W = api.C, api.W
    security_information = W.DWORD(0x1 | 0x2 | 0x4)
    needed = W.DWORD(0)
    if api.u.GetUserObjectSecurity(station, C.byref(security_information), None, 0,
                                   C.byref(needed)):
        _fail(ERROR_DESKTOP_FAILED, "station security size probe unexpectedly succeeded")
    if not 0 < int(needed.value or 0) <= 1 << 20:
        _fail(ERROR_DESKTOP_FAILED, "station security size probe was ambiguous")
    raw = C.create_string_buffer(int(needed.value))
    returned = W.DWORD(0)
    security_information = W.DWORD(0x1 | 0x2 | 0x4)
    if not api.u.GetUserObjectSecurity(station, C.byref(security_information), raw,
                                       C.sizeof(raw), C.byref(returned)):
        _fail(ERROR_DESKTOP_FAILED, "station security readback failed", winerror=_last_error(C))
    if not 0 < int(returned.value or 0) <= C.sizeof(raw):
        _fail(ERROR_DESKTOP_FAILED, "station security readback length is ambiguous")
    try:
        actual = canonical_security_descriptor(raw.raw[:int(returned.value)])
        expected = canonical_security_descriptor(C.string_at(expected_address, expected_size))
        for value in (actual, expected):
            aces = value["dacl"]["aces"]
            for index, encoded in enumerate(aces):
                ace = bytearray.fromhex(encoded)
                if len(ace) >= 8 and struct.unpack_from("<I", ace, 4)[0] == WINSTA_NONINTERACTIVE_ACCESS:
                    struct.pack_into("<I", ace, 4, 0x10000000)  # GENERIC_ALL
                    aces[index] = ace.hex()
        if actual != expected:
            _fail(ERROR_DESKTOP_FAILED, "window-station security readback differs from its exact pinned DACL")
    except (TypeError, ValueError, IndexError, struct.error) as error:
        raise PrivateDesktopError(ERROR_DESKTOP_FAILED,
            "window-station security readback could not be decoded",
            safe_retry=False, stage="pre_dispatch") from error


def _acquire_private_desktop(api, registry, u, profile, sddl) -> PrivateSession0Desktop:
    """Locked station/desktop creation; the process switch is fully bounded."""
    from ._windows_owned_resources import own
    C, W = api.C, api.W
    k, a = api.k, api.a

    class SECURITY_ATTRIBUTES(C.Structure):
        _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", C.c_void_p),
                    ("bInheritHandle", W.BOOL)]

    station_name = _claim_station_name()
    lp_desktop = station_name + "\\" + DESKTOP_NAME
    if len(lp_desktop) > _MAX_LP_DESKTOP:
        _fail(ERROR_DESKTOP_FAILED, "private lpDesktop text exceeds its pinned bound")
    buffer = C.create_unicode_buffer(lp_desktop)

    sd = C.c_void_p()
    sd_length = W.DWORD()
    if not a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, C.byref(sd), C.byref(sd_length)):
        _fail(ERROR_DESKTOP_FAILED, "ConvertStringSecurityDescriptorToSecurityDescriptorW(private DACL) failed",
              winerror=_last_error(C))
    # Conversion returned an allocation even when its reported length is
    # ambiguous.  Register that original pointer before rejecting the length,
    # then release it once instead of dropping an untracked LocalAlloc block.
    sd_entry = own(api, sd, k.LocalFree, mode="LOCALFREE", label="private_desktop_sd")
    if not 0 < int(sd_length.value or 0) <= 1 << 20:
        sd_entry.release_owned(registry.owner)
        _fail(ERROR_DESKTOP_FAILED, "private DACL conversion reported no security descriptor length",
              winerror=_last_error(C))
    attributes = SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), sd.value, False)

    station_entry = desktop_entry = station_sd_entry = None
    previous = previous_value = None
    switched = False
    try:
        # The final desktop policy grants access to AppContainers.  Install a
        # SYSTEM-only station first so no other desktop creator can win the
        # interval between station creation and CreateDesktopW (which has no
        # documented create-only flag).  The final pinned DACL is installed
        # only after the desktop handle is owned.
        station_sd = C.c_void_p()
        station_sd_length = W.DWORD()
        if not a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                _INITIAL_STATION_SDDL, 1, C.byref(station_sd), C.byref(station_sd_length)):
            _fail(ERROR_DESKTOP_FAILED, "initial station DACL conversion failed", winerror=_last_error(C))
        station_sd_entry = own(api, station_sd, k.LocalFree, mode="LOCALFREE", label="private_station_sd")
        if not 0 < int(station_sd_length.value or 0) <= 1 << 20:
            _fail(ERROR_DESKTOP_FAILED, "initial station DACL length is ambiguous")
        station_attributes = SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), station_sd.value, False)
        previous = u.GetProcessWindowStation()
        previous_value = getattr(previous, "value", previous)
        if type(previous_value) is not int or previous_value <= 0 or previous_value == C.c_void_p(-1).value:
            _fail(ERROR_DESKTOP_FAILED, "GetProcessWindowStation returned no usable borrowed window station",
                  winerror=_last_error(C))
        # The returned HWINSTA is borrowed: it is never passed to own() and
        # never closed; only the exact value/object is pinned for the restore.
        station = u.CreateWindowStationW(station_name, CWF_CREATE_ONLY, WINSTA_NONINTERACTIVE_ACCESS,
                                         C.byref(station_attributes))
        station_last_error = _last_error(C)
        if not getattr(station, "value", station):
            _fail(ERROR_DESKTOP_FAILED, "CreateWindowStationW(create-only) failed",
                  winerror=station_last_error)
        station_entry = own(api, station, u.CloseWindowStation, mode="BOOL", label="private_window_station")
        # CWF_CREATE_ONLY itself proves that a successful call did not open an
        # existing station. GetLastError is unspecified after success and may
        # still contain ERROR_ALREADY_EXISTS from an earlier call.
        _require_newly_created(station_entry, "window station", {previous_value}, None)
        _require_station_security(api, station, station_sd.value, int(station_sd_length.value))
        station_sd_entry.release_owned(registry.owner)
        station_sd_entry = None
        try:
            try:
                switched = bool(u.SetProcessWindowStation(station))
            except BaseException as error:
                # A documented FALSE return means no switch happened.  A call
                # that raises leaves this process-global switch unclassified, so
                # every still-held handle is fenced and never retried.
                fence_error = PrivateDesktopError(ERROR_DESKTOP_RESTORE_UNKNOWN,
                    "SetProcessWindowStation(private station) result is unknown; held handles are fenced",
                    safe_retry=False, stage="pre_dispatch")
                _fence_entries((desktop_entry, station_entry), fence_error)
                _fence_process_switch(fence_error)
                raise fence_error from error
            if not switched:
                _fail(ERROR_DESKTOP_FAILED, "SetProcessWindowStation(private station) failed",
                      winerror=_last_error(C))
            reset_last_error = getattr(C, "set_last_error", None)
            if callable(reset_last_error):
                reset_last_error(0)
            desktop = u.CreateDesktopW(DESKTOP_NAME, None, None, 0, DESKTOP_ALL_ACCESS, C.byref(attributes))
            desktop_last_error = _last_error(C)
            desktop_entry = own(api, desktop, u.CloseDesktop, mode="BOOL", label="private_desktop")
            _require_newly_created(desktop_entry, "desktop",
                                   {previous_value, station_entry.value}, desktop_last_error)
            dacl_information = W.DWORD(0x4)  # DACL_SECURITY_INFORMATION
            if not u.SetUserObjectSecurity(station, C.byref(dacl_information), sd):
                _fail(ERROR_DESKTOP_FAILED, "final station DACL installation failed", winerror=_last_error(C))
            _require_station_security(api, station, sd.value, int(sd_length.value))
        finally:
            if switched:
                restored = False
                if getattr(previous, "value", previous) == previous_value:
                    try:
                        restored = bool(u.SetProcessWindowStation(previous))
                    except BaseException:
                        restored = False
                if not restored:
                    # The process may still be switched to the private station:
                    # nothing may close or retry these handles afterwards.
                    error = PrivateDesktopError(ERROR_DESKTOP_RESTORE_UNKNOWN,
                        "previous process window station could not be restored; "
                        "station/desktop handles are fenced",
                        safe_retry=False, stage="pre_dispatch",
                        details={"borrowed_previous": previous_value})
                    _fence_entries((desktop_entry, station_entry), error)
                    _fence_process_switch(error)
                    raise error
        # The process window station is confirmed back on its exact borrowed
        # object; the SDDL allocation is no longer needed.
        sd_entry.release_owned(registry.owner)
        return PrivateSession0Desktop(seal=_DESKTOP_SEAL, api=api, profile=profile,
            station_name=station_name, buffer=buffer, station_entry=station_entry,
            desktop_entry=desktop_entry, sd_entry=sd_entry,
            previous_station=previous, previous_value=previous_value)
    except BaseException:
        if any(entry is not None and entry.state == "UNKNOWN"
               for entry in (desktop_entry, station_entry)):
            raise  # Restore-unknown fence: original handles stay owned and fenced.
        failures = []
        cleanup_entries = (desktop_entry, station_entry, station_sd_entry)
        for index, entry in enumerate(cleanup_entries):
            if entry is None:
                continue
            try:
                entry.release_owned(registry.owner)
            except BaseException as release_error:
                if entry.state != "UNKNOWN":
                    entry.state, entry.error = "UNKNOWN", release_error
                failures.append(release_error)
                for pending in cleanup_entries[index + 1:]:
                    if pending is not None and pending.state not in {"RELEASED", "UNKNOWN"}:
                        pending.state, pending.error = "UNKNOWN", release_error
                break
        if failures:
            if sd_entry.state != "UNKNOWN":
                sd_entry.state, sd_entry.error = "UNKNOWN", failures[0]
        elif sd_entry.state == "ACQUIRED":
            try:
                sd_entry.release_owned(registry.owner)
            except BaseException as release_error:
                if sd_entry.state != "UNKNOWN":
                    sd_entry.state, sd_entry.error = "UNKNOWN", release_error
        raise


def create_private_session0_desktop(api, profile) -> PrivateSession0Desktop:
    """Create the private station/desktop and restore the previous station.

    Ordering is fixed and every branch fails closed: convert the pinned SDDL,
    read the process's borrowed window-station handle, create the named private
    station, switch to it, create the desktop by short name inside it, and
    only then switch back with the exact pinned handle.  The previous station
    is restored on every path after a confirmed switch; an unconfirmed restore
    fences the still-held handles and blocks every later switch in this
    process.  The borrowed handle is never owned or closed.
    """
    from ._windows_t037 import WindowsT037Profile, WindowsT037ProfileV2  # late-bound: no import cycle
    from ._windows_owned_resources import registry_for
    if type(profile) not in (WindowsT037Profile, WindowsT037ProfileV2):
        _fail(ERROR_DESKTOP_FAILED, "private desktop requires an original T037 profile")
    sddl = pinned_desktop_sddl(profile.appcontainer_sid)
    C, W = api.C, api.W
    u, k, a = getattr(api, "u", None), api.k, api.a
    if u is None:
        _fail(ERROR_DESKTOP_FAILED, "native launch api is missing its bound user32 leaf")
    for name in ("GetProcessWindowStation", "CreateWindowStationW", "SetProcessWindowStation",
                 "CreateDesktopW", "CloseWindowStation", "CloseDesktop"):
        if not callable(getattr(u, name, None)):
            _fail(ERROR_DESKTOP_FAILED, f"bound user32 private-desktop export {name} is unavailable")
    if not callable(getattr(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", None)):
        _fail(ERROR_DESKTOP_FAILED, "bound advapi32 SDDL converter is unavailable")
    if not callable(getattr(k, "LocalFree", None)):
        _fail(ERROR_DESKTOP_FAILED, "bound kernel32 LocalFree is unavailable")
    registry = registry_for(api)
    with _STATION_SWITCH_LOCK:
        if _SWITCH_FENCE is not None:
            raise _SWITCH_FENCE
        return _acquire_private_desktop(api, registry, u, profile, sddl)


def pinned_lp_desktop_drift(api, child, desktop) -> str | None:
    """First reason the pinned lpDesktop/CreateProcess storage is untrusted, else None.

    Checks the owner bindings, the STARTUPINFOEXW field, the pointer actually
    passed as CreateProcessAsUserW lpStartupInfo, and the pinned buffer text.
    """
    C = api.C
    if type(desktop) is BrokerPrivateSession0Desktop:
        from ._windows_t037_privileged_broker import canonical_sha as _canonical_sha
        if (desktop._seal is not _BROKER_DESKTOP_SEAL or desktop._api is not api
                or getattr(child, "_desktop_owner", None) is not desktop
                or desktop._child is not child or desktop.state not in {"BOUND", "SETTLED"}):
            return "retained native child lost its exact broker desktop owner"
        if (_canonical_sha({"station": desktop.station_name, "desktop": desktop.lp_desktop})
                != desktop._descriptor["lp_desktop_sha256"]):
            return "broker desktop descriptor no longer matches its pinned digest"
    elif (type(desktop) is not PrivateSession0Desktop or desktop._seal is not _DESKTOP_SEAL
            or desktop._api is not api or getattr(child, "_desktop_owner", None) is not desktop
            or desktop._child is not child or desktop.state not in {"BOUND", "SETTLED"}):
        return "retained native child lost its exact private desktop owner"
    storage, create_arguments = getattr(child, "_call_storage", None), getattr(child, "_create_arguments", None)
    if storage is None or len(storage) < 10 or storage[9] is not desktop:
        return "original CreateProcess call storage lacks its pinned desktop owner slot"
    if create_arguments is None or len(create_arguments) < 11:
        return "original CreateProcess call storage is incomplete"
    startup = storage[1]
    try:
        startup_pointer = int(C.cast(create_arguments[9], C.c_void_p).value or 0)
    except Exception:
        return "CreateProcessAsUserW lpStartupInfo pointer cannot be read from the original storage"
    if startup_pointer != C.addressof(startup):
        return "CreateProcessAsUserW lpStartupInfo no longer addresses the pinned STARTUPINFOEXW storage"
    inner = startup.StartupInfo
    try:
        offset = type(startup).StartupInfo.offset + type(inner).lpDesktop.offset
        stored = int(C.c_void_p.from_buffer_copy(startup, offset).value or 0)
    except Exception:
        return "STARTUPINFOEX lpDesktop field could not be read from the original storage"
    buffer_address = C.addressof(desktop.buffer)
    if stored != buffer_address or inner.lpDesktop != desktop.lp_desktop:
        return "STARTUPINFOEX lpDesktop no longer points at the pinned desktop text"
    try:
        text_at_buffer = C.wstring_at(buffer_address, len(desktop.lp_desktop))
    except Exception:
        return "pinned desktop buffer is not readable as the pinned station/desktop text"
    if (len(desktop.lp_desktop) > _MAX_LP_DESKTOP
            or desktop.lp_desktop != desktop.station_name + "\\" + DESKTOP_NAME
            or text_at_buffer != desktop.lp_desktop
            or len(desktop.buffer) != len(desktop.lp_desktop) + 1):
        return "pinned desktop buffer differs from the private station/desktop names"
    return None


def require_pinned_lp_desktop(api, child, desktop=None) -> str:
    """Seal the pinned lpDesktop storage inside a retained native child.

    The STARTUPINFOEX field, the lpStartupInfo pointer handed to
    CreateProcessAsUserW, the pinned buffer contents, and the owner/child
    bindings must all still agree with the private desktop object; otherwise
    the original CreateProcess storage cannot be trusted and this fails closed.
    Returns the pinned 'station\\desktop' text on success.
    """
    if desktop is None:
        desktop = getattr(child, "_desktop_owner", None)
    reason = pinned_lp_desktop_drift(api, child, desktop)
    if reason is not None:
        raise PrivateDesktopError(ERROR_LP_DESKTOP_STORAGE, reason,
                                  safe_retry=False, stage="pre_dispatch")
    return desktop.lp_desktop

