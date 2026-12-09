"""T36.b regressions for disconnect jobs against an UNKNOWN lifecycle.

No undispatched job should remain UNKNOWN; dispatched uncertainty, quarantine,
idempotency, and lifecycle fail-closed behaviour remain intact.

Software fixtures only: synthetic backends, temporary stores, and harmless
task-owned child processes. No COMSOL, no network listeners, no host-wide
process inspection.
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comsol_mcp import _platform_process
from comsol_mcp._session_context import SessionEndpointIdentity
from comsol_mcp._session_lifecycle import new_lifecycle_record
from comsol_mcp._session_server import ManagedServerHandle

from tests.test_control_daemon_sessions import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    _InjectedConnectWorker,
    _InvocationBackend,
    _connect_daemon,
    _connect_request,
    _engine_daemon,
    _runtime_context,
    _session_mutation_request,
)


# Same protection as tests/test_control_daemon_sessions.py: replacing the
# default ManagedBackend with a double leaves its OfflineDocsIndex SQLite
# handle open, which would surface as an unraisable ResourceWarning under
# -W error. Close only these test-owned handles; no daemon or engine
# teardown is triggered and no fail-closed path is altered.
@pytest.fixture(autouse=True)
def _close_owned_backend_doc_indexes(monkeypatch):
    from comsol_mcp import _g2_docs

    created = []
    original_init = _g2_docs.OfflineDocsIndex.__init__
    original_close = _g2_docs.OfflineDocsIndex.close

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    def tracked_close(self):
        result = original_close(self)
        self._owned_handle_closed = True
        return result

    monkeypatch.setattr(_g2_docs.OfflineDocsIndex, "__init__", tracked_init)
    monkeypatch.setattr(_g2_docs.OfflineDocsIndex, "close", tracked_close)
    yield
    for index in created:
        if not getattr(index, "_owned_handle_closed", False):
            index.close()


def _store_statuses(daemon):
    return [job["status"] for job in daemon.store.list_jobs(offset=0, limit=1000)]


def test_post_force_stop_disconnect_terminates_failed_not_unknown(tmp_path, monkeypatch):
    # T36.b live sequence: an MCP-owned Server is scoped-force-stopped, which
    # deliberately leaves the session lifecycle UNKNOWN; the following
    # session.disconnect must fail closed with EXECUTION_STATE_UNKNOWN while
    # terminating its own job FAILED, because this job dispatched nothing.
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    daemon, project_id = _engine_daemon(tmp_path, host_control=True)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    session_id = "t36b-session"
    try:
        birth = _platform_process.process_identity(child.pid)["start_epoch_ms"]
        assert type(birth) is int and birth > 0
        socket = CanonicalSocket("127.0.0.1", 24777)
        identity = OwnedServerProcessIdentity(
            pid=child.pid, birth=f"t36b-regress-birth-{child.pid}", executable="/opt/comsol/server",
            listener_sockets=(socket,), start_epoch_ms=birth,
        )
        worker = SimpleNamespace(close=lambda: None)
        service = SimpleNamespace(
            is_shared=False, server_pid=child.pid,
            ledger=SimpleNamespace(session_id=session_id,
                                   permissions={"inspect", "project_write", "compute", "host_control"}),
        )
        backend = _InvocationBackend("t36b-regress", worker=worker, service=service)
        backend.host_permission_ceiling.add("host_control")
        base = _runtime_context(project_id, session_id, pid=child.pid, port=24777,
                                worker=worker, backend=backend)
        context = replace(
            base,
            endpoint=SessionEndpointIdentity(host="127.0.0.1", port=24777, worker_epoch=1,
                                             observed_peer=socket, owned_process=identity),
            process_identity=identity,
        )
        daemon.session_registry.register(context)
        # A connected session has a durable lifecycle row bound to this exact
        # Worker identity; the force-stop path only updates it.
        daemon.session_lifecycle.save(new_lifecycle_record(
            project_id=project_id, session_id=session_id, state="CONNECTED",
            runtime_id=context.runtime.runtime_id, endpoint={"host": "127.0.0.1", "port": 24777},
            client_state="CONNECTED", server_state="MCP_MANAGED", server_ownership="mcp_managed",
            worker_instance_id=context.worker_instance_id, worker_epoch=context.worker_epoch,
            server_process_identity={
                "pid": child.pid, "birth": f"t36b-regress-birth-{child.pid}",
                "executable": "/opt/comsol/server", "runtime_id": context.runtime.runtime_id,
                "endpoint": {"host": "127.0.0.1", "port": 24777},
            },
        ))
        daemon._default_backend = _InvocationBackend("t36b-regress-default")
        daemon._default_backend.host_permission_ceiling.add("host_control")
        daemon._default_backend.service.ledger.permissions.add("host_control")
        daemon._session_server_handles[(project_id, session_id)] = ManagedServerHandle(
            process=child, runtime_id=context.runtime.runtime_id, executable="/opt/comsol/server",
            directories=None, endpoint=socket, process_identity=identity, start_epoch_ms=birth,
        )
        binding = {
            "kind": "registered_session", "project_id": project_id,
            "session_id": session_id, "worker_epoch": context.worker_epoch,
            "worker_instance_id": context.worker_instance_id,
        }
        job, _ = daemon.store.begin(
            request_id="t36b-regress-request", idempotency_key="t36b-regress-key",
            request_hash="t36b-regress-hash", operation="study.run",
            metadata={"operation": "study.run", "arguments": {},
                      "execution": {"project_id": project_id, "session_id": session_id},
                      "runtime_binding": binding},
        )
        daemon.store.update_job(job["job_id"], "RUNNING")

        stopped = daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job["job_id"], "force_stop": True,
                          "server_scope": {"authorized": True, "pid": child.pid,
                                           "process_start_epoch_ms": birth}},
            "execution": {"project_id": project_id, "session_id": session_id},
        })
        assert stopped["success"] is True, stopped
        assert stopped["data"]["engine_stopped"] is True
        assert daemon.store.job(job["job_id"])["status"] == "CANCELLED"
        assert daemon.session_lifecycle.get(project_id, session_id)["state"] == "UNKNOWN"

        disconnect = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-disconnect-after-force-stop",
        ))
        assert disconnect["success"] is False
        assert disconnect["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert disconnect["error"]["execution_state_unknown"] is True
        assert disconnect["error"]["safe_retry"] is False
        assert disconnect["data"]["state"] == "UNKNOWN"
        stored = daemon.store.job(disconnect["execution"]["job_id"])
        assert stored["status"] == "FAILED"
        assert stored["operation"]["status"] == "FAILED"
        events = daemon.store.events(disconnect["execution"]["job_id"])
        running = [event for event in events if event["event"] == "RUNNING"]
        assert running and all(event["metadata"]["engine_dispatched"] is False for event in running)
        assert not any(event["event"] == "worker_request" for event in events)
        assert "runtime_binding" not in stored["metadata"]

        # Idempotent retry returns the identical stored rejection without a
        # second job row.
        retry = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-disconnect-after-force-stop",
        ))
        assert retry == disconnect
        assert daemon.store.job(retry["execution"]["job_id"])["status"] == "FAILED"

        # A fresh-key disconnect, and one that requests Worker retirement on
        # the prior force-stop, stay fail-closed and terminate FAILED.
        second = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-disconnect-fresh-key",
        ))
        assert second["success"] is False
        assert second["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert daemon.store.job(second["execution"]["job_id"])["status"] == "FAILED"
        retired = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-retire-after-force-stop",
            retire_worker=True,
        ))
        assert retired["success"] is False
        assert retired["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert daemon.store.job(retired["execution"]["job_id"])["status"] == "FAILED"
        assert daemon.session_lifecycle.get(project_id, session_id)["state"] == "UNKNOWN"
        assert "UNKNOWN" not in _store_statuses(daemon)

        # Reconnect remains refused on the UNKNOWN lifecycle.
        reconnect = daemon.dispatch(_session_mutation_request(
            "session.reconnect", project_id, session_id, "t36b-reconnect-refused",
        ))
        assert reconnect["success"] is False
        assert reconnect["error"]["code"] == "EXECUTION_STATE_UNKNOWN"

        # Recovery still reports the lifecycle honestly. The preceding
        # reconnect refusal retains its own pre-existing UNKNOWN status.
        recovered = daemon.dispatch(_session_mutation_request(
            "session.recover", project_id, session_id, "t36b-recover-after-force-stop",
        ))
        assert recovered["success"] is True, recovered
        assert recovered["data"]["lifecycle_state"] == "UNKNOWN"
        assert any(item.get("reason") == "LIFECYCLE_STATE_REMAINS_UNKNOWN"
                   for item in recovered["data"]["unresolved_items"])
        # Every session.disconnect job in this sequence is terminal FAILED;
        # no disconnect job lingers as an unreconcilable UNKNOWN. (The
        # refused session.reconnect keeps its own pre-existing job status,
        # which is outside the T36.b disconnect fix.)
        disconnect_statuses = [
            job["status"] for job in daemon.store.list_jobs(offset=0, limit=1000)
            if (job.get("operation") or {}).get("operation") == "session.disconnect"
        ]
        assert len(disconnect_statuses) == 3
        assert set(disconnect_statuses) == {"FAILED"}
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        daemon.close()



def test_disconnect_on_quarantined_session_terminates_failed_without_dispatch(tmp_path):
    worker = _InjectedConnectWorker()
    daemon, project_id = _connect_daemon(tmp_path, worker)
    try:
        connected = daemon.dispatch(_connect_request(project_id, "t36b-quarantined-connect"))
        session_id = connected["data"]["session_id"]
        lifecycle = daemon.session_lifecycle.get(project_id, session_id)
        unknown = daemon._updated_session_lifecycle(
            lifecycle, state="UNKNOWN", client_state="UNKNOWN",
            worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
            server_instance_id=lifecycle["server_instance_id"],
        )
        daemon.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
        result = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-quarantined-disconnect",
        ))
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        stored = daemon.store.job(result["execution"]["job_id"])
        assert stored["status"] == stored["operation"]["status"] == "FAILED"
        assert worker.disconnect_calls == worker.close_calls == 0
        assert daemon._session_worker_handles[(project_id, session_id)] is worker
        assert daemon.session_lifecycle.get(project_id, session_id)["state"] == "UNKNOWN"
        assert not [event for event in daemon.store.events(stored["job_id"])
                    if event["event"] == "worker_request"]
    finally:
        daemon.close()


def test_dispatched_disconnect_timeout_still_closes_unknown(tmp_path):
    # The genuine engine-dispatched UNKNOWN must keep its fail-closed job
    # status and retained live Worker handle.
    worker = _InjectedConnectWorker(disconnect_timeout=True)
    daemon, project_id = _connect_daemon(tmp_path, worker)
    try:
        connected = daemon.dispatch(_connect_request(project_id, "t36b-dispatch-timeout-connect"))
        session_id = connected["data"]["session_id"]
        failed = daemon.dispatch(_session_mutation_request(
            "session.disconnect", project_id, session_id, "t36b-dispatch-timeout",
        ))
        assert failed["success"] is False
        assert failed["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert failed["data"]["engine_dispatched"] is True
        stored = daemon.store.job(failed["execution"]["job_id"])
        assert stored["status"] == "UNKNOWN"
        assert stored["operation"]["status"] == "UNKNOWN"
        assert daemon.session_lifecycle.get(project_id, session_id)["state"] == "UNKNOWN"
        assert daemon._session_worker_handles[(project_id, session_id)] is worker
        assert worker.close_calls == 0
    finally:
        daemon.close()
