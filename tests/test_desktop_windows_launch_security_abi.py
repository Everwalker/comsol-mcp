"""Pseudo-Win32 ABI coverage for the desktop/JWT readback paths of the GUI owner.

The faked entrypoints here carry the exact SDK arity, write through the
caller's ctypes buffers, and parse genuine self-relative SECURITY_DESCRIPTOR,
ACL, ACCESS_ALLOWED_ACE, JOBOBJECT_BASIC_LIMIT_INFORMATION and
JOBOBJECT_BASIC_PROCESS_ID_LIST byte layouts, so desktop_security(),
window_station_name(), job_kill_on_close_verified() and job_member_pids() run
for real off Windows.  This pins: the GetUserObjectSecurity five-parameter
shape with two bounded buffer reads into a caller-owned buffer that is never
LocalFree'd; OWNER|DACL (never SACL) flags; ACCESS_ALLOWED_ACE offsets
(header 0, mask 4, SID 8) with ACL AclBytesInUse bounds and a canonical
ACE-length check; kernel32 LocalFree of every ConvertSidToStringSidW string
with an unconfirmed release staying UNKNOWN; the borrowed process window
station handle never being closed; JobObjectBasicLimitInformation=2 and
JobObjectBasicProcessIdList=3; and the verifier's refusal of any nonzero
ACE flag (the real INHERITED_ACE is 0x10).  This is a software ABI boundary
only: native Windows acceptance stays NOT_RUN and no fake result is reported
as a native PASS.  Off Windows ctypes.wintypes maps DWORD/LONG to the LP64
c_long (8 bytes); the fixture remaps them to the Windows 4-byte widths.
"""
from __future__ import annotations

import ctypes
import struct
from ctypes import wintypes

import pytest

import comsol_mcp._desktop_windows_launch as launch_module
from comsol_mcp._desktop_windows_launch import (
    DESKTOP_RIGHTS_MASK,
    DesktopNativeCallUnknown,
    WindowsGuiNativeGateway,
)
from tests.test_desktop_windows_launch import (
    CONFORMING_SID,
    FakeGuiGateway,
    _owner,
    _policy,
)

OWNER_SID = "S-1-5-21-1000-2000-3000-4000"
DESKTOP_NAME = "comsol-gui-w30"
STATION_NAME = "WinSta0"
ERROR_INSUFFICIENT_BUFFER = 122
OWNER_AND_DACL = 0x00000001 | 0x00000004

WINDOWS_WIDTHS = {"DWORD": ctypes.c_uint32, "ULONG": ctypes.c_uint32,
                  "LONG": ctypes.c_int32, "BOOL": ctypes.c_int32}


@pytest.mark.parametrize("method", ["desktop_exists", "desktop_absent"])
def test_probe_close_failure_retains_full_width_handle_and_declares_abi(monkeypatch, method):
    handle = 0x123456789
    closed = []
    open_fn = AbiFunction(lambda *_args: handle)
    close_fn = AbiFunction(lambda value: closed.append(value) or 0)
    user32 = type("ProbeApi", (), {})()
    user32.OpenDesktopW = open_fn
    user32.CloseDesktop = close_fn
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name, **_kwargs: user32, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _value: None, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    with pytest.raises(DesktopNativeCallUnknown) as refused:
        getattr(WindowsGuiNativeGateway(), method)("private-desktop")
    assert refused.value.handle == handle
    assert closed == [handle]
    assert close_fn.argtypes == [wintypes.HANDLE]
    assert close_fn.restype is wintypes.BOOL


def _sid_bytes(sid: str, revision: int = 1) -> bytes:
    parts = sid.split("-")
    subauthorities = [int(value) for value in parts[3:]]
    body = bytes([revision, len(subauthorities)]) + int(parts[2]).to_bytes(6, "big")
    body += b"".join(struct.pack("<I", value) for value in subauthorities)
    while len(body) % 4:
        body += b"\x00"
    return body


