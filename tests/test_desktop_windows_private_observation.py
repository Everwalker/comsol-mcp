"""Software-only tests for private Session-1 window discovery and lease scope."""
from __future__ import annotations

import sys
import threading
import types
from dataclasses import replace

from comsol_mcp._desktop_service import AVAILABLE, WindowIdentity
from comsol_mcp._desktop_windows import WindowsDesktopAdapter, WindowsMetadataAdapter
import comsol_mcp._desktop_capture as capture
from tests.test_desktop_service import Harness


def test_owned_private_window_is_project_scoped_and_revalidated(monkeypatch, tmp_path):
    image = str(tmp_path / "comsol.exe")
    sid = "S-1-5-21-111"
    birth = "UTC:2026-01-01T00:00:00.000000Z"
    identity = WindowIdentity("windows", "HWND:abc", 321, birth, sid, "WTS:1", "6.4.0.293")
    proof = {"pid": 321, "proven": True, "image": image, "session": 1,
             "birth_utc": birth, "token_user_sid": sid}
    closed = []
    gateway = types.SimpleNamespace(
        job_member_pids=lambda _job: {321},
        member_proof=lambda *_args: dict(proof),
        enumerate_desktop_windows=lambda _desktop, _members: [
            {"hwnd": 0xABC, "pid": 321, "title": "COMSOL Multiphysics"},
            {"hwnd": 0xDEF, "pid": 999, "title": "foreign"}],
    )
    owner = types.SimpleNamespace(
        _owner_lock=threading.RLock(), _phase="ACTIVE", _owner_project_id="project-a",
        _handles={"desktop": 4, "job": 5},
        _launch_identity={"image_path": image, "owner_sid": sid}, _launch_unix=1.0,
        gateway=gateway,
    )
    monkeypatch.setitem(sys.modules, "win32api", types.SimpleNamespace(
        OpenProcess=lambda *_args: 101, CloseHandle=lambda handle: closed.append(handle)))
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(
        PROCESS_QUERY_LIMITED_INFORMATION=0x1000))
    monkeypatch.setattr(capture, "_observe_hwnd", lambda _hwnd: identity)
    monkeypatch.setattr(WindowsMetadataAdapter, "enumerate_windows", lambda *_args: [])
    monkeypatch.setattr(WindowsDesktopAdapter, "_profile", lambda *_args: {
        "selectors": {"active_model_label": {}}})
    adapter = WindowsDesktopAdapter()
    adapter._gui_launch_owner = owner

    assert adapter.enumerate_windows_for_project("project-b") == []
    rows = adapter.enumerate_windows_for_project("project-a")
    assert len(rows) == 1 and rows[0].identity == identity and rows[0].control_status == AVAILABLE
    assert adapter.revalidate_window(identity) == rows[0]
    assert closed == [101, 101]

    proof["birth_utc"] = "UTC:2025-01-01T00:00:00.000000Z"
    assert adapter.enumerate_windows_for_project("project-a") == []
    assert adapter.revalidate_window(identity) is None

    proof["birth_utc"] = birth
    calls = []

    def disappears(_desktop, _members):
        calls.append(True)
        return [{"hwnd": 0xABC, "pid": 321, "title": "COMSOL"}] if len(calls) == 1 else []

    gateway.enumerate_desktop_windows = disappears
    assert adapter.enumerate_windows_for_project("project-a") == []


def test_window_lease_cannot_be_reused_by_another_project(tmp_path):
    harness = Harness(tmp_path)
    try:
        original = harness.adapter.windows["WINDOW:1"]
        harness.adapter.windows["WINDOW:1"] = replace(original, owner_project_id="proj-1")
        token = harness.windows()[0]
        response = harness.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-2", "idempotency_key": "cross-project-window",
            "window_ref": token, "model_ref": "model-a-id"})
        assert response["success"] is False
        assert response["error"]["code"] == "WINDOW_HANDLE_PROJECT_MISMATCH"
    finally:
        harness.close()
