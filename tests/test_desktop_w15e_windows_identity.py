"""W15e mock regression for Windows metadata window-identity enumeration.

Pins the pywin32-312 compatibility fix in ``comsol_mcp._desktop_windows``:
the process image path resolves through
``kernel32.QueryFullProcessImageNameW`` with a fixed ctypes signature, and
the legacy ``win32process.QueryFullProcessImageName`` wrapper is consulted
only when the installed pywin32 build still exports it.  Every Windows
dependency below is faked, so this suite runs on macOS without loading real
pywin32 or kernel32.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import sys
from types import SimpleNamespace

import pytest

from comsol_mcp._desktop_service import UNSUPPORTED_CONTROL
from comsol_mcp._desktop_windows import (
    _FULL_IMAGE_NAME_LIMIT_CHARS,
    _query_full_process_image_name,
    WindowsMetadataAdapter,
)

COMSOL_IMAGE = "C:\\COMSOL64\\Multiphysics\\bin\\win64\\comsol.exe"
NOTEPAD_IMAGE = "C:\\Windows\\System32\\Notepad.exe"
HWND = 0x11A2B3
PID = 4242
HANDLE_AS_INT = 0x7C4
# Synthetic token-user SID in the S-1-5-21-authority-rid shape.  It stands
# apart from the Windows logon SID shape (S-1-5-5-x-y), which is exactly the
# distinction this suite pins; no real host account identifier is embedded.
SYNTHETIC_USER_SID = "S-1-5-21-1111111111-2222222222-3333333333-1001"
PROCESS_BIRTH_UTC = "UTC:2026-12-07T10:19:02.711000Z"
WINDOW_TITLE = "Untitled.mph - COMSOL Multiphysics"

# Sentinel: pywin32-312 shape where win32process lacks the attribute entirely.
ABSENT = object()


class PyHandle:
    """Mimics recent pywin32 OpenProcess results: __int__ but no ctypes support."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __int__(self) -> int:
        return self.value


class FakeKernel32:
    """Stand-in for the ``ctypes.WinDLL("kernel32")`` result on a macOS host."""

    def __init__(self, *, executable: str = COMSOL_IMAGE,
                 return_false: bool = False, missing_export: bool = False) -> None:
        self.call_record: dict[str, object] = {}

        def query_image_name(process_handle, flags, buffer, size_ref):
            # ``ctypes.byref`` yields a CArgObject without ``contents`` on this
            # build, so the fake re-casts it to the declared POINTER type.
            size_ptr = ctypes.cast(size_ref, ctypes.POINTER(wintypes.DWORD))
            self.call_record = {
                "argtypes": getattr(query_image_name, "argtypes", None),
                "restype": getattr(query_image_name, "restype", None),
                "process_handle": process_handle,
                "flags": flags,
                "capacity": size_ptr.contents.value,
            }
            if return_false:
                return 0
            buffer.value = executable
            size_ptr.contents.value = len(executable)
            return 1

        if not missing_export:
            self.QueryFullProcessImageNameW = query_image_name


def install_fake_win32(monkeypatch, *, legacy_query=ABSENT):
    """Install the pywin32 surface that ``enumerate_windows`` imports.

    ``legacy_query`` becomes ``win32process.QueryFullProcessImageName``
    unless it is the ABSENT sentinel, which reproduces the pywin32 312 shape
    where the attribute does not exist at all.
    """
    process_handle = PyHandle(HANDLE_AS_INT)
    token_handle = object()
    closed_handles: list[object] = []
    token_reads: list[object] = []

    win32gui = SimpleNamespace(
        IsWindowVisible=lambda hwnd: True,
        EnumWindows=lambda visit, context: visit(HWND, context),
        GetWindowText=lambda hwnd: WINDOW_TITLE,
    )
    win32process = SimpleNamespace(
        GetWindowThreadProcessId=lambda hwnd: (901, PID),
        GetProcessTimes=lambda process: {
            "CreationTime": datetime(2026, 12, 7, 10, 19, 2, 711000, tzinfo=timezone.utc)
        },
    )
    if legacy_query is not ABSENT:
        win32process.QueryFullProcessImageName = legacy_query
    win32api = SimpleNamespace(
        OpenProcess=lambda access, inherit, pid: process_handle,
        CloseHandle=lambda handle: closed_handles.append(handle),
        GetFileVersionInfo=lambda path, sub: {
            "ProductVersionMS": (6 << 16) | 4,
            "ProductVersionLS": (0 << 16) | 293,
        },
    )
    win32con = SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=0x1000, TOKEN_QUERY=0x8)

    def get_token_information(token, kind):
        token_reads.append(kind)
        return (b"token-user-sid", "user", "domain", 1)

    def convert_sid_to_string(sid):
        assert sid == b"token-user-sid"
        return SYNTHETIC_USER_SID

    win32security = SimpleNamespace(
        TokenUser=1,
        OpenProcessToken=lambda process, access: token_handle,
        GetTokenInformation=get_token_information,
        ConvertSidToStringSid=convert_sid_to_string,
    )
    win32ts = SimpleNamespace(ProcessIdToSessionId=lambda pid: 1)

    for name, module in {
        "win32api": win32api,
        "win32con": win32con,
        "win32gui": win32gui,
        "win32process": win32process,
        "win32security": win32security,
        "win32ts": win32ts,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys, "platform", "win32")
    return SimpleNamespace(
        process_handle=process_handle,
        token_handle=token_handle,
        closed_handles=closed_handles,
        token_reads=token_reads,
        token_user_constant=win32security.TokenUser,
    )


