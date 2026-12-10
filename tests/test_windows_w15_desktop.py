"""W15 private Session-0 window station/desktop lifecycle, SOFTWARE ONLY.

Every user32/advapi32 leaf below is a local software fake on a non-Windows
host. Nothing here touches a real SDK, window station, desktop, process,
remote host, license, or COMSOL installation.

The fake models the documented winuser semantics rather than any earlier
implementation: CreateDesktopW takes six arguments with two reserved NULL
pointers, the desktop is created in the process's *current* window station,
GetProcessWindowStation returns a borrowed handle that must never reach
CloseWindowStation, and a name that already exists is adopted by the create
calls unless CreateWindowStationW uses CWF_CREATE_ONLY, in which case an
existing station name returns NULL without opening that foreign object.
"""
from __future__ import annotations

import ctypes as C
import re
import struct
import threading
import time
from types import SimpleNamespace as NS

import pytest

from comsol_mcp import _windows_t037 as win
from comsol_mcp import _windows_t037_desktop as desk
from comsol_mcp._windows_t037_desktop import (
    DESKTOP_ALL_ACCESS, DESKTOP_CREATEWINDOW, DESKTOP_NAME,
    ERROR_ALREADY_EXISTS, ERROR_DESKTOP_RESTORE_UNKNOWN, ERROR_LP_DESKTOP_STORAGE,
    PrivateDesktopError, WINSTA_ALL_ACCESS, WINSTA_NONINTERACTIVE_ACCESS, create_private_session0_desktop,
    pinned_desktop_sddl, require_pinned_lp_desktop)
from comsol_mcp._windows_owned_resources import NativeResourceError, registry_for
from comsol_mcp._windows_t037_primary import LOW_SID
from tests.test_windows_suspended_ownership import _launch_api

PREVIOUS, FIRST_STATION, FIRST_DESKTOP = 400, 401, 402
OWNED_LABELS = {"private_window_station", "private_desktop", "private_desktop_sd", "private_station_sd"}


@pytest.fixture(autouse=True)
def isolated_process_switch_state(monkeypatch):
    """One process-global lock/fence/name set must not leak between tests."""
    monkeypatch.setattr(desk, "_SWITCH_FENCE", None)
    monkeypatch.setattr(desk, "_CLAIMED_STATION_NAMES", set())


