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
* CreateWindowStationW and CreateDesktopW succeed by adopting an object whose
  name already exists, so any existing-name signal is refused rather than
  adopted.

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

# Object-specific access masks: STANDARD_RIGHTS_REQUIRED | SYNCHRONIZE | bits.
WINSTA_ALL_ACCESS = 0x001F03FF
DESKTOP_ALL_ACCESS = 0x001F01FF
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
_SDDL_SHAPE = re.compile(r"O:SYG:SYD:P(?:\(A;;GA;;;[A-Z0-9-]+\)){5}")
_APPCONTAINER_SID = re.compile(r"^S-1-15-2-\d{1,10}(-\d{1,10})*$")
_STATION_NAME = re.compile(r"^cmcp0-[0-9a-f]{12}$")
DESKTOP_NAME = "cmcpmain"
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
        failures = []
        for entry in (self._desktop_entry, self._station_entry):
            if entry.state == "RELEASED":
                continue
            try:
                entry.release_owned(registry.owner)
            except BaseException as error:
                failures.append((entry, error))
        if failures:
            error = failures[0][1]
            for entry, cause in failures:
                if entry.state != "UNKNOWN":
                    entry.state, entry.error = "UNKNOWN", cause
            self._fence_error = error
            self.state = "FENCED"
            raise error
        self.state = "SETTLED"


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

    CreateWindowStationW returns the existing object when a name is already
    taken, so a name this process already used may never be re-requested.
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
    if not 0 < int(sd_length.value or 0):
        _fail(ERROR_DESKTOP_FAILED, "private DACL conversion reported no security descriptor length",
              winerror=_last_error(C))
    sd_entry = own(api, sd, k.LocalFree, mode="LOCALFREE", label="private_desktop_sd")
    attributes = SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), sd.value, False)

    station_entry = desktop_entry = None
    previous = previous_value = None
    switched = False
    try:
        previous = u.GetProcessWindowStation()
        previous_value = getattr(previous, "value", previous)
        if type(previous_value) is not int or previous_value <= 0 or previous_value == C.c_void_p(-1).value:
            _fail(ERROR_DESKTOP_FAILED, "GetProcessWindowStation returned no usable borrowed window station",
                  winerror=_last_error(C))
        # The returned HWINSTA is borrowed: it is never passed to own() and
        # never closed; only the exact value/object is pinned for the restore.
        station = u.CreateWindowStationW(station_name, 0, WINSTA_ALL_ACCESS, C.byref(attributes))
        station_last_error = _last_error(C)
        station_entry = own(api, station, u.CloseWindowStation, mode="BOOL", label="private_window_station")
        _require_newly_created(station_entry, "window station", {previous_value}, station_last_error)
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
            desktop = u.CreateDesktopW(DESKTOP_NAME, None, None, 0, DESKTOP_ALL_ACCESS, C.byref(attributes))
            desktop_last_error = _last_error(C)
            desktop_entry = own(api, desktop, u.CloseDesktop, mode="BOOL", label="private_desktop")
            _require_newly_created(desktop_entry, "desktop",
                                   {previous_value, station_entry.value}, desktop_last_error)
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
        for entry in (desktop_entry, station_entry):
            if entry is None:
                continue
            try:
                entry.release_owned(registry.owner)
            except BaseException as release_error:
                if entry.state != "UNKNOWN":
                    entry.state, entry.error = "UNKNOWN", release_error
                failures.append(release_error)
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
    if (type(desktop) is not PrivateSession0Desktop or desktop._seal is not _DESKTOP_SEAL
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

