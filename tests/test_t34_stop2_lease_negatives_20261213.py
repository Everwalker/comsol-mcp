"""T34 stop2 -- fully synthetic negative controls for the job.cancel force-stop chain.

Scope and honesty limits:
- Every process identity here is synthetic (fake PID values that are never signalled).
  terminate_process_tree is replaced by a recording spy: any real signal would be a test
  failure by construction, so these tests never touch any process on the host.
- No Popen, no sockets, no COMSOL, no historical resource.  Durable state lives in the
  per-test private control home under pytest tmp_path only.
- Test 1 red-greens the confirmed defect: on the 1b7f745e baseline the lease-mismatch refusal
  message echoes both the request lease value and the backend authorized lease value into
  the client-visible error.  The candidate drops both values.  Nothing else about the
  refusal (code, data shape, durable state) is changed.
- Tests 2 and 3 re-prove, with signal-auditing spies, the two audit points whose earlier
  real-process formulation was imprecise: a scope naming ANOTHER live session's owned PID
  is refused without any termination, and a missing host_control grant is refused with a
  distinct code from a foreign-project lookup miss, touching no durable state.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionEndpointIdentity,
    SessionRuntimeConfig,
    SessionRuntimeContext,
)

LEASE_AUTH = "t34b-authorized-lease-2c9f8e41d7"
LEASE_REQ = "t34b-request-lease-7ab15c0392"


class _SyntheticStopFixture:
    """Daemon + registered session + RUNNING job over purely synthetic process identities."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.births = {}
        self.terminate_calls = []
        project_root = tmp_path / "projects"
        project_root.mkdir()
        with patch.dict("os.environ", {"COMSOL_MCP_HOST_CONTROL": "1"}):
            self.daemon = ControlDaemon(tmp_path / "control", project_root=project_root,
                                        service=None, worker=None)
        monkeypatch.setattr("comsol_mcp._control_daemon.process_identity",
                            self._process_identity)
        monkeypatch.setattr("comsol_mcp._control_daemon.terminate_process_tree",
                            self._terminate_spy)

    def _process_identity(self, pid, *_args, **_kwargs):
        birth = self.births.get(pid)
        if birth is None:
            return {"alive": False, "start_epoch_ms": None}
        return {"alive": True, "start_epoch_ms": birth}

    def _terminate_spy(self, pid, *_args, **_kwargs):
        # Recording only: this fixture must never reach termination, and even if it
        # did, no real host process is ever signalled.
        self.terminate_calls.append(pid)
        return False

    def make_project(self, label: str, *, grant_host_control: bool) -> str:
        permissions = ["inspect", "project_write", "compute"] + (
            ["host_control"] if grant_host_control else [])
        response = self.daemon.dispatch({
            "operation": "project.create",
            "arguments": {"label": label, "workspace": label, "policy": {"permissions": permissions}},
            "execution": {"request_id": label, "idempotency_key": label},
        })
        assert response["success"] is True, response
        return response["data"]["project"]["project_id"]

    def register(self, *, project: str, session: str, pid: int, port: int, birth_ms: int,
                 lease_id: str | None = LEASE_AUTH):
        self.births[pid] = birth_ms
        socket_id = CanonicalSocket("127.0.0.1", port)
        owned = OwnedServerProcessIdentity(
            pid=pid, birth=f"synthetic-start-epoch-ms-{birth_ms}",
            executable="/synthetic/comsol/server",
            listener_sockets=(socket_id,), start_epoch_ms=birth_ms,
        )
        worker = SimpleNamespace(close=lambda: None)
        service = SimpleNamespace(
            is_shared=False, server_pid=pid,
            lease=None if lease_id is None else {"lease_id": lease_id},
            invalidate_runtime=lambda: None,
            ledger=SessionLedger(session, f"{session}-server",
                                 permissions={"inspect", "project_write", "compute", "host_control"}),
        )
        backend = SimpleNamespace(
            service=service, worker=worker,
            worker_identity={"connection_epoch": 1, "worker_instance_id": f"{session}-worker",
                             "endpoint": f"127.0.0.1:{port}"},
            host_permission_ceiling={"inspect", "project_write", "compute", "host_control"},
        )
        context = SessionRuntimeContext(
            project_id=project, session_id=session, project_root=self.tmp_path,
            runtime=SessionRuntimeConfig(
                runtime_id=f"{session}-runtime", comsol_version="6.4.0.293",
                installation_root=self.tmp_path / "synthetic-comsol",
                java_executable=self.tmp_path / "synthetic-comsol" / "java",
                classpath=(self.tmp_path / "synthetic-client.jar",),
                preferences_dir=self.tmp_path / "prefs",
                session_state_root=self.tmp_path / "session-state",
            ),
            endpoint=SessionEndpointIdentity(
                host="127.0.0.1", port=port, worker_epoch=1,
                observed_peer=socket_id, owned_process=owned,
            ),
            backend=backend, worker_instance_id=f"{session}-worker", worker=worker,
            server_ownership="mcp_managed", process_identity=owned,
        )
        self.daemon.session_registry.register(context)
        return context

    def begin_running_job(self, *, project: str, session: str, key: str) -> str:
        job, reused = self.daemon.store.begin(
            request_id=key, idempotency_key=key, request_hash="t34b-hash",
            operation="study.run",
            metadata={
                "operation": "study.run", "arguments": {},
                "execution": {"project_id": project, "session_id": session},
                "runtime_binding": {"kind": "registered_session", "project_id": project,
                                    "session_id": session, "worker_epoch": 1,
                                    "worker_instance_id": f"{session}-worker"},
            },
        )
        assert reused is False
        self.daemon.store.update_job(job["job_id"], "RUNNING")
        return job["job_id"]

    def cancel(self, job_id: str, *, project: str, session: str, scope):
        return self.daemon.dispatch({
            "operation": "job.cancel",
            "arguments": {"job_id": job_id, "force_stop": True, "server_scope": scope},
            "execution": {"project_id": project, "session_id": session},
        })

    def job_row(self, job_id: str) -> str:
        return json.dumps(self.daemon.store.job(job_id), sort_keys=True, default=str)

    def close(self):
        self.daemon.close()