class DesktopSdk:
    """Software-only user32 station/desktop surface modelling the real ABI."""

    def __init__(self, events, *, switch_fail=False, switch_raises=False,
                 restore_fail=False, station_null=False, desktop_null=False,
                 station_exists=False, converter_fail=False, sd_length=68,
                 close_station_fail=False, close_desktop_fail=False, overlap_delay=0.0):
        self.events = events
        self.switch_fail = switch_fail
        self.switch_raises = switch_raises
        self.restore_fail = restore_fail
        self.station_null = station_null
        self.desktop_null = desktop_null
        self.station_exists = station_exists
        self.converter_fail = converter_fail
        self.sd_length = sd_length
        self.close_station_fail = close_station_fail
        self.close_desktop_fail = close_desktop_fail
        self.overlap_delay = overlap_delay
        self.process_station = PREVIOUS          # documented process-global state
        self.stations = {}                       # name -> owned HWINSTA value
        self.desktops = set()                     # desktop names inside the current station
        self.next_station, self.next_desktop = FIRST_STATION, FIRST_DESKTOP
        self.descriptors = {}
        self.station_security = {}
        self.last_error = 0
        self.closed_values = []
        self.violations = []
        self.captured: dict = {}

    # --- advapi32 -----------------------------------------------------------
    def convert(self, sddl, revision, out, length):
        self.events.append(("convert-sddl", sddl, revision))
        if self.converter_fail:
            return 0
        # Actual self-relative OWNER/GROUP/DACL bytes, not a made-up pointer:
        # the production readback parser must see the same structure as Win32.
        def fixture_sid_bytes(value):
            parts = value.split("-")
            assert parts[:2] == ["S", "1"]
            authorities = [int(part) for part in parts[3:]]
            return (bytes((1, len(authorities))) + int(parts[2]).to_bytes(6, "big")
                    + b"".join(struct.pack("<I", part) for part in authorities))

        system = fixture_sid_bytes("S-1-5-18")
        aliases = {"SY": "S-1-5-18", "BA": "S-1-5-32-544"}
        principals = re.findall(r"\(A;;GA;;;([A-Z0-9-]+)\)", sddl)
        aces = b"".join(struct.pack("<BBHI", 0, 0, 8 + len(sid), 0x10000000) + sid
                        for sid in (fixture_sid_bytes(aliases.get(p, p)) for p in principals))
        acl = struct.pack("<BBHHH", 2, 0, 8 + len(aces), len(principals), 0) + aces
        descriptor = (struct.pack("<BBHIIII", 1, 0, 0x9004, 20, 20 + len(system), 0,
                                  20 + 2 * len(system)) + system + system + acl)
        buffer = C.create_string_buffer(descriptor)
        address = C.addressof(buffer)
        self.descriptors[address] = (sddl, buffer, descriptor)
        C.cast(out, C.POINTER(C.c_void_p)).contents.value = address
        C.cast(length, C.POINTER(C.c_uint32)).contents.value = (
            len(descriptor) if self.sd_length == 68 else self.sd_length)
        return 1

    def _security_attributes(self, sa_pointer):
        class SECURITY_ATTRIBUTES(C.Structure):
            _fields_ = [("nLength", C.c_uint32), ("lpSecurityDescriptor", C.c_void_p),
                        ("bInheritHandle", C.c_int32)]
        if not sa_pointer:
            return None
        raw = C.create_string_buffer(C.sizeof(SECURITY_ATTRIBUTES))
        C.memmove(raw, sa_pointer, C.sizeof(SECURITY_ATTRIBUTES))
        sa = SECURITY_ATTRIBUTES.from_buffer_copy(raw)
        assert sa.nLength == C.sizeof(SECURITY_ATTRIBUTES)
        assert sa.lpSecurityDescriptor in self.descriptors
        assert sa.bInheritHandle == 0
        return sa

    # --- user32 window station ---------------------------------------------
    def get_process_window_station(self):
        self.events.append(("get-station", self.process_station))
        # The documented return is a borrowed handle: the caller may use it but
        # must never close it.
        return C.c_void_p(self.process_station)

    def create_window_station(self, name, flags, access, sa_pointer):
        sa = self._security_attributes(sa_pointer)
        assert flags in (0, 0x00000001) and access == WINSTA_NONINTERACTIVE_ACCESS
        if self.overlap_delay:
            time.sleep(self.overlap_delay)      # widens the race an unserialized build would hit
        self.events.append(("create-station", name, flags, access))
        self.captured["station_name"] = name
        self.last_error = 0
        if name in self.stations or self.station_exists:
            # Documented: CWF_CREATE_ONLY refuses an existing station instead
            # of returning a second handle to it.
            self.last_error = ERROR_ALREADY_EXISTS
            if flags & 0x00000001:
                return None
            existing = self.stations.get(name, FIRST_STATION)
            self.stations[name] = existing
            self.captured["collision_handle"] = existing
            return C.c_void_p(existing)
        if self.station_null:
            self.last_error = 5
            return None
        value = self.next_station
        self.next_station += 10        # a fresh HWINSTA per station, never a reused value
        self.stations[name] = value
        self.station_security[value] = self.descriptors[sa.lpSecurityDescriptor]
        self.captured["station_create_sddl"] = self.station_security[value][0]
        return C.c_void_p(value)

    def get_user_object_security(self, station, requested, target, capacity, needed):
        value = getattr(station, "value", station)
        assert C.cast(requested, C.POINTER(C.c_uint32)).contents.value == 7
        raw = self.station_security[value][2]
        C.cast(needed, C.POINTER(C.c_uint32)).contents.value = len(raw)
        self.events.append(("get-station-security", value, bool(target)))
        if not target or capacity < len(raw):
            self.last_error = 122
            return 0
        C.memmove(target, raw, len(raw))
        return 1

    def set_user_object_security(self, station, requested, descriptor):
        value = getattr(station, "value", station)
        address = getattr(descriptor, "value", descriptor)
        assert C.cast(requested, C.POINTER(C.c_uint32)).contents.value == 4
        self.station_security[value] = self.descriptors[address]
        self.captured["station_final_sddl"] = self.descriptors[address][0]
        self.events.append(("set-station-security", value))
        return 1

    def set_process_window_station(self, station):
        value = getattr(station, "value", station)
        self.events.append(("set-station", value))
        self.last_error = 0
        if self.switch_raises:
            raise RuntimeError("synthetic SetProcessWindowStation call failure")
        if value == PREVIOUS and self.restore_fail:
            return 0
        if value in self.stations.values() and self.switch_fail:
            return 0
        if value == PREVIOUS:
            self.process_station = value
            return 1
        if value in self.stations.values():
            if self.process_station != PREVIOUS:
                self.violations.append(("nested-private-station-switch", value, self.process_station))
            self.process_station = value
            return 1
        self.violations.append(("switch-to-unowned-station", value))
        return 1

    # --- user32 desktop: six documented arguments ---------------------------
    def create_desktop(self, name, device, devmode, flags, access, sa_pointer):
        assert device is None and devmode is None, "lpszDevice and pDevmode are reserved NULL"
        assert flags == 0
        assert access == DESKTOP_ALL_ACCESS and access & DESKTOP_CREATEWINDOW
        assert self._security_attributes(sa_pointer) is not None, "lpsa must carry the pinned DACL"
        self.events.append(("create-desktop", name, device, devmode, flags, access))
        self.last_error = 0
        if self.process_station not in self.stations.values():
            self.violations.append(("desktop-outside-private-station", self.process_station))
        if name in self.desktops:
            self.last_error = ERROR_ALREADY_EXISTS
            return C.c_void_p(FIRST_DESKTOP)
        if self.desktop_null:
            self.last_error = 5
            return None
        self.desktops.add(name)
        value = self.next_desktop
        self.next_desktop += 1
        return C.c_void_p(value)

    # --- object-specific closers -------------------------------------------
    def close_window_station(self, handle):
        value = getattr(handle, "value", handle)
        self.events.append(("close-window-station", value))
        self.closed_values.append(("CloseWindowStation", value))
        if value == PREVIOUS:
            self.violations.append(("closed-borrowed-station", value))
        return 0 if self.close_station_fail else 1

    def close_desktop(self, handle):
        value = getattr(handle, "value", handle)
        self.events.append(("close-desktop", value))
        self.closed_values.append(("CloseDesktop", value))
        return 0 if self.close_desktop_fail else 1

    def attach(self, api):
        api.u = NS(
            GetProcessWindowStation=self.get_process_window_station,
            CreateWindowStationW=self.create_window_station,
            SetProcessWindowStation=self.set_process_window_station,
            GetUserObjectSecurity=self.get_user_object_security,
            SetUserObjectSecurity=self.set_user_object_security,
            CreateDesktopW=self.create_desktop,
            CloseWindowStation=self.close_window_station,
            CloseDesktop=self.close_desktop)
        api.a.ConvertStringSecurityDescriptorToSecurityDescriptorW = self.convert
        return self

    # --- helpers ------------------------------------------------------------
    def kinds(self):
        return [event[0] if isinstance(event, tuple) else event for event in self.events]

    def close_of(self, value):
        return [call for call in self.closed_values if call[1] == value]

    def unresolved(self, api):
        return [entry for entry in registry_for(api).unresolved() if entry.label in OWNED_LABELS]


