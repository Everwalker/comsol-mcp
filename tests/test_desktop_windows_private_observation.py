"""Software-only tests for private Session-1 window discovery and lease scope."""
from __future__ import annotations

import pytest
import sys
import threading
import types
from dataclasses import replace

from comsol_mcp._desktop_service import AVAILABLE, DesktopOperationError, WindowIdentity, WindowObservation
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
        policy=types.SimpleNamespace(window_needle="COMSOL"),
        _window_key=(321, 0xABC, birth),
        _handles={"desktop": 4, "job": 5},
        _launch_identity={"image_path": image, "owner_sid": sid}, _launch_unix=1.0,
        gateway=gateway,
    )
    monkeypatch.setitem(sys.modules, "win32api", types.SimpleNamespace(
        OpenProcess=lambda *_args: 101, CloseHandle=lambda handle: closed.append(handle)))
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(
        PROCESS_QUERY_LIMITED_INFORMATION=0x1000))
    monkeypatch.setattr(capture, "_observe_hwnd", lambda _hwnd: identity)
    ordinary = WindowObservation(identity, "ordinary", AVAILABLE)
    ordinary_rows = []
    calls_normal = []
    monkeypatch.setattr(WindowsMetadataAdapter, "enumerate_windows",
                        lambda *_args: calls_normal.append(True) or list(ordinary_rows))
    monkeypatch.setattr(WindowsDesktopAdapter, "_profile", lambda *_args: {
        "selectors": {"active_model_label": {}}})
    adapter = WindowsDesktopAdapter()
    adapter._gui_launch_owner = owner

    assert adapter.enumerate_windows_for_project("project-b") == []
    ordinary_rows.append(ordinary)
    calls_normal.clear()
    assert adapter.enumerate_windows_for_project("project-b") == [ordinary]
    assert adapter.revalidate_private_window("project-b", identity) is None
    rows = adapter.enumerate_windows_for_project("project-a")
    assert len(rows) == 1 and rows[0].identity == identity and rows[0].control_status == AVAILABLE
    assert rows[0].title == ""
    assert adapter.revalidate_private_window("project-a", identity) == rows[0]
    assert closed == [101, 101]

    proof["birth_utc"] = "UTC:2025-01-01T00:00:00.000000Z"
    assert adapter.enumerate_windows_for_project("project-a") == []
    assert owner._phase == "HELD"
    assert adapter.revalidate_private_window("project-a", identity) is None
    assert adapter.enumerate_windows_for_project("project-a") == []
    assert calls_normal == [True]

    owner = types.SimpleNamespace(**{**vars(owner), "_phase": "ACTIVE"})
    adapter._gui_launch_owner = owner

    proof["birth_utc"] = birth
    calls = []

    def disappears(_desktop, _members):
        calls.append(True)
        return [{"hwnd": 0xABC, "pid": 321, "title": "COMSOL"}] if len(calls) == 1 else []

    gateway.enumerate_desktop_windows = disappears
    assert adapter.enumerate_windows_for_project("project-a") == []
    assert len(calls) == 2 and owner._phase == "HELD"

    owner = types.SimpleNamespace(**{**vars(owner), "_phase": "ACTIVE"})
    adapter._gui_launch_owner = owner
    gateway.enumerate_desktop_windows = lambda *_: [
        {"hwnd": hwnd, "pid": 321, "title": "COMSOL"} for hwnd in (0xABC, 0xDEF)]
    assert adapter.enumerate_windows_for_project("project-a") == []
    assert owner._phase == "HELD" and calls_normal == [True]

    # Only the original matching window can survive both snapshots.
    target = {"pid": 321, "hwnd": 0xABC, "title": "private COMSOL label"}
    helper = {"pid": 321, "hwnd": 0xDEF, "title": "helper"}
    third = dict(helper, hwnd=0x123)
    stable = [helper, target, third]
    moved = [dict(helper, title="COMSOL"), dict(target, title="other"), third]
    owner._phase = "ACTIVE"
    snapshots = iter([stable, stable[::-1]])
    gateway.enumerate_desktop_windows = lambda *_: next(snapshots)
    rows = adapter.enumerate_windows_for_project("project-a")
    assert len(rows) == 1 and rows[0].identity == identity and rows[0].title == ""

    for first, second, final_members in [
        (moved, moved, {321}),
        (stable, moved, {321}),
        (stable, [helper, dict(target, title="other"), third], {321}),
        (stable, [helper, target, dict(third, title="COMSOL")], {321}),
        (stable, [helper, target, dict(third, hwnd=0x456)], {321}),
        (stable, stable, {321, 322}),
        (stable + [helper], stable + [helper], {321}),
    ]:
        owner._phase = "ACTIVE"
        snapshots = iter([first, second])
        membership = iter([{321}, final_members])
        gateway.job_member_pids = lambda *_: next(membership)
        assert adapter.enumerate_windows_for_project("project-a") == []
        assert owner._phase == "HELD" and calls_normal == [True]

    # The unscoped API still revalidates ordinary observations only.
    rows = adapter.enumerate_windows_for_project("project-b")
    assert rows == [ordinary]
    assert adapter.revalidate_window(identity) == rows[0]
    ordinary_rows.clear()
    assert adapter.revalidate_window(identity) is None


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