def test_force_stop_lease_mismatch_error_never_echoes_lease_values(tmp_path, monkeypatch):
    fx = _SyntheticStopFixture(tmp_path, monkeypatch)
    try:
        project = fx.make_project("t34b-lease", grant_host_control=True)
        fx.register(project=project, session="t34b-sess", pid=99991, port=24567, birth_ms=1000)
        job_id = fx.begin_running_job(project=project, session="t34b-sess", key="t34b-lease-job")
        before_row = fx.job_row(job_id)
        before_events = len(fx.daemon.store.events(job_id))

        refused = fx.cancel(job_id, project=project, session="t34b-sess",
                            scope={"authorized": True, "pid": 99991,
                                   "process_start_epoch_ms": 1000, "lease_id": LEASE_REQ})
        assert refused["success"] is False
        assert refused["error"]["code"] == "UNAUTHORIZED_FORCE_STOP"
        assert refused["data"]["mode"] == "FORCE_STOP_REJECTED"
        assert refused["data"]["engine_stopped"] is False

        # Defect red/green: the client-visible envelope must carry neither lease value.
        blob = json.dumps(refused, sort_keys=True)
        assert LEASE_REQ not in blob
        assert LEASE_AUTH not in blob

        # Negative control: nothing terminated, nothing durable changed.
        assert fx.terminate_calls == []
        assert fx.job_row(job_id) == before_row
        assert len(fx.daemon.store.events(job_id)) == before_events
    finally:
        fx.close()


def test_force_stop_scope_for_another_live_sessions_pid_refused_without_signal(tmp_path, monkeypatch):
    fx = _SyntheticStopFixture(tmp_path, monkeypatch)
    try:
        project_a = fx.make_project("t34b-a", grant_host_control=True)
        project_b = fx.make_project("t34b-b", grant_host_control=True)
        fx.register(project=project_a, session="t34b-sess-a", pid=99991, port=24567, birth_ms=1000)
        fx.register(project=project_b, session="t34b-sess-b", pid=99992, port=24568, birth_ms=2000)
        job_a = fx.begin_running_job(project=project_a, session="t34b-sess-a", key="t34b-job-a")
        job_b = fx.begin_running_job(project=project_b, session="t34b-sess-b", key="t34b-job-b")
        before_a = fx.job_row(job_a)
        before_b = fx.job_row(job_b)

        # The scope names the OTHER session's live, fully matching process identity; the
        # job's own binding must still win and no termination may be attempted.
        refused = fx.cancel(job_a, project=project_a, session="t34b-sess-a",
                            scope={"authorized": True, "pid": 99992,
                                   "process_start_epoch_ms": 2000, "lease_id": LEASE_AUTH})
        assert refused["success"] is False
        assert refused["error"]["code"] == "PROCESS_IDENTITY_MISMATCH"
        assert fx.terminate_calls == []
        assert fx.job_row(job_a) == before_a
        assert fx.job_row(job_b) == before_b
        assert "force_stop_claim" not in fx.daemon.store.job(job_a)["metadata"]
    finally:
        fx.close()


def test_missing_host_control_grant_refusal_is_distinct_and_touches_nothing(tmp_path, monkeypatch):
    fx = _SyntheticStopFixture(tmp_path, monkeypatch)
    try:
        granted = fx.make_project("t34b-granted", grant_host_control=True)
        ungranted = fx.make_project("t34b-ungranted", grant_host_control=False)
        fx.register(project=ungranted, session="t34b-sess-u", pid=99993, port=24569, birth_ms=3000)
        job_id = fx.begin_running_job(project=ungranted, session="t34b-sess-u", key="t34b-job-u")
        before = fx.job_row(job_id)
        before_events = len(fx.daemon.store.events(job_id))
        scope = {"authorized": True, "pid": 99993, "process_start_epoch_ms": 3000,
                 "lease_id": LEASE_AUTH}

        # Same project as the job, but that project has no host_control grant.
        denied = fx.cancel(job_id, project=ungranted, session="t34b-sess-u", scope=scope)
        assert denied["success"] is False
        assert denied["error"]["code"] == "PERMISSION_DENIED"

        # A granted but foreign project envelope must fail closed differently: the job is
        # not bound to that project, so it is not found there at all.
        foreign = fx.cancel(job_id, project=granted, session="t34b-sess-u", scope=scope)
        assert foreign["success"] is False
        assert foreign["error"]["code"] == "NODE_NOT_FOUND"
        assert foreign["error"]["code"] != denied["error"]["code"]

        assert fx.terminate_calls == []
        assert fx.job_row(job_id) == before
        assert len(fx.daemon.store.events(job_id)) == before_events
    finally:
        fx.close()
