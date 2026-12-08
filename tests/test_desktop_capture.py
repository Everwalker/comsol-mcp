"""Software tests for the isolated HWND capture helper; no native UI calls."""
from __future__ import annotations

import hashlib
import multiprocessing
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from comsol_mcp import _desktop_capture as capture
from comsol_mcp._desktop_service import WindowIdentity


def test_observe_hwnd_uses_kernel32_helper_when_pywin32_has_no_image_query(monkeypatch):
    from comsol_mcp import _desktop_windows

    process = object()
    identity_handle = object()
    closed = []
    win32process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 42))
    monkeypatch.setattr(_desktop_windows, '_query_full_process_image_name_via_kernel32',
                        lambda handle: r'C:\COMSOL\comsol.exe' if handle is process else None)
    modules = {
        'win32api': SimpleNamespace(OpenProcess=lambda *args: process,
            GetFileVersionInfo=lambda *args: {'ProductVersionMS': 6 << 16 | 4,
                                               'ProductVersionLS': 293}, CloseHandle=closed.append),
        'win32con': SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=1, TOKEN_QUERY=2),
        'win32gui': SimpleNamespace(IsWindow=lambda hwnd: True),
        'win32process': win32process,
        'win32security': SimpleNamespace(OpenProcessToken=lambda *args: identity_handle,
            GetTokenInformation=lambda *args: (object(),), TokenUser=object(),
            ConvertSidToStringSid=lambda sid: 'S-1-5-21-test'),
        'win32ts': SimpleNamespace(),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(capture, 'observe_process_birth_and_session', lambda *args: ('filetime:123', 4))
    observed = capture._observe_hwnd(42)
    assert observed.process_id == 42 and observed.comsol_version == '6.4.0.293'
    assert closed == [identity_handle, process]


def _identity() -> WindowIdentity:
    return WindowIdentity(
        "windows", "HWND:1a2b", 4321, "filetime:123456", "S-1-5-21-test", "WTS:4", "6.4.0.293",
    )


def _fixture_worker(identity, output_path, max_dimension, max_pixels, max_bytes, sender):
    payload = capture._encode_bmp(bytes([0x30, 0x20, 0x10, 0xFF]) * 4, 2, 2)
    with open(output_path, "xb") as stream:
        stream.write(payload)
    fingerprint = identity.fingerprint()
    sender.send({
        "ok": True,
        "output_path": output_path,
        "width": 2,
        "height": 2,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "target_identity_fingerprint": fingerprint,
        "pre_identity_fingerprint": fingerprint,
        "post_identity_fingerprint": fingerprint,
    })


def _bad_reported_path_worker(identity, output_path, max_dimension, max_pixels, max_bytes, sender):
    _fixture_worker(identity, output_path, max_dimension, max_pixels, max_bytes, _RecordingSender(sender, "../outside.bmp"))


class _RecordingSender:
    def __init__(self, sender, path):
        self.sender = sender
        self.path = path

    def send(self, value):
        value = dict(value)
        value["output_path"] = self.path
        self.sender.send(value)


def _timeout_worker(identity, output_path, max_dimension, max_pixels, max_bytes, sender):
    time.sleep(10)


def test_identity_validation_rejects_non_windows_or_incomplete_handle_fields():
    assert capture._validate_identity(_identity()) == 0x1A2B
    with pytest.raises(capture.WindowCaptureError, match="canonical HWND"):
        capture._validate_identity(WindowIdentity("windows", "title:COMSOL", 4321, "birth", "sid", "session", "6.4"))
    with pytest.raises(capture.WindowCaptureError, match="process birth"):
        capture._validate_identity(WindowIdentity("windows", "HWND:1a2b", 4321, "UNVERIFIED", "sid", "session", "6.4"))
    with pytest.raises(capture.WindowCaptureError, match="Windows WindowIdentity"):
        capture._validate_identity(WindowIdentity("macos", "CGWindow:42", 4321, "birth", "uid:42", "session", "6.4"))


