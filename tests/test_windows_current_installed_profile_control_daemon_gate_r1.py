from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp import _windows_t037 as windows_t037
from tools import windows_current_installed_profile_runtime_binding_r1 as binding
from tests.test_windows_current_installed_profile_runtime_binding_r1 import _inputs
from tests.test_windows_host_change import _profile as windows_host_profile


@pytest.mark.parametrize("target", sorted(binding.TARGET_BUILDS))
def test_bound_installed_runtime_reaches_core_resolver_but_t037_blocks_birth(
        tmp_path, monkeypatch, target):
    """The current-source runtime can enter Core; unverified T037 stops before birth."""
    monkeypatch.setattr(
        binding, "_windows_product_version",
        lambda executable: Path(executable).read_text(encoding="ascii"),
    )
    inputs = _inputs(tmp_path, target)
    candidate = binding.build_runtime_binding(**inputs)
    runtime = binding.make_session_runtime_config(candidate)
    workspace = tmp_path / "project-root"
    workspace.mkdir()

    resolved_calls = []

    def resolve_runtime(runtime_id, project_id, session_id, project_root, state_root):
        resolved_calls.append((runtime_id, project_id, session_id, project_root, state_root))
        return runtime

    daemon = ControlDaemon(
        tmp_path / "control-home",
        project_root=workspace,
        session_runtime_resolver=resolve_runtime,
    )
    monkeypatch.setattr(
        subprocess, "Popen",
        lambda *args, **kwargs: pytest.fail("T037 admission refusal must precede process creation"),
    )
    daemon._windows_t037_profile = windows_t037.WindowsT037ProfileV2(
        windows_host_profile(), "d" * 64, {}, "SOFTWARE_ONLY",
    )
    monkeypatch.setattr(daemon, "_authorize_server_control", lambda *args: None)
    monkeypatch.setattr(
        daemon, "_require_t037_policy",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ExecutionContractError("T037_POLICY_UNVERIFIED", "task-specific isolation is unverified")
        ),
    )
    monkeypatch.setattr(
        windows_t037.T037SessionProcessFactory, "preflight",
        lambda *args: pytest.fail("T037 policy refusal must precede native preflight"),
    )
    try:
        observed = daemon._resolve_session_runtime(
            runtime.runtime_id, "project-a", "session-a", workspace,
        )
        assert observed is runtime
        assert resolved_calls and resolved_calls[0][:4] == (
            runtime.runtime_id, "project-a", "session-a", workspace,
        )
        with pytest.raises(ExecutionContractError) as captured:
            daemon._dispatch_session_start({
                "project_id": "project-a",
                "runtime_id": runtime.runtime_id,
                "idempotency_key": "no-birth-under-unverified-t037",
            }, {})
        assert captured.value.code == "T037_POLICY_UNVERIFIED"
        assert daemon._session_t037_process_factories == {}
        assert daemon._session_server_handles == {}
        assert candidate["gates"]["original_Popen_or_Windows_handle"] == "NOT_BORN"
    finally:
        daemon.close()


@pytest.mark.parametrize("profile_kind", ["v1", "unknown_v2_schema"])
@pytest.mark.parametrize("boundary", ["policy", "session_start", "session_start_without_policy"])
def test_unrecognized_profile_cannot_bypass_t037_policy(tmp_path, monkeypatch, profile_kind, boundary):
    from tests.test_windows_t037 import parsed_profile

    if profile_kind == "v1":
        profile = parsed_profile()
    else:
        profile = windows_t037.WindowsT037ProfileV2(
            windows_host_profile(), "d" * 64, {}, "SOFTWARE_ONLY", wrapper_schema="unknown",
        )

    class IncorrectlyVerifiedObserver:
        def assess_profile(self, selected, *, workspace_root=None):
            assert selected is profile
            return windows_t037.T037PolicyAssessment(
                "VERIFIED", (), profile.source_sha256, profile.host_fingerprint_sha256,
            )

    monkeypatch.setattr(windows_t037, "WindowsT037Observer", IncorrectlyVerifiedObserver)
    daemon = ControlDaemon(tmp_path / "control-home")
    daemon._windows_t037_profile = profile
    monkeypatch.setattr(daemon, "_authorize_server_control", lambda *args: None)
    monkeypatch.setattr(daemon, "_new_t037_session_factory",
                        lambda *args: pytest.fail("unrecognized profile reached factory creation"))
    monkeypatch.setattr(daemon.store, "begin",
                        lambda **kwargs: pytest.fail("unrecognized profile reached durable admission"))
    if boundary == "session_start_without_policy":
        monkeypatch.setattr(daemon, "_require_t037_policy", lambda *args, **kwargs: None)
    try:
        with pytest.raises(ExecutionContractError) as captured:
            if boundary == "policy":
                daemon._require_t037_policy("code.execute_java")
            else:
                daemon._dispatch_session_start({
                    "project_id": "project-a", "runtime_id": "runtime-a", "idempotency_key": "start-a",
                }, {})
        assert captured.value.code == "T037_POLICY_UNVERIFIED"
        assert captured.value.details["dispatch_performed"] is False
        assert captured.value.details["reason_codes"] == ["T037_PROFILE_SCHEMA_UNVERIFIED"]
    finally:
        daemon.close()