def _ace_bytes(*, ace_type: int = 0, ace_flags: int = 0, ace_size: int | None = None,
               sid: str = OWNER_SID, sid_revision: int = 1, trailing_pad: int = 0) -> tuple[bytes, int]:
    sid_body = _sid_bytes(sid, sid_revision)
    declared = ace_size if ace_size is not None else 8 + len(sid_body)
    ace = struct.pack("<BBHI", ace_type, ace_flags, declared, DESKTOP_RIGHTS_MASK) + sid_body
    ace += b"\x00" * trailing_pad
    return ace, 8 + len(ace)


def _security_descriptor_bytes(**ace_kwargs) -> tuple[bytes, int]:
    """Self-relative SD: protected control, owner SID, single-ACE DACL."""
    owner = _sid_bytes(OWNER_SID)
    ace, acl_size = _ace_bytes(**ace_kwargs)
    # ACL header is rev(1)+sbz(1)+AclSize(2)+AceCount(2) plus 2 pad bytes so
    # the first ACE starts at ACL offset 8.
    acl = struct.pack("<BBHH", 2, 0, acl_size, 1) + b"\x00\x00" + ace
    header = struct.pack("<BBHIIII", 1, 0, 0x1000, 20, 0, 0, 20 + len(owner))
    return header + owner + acl, acl_size


def _read(base: int, offset: int, size: int) -> bytes:
    return ctypes.string_at(base + offset, size)


def _write_ptr(byref_arg, target_type, value) -> None:
    ctypes.cast(byref_arg, ctypes.POINTER(target_type))[0] = value


def _read_ptr(byref_arg, target_type):
    return ctypes.cast(byref_arg, ctypes.POINTER(target_type))[0]


def _address_of(arg) -> int:
    if arg is None:
        return 0
    if isinstance(arg, int):
        return int(arg)
    if isinstance(arg, ctypes.c_void_p):
        return int(arg.value or 0)
    try:
        return ctypes.addressof(arg)
    except TypeError:  # byref() CArgObject
        return int(ctypes.cast(arg, ctypes.c_void_p).value or 0)


class AbiFunction:
    """Stands in for a ctypes export: records declared prototypes, enforces arity."""

    def __init__(self, handler):
        self._handler = handler
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._handler(*args)


