"""Defect tests for G3.6: D01-D06 fixes (Isolation, Cancel State Machine, CAS, Lease, Cache, DACL)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from comsol_mcp import _g2_isolation as isolation
from comsol_mcp import _java_worker as java_worker
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._session_lifecycle import new_lifecycle_record
from comsol_mcp._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionContextMissing,
    SessionEndpointIdentity,
    SessionRuntimeConfig,
    SessionRuntimeContext,
    use_session_context,
)
from comsol_mcp._platform_process import (
    validate_windows_path_security,
    terminate_process_tree,
    is_process_in_job,
)
from comsol_mcp._security_os import (
    set_private_directory_permissions,
    validate_path_boundaries,
)
from tests.test_g3_5_w19_control import _project_for_jobs


# ===========================================================================
# D01: Windows Isolation & Observation Tests
# ===========================================================================

def test_windows_socket_rows_parsing(monkeypatch):
    sample_netstat_output = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       888
  TCP    127.0.0.1:56389        0.0.0.0:0              LISTENING       12345
  TCP    127.0.0.1:56389        127.0.0.1:58412        ESTABLISHED     12345
  TCP    127.0.0.1:58412        127.0.0.1:56389        ESTABLISHED     777
  TCP    192.168.100.2:139      0.0.0.0:0              LISTENING       4
"""
    def mock_run(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout=sample_netstat_output, stderr="")

    monkeypatch.setattr(subprocess, "run", mock_run)
    monkeypatch.setattr(isolation, "_require_isolation_adapter", lambda: None)

    rows = isolation._windows_socket_rows(56389)
    assert len(rows) == 3
    # Check listener
    listener = [r for r in rows if r["state"] == "LISTEN"]
    assert len(listener) == 1
    assert listener[0]["pid"] == 12345
    assert listener[0]["endpoint"] == "127.0.0.1:56389"

    # Check established
    established = [r for r in rows if r["state"] == "ESTABLISHED"]
    assert len(established) == 2
    pids = {r["pid"] for r in established}
    assert pids == {12345, 777}


def test_isolation_probe_unsupported_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "freebsd")
    monkeypatch.setattr(isolation.os, "name", "posix")
    with pytest.raises(ExecutionContractError) as exc_info:
        isolation._require_isolation_adapter()
    assert exc_info.value.code == "UNSUPPORTED_PLATFORM"


# ===========================================================================
# D02: UNKNOWN/RECONCILING Cancel and Parameter Validation
# ===========================================================================

def test_cancel_job_unknown_status_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    daemon = ControlDaemon(tmp_path, project_root=tmp_path)
    store = daemon.store
    try:
        project_id = _project_for_jobs(daemon, host_control=True)
        rec, _ = store.begin(request_id="r1", idempotency_key="k1", request_hash="h1", operation="run_study", metadata={"project_id": project_id})
        job_id = rec["job_id"]

        # Transition job to UNKNOWN
        store.update_job(job_id, "UNKNOWN")
        assert store.job(job_id)["status"] == "UNKNOWN"

        # Request cancellation
        res = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {"job_id": job_id, "reason": "cancel unknown job"},
            "execution": {"project_id": project_id},
        })
        assert res["success"] is True
        assert res["data"]["status"] == "UNKNOWN"
        assert res["data"]["cancel_accepted"] is True
        assert res["data"]["engine_stopped"] is False
        assert res["data"]["cancel_requested"] is True

        # Ensure the job status in the store remains UNKNOWN, NOT RUNNING!
        assert store.job(job_id)["status"] == "UNKNOWN"
    finally:
        daemon.close()


def test_cancel_job_reconciling_status_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    daemon = ControlDaemon(tmp_path, project_root=tmp_path)
    store = daemon.store
    try:
        project_id = _project_for_jobs(daemon, host_control=True)
        rec, _ = store.begin(request_id="r2", idempotency_key="k2", request_hash="h2", operation="run_study", metadata={"project_id": project_id})
        job_id = rec["job_id"]

        # Transition job to RECONCILING
        store.update_job(job_id, "RECONCILING")
        assert store.job(job_id)["status"] == "RECONCILING"

        # Request cancellation
        res = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {"job_id": job_id, "reason": "cancel reconciling job"},
            "execution": {"project_id": project_id},
        })
        assert res["success"] is True
        assert res["data"]["status"] == "RECONCILING"
        assert res["data"]["cancel_requested"] is True

        # Ensure the job status in the store remains RECONCILING, NOT RUNNING!
        assert store.job(job_id)["status"] == "RECONCILING"
    finally:
        daemon.close()