def _entries(api, label):
    return [entry for entry in registry_for(api).unresolved() if entry.label == label]


def _last_error_source(monkeypatch, sdk):
    monkeypatch.setattr(C, "get_last_error", lambda: sdk.last_error, raising=False)


def _software_resume(monkeypatch):
    """Same SOFTWARE_ONLY positive-consumer stand-in as the existing suites.

    The real Resume issuer remains unqualified and untouched; these two
    replacements only exist in test memory and mint no native authority.
    """
    def software_issue(process, bound_profile, child_binding, dacl):
        assert bound_profile is not None and child_binding is not None and dacl is not None
        return NS(capability="SOFTWARE_ONLY_NO_NATIVE_AUTHORITY")
    def software_resume(child, capability):
        assert getattr(capability, "capability", None) == "SOFTWARE_ONLY_NO_NATIVE_AUTHORITY"
        child.note_resume_attempt()
        child._resume_epoch += 1
        return 1
    monkeypatch.setattr("comsol_mcp._windows_t037_resume.issue_native_resume", software_issue)
    monkeypatch.setattr("comsol_mcp._windows_t037_resume.resume_native_child", software_resume)


def _launched_child(monkeypatch, profile, api):
    _software_resume(monkeypatch)
    return api.create_suspended_appcontainer_child(
        [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")


def test_pinned_sddl_is_exact_and_rejects_foreign_sids():
    appcontainer = ("S-1-15-2-109654503-3096750175-3052530248-143794095"
                    "-3196220920-1390928946")
    sddl = pinned_desktop_sddl(appcontainer)
    assert sddl == ("O:SYG:SYD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;S-1-15-2-1)"
                    "(A;;GA;;;" + LOW_SID + ")(A;;GA;;;" + appcontainer + ")")
    assert LOW_SID == "S-1-16-4096" and " " not in sddl and "LD" not in sddl
    assert sddl.count("(A;;GA;;;") == 5
    for bad in ("S-1-5-18", "S-1-15-2-1", "S-1-16-4096", "not-a-sid", None,
                "S-1-15-2-", "s-1-15-2-109654503", "S-1-15-2-109654503 "):
        with pytest.raises(PrivateDesktopError):
            pinned_desktop_sddl(bad)


def test_user32_binding_declares_the_documented_desktop_abi(monkeypatch):
    bound: dict = {}

    class RecordingDll:
        def __init__(self, name, **_kwargs):
            self.name = name

        def __getattr__(self, item):
            return bound.setdefault(item, NS(name=item, argtypes=None, restype=None))

    api = NS(C=NS(WinDLL=RecordingDll, c_void_p=C.c_void_p, POINTER=C.POINTER),
             W=NS(HANDLE=C.c_void_p, DWORD=C.c_uint32, BOOL=C.c_int32, LPCWSTR=C.c_wchar_p),
             a=NS(ConvertStringSecurityDescriptorToSecurityDescriptorW=NS()))
    desk.bind_user32_desktop_exports(api)
    assert api.u is not None and bound["GetProcessWindowStation"].argtypes == []
    assert bound["GetProcessWindowStation"].restype == C.c_void_p
    # CreateDesktopW: name, reserved device, reserved devmode, flags, access, lpsa.
    assert bound["CreateDesktopW"].argtypes == [C.c_wchar_p, C.c_wchar_p, C.c_void_p,
                                                C.c_uint32, C.c_uint32, C.c_void_p]
    assert bound["CreateDesktopW"].restype == C.c_void_p
    assert bound["SetProcessWindowStation"].argtypes == [C.c_void_p]
    assert bound["SetUserObjectSecurity"].argtypes == [C.c_void_p, C.POINTER(C.c_uint32), C.c_void_p]
    assert bound["SetUserObjectSecurity"].restype == C.c_int32
    assert bound["GetUserObjectSecurity"].argtypes == [C.c_void_p, C.POINTER(C.c_uint32),
                                                        C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]
    assert bound["GetUserObjectSecurity"].restype == C.c_int32
    assert bound["CloseWindowStation"].argtypes == [C.c_void_p]
    assert bound["CloseWindowStation"].restype == C.c_int32
    assert bound["CloseDesktop"].argtypes == [C.c_void_p] and bound["CloseDesktop"].restype == C.c_int32


def test_window_station_is_created_exclusively_by_documented_flag(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    create_private_session0_desktop(api, profile)
    station_calls = [event for event in events if event[0] == "create-station"]
    assert len(station_calls) == 1
    assert station_calls[0][2] == 0x00000001  # winuser.h CWF_CREATE_ONLY


def test_window_station_and_desktop_masks_only_request_documented_rights():
    # Window stations expose WINSTA_ALL_ACCESS=0x37f; desktops expose
    # object-specific rights through 0x1ff.  Both permit the standard
    # required rights (0xf0000), but neither supports SYNCHRONIZE (0x100000).
    assert WINSTA_ALL_ACCESS == 0x000F037F
    assert DESKTOP_ALL_ACCESS == 0x000F01FF


def test_session_zero_station_requests_only_noninteractive_generic_all(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    create_private_session0_desktop(api, profile)
    call = next(event for event in events if event[0] == "create-station")
    # Session 0 is noninteractive: its GENERIC_ALL excludes WINSTA_READSCREEN
    # and WINSTA_WRITEATTRIBUTES even though both are valid station rights.
    assert call[3] == 0x000F016F


@pytest.mark.parametrize("mapped_mask,accept", [(0x000F016F, True), (0x000F037F, False)])
def test_station_security_readback_maps_only_noninteractive_generic_all(monkeypatch, mapped_mask, accept):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    original = api.u.GetUserObjectSecurity

    def get_with_mapped_access(station, *args):
        value = getattr(station, "value", station)
        text, buffer, raw = sdk.station_security[value]
        mapped = bytearray(raw)
        acl_offset = struct.unpack_from("<I", mapped, 16)[0]
        count = struct.unpack_from("<H", mapped, acl_offset + 4)[0]
        cursor = acl_offset + 8
        for _ in range(count):
            size = struct.unpack_from("<H", mapped, cursor + 2)[0]
            if struct.unpack_from("<I", mapped, cursor + 4)[0] == 0x10000000:
                struct.pack_into("<I", mapped, cursor + 4, mapped_mask)
            cursor += size
        sdk.station_security[value] = (text, buffer, bytes(mapped))
        return original(station, *args)

    api.u.GetUserObjectSecurity = get_with_mapped_access
    if accept:
        assert create_private_session0_desktop(api, profile).state == "PINNED"
    else:
        with pytest.raises(PrivateDesktopError, match="security readback differs"):
            create_private_session0_desktop(api, profile)
        assert "create-desktop" not in sdk.kinds()


def test_station_does_not_admit_other_desktop_creators_until_desktop_is_owned(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    owner = create_private_session0_desktop(api, profile)
    station = sdk.captured["station_name"]
    assert sdk.captured["station_create_sddl"] == "O:SYG:SYD:P(A;;GA;;;SY)"
    assert sdk.captured["station_final_sddl"] == pinned_desktop_sddl(profile.appcontainer_sid)
    kinds = sdk.kinds()
    assert kinds.index("create-station") < kinds.index("create-desktop")
    assert kinds.index("create-desktop") < kinds.index("set-station-security")
    assert station == owner.station_name


@pytest.mark.parametrize("drift_at", ["initial", "final"])
def test_station_security_readback_refuses_acl_drift(monkeypatch, drift_at):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    if drift_at == "initial":
        original = api.u.GetUserObjectSecurity

        def get_with_unexpected_initial_dacl(station, *args):
            value = getattr(station, "value", station)
            wrong = next(item for item in sdk.descriptors.values()
                         if item[0] == pinned_desktop_sddl(profile.appcontainer_sid))
            sdk.station_security[value] = wrong
            return original(station, *args)

        api.u.GetUserObjectSecurity = get_with_unexpected_initial_dacl
    else:
        original = api.u.SetUserObjectSecurity

        def set_with_unexpected_final_dacl(station, *args):
            value = getattr(station, "value", station)
            initial = sdk.station_security[value]
            result = original(station, *args)
            sdk.station_security[value] = initial
            return result

        api.u.SetUserObjectSecurity = set_with_unexpected_final_dacl
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.safe_retry is False
    assert "security readback differs" in str(caught.value)
    assert sdk.process_station == PREVIOUS and not sdk.close_of(PREVIOUS)
    if drift_at == "initial":
        assert "create-desktop" not in sdk.kinds()
    else:
        assert sdk.kinds().count("set-station-security") == 1


def test_acquisition_cleanup_keeps_station_if_desktop_close_is_unknown(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, close_desktop_fail=True).attach(api)
    api.u.SetUserObjectSecurity = lambda *_args: 0
    with pytest.raises(PrivateDesktopError):
        create_private_session0_desktop(api, profile)
    assert sdk.closed_values == [("CloseDesktop", FIRST_DESKTOP)]
    assert not sdk.close_of(FIRST_STATION)
    unresolved = {entry.label: entry.state for entry in sdk.unresolved(api)}
    assert unresolved["private_desktop"] == "UNKNOWN"
    assert unresolved["private_window_station"] == "UNKNOWN"
    assert sdk.process_station == PREVIOUS


def test_converted_descriptor_with_ambiguous_length_is_released_once(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, sd_length=0).attach(api)
    with pytest.raises(PrivateDesktopError):
        create_private_session0_desktop(api, profile)
    assert sdk.kinds().count("free-sid") == 1
    assert "create-station" not in sdk.kinds()
    assert not sdk.unresolved(api)


def test_successful_create_only_station_does_not_trust_stale_last_error(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    create = api.u.CreateWindowStationW

    def create_with_stale_error(*args):
        result = create(*args)
        sdk.last_error = ERROR_ALREADY_EXISTS  # undefined after a successful create-only call
        return result

    api.u.CreateWindowStationW = create_with_stale_error
    owner = create_private_session0_desktop(api, profile)
    assert owner.state == "PINNED"
    assert not sdk.violations


def test_desktop_call_clears_stale_error_before_call(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    monkeypatch.setattr(api.C, "set_last_error", lambda value: setattr(sdk, "last_error", value),
                        raising=False)
    switch = api.u.SetProcessWindowStation
    create = api.u.CreateDesktopW

    def switch_with_stale_error(*args):
        result = switch(*args)
        sdk.last_error = ERROR_ALREADY_EXISTS
        return result

    def successful_create_leaves_error_untouched(*args):
        previous_error = sdk.last_error
        result = create(*args)
        sdk.last_error = previous_error
        return result

    api.u.SetProcessWindowStation = switch_with_stale_error
    api.u.CreateDesktopW = successful_create_leaves_error_untouched
    owner = create_private_session0_desktop(api, profile)
    assert owner.state == "PINNED"


def test_creation_owns_exact_handles_and_restores_previous_station(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    owner = create_private_session0_desktop(api, profile)
    # The initial descriptor is released after the station is pinned; the
    # final descriptor is released after station restore. Both readbacks use
    # a size probe followed by a bounded read.
    assert sdk.kinds() == ["convert-sddl", "convert-sddl", "get-station", "create-station",
                           "get-station-security", "get-station-security", "free-sid",
                           "set-station", "create-desktop", "set-station-security",
                           "get-station-security", "get-station-security", "set-station", "free-sid"]
    assert re.fullmatch(r"cmcp0-[0-9a-f]{12}", sdk.captured["station_name"])
    assert ("create-station", sdk.captured["station_name"], 0x00000001, WINSTA_NONINTERACTIVE_ACCESS) in events
    assert ("set-station", FIRST_STATION) in events
    # CreateDesktopW receives the short name inside the newly owned station, NULL
    # reserved arguments, zero flags and the full desktop access mask.
    assert ("create-desktop", DESKTOP_NAME, None, None, 0, DESKTOP_ALL_ACCESS) in events
    assert ("set-station", PREVIOUS) in events and sdk.process_station == PREVIOUS
    assert owner.lp_desktop == sdk.captured["station_name"] + chr(92) + DESKTOP_NAME
    assert owner.state == "PINNED" and not owner.child_bound
    assert owner.station_name == sdk.captured["station_name"]
    station, desktop = owner.native_entries()
    assert (station.label, station.mode, station.value) == ("private_window_station", "BOOL", FIRST_STATION)
    assert (desktop.label, desktop.mode, desktop.value) == ("private_desktop", "BOOL", FIRST_DESKTOP)
    assert station.closer.__func__ is DesktopSdk.close_window_station
    assert desktop.closer.__func__ is DesktopSdk.close_desktop
    assert not sdk.violations and not sdk.close_of(PREVIOUS)
    assert _entries(api, "previous_window_station") == []
    assert owner.borrowed_previous_station_value == PREVIOUS


def test_private_desktop_accepts_the_existing_v1_profile(monkeypatch):
    from dataclasses import fields

    profile, api, events, _state = _launch_api(monkeypatch)
    legacy = win.WindowsT037Profile(**{
        item.name: getattr(profile, item.name) for item in fields(win.WindowsT037Profile)
    })
    sdk = DesktopSdk(events).attach(api)
    _last_error_source(monkeypatch, sdk)
    owner = create_private_session0_desktop(api, legacy)
    assert legacy.appcontainer_sid in pinned_desktop_sddl(legacy.appcontainer_sid)
    owner.settle_owned()
    assert not sdk.violations and not sdk.close_of(PREVIOUS)


def test_borrowed_previous_station_is_pinned_and_never_closed(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    child = _launched_child(monkeypatch, profile, api)
    owner = child._desktop_owner
    assert owner.borrowed_previous_station_value == PREVIOUS
    assert _entries(api, "previous_window_station") == []
    assert child.retire_owned(api) == 1
    assert sdk.closed_values == [("CloseDesktop", FIRST_DESKTOP), ("CloseWindowStation", FIRST_STATION)]
    assert sdk.process_station == PREVIOUS and not sdk.violations
    with pytest.raises(AttributeError):
        owner._previous_value = FIRST_STATION
    with pytest.raises(AttributeError):
        owner._previous_station = None


def test_desktop_creation_failure_still_restores_and_releases(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, desktop_null=True).attach(api)
    with pytest.raises(NativeResourceError):
        create_private_session0_desktop(api, profile)
    kinds = sdk.kinds()
    assert kinds.index("set-station") < kinds.index("set-station", kinds.index("create-desktop"))
    assert ("set-station", PREVIOUS) in events and sdk.process_station == PREVIOUS
    assert sdk.closed_values == [("CloseWindowStation", FIRST_STATION)]
    assert "free-sid" in kinds and not sdk.unresolved(api)
    assert not sdk.violations and not sdk.close_of(PREVIOUS)


def test_switch_failure_never_creates_a_desktop(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, switch_fail=True).attach(api)
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == desk.ERROR_DESKTOP_FAILED
    assert "create-desktop" not in sdk.kinds()
    assert ("set-station", PREVIOUS) not in events      # never switched: nothing to restore
    assert sdk.closed_values == [("CloseWindowStation", FIRST_STATION)]
    assert "free-sid" in sdk.kinds() and not sdk.unresolved(api) and not sdk.violations


def test_raising_switch_call_fences_without_close_or_retry(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, switch_raises=True).attach(api)
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == ERROR_DESKTOP_RESTORE_UNKNOWN
    assert "create-desktop" not in sdk.kinds()
    assert sdk.closed_values == [] and sdk.process_station == PREVIOUS
    assert sorted((entry.label, entry.state) for entry in sdk.unresolved(api)) == [
        ("private_desktop_sd", "ACQUIRED"), ("private_window_station", "UNKNOWN")]
    assert desk._SWITCH_FENCE is caught.value


def test_restore_failure_fences_every_held_handle(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, restore_fail=True).attach(api)
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == ERROR_DESKTOP_RESTORE_UNKNOWN
    assert not sdk.close_of(FIRST_STATION) and not sdk.close_of(FIRST_DESKTOP)
    assert not sdk.close_of(PREVIOUS) and not sdk.violations
    assert sorted((entry.label, entry.state) for entry in sdk.unresolved(api)) == [
        ("private_desktop", "UNKNOWN"), ("private_desktop_sd", "ACQUIRED"),
        ("private_window_station", "UNKNOWN")]
    assert desk._SWITCH_FENCE is caught.value
    # A fenced process switch is never attempted again, even on a fresh api:
    # no user32/desktop call is re-issued anywhere in the process.
    other_profile, other_api, other_events, _other = _launch_api(monkeypatch)
    DesktopSdk(other_events).attach(other_api)
    with pytest.raises(PrivateDesktopError) as second:
        create_private_session0_desktop(other_api, other_profile)
    assert second.value is caught.value and other_events == []


def test_existing_station_name_is_refused_without_switching(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, station_exists=True).attach(api)
    _last_error_source(monkeypatch, sdk)
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == desk.ERROR_DESKTOP_FAILED
    assert caught.value.details["winerror"] == ERROR_ALREADY_EXISTS
    assert ("set-station", FIRST_STATION) not in events and "create-desktop" not in sdk.kinds()
    # No handle to the foreign station was acquired or closed.
    assert sdk.closed_values == []
    assert sdk.process_station == PREVIOUS and not sdk.violations and not sdk.unresolved(api)


def test_reused_station_handle_value_fences_instead_of_closing(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    sdk.next_station = PREVIOUS          # the created station aliases the borrowed value
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == desk.ERROR_DESKTOP_FAILED
    assert sdk.closed_values == [] and sdk.process_station == PREVIOUS
    assert sorted((entry.label, entry.state) for entry in sdk.unresolved(api)) == [
        ("private_desktop_sd", "ACQUIRED"), ("private_station_sd", "ACQUIRED"),
        ("private_window_station", "UNKNOWN")]
    assert desk._SWITCH_FENCE is caught.value


def test_claimed_station_names_are_never_requested_twice(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    monkeypatch.setattr(desk.uuid, "uuid4", lambda: NS(hex="0123456789abcdef0123456789abcdef"))
    first = create_private_session0_desktop(api, profile)
    with pytest.raises(PrivateDesktopError) as caught:
        create_private_session0_desktop(api, profile)
    assert caught.value.code == desk.ERROR_DESKTOP_FAILED and "claimed" in str(caught.value)
    assert [event for event in events if event[0] == "create-station"] == [
        ("create-station", first.station_name, 0x00000001, WINSTA_NONINTERACTIVE_ACCESS)]
    # The refused second attempt never reached user32, and the first pair stays
    # owned under its own unsettled owner.
    assert sdk.closed_values == [] and len(sdk.unresolved(api)) == 2


def test_private_station_switches_are_serialized_across_threads(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, overlap_delay=0.02).attach(api)
    started, results = threading.Barrier(3), {}

    def worker(index):
        started.wait(timeout=10)
        try:
            results[index] = create_private_session0_desktop(api, profile)
        except BaseException as error:
            results[index] = error

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()
    assert all(isinstance(result, desk.PrivateSession0Desktop) for result in results.values())
    switches = [event for event in events if event[0] == "set-station"]
    private = [value for _, value in switches if value != PREVIOUS]
    assert len(switches) == 6 and len(private) == 3 and len(set(private)) == 3
    assert switches == [("set-station", value) for pair in
                        ((private[0], PREVIOUS), (private[1], PREVIOUS), (private[2], PREVIOUS))
                        for value in pair]
    assert sdk.process_station == PREVIOUS and not sdk.violations
    assert sorted(entry.value for entry in sdk.unresolved(api)
                  if entry.label == "private_window_station") == sorted(private)


def test_full_launch_pins_lp_desktop_and_retirement_closes_in_order(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    child = _launched_child(monkeypatch, profile, api)
    owner = child._desktop_owner
    assert owner.state == "BOUND" and child._call_storage[9] is owner
    assert C.cast(child._create_arguments[9], C.c_void_p).value == C.addressof(child._call_storage[1])
    pinned = require_pinned_lp_desktop(api, child, owner)
    assert pinned == owner.lp_desktop == child._call_storage[1].StartupInfo.lpDesktop
    # Station/desktop stay owned while the resumed child lives.
    assert [(entry.label, entry.state) for entry in sdk.unresolved(api)] == [
        ("private_window_station", "ACQUIRED"), ("private_desktop", "ACQUIRED")]
    assert child.retire_owned(api) == 1
    assert owner.state == "SETTLED"
    assert sdk.closed_values[-2:] == [("CloseDesktop", FIRST_DESKTOP), ("CloseWindowStation", FIRST_STATION)]
    assert not sdk.close_of(PREVIOUS) and not sdk.violations and not sdk.unresolved(api)
    owner.settle_owned()  # idempotent


@pytest.mark.parametrize("failing_closer", ["desktop", "station"])
def test_retirement_release_failure_fences_and_is_never_retried(monkeypatch, failing_closer):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events,
                     close_desktop_fail=failing_closer == "desktop",
                     close_station_fail=failing_closer == "station").attach(api)
    child = _launched_child(monkeypatch, profile, api)
    owner = child._desktop_owner
    with pytest.raises(NativeResourceError):
        child.retire_owned(api)
    assert owner.state == "FENCED"
    expected = [("CloseDesktop", FIRST_DESKTOP)]
    if failing_closer == "station":
        expected.append(("CloseWindowStation", FIRST_STATION))
    assert sdk.closed_values == expected
    assert sdk.close_of(PREVIOUS) == [] and not sdk.violations
    assert not child._closed
    with pytest.raises(BaseException):
        owner.settle_owned()
    assert sdk.closed_values.count(("CloseDesktop", FIRST_DESKTOP)) == 1
    assert sdk.closed_values.count(("CloseWindowStation", FIRST_STATION)) == (
        1 if failing_closer == "station" else 0)


def test_pre_create_lp_desktop_tamper_is_refused_before_create(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _software_resume(monkeypatch)
    attacker = C.create_unicode_buffer("WinSta0" + chr(92) + "Default")
    real_init = win._RetainedSuspendedChild.__init__

    def tampering_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        self._call_storage[1].StartupInfo.lpDesktop = C.addressof(attacker)

    monkeypatch.setattr(win._RetainedSuspendedChild, "__init__", tampering_init)
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child(
            [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")
    assert caught.value.code == "NATIVE_CHILD_OWNER_UNKNOWN"
    assert "lpDesktop" in str(caught.value)
    assert "CREATE_SUSPENDED" not in events            # CreateProcessAsUserW never entered
    assert sdk.closed_values[:2] == [("CloseDesktop", FIRST_DESKTOP), ("CloseWindowStation", FIRST_STATION)]
    assert not sdk.close_of(PREVIOUS) and not sdk.violations and not sdk.unresolved(api)


def test_pre_create_startupinfo_pointer_tamper_is_refused_before_create(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _software_resume(monkeypatch)
    class FAKE_STARTUPINFOEXW(C.Structure):
        _fields_ = [("lpDesktop", C.c_wchar_p)]
    attacker = FAKE_STARTUPINFOEXW()
    real_init = win._RetainedSuspendedChild.__init__

    def tampering_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        arguments = list(self._create_arguments)
        arguments[9] = C.byref(attacker)               # lpStartupInfo points elsewhere
        object.__setattr__(self, "_create_arguments", tuple(arguments))

    monkeypatch.setattr(win._RetainedSuspendedChild, "__init__", tampering_init)
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child(
            [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")
    assert caught.value.code == "NATIVE_CHILD_OWNER_UNKNOWN"
    assert "lpStartupInfo" in str(caught.value)
    assert "CREATE_SUSPENDED" not in events and not sdk.violations


def test_pinned_lp_desktop_seal_detects_storage_drift(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    DesktopSdk(events).attach(api)
    child = _launched_child(monkeypatch, profile, api)
    owner = child._desktop_owner
    owner.buffer[0] = "X"
    with pytest.raises(PrivateDesktopError) as caught:
        require_pinned_lp_desktop(api, child, owner)
    assert caught.value.code == ERROR_LP_DESKTOP_STORAGE
    owner.buffer[0] = owner.lp_desktop[0]
    startup = child._call_storage[1]
    startup.StartupInfo.lpDesktop = C.addressof(owner.buffer) + 8
    with pytest.raises(PrivateDesktopError) as caught:
        require_pinned_lp_desktop(api, child, owner)
    assert caught.value.code == ERROR_LP_DESKTOP_STORAGE
    startup.StartupInfo.lpDesktop = C.addressof(owner.buffer)
    assert require_pinned_lp_desktop(api, child, owner) == owner.lp_desktop
    forged = NS(_desktop_owner=None)
    with pytest.raises(PrivateDesktopError):
        require_pinned_lp_desktop(api, forged)
    # A drifted lpStartupInfo pointer is refused by the seal and every later
    # original-binding gate.
    arguments = list(child._create_arguments)
    arguments[9] = C.c_void_p(C.addressof(startup) + 16)
    object.__setattr__(child, "_create_arguments", tuple(arguments))
    with pytest.raises(PrivateDesktopError) as caught:
        require_pinned_lp_desktop(api, child, owner)
    assert "lpStartupInfo" in str(caught.value)
    with pytest.raises(win.WindowsT037Error) as caught:
        child._check_original()
    assert caught.value.code == "NATIVE_CHILD_OWNER_UNKNOWN"
    object.__setattr__(child, "_create_arguments",
                       tuple(arguments[:9]) + (C.byref(startup),) + tuple(arguments[10:]))
    assert child._check_original() is None
    # The retained-child ownership check refuses a swapped desktop binding.
    owner._child = None
    with pytest.raises(win.WindowsT037Error) as caught:
        child._check_original()
    assert caught.value.code == "NATIVE_CHILD_OWNER_UNKNOWN"


def test_original_creation_flags_are_pinned_against_console_flags(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    DesktopSdk(events).attach(api)
    child = _launched_child(monkeypatch, profile, api)
    assert child._creation_flags_pin & win._Win32LaunchApi.CREATE_SUSPENDED
    assert not child._creation_flags_pin & (win._Win32LaunchApi.CREATE_NEW_CONSOLE
                                            | win._Win32LaunchApi.CREATE_NO_WINDOW)
    arguments = list(child._create_arguments)
    arguments[6] = arguments[6] | win._Win32LaunchApi.CREATE_NO_WINDOW
    object.__setattr__(child, "_create_arguments", tuple(arguments))
    with pytest.raises(win.WindowsT037Error) as caught:
        child._check_original()
    assert caught.value.code == "NATIVE_CHILD_OWNER_UNKNOWN"
    assert "console flag" in str(caught.value)


def test_console_and_new_window_creation_flags_are_refused(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    DesktopSdk(events).attach(api)
    _software_resume(monkeypatch)
    for flags in (win._Win32LaunchApi.CREATE_NO_WINDOW,
                  win._Win32LaunchApi.CREATE_NEW_CONSOLE,
                  win._Win32LaunchApi.CREATE_NO_WINDOW | win._Win32LaunchApi.CREATE_NEW_PROCESS_GROUP):
        with pytest.raises(win.WindowsT037Error) as caught:
            api.create_suspended_appcontainer_child(
                [profile._launch_image("server").path], {"creationflags": flags},
                profile=profile, job=300, role="server")
        assert "creation flags" in str(caught.value)
    assert "CREATE_SUSPENDED" not in events  # a refused flag never reaches CREATE


def test_windows_launch_without_desktop_api_refuses_before_birth(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    image = profile._launch_image("server").path
    monkeypatch.setattr(win, "_NATIVE_WINDOWS", True)
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child([image], {}, profile=profile, job=300, role="server")
    assert caught.value.code == win.ERROR_POLICY_UNVERIFIED
    assert "private desktop API" in str(caught.value)
    assert "CREATE_SUSPENDED" not in events


def test_no_effect_create_releases_desktop_in_the_same_launch_cleanup(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events).attach(api)
    _software_resume(monkeypatch)

    def refused_create(*_args):
        events.append("CREATE_SUSPENDED")
        return 0                              # documented failure with no written outputs

    monkeypatch.setattr(api.a, "CreateProcessAsUserW", refused_create)
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child(
            [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")
    assert caught.value.code == "NATIVE_TEST_FAILURE"
    assert sdk.closed_values == [("CloseDesktop", FIRST_DESKTOP), ("CloseWindowStation", FIRST_STATION)]
    assert "free-sid" in sdk.kinds() and not sdk.close_of(PREVIOUS) and not sdk.violations and not sdk.unresolved(api)


def test_unbound_launch_failure_settles_desktop_and_fence_blocks_next_birth(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    sdk = DesktopSdk(events, restore_fail=True).attach(api)
    _software_resume(monkeypatch)
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child(
            [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")
    # The launch finally reports the fenced private-desktop ownership exactly
    # as an unresolved ancillary release; nothing here closed or retried them.
    assert caught.value.code == "NATIVE_LAUNCH_RELEASE_UNKNOWN"
    stages = {row["stage"] for row in caught.value.details["ancillary_cleanup_failures"]}
    assert "private_desktop" in stages
    assert not sdk.close_of(FIRST_STATION) and not sdk.close_of(FIRST_DESKTOP)
    assert not sdk.close_of(PREVIOUS) and not sdk.violations
    with pytest.raises(win.WindowsT037Error) as caught:
        api.create_suspended_appcontainer_child(
            [profile._launch_image("server").path], {}, profile=profile, job=300, role="server")
    assert caught.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    assert "CREATE_SUSPENDED" not in events


def test_software_api_without_user32_keeps_the_legacy_null_lp_desktop(monkeypatch):
    profile, api, events, _state = _launch_api(monkeypatch)
    child = _launched_child(monkeypatch, profile, api)
    assert child._desktop_owner is None
    assert child._call_storage[1].StartupInfo.lpDesktop is None
    with pytest.raises(PrivateDesktopError):
        require_pinned_lp_desktop(api, child)
    assert child.retire_owned(api) == 1