class FakeWin32Abi:
    """Memory-level Win32 fakes with the exact SDK parameter counts."""

    def __init__(self, sd_bytes: bytes | None = None, acl_bytes_in_use: int | None = None):
        if sd_bytes is None:
            sd_bytes, acl_bytes_in_use = _security_descriptor_bytes()
        self.sd_bytes = sd_bytes
        self.acl_bytes_in_use = acl_bytes_in_use or 0
        self.object_name = DESKTOP_NAME
        self.last_error = {"value": 0}
        self.gous_calls: list[tuple[int, int, int, int]] = []
        self.goui_calls: list[tuple[int, int]] = []
        self.sid_addresses: list[int] = []
        self.allocations: dict[int, str] = {}
        self.freed: list[int] = []
        self.foreign_free: list[int] = []
        self.closed_handles: list[int] = []
        self.job_query_classes: list[int] = []
        self.violations: list[str] = []
        self.kept: list[object] = []
        self.fill_bytes = b""
        self.probe_reports_zero = False
        self.probe_succeeds = False
        self.fill_fails = False
        self.clip_owner_on_fill = False
        self.convert_sid_fails = False
        self.free_fails = False
        self.name_fails = False
        self.job_limit_flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.job_pids = [4242, 4243]
        self.job_assigned = None
        self.job_return_bytes = None
        self.job_limit_return_bytes = None
        self.user32 = self._library({
            "GetUserObjectSecurity": self._get_user_object_security,
            "GetUserObjectInformationW": self._get_user_object_information_w,
            "GetProcessWindowStation": self._get_process_window_station,
            "CloseWindowStation": self._close_window_station,
        })
        self.advapi32 = self._library({
            "GetSecurityDescriptorControl": self._get_security_descriptor_control,
            "GetSecurityDescriptorDacl": self._get_security_descriptor_dacl,
            "GetSecurityDescriptorOwner": self._get_security_descriptor_owner,
            "GetAclInformation": self._get_acl_information,
            "GetAce": self._get_ace,
            "IsValidSid": self._is_valid_sid,
            "GetLengthSid": self._get_length_sid,
            "ConvertSidToStringSidW": self._convert_sid_to_string_sid_w,
        })
        self.kernel32 = self._library({"LocalFree": self._local_free,
                                       "QueryInformationJobObject": self._query_information_job_object})
        self.libraries = {"user32": self.user32, "advapi32": self.advapi32,
                          "kernel32": self.kernel32}

    def _library(self, handlers):
        return type("FakeLibrary", (), {name: AbiFunction(handler)
                                        for name, handler in handlers.items()})()

    def set_error(self, value: int) -> None:
        self.last_error["value"] = value

    # BOOL GetUserObjectSecurity(HANDLE, PSECURITY_INFORMATION, PSECURITY_DESCRIPTOR,
    #                            DWORD, LPDWORD) -- five parameters, caller buffer.
    def _get_user_object_security(self, handle, security_information, descriptor, length,
                                  needed_out):
        requested = _read_ptr(security_information, wintypes.DWORD)
        self.gous_calls.append((int(handle), requested, _address_of(descriptor), int(length)))
        if requested & 0x00000008:  # SACL_SECURITY_INFORMATION
            self.violations.append("sacl_requested")
        if requested & ~OWNER_AND_DACL:
            self.violations.append("unexpected_security_information_bits")
        if int(length) == 0 and _address_of(descriptor) == 0:
            if self.probe_succeeds:
                return 1
            needed_value = 0 if self.probe_reports_zero else len(self.sd_bytes)
            _write_ptr(needed_out, wintypes.DWORD, needed_value)
            self.set_error(ERROR_INSUFFICIENT_BUFFER)
            return 0
        if self.fill_fails:
            self.set_error(5)
            return 0
        address = _address_of(descriptor)
        if int(length) < len(self.sd_bytes):
            _write_ptr(needed_out, wintypes.DWORD, len(self.sd_bytes))
            self.set_error(ERROR_INSUFFICIENT_BUFFER)
            return 0
        ctypes.memmove(address, self.sd_bytes, len(self.sd_bytes))
        # Snapshot inside the call: the caller frees its buffer on return.
        self.fill_bytes = ctypes.string_at(address, len(self.sd_bytes))
        if self.clip_owner_on_fill:
            _write_ptr(security_information, wintypes.DWORD, requested & ~0x00000001)
        return 1

    # BOOL GetUserObjectInformationW(HANDLE, int, PVOID, DWORD, LPDWORD)
    def _get_user_object_information_w(self, handle, information_class, buffer, length,
                                       used_out):
        self.goui_calls.append((int(handle), int(information_class)))
        if self.name_fails:
            self.set_error(6)
            return 0
        if int(information_class) != 2:
            self.violations.append("wrong_uoi_class")
        source = ctypes.create_unicode_buffer(self.object_name)
        if int(length) < ctypes.sizeof(source):
            self.set_error(ERROR_INSUFFICIENT_BUFFER)
            return 0
        ctypes.memmove(_address_of(buffer), ctypes.addressof(source), ctypes.sizeof(source))
        self.kept.append(source)
        _write_ptr(used_out, wintypes.DWORD, ctypes.sizeof(source))
        return 1

    # HWINSTA GetProcessWindowStation(void): a borrowed handle that must not close.
    def _get_process_window_station(self):
        return 777

    def _close_window_station(self, handle):
        self.closed_handles.append(int(handle))
        return 1

    # BOOL GetSecurityDescriptorControl(PSECURITY_DESCRIPTOR, PSECURITY_DESCRIPTOR_CONTROL,
    #                                   LPDWORD)
    def _get_security_descriptor_control(self, descriptor, control_out, revision_out):
        base = _address_of(descriptor)
        _write_ptr(control_out, wintypes.WORD, struct.unpack("<H", _read(base, 2, 2))[0])
        _write_ptr(revision_out, wintypes.DWORD, _read(base, 0, 1)[0])
        return 1

    def _get_security_descriptor_dacl(self, descriptor, present_out, dacl_out, defaulted_out):
        base = _address_of(descriptor)
        dacl_offset = struct.unpack("<I", _read(base, 16, 4))[0]
        _write_ptr(present_out, wintypes.BOOL, 1 if dacl_offset else 0)
        _write_ptr(dacl_out, ctypes.c_void_p, base + dacl_offset if dacl_offset else None)
        _write_ptr(defaulted_out, wintypes.BOOL, 0)
        return 1

    def _get_security_descriptor_owner(self, descriptor, owner_out, defaulted_out):
        base = _address_of(descriptor)
        owner_offset = struct.unpack("<I", _read(base, 4, 4))[0]
        _write_ptr(owner_out, ctypes.c_void_p, base + owner_offset if owner_offset else None)
        _write_ptr(defaulted_out, ctypes.wintypes.BOOL, 0)
        return 1

    # BOOL GetAclInformation(PACL, PVOID, DWORD, ACL_INFORMATION_CLASS)
    def _get_acl_information(self, acl, information, information_length, information_class):
        if int(information_length) != 12 or int(information_class) != 2:
            self.violations.append("wrong_acl_size_information_call")
            self.set_error(87)
            return 0
        base = _address_of(acl)
        ace_count = struct.unpack("<H", _read(base, 4, 2))[0]
        pointer = ctypes.cast(information, ctypes.POINTER(wintypes.DWORD))
        pointer[0] = ace_count
        pointer[1] = self.acl_bytes_in_use
        pointer[2] = 0
        return 1

    def _get_ace(self, acl, index, ace_out):
        base = _address_of(acl)
        offset = 8
        for _ in range(int(index)):
            offset += struct.unpack("<H", _read(base + offset, 2, 2))[0]
        _write_ptr(ace_out, ctypes.c_void_p, base + offset)
        return 1

    def _is_valid_sid(self, sid):
        return 1 if _read(_address_of(sid), 0, 1)[0] == 1 else 0

    def _get_length_sid(self, sid):
        base = _address_of(sid)
        count = _read(base, 1, 1)[0]
        return 8 + 4 * count

    # BOOL ConvertSidToStringSidW(PSID, LPWSTR*); the string is LocalAlloc'd.
    def _convert_sid_to_string_sid_w(self, sid, text_out):
        if self.convert_sid_fails:
            self.set_error(1460)
            return 0
        base = _address_of(sid)
        self.sid_addresses.append(base)
        if _read(base, 0, 1)[0] != 1:
            self.set_error(1338)  # ERROR_INVALID_SID: wrong pointer offset
            return 0
        count = _read(base, 1, 1)[0]
        authority = int.from_bytes(_read(base, 2, 6), "big")
        subauthorities = [struct.unpack("<I", _read(base, 8 + 4 * i, 4))[0]
                          for i in range(count)]
        text = "S-1-%d-%s" % (authority, "-".join(str(value) for value in subauthorities))
        buffer = ctypes.create_unicode_buffer(text)
        address = ctypes.addressof(buffer)
        self.kept.append(buffer)
        self.allocations[address] = text
        _write_ptr(text_out, ctypes.c_wchar_p, ctypes.c_wchar_p(address))
        return 1

    # BOOL QueryInformationJobObject(HANDLE, JOBOBJECTINFOCLASS, LPVOID, DWORD, LPDWORD)
    def _query_information_job_object(self, job, information_class, buffer, length, used_out):
        self.job_query_classes.append(int(information_class))
        base = _address_of(buffer)
        if int(information_class) == 2:  # JobObjectBasicLimitInformation
            if int(length) < 20:
                self.set_error(ERROR_INSUFFICIENT_BUFFER)
                return 0
            ctypes.memmove(base + 16, struct.pack("<I", self.job_limit_flags), 4)
            used = int(length) if self.job_limit_return_bytes is None \
                else self.job_limit_return_bytes
            _write_ptr(used_out, wintypes.DWORD, used)
            return 1
        if int(information_class) == 3:  # JobObjectBasicProcessIdList
            dword = ctypes.cast(ctypes.c_void_p(base), ctypes.POINTER(wintypes.DWORD))
            dword[0] = len(self.job_pids) if self.job_assigned is None else self.job_assigned
            dword[1] = len(self.job_pids)
            pids = ctypes.cast(ctypes.c_void_p(base + 8), ctypes.POINTER(ctypes.c_size_t))
            for position, pid in enumerate(self.job_pids):
                pids[position] = pid
            used = 8 + 8 * len(self.job_pids) if self.job_return_bytes is None else self.job_return_bytes
            _write_ptr(used_out, wintypes.DWORD, used)
            return 1
        self.violations.append("invalid_job_information_class:%d" % int(information_class))
        self.set_error(87)  # ERROR_INVALID_PARAMETER
        return 0

    # kernel32 LocalFree: releases only strings this fake LocalAlloc'd.
    def _local_free(self, allocation):
        address = _address_of(allocation)
        if address in self.allocations:
            if self.free_fails:
                return address  # non-NULL LocalFree return means the free failed
            del self.allocations[address]
            self.freed.append(address)
            return 0
        self.foreign_free.append(address)  # caller-owned memory: must never be freed
        return address