def install_fake_win_dll(monkeypatch, kernel32=None, load_error: bool = False):
    """Replace ``ctypes.WinDLL`` (absent on macOS) for the kernel32 route."""

    def fake_win_dll(name, use_last_error=False):
        if load_error:
            raise OSError(126, "kernel32 could not be loaded")
        assert name == "kernel32"
        return kernel32

    monkeypatch.setattr(ctypes, "WinDLL", fake_win_dll, raising=False)


def test_kernel32_primary_route_pins_fixed_signature_and_identity(monkeypatch):
    legacy_calls: list[tuple[object, int]] = []

    def legacy_query(process, flags):
        legacy_calls.append((process, flags))
        return NOTEPAD_IMAGE

    fake = install_fake_win32(monkeypatch, legacy_query=legacy_query)
    kernel32 = FakeKernel32()
    install_fake_win_dll(monkeypatch, kernel32=kernel32)

    rows = WindowsMetadataAdapter().enumerate_windows()

    assert len(rows) == 1
    row = rows[0]
    assert row.title == WINDOW_TITLE
    assert row.control_status == UNSUPPORTED_CONTROL
    identity = row.identity
    assert identity.platform == "windows"
    assert identity.native_window_id == f"HWND:{HWND:x}"
    assert identity.process_id == PID
    assert identity.process_birth == PROCESS_BIRTH_UTC
    assert identity.login_id == SYNTHETIC_USER_SID
    assert identity.desktop_session_id == "WTS:1"
    assert identity.comsol_version == "6.4.0.293"

    assert kernel32.call_record == {
        "argtypes": (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ),
        "restype": wintypes.BOOL,
        "process_handle": HANDLE_AS_INT,
        "flags": 0,
        "capacity": _FULL_IMAGE_NAME_LIMIT_CHARS,
    }
    assert _FULL_IMAGE_NAME_LIMIT_CHARS >= 32767

    # The legacy wrapper must stay untouched while the kernel32 route works.
    assert legacy_calls == []
    # TokenUser (the account SID) remains the login_id source, and both
    # handles are closed even on the success path.
    assert fake.token_reads == [fake.token_user_constant]
    assert fake.closed_handles == [fake.token_handle, fake.process_handle]


def test_pywin32_312_without_legacy_wrapper_still_enumerates_comsol(monkeypatch):
    fake = install_fake_win32(monkeypatch)
    install_fake_win_dll(monkeypatch, kernel32=FakeKernel32())

    rows = WindowsMetadataAdapter().enumerate_windows()

    assert len(rows) == 1
    assert rows[0].identity.login_id == SYNTHETIC_USER_SID
    assert rows[0].identity.comsol_version == "6.4.0.293"
    assert fake.closed_handles == [fake.token_handle, fake.process_handle]


@pytest.mark.parametrize("failure_mode", [
    "win_dll_unloadable",
    "missing_export",
    "query_returns_false",
    "empty_result",
])
def test_legacy_wrapper_retained_when_kernel32_route_fails(monkeypatch, failure_mode):
    legacy_calls: list[tuple[object, int]] = []

    def legacy_query(process, flags):
        legacy_calls.append((process, flags))
        return COMSOL_IMAGE

    fake = install_fake_win32(monkeypatch, legacy_query=legacy_query)
    if failure_mode == "win_dll_unloadable":
        install_fake_win_dll(monkeypatch, load_error=True)
    elif failure_mode == "missing_export":
        install_fake_win_dll(monkeypatch, kernel32=FakeKernel32(missing_export=True))
    elif failure_mode == "query_returns_false":
        # macOS ctypes lacks WinError/get_last_error; installing Windows-shaped
        # fakes lets the FALSE-return branch run through the same production
        # path here as it takes on a Windows host.
        monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
        monkeypatch.setattr(
            ctypes, "WinError", lambda code: OSError(code, "Access is denied."), raising=False
        )
        install_fake_win_dll(monkeypatch, kernel32=FakeKernel32(return_false=True))
    else:
        install_fake_win_dll(monkeypatch, kernel32=FakeKernel32(executable=""))

    rows = WindowsMetadataAdapter().enumerate_windows()

    assert len(rows) == 1
    assert rows[0].identity.comsol_version == "6.4.0.293"
    # The raw pywin32 handle object (not an int) is what the wrapper receives.
    assert legacy_calls == [(fake.process_handle, 0)]


def test_pywin32_312_shape_without_kernel32_fails_closed(monkeypatch):
    fake = install_fake_win32(monkeypatch)  # no QueryFullProcessImageName at all
    install_fake_win_dll(monkeypatch, load_error=True)

    assert WindowsMetadataAdapter().enumerate_windows() == []
    assert fake.closed_handles == [fake.process_handle]


def test_helper_reraises_when_both_image_name_routes_are_unavailable():
    with pytest.raises((AttributeError, OSError, TypeError)):
        _query_full_process_image_name(SimpleNamespace(), PyHandle(HANDLE_AS_INT))


def test_non_comsol_executable_is_filtered_before_identity_reads(monkeypatch):
    fake = install_fake_win32(monkeypatch)
    install_fake_win_dll(monkeypatch, kernel32=FakeKernel32(executable=NOTEPAD_IMAGE))

    assert WindowsMetadataAdapter().enumerate_windows() == []
    assert fake.token_reads == []