def test_lease_requires_private_route_and_matching_owner(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    try:
        original = harness.adapter.windows["WINDOW:1"]
        ordinary = harness.coordinator._get_lease(harness.windows()[0])
        private = replace(original, owner_project_id="proj-1")
        harness.adapter.windows["WINDOW:1"] = private
        lease = harness.coordinator._get_lease(harness.windows()[0])
        monkeypatch.setattr(harness.adapter, "revalidate_window",
                            lambda *_: pytest.fail("ordinary fallback"))
        monkeypatch.setattr(harness.adapter, "enumerate_windows_for_project",
                            lambda *_: [private], raising=False)
        check = harness.coordinator._revalidate
        with pytest.raises(DesktopOperationError):
            check(ordinary, "proj-1")
        with pytest.raises(DesktopOperationError):
            check(lease, "proj-1")
        for row in (original, replace(private, owner_project_id="proj-2"), None, private):
            monkeypatch.setattr(harness.adapter, "revalidate_private_window",
                                lambda project, identity: row if project == "proj-1" else None,
                                raising=False)
            if row is private:
                assert check(lease, "proj-1") == private
            else:
                with pytest.raises(DesktopOperationError) as caught:
                    check(lease, "proj-1")
                assert caught.value.code == "WINDOW_IDENTITY_CHANGED"
    finally:
        harness.close()

def test_private_status_redacts_and_requires_verified_birth(tmp_path):
    harness = Harness(tmp_path)
    try:
        original = harness.adapter.windows["WINDOW:1"]
        for birth in ("UNKNOWN:missing", original.identity.process_birth):
            harness.adapter.windows["WINDOW:1"] = replace(
                original, owner_project_id="proj-1", title="private-label",
                identity=replace(original.identity, process_birth=birth))
            result = harness.coordinator.dispatch("desktop.status", {"project_id": "proj-1"})
            row = result["data"]["windows"][0]
            assert "private-label" not in str(result) and row["title"] == ""
            assert row["model_binding"] == "UNKNOWN"
            assert bool(row["window_ref"]) == (birth == original.identity.process_birth)
            assert not harness.store.db.execute("SELECT count(*) FROM operations").fetchone()[0]
    finally:
        harness.close()


@pytest.mark.parametrize("action", ["launch", "release"])
def test_private_gui_admission_and_absent_receipt(tmp_path, monkeypatch, action):
    harness = Harness(tmp_path)
    try:
        calls = []

        def no_receipt(request, mark_effect):
            calls.append(True)
            mark_effect()
            return None

        method = action + "_session1_gui"
        monkeypatch.setattr(harness.adapter, method, no_receipt, raising=False)
        dispatch = harness.coordinator.dispatch
        operation = "desktop." + method
        args = {"project_id": "proj-1", "idempotency_key": "receipt-" + action}
        denied = dispatch(operation, args)
        assert denied["error"]["code"] == "PERMISSION_REQUIRED"
        harness.permissions.add("HOST_LAUNCH")
        for key in args:
            invalid = dispatch(operation, {k: v for k, v in args.items() if k != key})
            assert invalid["error"]["code"] == "INVALID_REQUEST"
        assert not calls and not harness.store.db.execute("SELECT count(*) FROM operations").fetchone()[0]
        response = dispatch(operation, args)
        assert response["error"]["code"] == "DESKTOP_" + action.upper() + "_RECEIPT_UNKNOWN"
        assert response["execution"]["status"] == "UNKNOWN"
        assert response["error"]["safe_retry"] is False
        assert dispatch(operation, args)["success"] is False
        assert calls == [True]
    finally:
        harness.close()