@pytest.fixture
def abi(monkeypatch):
    fake = FakeWin32Abi()
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_kwargs: fake.libraries[name],
                        raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", fake.set_error, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: fake.last_error["value"],
                        raising=False)
    for name, width in WINDOWS_WIDTHS.items():
        monkeypatch.setattr(wintypes, name, width)
    return fake


def _abi_with(monkeypatch, **ace_kwargs):
    sd, acl_size = _security_descriptor_bytes(**ace_kwargs)
    fake = FakeWin32Abi(sd, acl_size)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_kwargs: fake.libraries[name],
                        raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", fake.set_error, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: fake.last_error["value"],
                        raising=False)
    for name, width in WINDOWS_WIDTHS.items():
        monkeypatch.setattr(wintypes, name, width)
    return fake


def test_wintypes_widths_match_the_windows_abi_off_windows(abi):
    assert ctypes.sizeof(wintypes.DWORD) == 4
    assert ctypes.sizeof(wintypes.WORD) == 2
    assert ctypes.sizeof(wintypes.BOOL) == 4
    assert ctypes.sizeof(wintypes.HANDLE) == ctypes.sizeof(ctypes.c_void_p)


def test_desktop_security_reads_back_owner_and_dacl_through_the_real_abi(abi):
    gateway = WindowsGuiNativeGateway()
    security = gateway.desktop_security(4242)

    assert security["name"] == DESKTOP_NAME
    assert security["owner_sid"] == OWNER_SID
    assert security["dacl_present"] is True
    assert security["dacl_defaulted"] is False
    assert security["dacl_protected"] is True
    assert security["ace_count"] == 1
    assert security["aces"] == [{"ace_type": 0, "ace_flags": 0,
                                 "mask": DESKTOP_RIGHTS_MASK, "sid": OWNER_SID}]

    # Exactly two bounded GetUserObjectSecurity reads, OWNER|DACL only.
    assert [call[1] for call in abi.gous_calls] == [OWNER_AND_DACL, OWNER_AND_DACL]
    probe, fill = abi.gous_calls
    assert probe[0] == 4242 and probe[2] == 0 and probe[3] == 0
    assert fill[2] != 0 and fill[3] >= len(abi.sd_bytes)
    assert abi.fill_bytes == abi.sd_bytes

    # Owner SID was read at the SD owner offset; the ACE SID at header(4)+mask(4).
    owner_sid_address = fill[2] + 20
    ace_sid_address = owner_sid_address + len(_sid_bytes(OWNER_SID)) + 8 + 8
    assert abi.sid_addresses == [owner_sid_address, ace_sid_address]

    # Every ConvertSidToStringSidW string was LocalFree'd exactly once and the
    # caller-owned descriptor buffer (plus every other address) was never freed.
    assert abi.foreign_free == []
    assert len(abi.freed) == 2
    assert abi.allocations == {}
    assert abi.violations == []