def test_cancel_job_force_stop_validation_precedes_state_change(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    with patch.dict("os.environ", {"COMSOL_MCP_HOST_CONTROL": "1"}):
        daemon = ControlDaemon(tmp_path / "control", project_root=root)
    store = daemon.store
    try:
        created = daemon.dispatch({
            "operation": "project.create",
            "arguments": {"label": "force-stop-validation", "workspace": "force-stop-validation",
                          "policy": {"permissions": ["inspect", "host_control"]}},
            "execution": {"request_id": "create", "idempotency_key": "create"},
        })
        assert created["success"] is True, created
        project_id = created["data"]["project"]["project_id"]
        rec, _ = store.begin(request_id="r3", idempotency_key="k3", request_hash="h3", operation="run_study",
                             metadata={"execution": {"project_id": project_id}})
        job_id = rec["job_id"]
        assert store.job(job_id)["status"] == "QUEUED"

        # Pass invalid force_stop (non-boolean string)
        bad_fs_res = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {"job_id": job_id, "force_stop": "yes"},
            "execution": {"project_id": project_id},
        })
        assert bad_fs_res["success"] is False
        assert bad_fs_res["error"]["code"] == "INVALID_REQUEST"
        # Queued job must NOT have been cancelled!
        assert store.job(job_id)["status"] == "QUEUED"

        # Pass force_stop with unauthorized server_scope
        bad_scope_res = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {"job_id": job_id, "force_stop": True, "server_scope": {"authorized": False}},
            "execution": {"project_id": project_id},
        })
        assert bad_scope_res["success"] is False
        assert bad_scope_res["error"]["code"] == "UNAUTHORIZED_FORCE_STOP"
        # Queued job still untouched!
        assert store.job(job_id)["status"] == "QUEUED"
    finally:
        daemon.close()


# ===========================================================================
# D03: Terminal State Immunity & CAS Arbitration
# ===========================================================================

def test_operation_store_terminal_state_immunity_finish(tmp_path):
    store = OperationStore(tmp_path / "ops.sqlite")
    try:
        rec, _ = store.begin(request_id="r1", idempotency_key="k1", request_hash="h1", operation="run_study")
        job_id = rec["job_id"]
        op_id = rec["operation_id"]

        # Cancel while queued
        success, code, job = store.cancel_queued(job_id, reason="aborted early")
        assert success is True
        assert job["status"] == "CANCELLED"

        # A late worker callback arrives with finish(status="SUCCEEDED")
        store.finish(op_id, status="SUCCEEDED", result={"success": True, "data": {"answer": 42}})

        # Status must remain CANCELLED!
        assert store.job(job_id)["status"] == "CANCELLED"
        assert store.get_operation(op_id)["status"] == "CANCELLED"

        # A late event 'LateResultRecorded' was recorded in job_events
        events = [e["event"] for e in store.events(job_id)]
        assert "LateResultRecorded" in events
    finally:
        store.close()


def test_operation_store_terminal_state_immunity_update_job(tmp_path):
    store = OperationStore(tmp_path / "ops.sqlite")
    try:
        rec, _ = store.begin(request_id="r2", idempotency_key="k2", request_hash="h2", operation="run_study")
        job_id = rec["job_id"]

        store.update_job(job_id, "SUCCEEDED", metadata={"result": "done"})
        assert store.job(job_id)["status"] == "SUCCEEDED"

        # Attempt to overwrite with FAILED
        store.update_job(job_id, "FAILED", metadata={"error": "late crash"})

        # Must remain SUCCEEDED!
        assert store.job(job_id)["status"] == "SUCCEEDED"
        events = [e["event"] for e in store.events(job_id)]
        assert "LateTransitionRejected" in events
    finally:
        store.close()


def test_operation_store_transition_status_cas(tmp_path):
    store = OperationStore(tmp_path / "ops.sqlite")
    try:
        rec, _ = store.begin(request_id="r3", idempotency_key="k3", request_hash="h3", operation="run_study")
        job_id = rec["job_id"]

        # CAS: Transition from QUEUED to STARTING -> should succeed
        ok, status, updated = store.transition_status(job_id, "QUEUED", "STARTING")
        assert ok is True
        assert status == "STARTING"
        assert updated["status"] == "STARTING"

        # CAS: Transition from QUEUED (mismatch) to RUNNING -> should fail
        ok, status, updated = store.transition_status(job_id, "QUEUED", "RUNNING")
        assert ok is False
        assert status == "STARTING"

        # CAS: Transition from STARTING to RUNNING -> should succeed
        ok, status, updated = store.transition_status(job_id, {"STARTING"}, "RUNNING")
        assert ok is True
        assert status == "RUNNING"
    finally:
        store.close()