def test_bounded_helper_returns_only_hash_checked_target_window_bmp(tmp_path):
    identity = _identity()
    with __import__("tempfile").TemporaryDirectory(dir=tmp_path) as temp_name:
        scratch = Path(temp_name)
        output = scratch / "window.bmp"
        response = capture._run_isolated_capture_worker(
            identity, output, 5, worker=_fixture_worker,
        )
        data = capture._read_and_verify_capture(identity, output, scratch.resolve(), response)
    assert data[:2] == b"BM"
    assert capture._bmp_dimensions(data) == (2, 2)
    assert hashlib.sha256(data).hexdigest() == response["sha256"]
    assert response["target_identity_fingerprint"] == identity.fingerprint()


def test_helper_rejects_output_path_escape_and_changed_identity(tmp_path):
    identity = _identity()
    with __import__("tempfile").TemporaryDirectory(dir=tmp_path) as temp_name:
        scratch = Path(temp_name)
        output = scratch / "window.bmp"
        response = capture._run_isolated_capture_worker(identity, output, 5, worker=_bad_reported_path_worker)
        with pytest.raises(capture.WindowCaptureError, match="outside the exact private target path"):
            capture._read_and_verify_capture(identity, output, scratch.resolve(), response)

    with __import__("tempfile").TemporaryDirectory(dir=tmp_path) as temp_name:
        scratch = Path(temp_name)
        output = scratch / "window.bmp"
        response = capture._run_isolated_capture_worker(identity, output, 5, worker=_fixture_worker)
        response["post_identity_fingerprint"] = "f" * 64
        with pytest.raises(capture.WindowCaptureError, match="identity changed"):
            capture._read_and_verify_capture(identity, output, scratch.resolve(), response)


def test_helper_stops_only_its_own_process_when_deadline_expires(tmp_path):
    identity = _identity()
    with __import__("tempfile").TemporaryDirectory(dir=tmp_path) as temp_name:
        output = Path(temp_name) / "window.bmp"
        started = time.monotonic()
        with pytest.raises(capture.WindowCaptureError, match="COMSOL was not terminated") as exc:
            capture._run_isolated_capture_worker(identity, output, 0.25, worker=_timeout_worker)
        elapsed = time.monotonic() - started
    assert exc.value.code == "CAPTURE_HELPER_TIMEOUT"
    assert elapsed < 3


def test_parent_rejects_tampered_bmp_receipt(tmp_path):
    identity = _identity()
    with __import__("tempfile").TemporaryDirectory(dir=tmp_path) as temp_name:
        scratch = Path(temp_name)
        output = scratch / "window.bmp"
        response = capture._run_isolated_capture_worker(identity, output, 5, worker=_fixture_worker)
        response["sha256"] = "0" * 64
        with pytest.raises(capture.WindowCaptureError, match="hash does not match"):
            capture._read_and_verify_capture(identity, output, scratch.resolve(), response)


def test_bmp_dimension_parser_rejects_oversized_or_malformed_images():
    oversized = capture._encode_bmp(b"\0" * 4, 1, 1)
    damaged = bytearray(oversized)
    damaged[18:22] = (9000).to_bytes(4, "little", signed=True)
    with pytest.raises(capture.WindowCaptureError, match="dimensions exceed"):
        capture._bmp_dimensions(bytes(damaged))
    with pytest.raises(capture.WindowCaptureError, match="not a Windows BMP"):
        capture._bmp_dimensions(b"not-a-bitmap")


def test_public_capture_never_runs_off_windows(monkeypatch):
    monkeypatch.setattr(capture.sys, "platform", "darwin")
    with pytest.raises(capture.WindowCaptureError) as exc:
        capture.capture_windows_window(_identity())
    assert exc.value.code == "UNSUPPORTED_PLATFORM"


def test_scratch_root_must_be_an_existing_real_directory(tmp_path):
    link = tmp_path / "linked"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(capture.WindowCaptureError, match="symbolic link"):
        capture._validated_scratch_root(link)
    with pytest.raises(capture.WindowCaptureError, match="existing, readable directory"):
        capture._validated_scratch_root(tmp_path / "missing")