def test_desktop_security_declares_the_sdk_prototypes(abi):
    WindowsGuiNativeGateway().desktop_security(4242)

    def pointer_type(annotation):
        return getattr(annotation, "_type_", None)

    gous = abi.user32.GetUserObjectSecurity
    assert len(gous.argtypes) == 5
    assert gous.argtypes[0] is wintypes.HANDLE
    assert pointer_type(gous.argtypes[1]) is wintypes.DWORD
    assert gous.argtypes[2] is ctypes.c_void_p
    assert gous.argtypes[3] is wintypes.DWORD
    assert pointer_type(gous.argtypes[4]) is wintypes.DWORD
    assert gous.restype is wintypes.BOOL

    control = abi.advapi32.GetSecurityDescriptorControl
    assert pointer_type(control.argtypes[1]) is wintypes.WORD
    # lpRevision is LPDWORD, never a BYTE pointer.
    assert pointer_type(control.argtypes[2]) is wintypes.DWORD

    convert = abi.advapi32.ConvertSidToStringSidW
    assert pointer_type(convert.argtypes[1]) is ctypes.c_wchar_p

    assert abi.advapi32.GetLengthSid.restype is wintypes.DWORD

    local_free = abi.kernel32.LocalFree
    assert local_free.argtypes == [ctypes.c_void_p]
    # A truncated (int) LocalFree return would silently mask a failed release.
    assert local_free.restype is ctypes.c_void_p