# ===========================================================================
# D04: Force-Stop Backend Lease and Process Tree Termination
# ===========================================================================

def test_scoped_force_stop_rejects_unbound_job_before_selecting_backend(tmp_path):
    daemon, _service, _process, _owned_job, project = _registered_force_stop_fixture(tmp_path)
    try:
        rec, _ = daemon.store.begin(request_id="rf1", idempotency_key="kf1", request_hash="hf1", operation="run_study")
        job_id = rec["job_id"]
        daemon.store.update_job(job_id, "RUNNING")

        # An authorized project cannot select a job with no project binding.
        res_bad_lease = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {
                "job_id": job_id,
                "force_stop": True,
                "server_scope": {
                    "authorized": True,
                    "lease_id": "lease-wrong",
                    "pid": 99998,
                },
            },
            "execution": {"project_id": project},
        })
        assert res_bad_lease["success"] is False
        assert res_bad_lease["error"]["code"] == "NODE_NOT_FOUND"
    finally:
        daemon.close()


def test_scoped_force_stop_unbound_job_does_not_terminate_default_process(monkeypatch, tmp_path):
    daemon, _service, _process, _owned_job, project = _registered_force_stop_fixture(tmp_path)
    try:
        rec, _ = daemon.store.begin(request_id="rf2", idempotency_key="kf2", request_hash="hf2", operation="run_study")
        job_id = rec["job_id"]
        daemon.store.update_job(job_id, "RUNNING")

        terminated = []
        # A legacy job without a durable session/Worker binding must not
        # select this process even when the caller presents its PID.
        monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda pid: {"alive": True, "start_epoch_ms": 1000})
        monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda pid, timeout_s=5.0: terminated.append(pid) or False)

        res = daemon.dispatch({
            "operation": "job_cancel",
            "arguments": {
                "job_id": job_id,
                "force_stop": True,
                "server_scope": {"authorized": True, "pid": 99997, "process_start_epoch_ms": 1000},
            },
            "execution": {"project_id": project},
        })
        assert res["success"] is False
        assert res["error"]["code"] == "NODE_NOT_FOUND"
        assert terminated == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def _registered_force_stop_fixture(tmp_path, *, lease_id="lease-authorized-123", process_start_epoch_ms=1000,
                                   grant_host_control=True, real_service=False, ownership="mcp_managed"):
    project_root = tmp_path / "projects"
    project_root.mkdir()
    socket = CanonicalSocket("127.0.0.1", 24567)
    pid = 99991
    process = OwnedServerProcessIdentity(
        pid=pid,
        birth=f"synthetic-start-epoch-ms-{process_start_epoch_ms}",
        executable="/synthetic/comsol/server",
        listener_sockets=(socket,),
        start_epoch_ms=process_start_epoch_ms,
    )
    service = type("ManagedService", (), {
        "is_shared": False,
        "server_pid": pid,
        "lease": {"lease_id": lease_id},
        "ledger": SessionLedger("force-stop-session", "force-stop-server",
                                permissions={"inspect", "project_write", "compute", "host_control"}),
    })()
    if real_service:
        service = ExecutionService(service.ledger, SimpleNamespace(), project_root=tmp_path)
    worker = SimpleNamespace(close=lambda: None)
    backend = SimpleNamespace(
        service=service,
        worker=worker,
        worker_identity={"connection_epoch": 1, "worker_instance_id": "force-stop-worker",
                         "endpoint": "127.0.0.1:24567"},
        host_permission_ceiling={"inspect", "project_write", "compute", "host_control"},
    )
    with patch.dict("os.environ", {"COMSOL_MCP_HOST_CONTROL": "1"}):
        daemon = ControlDaemon(tmp_path / "control", project_root=project_root, service=service, worker=worker)
    project_response = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "force-stop-project", "workspace": "force-stop-project",
                      "policy": {"permissions": ["inspect", "project_write", "compute"]
                                 + (["host_control"] if grant_host_control else [])}},
        "execution": {"request_id": "force-stop-project-create",
                      "idempotency_key": "force-stop-project-create"},
    })
    assert project_response["success"] is True, project_response
    project = project_response["data"]["project"]["project_id"]
    workspace = Path(project_response["data"]["project"]["workspace"])
    context = SessionRuntimeContext(
        project_id=project,
        session_id="force-stop-session",
        project_root=workspace,
        runtime=SessionRuntimeConfig(
            runtime_id="force-stop-runtime", comsol_version="6.4.0.293",
            installation_root=Path("/synthetic/comsol64"),
            java_executable=Path("/synthetic/comsol64/java/bin/java"),
            classpath=(Path("/synthetic/comsol64/plugins/client.jar"),),
            preferences_dir=tmp_path / "prefs",
            session_state_root=tmp_path / "session-state",
        ),
        endpoint=SessionEndpointIdentity(
            host="127.0.0.1", port=socket.port, worker_epoch=1,
            observed_peer=socket, owned_process=process,
        ),
        backend=backend,
        worker_instance_id="force-stop-worker",
        worker=worker,
        server_ownership=ownership,
        process_identity=process,
    )
    daemon.session_registry.register(context)
    job, reused = daemon.store.begin(
        request_id="force-stop-request", idempotency_key="force-stop-key",
        request_hash="force-stop-hash", operation="study.run",
        metadata={
            "operation": "study.run", "arguments": {},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
            "runtime_binding": {"kind": "registered_session", "project_id": project,
                                "session_id": "force-stop-session", "worker_epoch": 1,
                                "worker_instance_id": "force-stop-worker"},
        },
    )
    assert reused is False
    daemon.store.update_job(job["job_id"], "RUNNING")
    return daemon, service, process, job["job_id"], project