def _install_fake_window_apis(monkeypatch, print_script):
    """Script user32/gdi32 so _draw_target_window runs offline on any host.

    print_script yields one outcome per PrintWindow call: 1 renders a
    recognizable pixel pattern and returns TRUE, 0 returns a clean FALSE,
    and an exception instance makes the native call itself raise.
    """
    import ctypes

    width, height = 2, 2
    pixel_buffer = ctypes.create_string_buffer(width * height * 4)
    log = {"print_flags": [], "cleanup": []}

    def print_window(hwnd, dc, flag):
        log["print_flags"].append(flag)
        outcome = print_script[len(log["print_flags"]) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome:
            pixel_buffer.raw = b"\xAB" * (width * height * 4)
        return int(outcome)

    def create_dib_section(hdc, info, usage, bits_byref, section, creation):
        ctypes.cast(bits_byref, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(pixel_buffer)
        return 33

    user32 = SimpleNamespace(
        GetDC=lambda hwnd: 11,
        ReleaseDC=lambda hwnd, dc: (log["cleanup"].append("ReleaseDC"), 1)[1],
        PrintWindow=print_window,
    )
    gdi32 = SimpleNamespace(
        CreateCompatibleDC=lambda hdc: 22,
        DeleteDC=lambda hdc: (log["cleanup"].append("DeleteDC"), 1)[1],
        CreateDIBSection=create_dib_section,
        SelectObject=lambda hdc, obj: (log["cleanup"].append("SelectObject"), 44)[1],
        DeleteObject=lambda obj: (log["cleanup"].append("DeleteObject"), 1)[1],
    )

    def windll(name, *args, **kwargs):
        if name == "user32":
            return user32
        if name == "gdi32":
            return gdi32
        raise AssertionError(f"unexpected DLL requested: {name}")

    monkeypatch.setattr(ctypes, "WinDLL", windll, raising=False)
    return log


def _assert_gdi_resources_released(log):
    assert log["cleanup"].count("ReleaseDC") == 1
    assert log["cleanup"].count("DeleteDC") == 1
    assert log["cleanup"].count("DeleteObject") == 1
    assert log["cleanup"].count("SelectObject") == 2


def test_print_window_prefers_renderfullcontent_and_skips_fallback(monkeypatch):
    log = _install_fake_window_apis(monkeypatch, [1])
    data = capture._draw_target_window(0x1A2B, 2, 2)
    assert log["print_flags"] == [capture._PW_RENDERFULLCONTENT]
    assert data == b"\xAB" * 16
    _assert_gdi_resources_released(log)


def test_print_window_falls_back_to_classic_flag_after_clean_failure(monkeypatch):
    log = _install_fake_window_apis(monkeypatch, [0, 1])
    data = capture._draw_target_window(0x1A2B, 2, 2)
    assert log["print_flags"] == [capture._PW_RENDERFULLCONTENT, 0]
    assert data == b"\xAB" * 16
    _assert_gdi_resources_released(log)


def test_print_window_fails_closed_when_both_flags_fail(monkeypatch):
    log = _install_fake_window_apis(monkeypatch, [0, 0])
    with pytest.raises(capture.WindowCaptureError) as exc:
        capture._draw_target_window(0x1A2B, 2, 2)
    assert exc.value.code == "CAPTURE_NATIVE_API_FAILED"
    assert "both PW_RENDERFULLCONTENT and the classic flag-0 path" in str(exc.value)
    assert log["print_flags"] == [capture._PW_RENDERFULLCONTENT, 0]
    _assert_gdi_resources_released(log)


def test_printwindow_exception_is_not_a_clean_failure_and_skips_fallback(monkeypatch):
    log = _install_fake_window_apis(monkeypatch, [OSError("simulated native crash")])
    with pytest.raises(OSError, match="simulated native crash"):
        capture._draw_target_window(0x1A2B, 2, 2)
    assert log["print_flags"] == [capture._PW_RENDERFULLCONTENT]
    _assert_gdi_resources_released(log)
