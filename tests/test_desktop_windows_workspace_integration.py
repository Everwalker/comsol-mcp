"""The GUI owner retains the prepared workspace across the child lifetime."""
from __future__ import annotations

from pathlib import Path

import pytest

from comsol_mcp._desktop_service import DesktopOperationError
from tests.test_desktop_windows_launch import FakeGuiGateway, _owner, _policy


class FakePins:
    def __init__(self, root, gateway, *, fail_create=False):
        self.root, self.gateway, self.fail_create = Path(root), gateway, fail_create
        self.closed = False

    def prepare(self):
        self.gateway._record("workspace_prepare")

    def create(self, leaf):
        self.gateway._record("workspace_create")
        root = self.root / leaf
        root.mkdir(parents=True, exist_ok=False)
        if self.fail_create:
            raise OSError("partially created workspace")
        for name in ("prefs", "tmp", "cwd", "profile/Roaming", "profile/Local"):
            (root / name).mkdir(parents=True, exist_ok=False)

    def recheck(self):
        self.gateway._record("workspace_recheck")

    def close(self):
        self.gateway._record("workspace_close")
        self.closed = True


class WorkspaceGateway(FakeGuiGateway):
    def __init__(self, *, fail_create=False):
        super().__init__()
        self.fail_create = fail_create
        self.pins = None

    def workspace_pins(self, root):
        self.pins = FakePins(root, self, fail_create=self.fail_create)
        return self.pins


def test_gui_launch_pins_workspace_before_creation_until_proven_release(tmp_path):
    gateway = WorkspaceGateway()
    owner = _owner(gateway, _policy(tmp_path))
    owner.launch({"project_id": "project-a", "operation_id": "op-workspace"}, lambda: None)
    assert gateway.names.index("workspace_prepare") < gateway.names.index("workspace_create")
    assert gateway.names.index("workspace_create") < gateway.names.index("workspace_recheck")
    assert gateway.names.index("workspace_recheck") < gateway.names.index("create_process")
    assert not gateway.pins.closed
    owner.release({"project_id": "project-a", "operation_id": "op-release"}, lambda: None)
    assert gateway.pins.closed


def test_gui_workspace_partial_creation_is_unknown_and_pins_are_retained(tmp_path):
    gateway = WorkspaceGateway(fail_create=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-a", "operation_id": "op-partial"}, lambda: None)
    assert raised.value.safe_retry is False and raised.value.side_effect_started is True
    assert owner.state()["phase"] == "HELD" and not gateway.pins.closed
    assert not gateway.create_process_calls


def test_gui_launch_requires_the_measured_interactive_window_station(tmp_path):
    gateway = FakeGuiGateway(station="OtherStation")
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-a", "operation_id": "op-other-station"}, lambda: None)
    assert raised.value.code == "DESKTOP_LAUNCH_STATION_MISMATCH"
    assert not gateway.create_process_calls and not gateway.created_desktops


def test_unverified_child_image_is_never_resumed(tmp_path):
    gateway = FakeGuiGateway(child_identity_mismatch=True)
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-a", "operation_id": "op-child-swap"}, lambda: None)
    assert raised.value.safe_retry is False
    assert "resume_thread" not in gateway.names
    assert "launcher_thread" in owner.state()["handles_retained"]


def test_revoked_grant_before_resume_keeps_child_suspended(tmp_path):
    gateway = FakeGuiGateway()
    owner = _owner(gateway, _policy(tmp_path))
    calls = []

    def authorize():
        calls.append(True)
        if len(calls) == 3:
            raise PermissionError("grant revoked before resume")

    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-a", "operation_id": "op-revoke-resume"}, authorize)
    assert raised.value.safe_retry is False and len(calls) == 3
    assert "resume_thread" not in gateway.names
    assert "launcher_thread" in owner.state()["handles_retained"]


def test_malformed_child_result_retains_any_returned_handles(tmp_path):
    class IncompleteGateway(FakeGuiGateway):
        def create_process(self, *_args, **_kwargs):
            self._record("create_process")
            return {"process_handle": 123, "thread_handle": 124}

    gateway = IncompleteGateway()
    owner = _owner(gateway, _policy(tmp_path))
    with pytest.raises(DesktopOperationError) as raised:
        owner.launch({"project_id": "project-a", "operation_id": "op-partial-result"}, lambda: None)
    assert raised.value.safe_retry is False
    assert owner.state()["phase"] == "HELD"
    assert {"launcher_process", "launcher_thread"} <= set(owner.state()["handles_retained"])