def test_get_user_object_security_three_parameter_call_is_rejected(abi):
    # The fake entrypoint has the exact SDK arity: a legacy 3-argument call
    # shape cannot even reach the fake OS.
    with pytest.raises(TypeError):
        abi.user32.GetUserObjectSecurity(1, ctypes.byref(wintypes.DWORD(OWNER_AND_DACL)),
                                         ctypes.byref(ctypes.c_void_p()))


def test_fill_readback_failure_is_an_error(abi):
    abi.fill_fails = True
    with pytest.raises(OSError, match="GetUserObjectSecurity failed"):
        WindowsGuiNativeGateway().desktop_security(4242)


@pytest.mark.parametrize("flag", ["probe_reports_zero", "probe_succeeds"])
def test_probe_anomalies_refuse_to_read(abi, flag):
    setattr(abi, flag, True)
    expected = ("size probe unexpectedly succeeded" if flag == "probe_succeeds"
                else "size probe failed")
    with pytest.raises(OSError, match=expected):
        WindowsGuiNativeGateway().desktop_security(4242)


def test_clipped_owner_information_is_rejected(abi):
    abi.clip_owner_on_fill = True
    with pytest.raises(OSError, match="did not return both"):
        WindowsGuiNativeGateway().desktop_security(4242)


def test_convert_sid_failure_leaves_nothing_to_free(abi):
    abi.convert_sid_fails = True
    with pytest.raises(OSError, match="ConvertSidToStringSidW failed"):
        WindowsGuiNativeGateway().desktop_security(4242)
    assert abi.freed == []
    assert abi.allocations == {}


def test_unconfirmed_string_release_stays_unknown(abi):
    abi.free_fails = True
    with pytest.raises(DesktopNativeCallUnknown) as raised:
        WindowsGuiNativeGateway().desktop_security(4242)
    (owner_string_address,) = abi.allocations
    assert abi.allocations[owner_string_address] == OWNER_SID
    assert raised.value.allocations == (("sid_string", owner_string_address),)
    assert abi.freed == []


def test_name_readback_failure_is_an_error(abi):
    abi.name_fails = True
    with pytest.raises(OSError, match="GetUserObjectInformationW\\(UOI_NAME\\) failed"):
        WindowsGuiNativeGateway().desktop_security(4242)


@pytest.mark.parametrize("ace_kwargs,expected", [
    ({"ace_count_header": 5000}, "implausible ACE"),
    ({"ace_size": 12}, "truncated or exceeds the ACL"),
    ({"ace_size": 200}, "truncated or exceeds the ACL"),
    ({"ace_size": 40, "trailing_pad": 8}, "does not fit its ACE"),
    ({"sid_revision": 7}, "ACE SID is invalid"),
])
def test_malformed_acl_encodings_are_refused_before_verification(monkeypatch, ace_kwargs,
                                                                 expected):
    if "ace_count_header" in ace_kwargs:
        owner = _sid_bytes(OWNER_SID)
        ace, acl_size = _ace_bytes()
        acl = (struct.pack("<BBHH", 2, 0, acl_size, ace_kwargs.pop("ace_count_header"))
               + b"\x00\x00" + ace)
        header = struct.pack("<BBHIIII", 1, 0, 0x1000, 20, 0, 0, 20 + len(owner))
        sd = header + owner + acl
        fake = _abi_with(monkeypatch)  # placeholder replaced below
        fake.sd_bytes = sd
        fake.acl_bytes_in_use = acl_size
    else:
        fake = _abi_with(monkeypatch, **ace_kwargs)
    with pytest.raises(OSError, match=expected):
        WindowsGuiNativeGateway().desktop_security(4242)