def test_force_stop_requires_project_host_control(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path, grant_host_control=False)
    terminated = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: terminated.append(pid) or True)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is False, result
        assert result["error"]["code"] == "PERMISSION_DENIED"
        assert terminated == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_force_stop_refuses_missing_or_foreign_project_before_process_probe(tmp_path, monkeypatch):
    daemon, _service, process, job_id, _project = _registered_force_stop_fixture(tmp_path)
    calls = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda pid: calls.append(pid))
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda *a, **k: calls.append("stop"))
    try:
        created = daemon.dispatch({
            "operation": "project.create",
            "arguments": {"label": "other", "workspace": "other",
                          "policy": {"permissions": ["inspect", "host_control"]}},
            "execution": {"request_id": "other", "idempotency_key": "other"},
        })
        assert created["success"] is True, created
        other_project = created["data"]["project"]["project_id"]
        arguments = {"job_id": job_id, "force_stop": True,
                     "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                      "pid": process.pid, "process_start_epoch_ms": 1000}}
        for operation in ("job.cancel", "job_cancel"):
            for execution, code in (({}, "PROJECT_IDENTITY_REQUIRED"),
                                    ({"project_id": other_project}, "NODE_NOT_FOUND")):
                response = daemon.dispatch({"operation": operation, "arguments": arguments, "execution": execution})
                assert response["success"] is False, response
                assert response["error"]["code"] == code
        assert calls == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_force_stop_refuses_binding_change_before_termination(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    calls = []

    def change_binding(_pid):
        foreign = json.dumps({"project_id": "other", "execution": {"project_id": "other"}})
        daemon.store.db.execute("UPDATE jobs SET metadata=? WHERE job_id=?", (foreign, job_id))
        daemon.store.db.execute("UPDATE operations SET metadata=? WHERE operation_id=(SELECT operation_id FROM jobs WHERE job_id=?)",
                                (foreign, job_id))
        daemon.store.db.commit()
        return {"alive": True, "start_epoch_ms": 1000}

    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", change_binding)
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda *a, **k: calls.append("stop"))
    try:
        response = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert response["success"] is False
        assert response["error"]["code"] == "NODE_NOT_FOUND"
        assert calls == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


@pytest.mark.parametrize("stopped", [True, False])
def test_force_stop_does_not_record_result_after_binding_change(tmp_path, monkeypatch, stopped):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })

    def change_during_stop(_pid, timeout_s=5.0):
        foreign = json.dumps({"project_id": "other", "execution": {"project_id": "other"}})
        daemon.store.db.execute("UPDATE jobs SET metadata=? WHERE job_id=?", (foreign, job_id))
        daemon.store.db.execute("UPDATE operations SET metadata=? WHERE operation_id=(SELECT operation_id FROM jobs WHERE job_id=?)",
                                (foreign, job_id))
        daemon.store.db.commit()
        return stopped

    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", change_during_stop)
    try:
        response = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert response["success"] is False
        assert response["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert response["error"]["safe_retry"] is False
        current = daemon.store.job(job_id)
        assert current["status"] == "RUNNING"
        assert current["operation"]["status"] == "RUNNING"
        assert not any(event["event"] == "CANCELLED" for event in daemon.store.events(job_id))
    finally:
        daemon.close()


def test_force_stop_does_not_overwrite_concurrent_terminal_result(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    original = {"success": True, "data": {"source": "concurrent-completion"}}

    def finish_during_stop(_pid, timeout_s=5.0):
        operation_id = daemon.store.job(job_id)["operation_id"]
        assert daemon.store.finish(operation_id, status="SUCCEEDED", result=original) == (True, "SUCCEEDED")
        return True

    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", finish_during_stop)
    try:
        response = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert response["success"] is False
        assert response["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        current = daemon.store.job(job_id)
        assert current["status"] == "SUCCEEDED"
        assert current["result"] == original
        assert not any(event["event"] == "CANCELLED" for event in daemon.store.events(job_id))
    finally:
        daemon.close()


@pytest.mark.parametrize("raced_status", ["FAILED", "UNKNOWN"])
@pytest.mark.parametrize("writer", ["finish", "update_job"])
def test_force_stop_claim_finalizes_background_error_race(tmp_path, monkeypatch, raced_status, writer):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    callback_errors = []

    def stop_with_background_error(_pid, timeout_s=5.0):
        current = daemon.store.job(job_id)
        claim = current["metadata"]["force_stop_claim"]
        assert claim == current["operation"]["metadata"]["force_stop_claim"]
        assert claim["job_id"] == job_id and claim["project_id"] == project

        def write_error():
            try:
                error_result = {"success": False, "error": {"code": "SOCKET_CLOSED"}}
                if writer == "finish":
                    daemon.store.finish(current["operation_id"], status=raced_status, result=error_result)
                else:
                    daemon.store.update_job(job_id, raced_status, result=error_result)
            except Exception as exc:
                callback_errors.append(exc)

        thread = threading.Thread(target=write_error)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive() and not callback_errors
        assert daemon.store.job(job_id)["status"] == raced_status
        return True

    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", stop_with_background_error)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel", "arguments": {"job_id": job_id, "force_stop": True,
                "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                 "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is True, result
        current = daemon.store.job(job_id)
        assert current["status"] == current["operation"]["status"] == "CANCELLED"
        assert current["metadata"]["force_stop_previous_status"] == raced_status
        assert current["result"]["error"]["code"] == "OPERATION_CANCELLED"
        assert daemon.store.finish(current["operation_id"], status="FAILED", result={"success": False}) == (False, "CANCELLED")
        assert daemon.store.job(job_id)["status"] == "CANCELLED"
    finally:
        daemon.close()


@pytest.mark.parametrize("terminal_status", ["SUCCEEDED", "FAILED"])
def test_force_stop_refuses_if_job_finished_before_claim(tmp_path, monkeypatch, terminal_status):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    original_fence = daemon.session_scheduler.fence_owned_server_lane
    calls = []

    def finish_before_claim(context):
        original_fence(context)
        operation_id = daemon.store.job(job_id)["operation_id"]
        daemon.store.finish(operation_id, status=terminal_status,
                            result={"success": terminal_status == "SUCCEEDED"})

    monkeypatch.setattr(daemon.session_scheduler, "fence_owned_server_lane", finish_before_claim)
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda *_args, **_kwargs: calls.append("stop"))
    try:
        result = daemon.dispatch({"operation": "job.cancel", "arguments": {
            "job_id": job_id, "force_stop": True,
            "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                             "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"}})
        assert result["success"] is False and result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert calls == []
        current = daemon.store.job(job_id)
        assert current["status"] == terminal_status
        assert "force_stop_claim" not in current["metadata"]
    finally:
        daemon.close()


def test_force_stop_claim_rejects_wrong_holder_and_second_claim(tmp_path):
    daemon, _service, _process, job_id, project = _registered_force_stop_fixture(tmp_path)
    try:
        observed = daemon.store.job(job_id)
        claim = daemon.store.claim_force_stop_scoped(observed, project)
        assert claim and daemon.store.claim_force_stop_scoped(observed, project) is None
        assert not daemon.store.record_force_stop_scoped(
            observed, project, "CANCELLED", {}, claim_id="different-claim")
        current = daemon.store.job(job_id)
        assert current["status"] == "RUNNING"
        assert current["metadata"]["force_stop_claim"] == current["operation"]["metadata"]["force_stop_claim"]
    finally:
        daemon.close()


@pytest.mark.parametrize("location,field", [
    ("jobs", "force_stop_claim"), ("operations", "force_stop_claim"),
    ("jobs", "runtime_binding"), ("operations", "runtime_binding"),
    ("jobs", "execution"), ("operations", "execution"),
])
def test_force_stop_refuses_tampered_claim_or_binding(tmp_path, monkeypatch, location, field):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})

    def change_during_stop(_pid, timeout_s=5.0):
        current = daemon.store.job(job_id)
        metadata = current["metadata"] if location == "jobs" else current["operation"]["metadata"]
        if field == "force_stop_claim":
            metadata[field] = {**metadata[field], "id": "different-claim"}
        else:
            metadata[field] = {**metadata[field], "session_id": "different-session"}
        if location == "jobs":
            daemon.store.db.execute("UPDATE jobs SET metadata=? WHERE job_id=?", (json.dumps(metadata), job_id))
        else:
            daemon.store.db.execute("UPDATE operations SET metadata=? WHERE operation_id=?",
                                    (json.dumps(metadata), current["operation_id"]))
        daemon.store.db.commit()
        return True

    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", change_during_stop)
    try:
        result = daemon.dispatch({"operation": "job.cancel", "arguments": {
            "job_id": job_id, "force_stop": True,
            "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                             "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"}})
        assert result["success"] is False and result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_force_stop_quarantines_and_updates_matching_lifecycle(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path, real_service=True)
    context = daemon.session_registry.get(project, "force-stop-session")
    endpoint = {"host": "127.0.0.1", "port": 24567}
    identity = {"pid": process.pid, "birth": process.birth, "executable": process.executable,
                "runtime_id": context.runtime.runtime_id, "endpoint": endpoint}
    daemon.session_lifecycle.save(new_lifecycle_record(
        project_id=project, session_id=context.session_id, state="CONNECTED",
        runtime_id=context.runtime.runtime_id, endpoint=endpoint, client_state="CONNECTED",
        server_state="MCP_MANAGED", server_ownership="mcp_managed",
        worker_instance_id=context.worker_instance_id, worker_epoch=context.worker_epoch,
        server_instance_id="force-stop-server", server_process_identity=identity))
    context.worker.close = lambda: None
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda *_args, **_kwargs: True)
    try:
        result = daemon.dispatch({"operation": "job.cancel", "arguments": {
            "job_id": job_id, "force_stop": True,
            "server_scope": {"authorized": True, "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": context.session_id}})
        assert result["success"] is True, result
        lifecycle = daemon.session_lifecycle.get(project, context.session_id)
        assert lifecycle["state"] == lifecycle["client_state"] == "UNKNOWN"
        assert lifecycle["server_state"] == "STOPPED"
        assert lifecycle["server_process_identity"] == identity
        assert lifecycle["server_instance_id"] is None
    finally:
        daemon.close()


def test_force_stop_closes_real_owned_worker_child(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path, real_service=True)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda *_args, **_kwargs: True)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    worker = java_worker.PersistentJavaWorker.__new__(java_worker.PersistentJavaWorker)
    worker._process, worker._lock = child, threading.RLock()
    worker._startup_unknown = worker._retirement_unknown = None
    worker._port = worker._generation = worker._classes_dir = None
    worker._fixed_process = worker._fixed_launch_owner = worker._pipe_transport = None
    context = daemon.session_registry.get(project, "force-stop-session")
    daemon.session_registry.remove(project, "force-stop-session", expected=context)
    context.backend.worker = worker
    context = replace(context, worker=worker)
    daemon.session_registry.register(context)
    try:
        result = daemon.dispatch({"operation": "job.cancel", "arguments": {
            "job_id": job_id, "force_stop": True,
            "server_scope": {"authorized": True, "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"}})
        assert result["success"] is True, result
        assert result["data"]["worker_retirement"]["status"] == "CLOSED"
        assert child.poll() is not None
        assert worker._process is None
        with pytest.raises(SessionContextMissing, match="no live runtime context"):
            daemon.session_registry.get(project, "force-stop-session")
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        daemon.close()


@pytest.mark.parametrize("close_failure", ["raises", "missing"])
def test_force_stop_reports_worker_close_failure_after_server_stops(tmp_path, monkeypatch, close_failure):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path, real_service=True)
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree", lambda *_args, **_kwargs: True)
    context = daemon.session_registry.get(project, "force-stop-session")
    def fail_close():
        raise RuntimeError("synthetic close failure")
    if close_failure == "raises":
        context.worker.close = fail_close
    else:
        del context.worker.close
    try:
        result = daemon.dispatch({"operation": "job.cancel", "arguments": {
            "job_id": job_id, "force_stop": True,
            "server_scope": {"authorized": True, "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"}})
        assert result["success"] is False
        assert result["error"]["code"] == "WORKER_RETIREMENT_UNCONFIRMED"
        assert result["data"]["engine_stopped"] is True
        current = daemon.store.job(job_id)
        assert current["status"] == "CANCELLED"
        assert current["result"]["data"]["worker_retirement"]["status"] == "UNKNOWN"
    finally:
        daemon.close()


def test_scoped_force_stop_rejects_wrong_registered_backend_lease(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    terminated = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: terminated.append((pid, timeout_s)) or True)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-wrong",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "UNAUTHORIZED_FORCE_STOP"
        assert terminated == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_scoped_force_stop_retains_unknown_when_owned_termination_unconfirmed(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    calls = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: calls.append((pid, timeout_s)) or False)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "TERMINATION_FAILED"
        assert calls == [(process.pid, 5.0)]
        assert daemon.store.job(job_id)["status"] == "UNKNOWN"
        assert daemon.store.job(job_id)["metadata"]["mode"] == "TERMINATION_UNCONFIRMED"
    finally:
        daemon.close()


def test_scoped_force_stop_rejects_pid_reuse_even_when_caller_matches_new_birth(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(
        tmp_path, process_start_epoch_ms=900,
    )
    terminated = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: terminated.append(pid) or True)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "PROCESS_IDENTITY_MISMATCH"
        assert terminated == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_scoped_force_stop_refuses_missing_backend_owned_birth(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(
        tmp_path, process_start_epoch_ms=None,
    )
    terminated = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: terminated.append(pid) or True)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "PROCESS_IDENTITY_UNKNOWN"
        assert terminated == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


def test_scoped_force_stop_accepts_exact_backend_owned_birth_match(tmp_path, monkeypatch):
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(tmp_path)
    original_identity = daemon.session_registry.get(project, "force-stop-session")
    process_context = original_identity.endpoint.owned_process
    assert process_context.start_epoch_ms == 1000
    calls = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity", lambda _pid: {
        "alive": True, "start_epoch_ms": 1000,
    })
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: calls.append(pid) or True)
    try:
        result = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True,
                          "server_scope": {"authorized": True, "lease_id": "lease-authorized-123",
                                           "pid": process.pid, "process_start_epoch_ms": 1000}},
            "execution": {"project_id": project, "session_id": "force-stop-session"},
        })
        assert result["success"] is True, result
        assert calls == [process.pid]
        assert daemon.store.job(job_id)["status"] == "CANCELLED"
    finally:
        daemon.close()


@pytest.mark.parametrize("route", ["no_active_session", "different_active_session", "public_dispatch"])
def test_real_execution_service_force_stop_uses_registered_job_context(tmp_path, monkeypatch, route):
    daemon, service, process, job_id, project = _registered_force_stop_fixture(tmp_path, real_service=True)
    assert not hasattr(service, "is_shared") and not hasattr(service, "server_pid")
    stopped = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: stopped.append(pid) or True)
    scope = {"authorized": True, "pid": process.pid, "process_start_epoch_ms": 1000}
    try:
        if route == "public_dispatch":
            result = daemon.dispatch({"operation": "job.cancel", "arguments": {
                "job_id": job_id, "force_stop": True, "server_scope": scope},
                "execution": {"project_id": project, "session_id": "force-stop-session"}})
        else:
            job = daemon.store.job(job_id)
            if route == "different_active_session":
                context = daemon.session_registry.get(project, "force-stop-session")
                other = replace(context, session_id="other-session",
                                backend=SimpleNamespace(service=SimpleNamespace(is_shared=True)))
                with use_session_context(other):
                    result = daemon._scoped_force_stop(job, reason="test", server_scope=scope,
                                                       scoped_project_id=project)
            else:
                result = daemon._scoped_force_stop(job, reason="test", server_scope=scope,
                                                   scoped_project_id=project)
        assert result["success"] is True, result
        assert stopped == [process.pid]
        assert daemon.store.job(job_id)["status"] == "CANCELLED"
    finally:
        daemon.close()


@pytest.mark.parametrize("case,expected", [
    ("shared", "CANNOT_TERMINATE_SHARED_SERVER"),
    ("user_owned", "PROCESS_IDENTITY_UNKNOWN"),
    ("missing_context", "PROCESS_IDENTITY_UNKNOWN"),
    ("wrong_session", "PROCESS_IDENTITY_UNKNOWN"),
    ("missing_session", "PROCESS_IDENTITY_UNKNOWN"),
    ("wrong_project", "PROCESS_IDENTITY_UNKNOWN"),
    ("wrong_epoch", "PROCESS_IDENTITY_UNKNOWN"),
    ("wrong_pid", "PROCESS_IDENTITY_MISMATCH"),
    ("wrong_birth", "PROCESS_IDENTITY_MISMATCH"),
])
def test_real_execution_service_force_stop_refuses_unverified_identity(tmp_path, monkeypatch, case, expected):
    ownership = case if case in {"shared", "user_owned"} else "mcp_managed"
    daemon, _service, process, job_id, project = _registered_force_stop_fixture(
        tmp_path, real_service=True, ownership=ownership)
    stopped = []
    monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1000})
    monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                        lambda pid, timeout_s=5.0: stopped.append(pid) or True)
    scope = {"authorized": True, "pid": process.pid, "process_start_epoch_ms": 1000}
    try:
        job = daemon.store.job(job_id)
        if case == "missing_context":
            context = daemon.session_registry.get(project, "force-stop-session")
            daemon.session_registry.remove(project, "force-stop-session", expected=context)
        elif case == "wrong_session":
            job["metadata"]["execution"]["session_id"] = "other-session"
        elif case == "missing_session":
            del job["metadata"]["execution"]["session_id"]
        elif case == "wrong_project":
            job["metadata"]["execution"]["project_id"] = "other-project"
        elif case == "wrong_epoch":
            job["metadata"]["runtime_binding"]["worker_epoch"] += 1
        elif case == "wrong_pid":
            scope["pid"] += 1
        elif case == "wrong_birth":
            scope["process_start_epoch_ms"] += 1
        result = daemon._scoped_force_stop(job, reason="test", server_scope=scope,
                                          scoped_project_id=project)
        assert result["error"]["code"] == expected, result
        assert stopped == []
        assert daemon.store.job(job_id)["status"] == "RUNNING"
    finally:
        daemon.close()