def test_window_station_name_never_closes_the_borrowed_handle(abi):
    abi.object_name = STATION_NAME
    gateway = WindowsGuiNativeGateway()
    assert gateway.window_station_name() == STATION_NAME
    assert abi.goui_calls == [(777, 2)]
    assert abi.closed_handles == []  # borrowed process handle is never closed
    assert abi.user32.GetProcessWindowStation.restype is wintypes.HWINSTA


def test_job_kill_on_close_reads_basic_limit_information_class_2(abi):
    gateway = WindowsGuiNativeGateway()
    assert gateway.job_kill_on_close_verified(311) is True
    abi.job_limit_flags = 0
    assert gateway.job_kill_on_close_verified(311) is False
    assert abi.job_query_classes == [2, 2]
    assert abi.violations == []
    job_query = abi.kernel32.QueryInformationJobObject
    assert len(job_query.argtypes) == 5
    assert job_query.argtypes[1] is ctypes.c_int
    assert job_query.argtypes[4]._type_ is wintypes.DWORD
    assert job_query.restype is wintypes.BOOL


@pytest.mark.parametrize("reported_bytes", [20, 0, 4096])
def test_job_kill_on_close_rejects_ambiguous_basic_limit_structure_size(abi, reported_bytes):
    # A TRUE return whose byte count does not cover the whole fixed structure
    # leaves LimitFlags partially unbacked; the flag answer must fail closed
    # like the Job membership census does.
    abi.job_limit_return_bytes = reported_bytes
    with pytest.raises(OSError, match="incomplete structure"):
        WindowsGuiNativeGateway().job_kill_on_close_verified(311)


def test_job_member_pids_uses_process_id_list_class_3(abi):
    gateway = WindowsGuiNativeGateway()
    assert gateway.job_member_pids(311) == {4242, 4243}
    assert abi.job_query_classes == [3]
    assert abi.violations == []


@pytest.mark.parametrize(("pids", "assigned", "used"), [
    ([4242, 4243], 3, None),  # the OS reports a member not present in this list
    ([4242, 4243], 2, 16),    # the returned byte count truncates the second PID
    ([4242, 4242], 2, None),  # duplicates cannot prove two distinct members
    ([0], 1, None),
    ([1 << 32], 1, None),
])
def test_job_member_pids_rejects_incomplete_or_invalid_job_census(abi, pids, assigned, used):
    abi.job_pids, abi.job_assigned, abi.job_return_bytes = pids, assigned, used
    with pytest.raises(OSError):
        WindowsGuiNativeGateway().job_member_pids(311)


def test_owner_holds_unconfirmed_sid_allocations_from_security_readback(tmp_path):
    class UnknownReleaseGateway(FakeGuiGateway):
        def desktop_security(self, handle):
            raise DesktopNativeCallUnknown(
                "the ConvertSidToStringSidW string release is unconfirmed",
                allocations=(("sid_string", 0x12345678),))

    gateway = UnknownReleaseGateway()
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(launch_module.DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-abi-unknown"},
                     lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATE_UNKNOWN"
    state = owner.state()
    assert state["phase"] == "HELD"
    assert "desktop" in state["handles_retained"]
    assert owner._handles["desktop_security_allocations"] == (("sid_string", 0x12345678),)
    assert gateway.create_process_calls == []


def test_single_ace_with_real_inherited_flag_0x10_is_refused(tmp_path):
    override = {"aces": [{"ace_type": 0, "ace_flags": 0x10,
                          "mask": DESKTOP_RIGHTS_MASK, "sid": CONFORMING_SID}]}
    gateway = FakeGuiGateway(security_overrides=override)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(launch_module.DesktopOperationError) as raised:
        owner.launch({"project_id": "project-test", "operation_id": "op-abi-flags"},
                     lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_DESKTOP_UNVERIFIED"
    assert "ace_flags" in str(raised.value)
    assert "desktop" in gateway.closed