# ===========================================================================
# D05: Version and Compilation Cache Fingerprinting
# ===========================================================================

def test_compilation_cache_fingerprint_isolation(tmp_path):
    root63 = tmp_path / "COMSOL63" / "Multiphysics"
    root64 = tmp_path / "COMSOL64" / "Multiphysics"
    (root63 / "bin").mkdir(parents=True)
    (root64 / "bin").mkdir(parents=True)
    (root63 / "bin" / "comsolclientpath.txt").write_text("v63.jar\n")
    (root64 / "bin" / "comsolclientpath.txt").write_text("v64.jar\n")
    jdk = tmp_path / "jdk11"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "javac").write_bytes(b"")
    (jdk / "bin" / "java").write_bytes(b"")

    paths63 = java_worker.JavaWorkerPaths(root63, jdk, project_root=tmp_path)
    paths64 = java_worker.JavaWorkerPaths(root64, jdk, project_root=tmp_path)

    source = b"class PersistentComsolWorker {}"
    key63, receipt63 = paths63.compilation_cache_fingerprint(source, "sha_manifest_63")
    key64, receipt64 = paths64.compilation_cache_fingerprint(source, "sha_manifest_64")

    # Cache keys must be completely different!
    assert key63 != key64
    assert receipt63["classpath_manifest_sha256"] != receipt64["classpath_manifest_sha256"]
    assert "-encoding" in receipt63["javac_flags"]
    assert "UTF-8" in receipt63["javac_flags"]


# ===========================================================================
# D06: Windows Lifecycle & Filesystem Boundaries
# ===========================================================================

def test_validate_windows_path_security_ads_rejected():
    with pytest.raises(ValueError, match="Alternate Data Stream"):
        validate_windows_path_security("data/model.mph:hidden_stream")


def test_validate_windows_path_security_reserved_devices():
    for dev in ("CON", "prn", "AUX", "nul", "COM1", "lpt3", "con.txt", "aux.dat"):
        with pytest.raises(ValueError, match="reserved device"):
            validate_windows_path_security(f"projects/{dev}")


def test_validate_windows_path_security_trailing_dots_spaces():
    with pytest.raises(ValueError, match="Trailing dot or space"):
        validate_windows_path_security("projects/folder. /file.txt")
    with pytest.raises(ValueError, match="Trailing dot or space"):
        validate_windows_path_security("projects/folder./file.txt")


def test_validate_windows_path_security_unc_rejected():
    with pytest.raises(ValueError, match="UNC network paths are rejected"):
        validate_windows_path_security(r"\\remote-server\share\model.mph")


def test_set_private_directory_permissions(tmp_path):
    priv_dir = tmp_path / "private_run"
    set_private_directory_permissions(priv_dir)
    assert priv_dir.is_dir()
