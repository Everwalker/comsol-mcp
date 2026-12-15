"""T33 restart-scoped UNKNOWN isolation on the public control routes.

A registered-session UNKNOWN job must not permanently fence provably
independent MCP-owned Servers after the control process is rebuilt over the
same durable SQLite ledger. Every step below goes through public
ControlDaemon.dispatch routes (project.create, session.start, session.connect,
session.disconnect/reconnect, job_status/job_log/job_result/job_reconcile, and
engine dispatch); no test writes the operation store directly, forges
credentials, or registers a context into the session registry to claim a pass.

The submit path freezes the attested owned-Server physical identity (process
birth, owned loopback listener, observed peer socket, and runtime identity) into
each registered-session job binding. The restart gate only treats an unresolved
job as physically distinct when that job-time identity and the current validated
lifecycle row still agree. Blank, malformed, non-launcher, missing, changed, or
stale durable evidence keeps the original conflict, and the damaged-row scenario
below rewrites the row through the production SessionLifecycleStore save path to
show exactly that.

Real software: ControlDaemon, OperationStore on isolated per-scenario SQLite
files, ProjectAuthority, the idempotency ledger, the durable session-lifecycle
store, the UNKNOWN coordination gate, the real OwnedServerLauncher with real
process-birth/listener readback over OS child processes, the real session
scheduler lanes, and the real ManagedBackend/ExecutionService dispatch path.
Deterministic stand-ins (recorded boundaries): the COMSOL Server binary is a
harmless loopback Python child under the production launcher contract; the
attached Java Worker double stands in for PersistentJavaWorker behind the
production connect/session backend; the engine tool callable behind the
registry boundary is deterministic. No COMSOL Server, JVM, engine, signal,
real control home, existing runtime library, credential, or user data is
touched. The restart model is a normal daemon close plus a fresh
ControlDaemon over the same control home (same durable files), matching the
frozen P/recovery33* restart scope.
"""
from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._platform_process import process_identity
from comsol_mcp._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionRuntimeConfig,
    active_session_context,
    session_state_directory,
)
from comsol_mcp._session_lifecycle import new_lifecycle_record
from comsol_mcp._session_server import OwnedServerLauncher, listener_rows


_HARMLESS_CHILDREN: list[subprocess.Popen] = []
_HARMLESS_LOGS: list[object] = []


@pytest.fixture(autouse=True)
def _cleanup_harmless_children():
    yield
    for process in _HARMLESS_CHILDREN:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
    for log in _HARMLESS_LOGS:
        if hasattr(log, "close") and not getattr(log, "closed", True):
            log.close()


def _sleeping_child() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _HARMLESS_CHILDREN.append(process)
    return process


class _LoopbackServerCommand:
    """Production launcher contract with a harmless loopback Python child."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.processes: list[subprocess.Popen] = []

    def __call__(self, command, **options):
        self.commands.append(list(command))
        port_file = command[command.index("-portfile") + 1]
        child = (
            "import http.server, pathlib, socketserver, sys\n"
            "class Quiet(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *args): pass\n"
            "class NumericHTTPServer(http.server.ThreadingHTTPServer):\n"
            "    def server_bind(self):\n"
            "        socketserver.TCPServer.server_bind(self)\n"
            "        self.server_name = '127.0.0.1'\n"
            "        self.server_port = self.server_address[1]\n"
            "server = NumericHTTPServer(('127.0.0.1', 0), Quiet)\n"
            "pathlib.Path(sys.argv[1]).write_text(str(server.server_port), encoding='ascii')\n"
            "server.serve_forever()\n"
        )
        process = subprocess.Popen([sys.executable, "-c", child, port_file], **options)
        log = options.get("stdout")
        if hasattr(log, "close") and hasattr(log, "closed"):
            _HARMLESS_LOGS.append(log)
        _HARMLESS_CHILDREN.append(process)
        self.processes.append(process)
        return process


class _AttachedWorkerDouble:
    """Deterministic stand-in behind the production connect/session-backend boundary."""

    def __init__(self, process: subprocess.Popen, *, tag: str) -> None:
        self._process = process
        self.tag = tag
        self.start_calls = 0
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.close_calls = 0
        self.status_calls: list[str] = []
        self.event_callback = None
        self.current_operation_id = None
        self.metadata = {"pid": process.pid, "instance_id": f"t33-worker-{tag}",
                         "generation": 1, "connected": False, "server": ""}

    def start(self):
        self.start_calls += 1
        return {"status": "HEALTHY", **self.metadata}

    def runtime_metadata(self):
        return dict(self.metadata)

    @contextmanager
    def operation_context(self, operation_id, *, on_request_event=None):
        previous_operation_id = self.current_operation_id
        previous_callback = self.event_callback
        self.current_operation_id = operation_id
        self.event_callback = on_request_event
        try:
            yield
        finally:
            self.current_operation_id = previous_operation_id
            self.event_callback = previous_callback

    def client(self):
        return self

    def connect(self, port, host, **kwargs):
        self.connect_calls += 1
        if self.event_callback:
            self.event_callback({"phase": "submitted", "request_id": kwargs.get("request_id"),
                                 "operation_id": self.current_operation_id, "kind": "connect",
                                 "metadata": {}})
        server = f"{host}:{port}"
        generation = self.metadata["generation"] + 1
        self.metadata.update(generation=generation, connected=True, server=server)
        return {"connected": True, "server": server, "generation": generation,
                "instance_id": self.metadata["instance_id"], "engine_version": "6.4.0.293"}

    def disconnect(self, **kwargs):
        self.disconnect_calls += 1
        if self.event_callback:
            self.event_callback({"phase": "submitted", "request_id": kwargs.get("request_id"),
                                 "operation_id": self.current_operation_id,
                                 "kind": "disconnect", "metadata": {}})
        generation = self.metadata["generation"] + 1
        self.metadata.update(generation=generation, connected=False, server="")
        return {"connected": False, "generation": generation,
                "instance_id": self.metadata["instance_id"]}

    def status(self, request_id, *, timeout_s=1.0):
        self.status_calls.append(request_id)
        return {"ok": False, "request_id": request_id, "status": "UNKNOWN",
                "failure": {"code": "REQUEST_NOT_FOUND"}}

    def close(self):
        self.close_calls += 1
        if self._process.poll() is None:
            self._process.terminate()
        self._process.wait(timeout=5)


class _RestartHarness:
    """One isolated control home whose durable store spans a daemon restart."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.root = tmp_path
        self.home = tmp_path / "control"
        self.workspace_root = tmp_path / "workspaces"
        self.workspace_root.mkdir(parents=True)
        monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
        self.installation = tmp_path / "synthetic-installation"
        (self.installation / "bin/servers/webbridge/conf").mkdir(parents=True)
        (self.installation / "bin/servers/webbridge/conf/server.xml").write_text(
            '<Server><Service><Connector port="2036" address="0.0.0.0" /></Service></Server>',
            encoding="utf-8",
        )
        (self.installation / "bin/comsol").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.installation / "bin/comsol").chmod(0o755)
        self.server_command = _LoopbackServerCommand()
        self.launcher = OwnedServerLauncher(
            process_factory=self.server_command,
            process_identity_reader=process_identity,
            listener_reader=lambda port: listener_rows(port, platform_name=sys.platform),
            platform_name=sys.platform,
            ready_timeout_s=5,
            poll_interval_s=0.02,
        )
        self.engine_calls: list[tuple[str, str]] = []
        self.engine_behaviour: dict[tuple[str, str], str] = {}
        self.workers: dict[tuple[str, str], _AttachedWorkerDouble] = {}
        self._runtime_keys: dict[str, tuple[str, str]] = {}
        self.daemons: list[ControlDaemon] = []

    def runtime_resolver(self, runtime_id, project_id, session_id, _project_root, state_root):
        assert runtime_id == "fixture-runtime"
        session_root = session_state_directory(state_root, project_id, session_id)
        config = SessionRuntimeConfig(
            runtime_id="fixture-runtime", comsol_version="6.4.0.293",
            installation_root=self.installation,
            java_executable=self.root / "jdk/bin/java",
            classpath=(self.installation / "client.jar",),
            preferences_dir=session_root / "preferences",
            session_state_root=state_root,
        )
        # connect_session derives worker_state as <session home>/worker from the
        # same hash-scoped session_state_directory; that path is the stable
        # per-session key across the launcher's preferences rewrite.
        self._runtime_keys[str(session_root / "worker")] = (project_id, session_id)
        return config

    def worker_factory(self, _runtime, worker_state):
        key = self._runtime_keys[str(Path(worker_state))]
        worker = self.workers.get(key)
        if worker is None:
            worker = _AttachedWorkerDouble(_sleeping_child(), tag=key[1])
            self.workers[key] = worker
        return worker

    def peer_observer(self, _worker, port, _metadata):
        return CanonicalSocket("127.0.0.1", port)

    def engine_callable(self, _args):
        context = active_session_context()
        key = (context.project_id, context.session_id)
        self.engine_calls.append(key)
        worker = self.workers.get(key)
        if worker is not None and worker.event_callback is not None:
            request_id = f"{worker.current_operation_id}:t33"
            worker.event_callback({
                "phase": "submitted", "request_id": request_id, "kind": "call",
                "operation_id": worker.current_operation_id,
                "metadata": {"type": "call", "request_id": request_id, "method": "t33EngineProbe"},
            })
        if self.engine_behaviour.get(key) == "lost-after-submit":
            raise RuntimeError("Worker transport disappeared after the request was dispatched")
        return {"success": True, "data": {"engine_calls": len(self.engine_calls)}}

    def open_daemon(self) -> ControlDaemon:
        daemon = ControlDaemon(
            self.home, project_root=self.workspace_root,
            registry={"workflow_info": self.engine_callable},
            session_runtime_resolver=self.runtime_resolver,
            session_worker_factory=self.worker_factory,
            session_peer_observer=self.peer_observer,
            session_server_launcher=self.launcher,
        )
        self.daemons.append(daemon)
        return daemon

    def close(self) -> None:
        for daemon in self.daemons:
            try:
                daemon.close()
            except Exception:
                pass


def _create_project(daemon: ControlDaemon, label: str) -> str:
    response = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": label, "workspace": label,
                      "policy": {"permissions": ["inspect", "project_write", "compute",
                                                 "host_control"]}},
        "execution": {"request_id": f"create-{label}", "idempotency_key": f"create-{label}"},
    })
    assert response["success"] is True, response
    return response["data"]["project"]["project_id"]


def _start_session(daemon: ControlDaemon, project_id: str, key: str) -> dict:
    return daemon.dispatch({
        "operation": "session.start",
        "arguments": {"project_id": project_id, "idempotency_key": key,
                      "runtime_id": "fixture-runtime"},
        "execution": {},
    })


def _connect_session(daemon: ControlDaemon, project_id: str, key: str, *,
                     session_id=None, endpoint=None) -> dict:
    arguments = {"project_id": project_id, "idempotency_key": key,
                 "runtime_id": "fixture-runtime"}
    if session_id is not None:
        arguments["session_id"] = session_id
    if endpoint is not None:
        arguments["endpoint"] = endpoint
    return daemon.dispatch({"operation": "session.connect", "arguments": arguments,
                            "execution": {}})


def _engine_request(project_id: str, session_id: str, key: str) -> dict:
    return {"operation": "workflow_info", "arguments": {},
            "execution": {"project_id": project_id, "session_id": session_id,
                          "request_id": key, "idempotency_key": key}}


def _job_action(daemon: ControlDaemon, operation: str, job_id: str, project_id: str,
                *, extra=None) -> dict:
    arguments = {"job_id": job_id}
    if extra:
        arguments.update(extra)
    return daemon.dispatch({"operation": operation, "arguments": arguments,
                            "execution": {"project_id": project_id}})


def _worker_event_phases(store, job_id: str) -> list[str]:
    events = []
    offset = 0
    while True:
        page = store.events(job_id, offset=offset, limit=1000)
        events.extend(page)
        if len(page) < 1000:
            break
        offset += len(page)
    return [str((event.get("metadata") or {}).get("phase"))
            for event in events if event.get("event") == "worker_request"]


def _owned_start_and_attach(harness: _RestartHarness, daemon: ControlDaemon, label: str):
    project_id = _create_project(daemon, label)
    started = _start_session(daemon, project_id, f"start-{label}")
    assert started["success"] is True, started
    session_id = started["data"]["session_id"]
    endpoint = started["data"]["endpoint"]
    assert started["data"]["server_ownership"] == "mcp_managed"
    connected = _connect_session(daemon, project_id, f"connect-{label}",
                                 session_id=session_id, endpoint=endpoint)
    assert connected["success"] is True, connected
    assert connected["data"]["server_ownership"] == "mcp_managed"
    return project_id, session_id, endpoint, started, connected


@pytest.mark.skipif(sys.platform not in {"darwin", "win32"},
                    reason="exact process/listener proof adapter is supported on Darwin and Windows")
def test_registered_session_unknown_job_does_not_fence_independent_owned_server_after_restart(tmp_path, monkeypatch):
    """The same-ledger chain: durable UNKNOWN stays, an independent owned Server continues."""
    harness = _RestartHarness(tmp_path, monkeypatch)
    try:
        daemon = harness.open_daemon()
        project_id, session_a, endpoint_a, started, _connected = _owned_start_and_attach(
            harness, daemon, "t33-restart-a")
        row_a = daemon.session_lifecycle.get(project_id, session_a)
        assert row_a["state"] == "CONNECTED"
        assert row_a["server_ownership"] == "mcp_managed"
        durable_identity_a = row_a["server_process_identity"]
        assert durable_identity_a == started["data"]["server_process_identity"]
        assert (row_a["worker_epoch"], row_a["worker_instance_id"]) == (
            _connected["data"]["worker_epoch"], _connected["data"]["worker_instance_id"])
        server_process_a = harness.server_command.processes[-1]

        # --- One real pending job: transport lost after the durable request event.
        harness.engine_behaviour[(project_id, session_a)] = "lost-after-submit"
        first = daemon.dispatch(_engine_request(project_id, session_a, "t33-lost-a"))
        assert first["success"] is False, first
        assert first["error"]["code"] == "EXECUTION_STATE_UNKNOWN", first
        assert first["error"]["safe_retry"] is False
        job_a = first["execution"]["job_id"]
        record_a = daemon.store.job(job_a)
        assert record_a["status"] == "UNKNOWN"
        binding_a = record_a["metadata"]["runtime_binding"]
        assert binding_a["kind"] == "registered_session"
        assert (binding_a["project_id"], binding_a["session_id"]) == (project_id, session_a)
        assert (binding_a["worker_epoch"], binding_a["worker_instance_id"]) == (
            row_a["worker_epoch"], row_a["worker_instance_id"])
        assert _worker_event_phases(daemon.store, job_a) == ["submitted"]

        # The job-time identity names the same physical Server that the public
        # session.start receipt named, and the job record stays tied to its own
        # accepted request rather than to a later row value.
        started_identity = started["data"]["server_process_identity"]
        recorded_a = binding_a["server_identity"]
        assert recorded_a["pid"] == started_identity["pid"]
        assert recorded_a["birth"] == started_identity["birth"]
        assert recorded_a["runtime_id"] == started_identity["runtime_id"]
        assert recorded_a["listeners"] == [started_identity["endpoint"]]
        assert recorded_a["observed_peer"] == started_identity["endpoint"]
        assert binding_a["project_id"] == started["data"]["project_id"]
        assert binding_a["session_id"] == started["data"]["session_id"]
        assert binding_a["worker_instance_id"] == row_a["worker_instance_id"]
        assert binding_a["worker_epoch"] == row_a["worker_epoch"]
        job_execution_a = record_a["metadata"]["execution"]
        assert job_execution_a["idempotency_key"] == "t33-lost-a"
        assert job_execution_a["project_id"] == project_id
        assert job_execution_a["session_id"] == session_a
        assert harness.engine_calls == [(project_id, session_a)]

        # Same key before restart: the durable receipt answers with no second dispatch.
        replay_pre = daemon.dispatch(_engine_request(project_id, session_a, "t33-lost-a"))
        assert replay_pre == first
        assert harness.engine_calls == [(project_id, session_a)]

        # --- Control restart: normal close, then a fresh daemon over the same files.
        daemon.close()
        assert (tmp_path / "control" / "operations.sqlite3").is_file()
        # close() must not touch the UNKNOWN job's Server: it stays under management.
        assert server_process_a.poll() is None
        worker_a = harness.workers[(project_id, session_a)]
        assert worker_a.close_calls == 0
        restarted = harness.open_daemon()

        # The original job stays queryable and unchanged after the restart.
        status = _job_action(restarted, "job_status", job_a, project_id)
        assert status["success"] is True and status["data"]["status"] == "UNKNOWN"
        assert status["data"]["operation_id"] == first["execution"]["operation_id"]
        log = _job_action(restarted, "job_log", job_a, project_id, extra={"limit": 50})
        assert [event["event"] for event in log["data"]["events"]] == [
            "RUNNING", "worker_request", "UNKNOWN"]
        assert _worker_event_phases(restarted.store, job_a) == ["submitted"]
        result_a = _job_action(restarted, "job_result", job_a, project_id)
        assert result_a["success"] is False
        assert result_a["data"]["status"] == "UNKNOWN"
        assert restarted.store.job(job_a)["result"] == first

        # Reconcile and session-scoped replay stay fail-closed with zero dispatch.
        reconcile = _job_action(restarted, "job_reconcile", job_a, project_id)
        assert reconcile["success"] is False
        assert reconcile["error"]["code"] == "WORKER_BINDING_UNKNOWN", reconcile
        assert restarted.store.job(job_a)["status"] == "UNKNOWN"
        assert restarted.store.job(job_a)["result"] == first
        replay_gone = restarted.dispatch(_engine_request(project_id, session_a, "t33-lost-a"))
        assert replay_gone["success"] is False
        assert replay_gone["error"]["code"] == "SESSION_NOT_FOUND", replay_gone
        assert restarted.store.job(job_a)["result"] == first
        assert harness.engine_calls == [(project_id, session_a)]
        assert worker_a.status_calls == []

        # A second MCP-owned Server through the public routes: different project,
        # session, Worker, process birth, and listener; engine work must continue.
        project_b, session_b, _endpoint_b, started_b, _connected_b = _owned_start_and_attach(
            harness, restarted, "t33-restart-b")
        follow_up = restarted.dispatch(_engine_request(project_b, session_b, "t33-follow-up"))
        assert follow_up["success"] is True, follow_up
        assert restarted.store.job(follow_up["execution"]["job_id"])["status"] == "SUCCEEDED"
        assert harness.engine_calls == [(project_id, session_a), (project_b, session_b)]
        second = restarted.dispatch(_engine_request(project_b, session_b, "t33-follow-up-2"))
        assert second["success"] is True, second
        assert len(harness.engine_calls) == 3

        # The original UNKNOWN is never rewritten: no replay, no resolution.
        final_a = restarted.store.job(job_a)
        assert final_a["status"] == "UNKNOWN"
        assert final_a["result"] == first
        assert final_a["metadata"]["runtime_binding"] == binding_a
        assert _worker_event_phases(restarted.store, job_a) == ["submitted"]
        assert restarted.store.session_recovery_resolution(job_a) is None
        assert "session_recovery_resolution" not in final_a["metadata"]
        assert harness.engine_calls.count((project_id, session_a)) == 1
        assert worker_a.status_calls == []

        # Reconcile stays fail-closed after independent progress.
        reconcile_after = _job_action(restarted, "job_reconcile", job_a, project_id)
        assert reconcile_after["success"] is False
        assert reconcile_after["error"]["code"] == "WORKER_BINDING_UNKNOWN"

        # Old aliases to the prior physical Server birth stay refused on the
        # public routes, and the durable identity stays untouched.
        reattach = _connect_session(restarted, project_id, "reattach-a-explicit",
                                    session_id=session_a, endpoint=endpoint_a)
        assert reattach["success"] is False
        assert reattach["error"]["code"] == "SERVER_OWNERSHIP_MISMATCH", reattach
        implicit = _connect_session(restarted, project_id, "attach-a-implicit",
                                    endpoint=endpoint_a)
        assert implicit["success"] is False
        assert implicit["error"]["code"] == "SESSION_ID_REQUIRED", implicit
        request = {
            "operation": "session.reconnect",
            "arguments": {"project_id": project_id, "session_id": session_a,
                          "idempotency_key": "reconnect-a"},
            "execution": {},
        }
        reconnect = restarted.dispatch(request)
        assert restarted.dispatch(request) == reconnect
        assert reconnect["success"] is False
        assert reconnect["error"]["code"] == "SERVER_OWNERSHIP_UNKNOWN", reconnect
        reconnect_job = reconnect["execution"]["job_id"]
        assert reconnect["data"]["engine_dispatched"] is False
        assert reconnect["error"]["execution_state_unknown"] is False
        assert reconnect["error"]["safe_retry"] is False
        assert restarted.store.job(reconnect_job)["result"] == reconnect
        again = restarted.dispatch({**request, "arguments": {
            **request["arguments"], "idempotency_key": "reconnect-a-again"}})
        assert again["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert again["error"]["execution_state_unknown"] is False
        assert again["data"]["engine_dispatched"] is False
        assert restarted.store.job(again["execution"]["job_id"])["status"] == "FAILED"
        after_probes = restarted.session_lifecycle.get(project_id, session_a)
        assert after_probes["server_process_identity"] == durable_identity_a
        assert after_probes["worker_epoch"] == row_a["worker_epoch"]
        assert after_probes["worker_instance_id"] == row_a["worker_instance_id"]
        assert len(harness.engine_calls) == 3
        assert harness.engine_calls.count((project_id, session_a)) == 1
        assert restarted.store.job(job_a)["status"] == "UNKNOWN"
        listed = restarted.dispatch({"operation": "job_list", "arguments": {},
                                     "execution": {"project_id": project_id}})
        rows = {row["job_id"]: row["status"] for row in listed["data"]["jobs"]}
        assert rows[reconnect_job] == "FAILED"
        assert {job for job, state in rows.items() if state not in {"SUCCEEDED", "FAILED"}} == {job_a}
        assert after_probes["state"] == "UNKNOWN"
        assert _worker_event_phases(restarted.store, reconnect_job) == []
        assert restarted.store.job(job_a) == final_a
        assert worker_a.close_calls == 0 and worker_a.status_calls == []
        continued = restarted.dispatch(_engine_request(project_b, session_b, "after-rejected-reconnect"))
        assert continued["success"] is True, continued
        assert len(harness.engine_calls) == 4 and harness.engine_calls[-1] == (project_b, session_b)
        assert restarted.store.job(job_a) == final_a
        assert restarted.store.job(job_a)["status"] == "UNKNOWN"
    finally:
        harness.close()


@pytest.mark.skipif(sys.platform not in {"darwin", "win32"},
                    reason="exact process/listener proof adapter is supported on Darwin and Windows")
def test_shared_session_unknown_job_keeps_every_new_engine_lane_fenced_after_restart(tmp_path, monkeypatch):
    """Evidence-poor UNKNOWN (shared endpoint) never gains an independence claim."""
    harness = _RestartHarness(tmp_path, monkeypatch)
    try:
        daemon = harness.open_daemon()
        project_id = _create_project(daemon, "t33-restart-shared")
        shared_endpoint = {"host": "127.0.0.1", "port": 20360}
        connected = _connect_session(daemon, project_id, "connect-shared",
                                     endpoint=shared_endpoint)
        assert connected["success"] is True, connected
        session_shared = connected["data"]["session_id"]
        row = daemon.session_lifecycle.get(project_id, session_shared)
        assert row["server_ownership"] == "shared"
        assert row["server_process_identity"] is None

        harness.engine_behaviour[(project_id, session_shared)] = "lost-after-submit"
        first = daemon.dispatch(_engine_request(project_id, session_shared, "t33-lost-shared"))
        assert first["success"] is False
        assert first["error"]["code"] == "EXECUTION_STATE_UNKNOWN", first
        job_id = first["execution"]["job_id"]
        assert daemon.store.job(job_id)["metadata"]["runtime_binding"]["kind"] == "registered_session"
        assert harness.engine_calls == [(project_id, session_shared)]
        daemon.close()

        restarted = harness.open_daemon()
        assert restarted.store.job(job_id)["status"] == "UNKNOWN"
        project_b, session_b, _endpoint_b, _started_b, _connected_b = _owned_start_and_attach(
            harness, restarted, "t33-shared-fenced")
        blocked = restarted.dispatch(_engine_request(project_b, session_b, "t33-blocked-by-shared"))
        assert blocked["success"] is False
        assert blocked["error"]["code"] == "EXECUTION_STATE_UNKNOWN", blocked
        assert blocked["error"]["message"] == "reconcile unfinished engine work before new operations"
        assert harness.engine_calls == [(project_id, session_shared)]
        reconcile = _job_action(restarted, "job_reconcile", job_id, project_id)
        assert reconcile["success"] is False
        assert reconcile["error"]["code"] == "WORKER_BINDING_UNKNOWN", reconcile
        assert restarted.store.job(job_id)["status"] == "UNKNOWN"
        assert restarted.store.job(job_id)["result"] == first
    finally:
        harness.close()


@pytest.mark.skipif(sys.platform not in {"darwin", "win32"},
                    reason="exact process/listener proof adapter is supported on Darwin and Windows")
@pytest.mark.parametrize("damage", ["blank-birth", "replaced-birth", "advanced-epoch"])
def test_damaged_or_stale_lifecycle_row_cannot_be_read_as_an_independent_server(
        tmp_path, monkeypatch, damage):
    """A durable row that no longer matches the job-time Server stays conflicting.

    The row is rewritten through the production SessionLifecycleStore save
    authority (the same validated path the public session routes use), never
    through the gate or the session registry, and the expectation is refusal.
    The blank-birth variant is a record the shared lifecycle validator accepts,
    which is exactly the shape that must not be read as physical evidence.
    The advanced-epoch variant is a structurally valid row for a later
    connection generation: it names the same physical Server but is no longer
    the record that accepted this job, so it cannot stand in for the job-time
    identity either.
    """
    harness = _RestartHarness(tmp_path, monkeypatch)
    try:
        daemon = harness.open_daemon()
        project_a, session_a, _endpoint_a, started_a, _connected_a = _owned_start_and_attach(
            harness, daemon, "t33-drift-a")
        harness.engine_behaviour[(project_a, session_a)] = "lost-after-submit"
        first = daemon.dispatch(_engine_request(project_a, session_a, "t33-lost-drift"))
        assert first["success"] is False
        assert first["error"]["code"] == "EXECUTION_STATE_UNKNOWN", first
        job_a = first["execution"]["job_id"]
        binding_a = daemon.store.job(job_a)["metadata"]["runtime_binding"]
        recorded = binding_a["server_identity"]
        assert recorded["birth"].startswith("start_epoch_ms:")
        assert recorded["listeners"] and recorded["observed_peer"]["port"]
        assert recorded["pid"] > 0 and recorded["runtime_id"]
        daemon.close()

        restarted = harness.open_daemon()
        assert restarted.store.job(job_a)["status"] == "UNKNOWN"

        # Control in the same scenario: while the row still matches the job-time
        # identity, a provably independent owned Server continues.  Any refusal
        # below is therefore attributable to the row no longer corresponding.
        project_b, session_b, _endpoint_b, _started_b, _connected_b = _owned_start_and_attach(
            harness, restarted, "t33-drift-b")
        allowed = restarted.dispatch(_engine_request(project_b, session_b, "t33-drift-allowed"))
        assert allowed["success"] is True, allowed
        assert restarted.store.job(allowed["execution"]["job_id"])["status"] == "SUCCEEDED"
        assert harness.engine_calls.count((project_b, session_b)) == 1
        row = restarted.session_lifecycle.get(project_a, session_a)
        damaged_identity = dict(row["server_process_identity"])
        if damage == "blank-birth":
            damaged_identity["birth"] = " "
        elif damage == "replaced-birth":
            damaged_identity["birth"] = "start_epoch_ms:1"
            damaged_identity["pid"] = damaged_identity["pid"] + 4096
        else:
            # advanced-epoch: a later connection generation of the same session.
            # The row stays structurally valid and keeps naming the same physical
            # Server, but it is no longer the record that accepted this job.
            assert damaged_identity == row["server_process_identity"]
        damaged = dict(row)
        damaged["server_process_identity"] = damaged_identity
        if damage == "advanced-epoch":
            damaged["worker_epoch"] = row["worker_epoch"] + 1
        saved = restarted.session_lifecycle.save(damaged, expected_revision=row["revision"])
        assert saved["server_process_identity"] == damaged_identity
        # The job still carries the physical identity frozen in at acceptance;
        # it is the durable row that no longer corresponds to it.
        assert (restarted.store.job(job_a)["metadata"]["runtime_binding"] == binding_a)

        # Now the same kind of independent Server must be refused: the durable row
        # no longer names the physical Server this job was accepted on.
        project_c, session_c, _endpoint_c, _started_c, _connected_c = _owned_start_and_attach(
            harness, restarted, "t33-drift-c")
        blocked = restarted.dispatch(_engine_request(project_c, session_c, "t33-drift-blocked"))
        assert blocked["success"] is False
        assert blocked["error"]["code"] == "EXECUTION_STATE_UNKNOWN", blocked
        assert harness.engine_calls.count((project_a, session_a)) == 1
        assert harness.engine_calls.count((project_c, session_c)) == 0
        assert restarted.store.job(job_a)["status"] == "UNKNOWN"
        assert restarted.store.session_recovery_resolution(job_a) is None
    finally:
        harness.close()


def _unit_job_binding(project_id: str, session_id: str, *, epoch: int = 2,
                      instance: str = "w-unit", pid: int = 9101,
                      birth: str = "start_epoch_ms:111", port: int = 31001,
                      runtime_id: str = "fixture-runtime",
                      with_server_identity: bool = True) -> dict:
    """A durable UNKNOWN job record, with or without its job-time Server identity.

    ``server_identity`` is the physical Server evidence the production submit
    path freezes into the binding; jobs accepted before it existed simply lack
    the key, and those must stay fail-closed.
    """
    binding = {"kind": "registered_session", "project_id": project_id,
               "session_id": session_id, "worker_epoch": epoch,
               "worker_instance_id": instance}
    if with_server_identity:
        binding["server_identity"] = {
            "pid": pid, "birth": birth, "runtime_id": runtime_id,
            "listeners": [{"host": "127.0.0.1", "port": port}],
            "observed_peer": {"host": "127.0.0.1", "port": port},
        }
    return {
        "job_id": "job-unit", "operation_id": "op-unit", "status": "UNKNOWN",
        "metadata": {
            "runtime_binding": binding,
            "execution": {"project_id": project_id, "session_id": session_id},
        },
    }
def _unit_lifecycle_row(*, project_id: str, session_id: str, epoch: int, instance: str,
                        pid: int, birth: str, host: str, port: int,
                        ownership: str = "mcp_managed") -> dict:
    endpoint = {"host": host, "port": port}
    identity = None
    if ownership == "mcp_managed":
        identity = {"pid": pid, "birth": birth, "executable": "/synthetic/comsol",
                    "runtime_id": "fixture-runtime", "endpoint": endpoint}
    return new_lifecycle_record(
        project_id=project_id, session_id=session_id, state="CONNECTED",
        runtime_id="fixture-runtime", endpoint=endpoint, client_state="CONNECTED",
        server_state="MCP_MANAGED" if ownership == "mcp_managed" else "SHARED",
        server_ownership=ownership, worker_instance_id=instance, worker_epoch=epoch,
        server_instance_id="unit-server", server_process_identity=identity,
    )


def _unit_live_context(*, project_id: str, session_id: str, host: str, requested_port: int,
                       peer: CanonicalSocket, pid: int, birth: str) -> object:
    from types import SimpleNamespace

    owner = OwnedServerProcessIdentity(
        pid=pid, birth=birth, executable="/synthetic/comsol",
        listener_sockets=(peer,), start_epoch_ms=12345,
    )
    endpoint = SimpleNamespace(host=host, port=requested_port, observed_peer=peer,
                               owned_process=owner)
    return SimpleNamespace(project_id=project_id, session_id=session_id,
                           endpoint=endpoint, server_ownership="mcp_managed",
                           process_identity=owner)


def _unit_daemon(tmp_path) -> ControlDaemon:
    """A daemon used only to call the private decision helpers on given inputs.

    No store rows are written and no context is registered. These are
    rejection-branch checks for the durable-evidence decision; every pass claim
    about coordination behaviour comes from the public-route tests above.
    """
    (tmp_path / "workspaces").mkdir(parents=True, exist_ok=True)
    return ControlDaemon(tmp_path / "control", project_root=tmp_path / "workspaces",
                         registry={})


def test_durable_independence_decision_rejects_alias_mismatch_and_shared_evidence(tmp_path, monkeypatch):
    """Alias, same-birth, shared, and advanced durable evidence stays conflicting."""
    daemon = _unit_daemon(tmp_path)
    try:
        project_id, session_id = "P-unit", "S-unit"
        peer_b = CanonicalSocket("127.0.0.1", 31002)
        context_b = _unit_live_context(project_id="P-other", session_id="S-other",
                                       host="127.0.0.1", requested_port=31002,
                                       peer=peer_b, pid=9202, birth="start_epoch_ms:222")

        rows: dict[tuple[str, str], dict] = {}
        monkeypatch.setattr(daemon.session_lifecycle, "get",
                            lambda p, s: rows.get((p, s)))

        job = _unit_job_binding(project_id, session_id)
        assert daemon._job_registered_session_context_missing(job) is True

        # Clean independence: distinct birth, distinct loopback listener.
        rows[(project_id, session_id)] = _unit_lifecycle_row(
            project_id=project_id, session_id=session_id, epoch=2, instance="w-unit",
            pid=9101, birth="start_epoch_ms:111", host="127.0.0.1", port=31001)
        durable = daemon._durable_job_owned_server_identity(job)
        assert durable is not None
        assert daemon._independent_durable_owned_server(durable, context_b) is True

        def job_and_row(*, pid: int, birth: str, port: int):
            """A job plus the matching durable row for one owned Server birth."""
            paired = _unit_job_binding(project_id, session_id, pid=pid, birth=birth, port=port)
            rows[(project_id, session_id)] = _unit_lifecycle_row(
                project_id=project_id, session_id=session_id, epoch=2, instance="w-unit",
                pid=pid, birth=birth, host="127.0.0.1", port=port)
            return daemon._durable_job_owned_server_identity(paired)

        # The job Server birth equals the live context birth: conflict.
        durable = job_and_row(pid=9202, birth="start_epoch_ms:222", port=31003)
        assert durable is not None
        assert daemon._independent_durable_owned_server(durable, context_b) is False

        # Port reuse: the job Server listener is attested by the live process.
        durable = job_and_row(pid=9101, birth="start_epoch_ms:111", port=31002)
        assert durable is not None
        assert daemon._independent_durable_owned_server(durable, context_b) is False

        # The live observed socket is exactly the one the job Server recorded.
        same_peer = _unit_live_context(project_id="P-other", session_id="S-other",
                                       host="127.0.0.1", requested_port=31002,
                                       peer=CanonicalSocket("127.0.0.1", 31002),
                                       pid=9204, birth="start_epoch_ms:444")
        assert daemon._independent_durable_owned_server(durable, same_peer) is False

        # A live hostname pointing at the job loopback port: conflict.
        durable = job_and_row(pid=9101, birth="start_epoch_ms:111", port=31004)
        alias_context = _unit_live_context(project_id="P-other", session_id="S-other",
                                           host="localhost", requested_port=31004,
                                           peer=CanonicalSocket("127.0.0.1", 31004),
                                           pid=9203, birth="start_epoch_ms:333")
        assert daemon._independent_durable_owned_server(durable, alias_context) is False
        # Durable row no longer names the job Worker epoch or instance: no evidence.
        rows[(project_id, session_id)] = _unit_lifecycle_row(
            project_id=project_id, session_id=session_id, epoch=3, instance="w-unit",
            pid=9101, birth="start_epoch_ms:111", host="127.0.0.1", port=31001)
        assert daemon._durable_job_owned_server_identity(job) is None
        rows[(project_id, session_id)] = _unit_lifecycle_row(
            project_id=project_id, session_id=session_id, epoch=2, instance="w-other",
            pid=9101, birth="start_epoch_ms:111", host="127.0.0.1", port=31001)
        assert daemon._durable_job_owned_server_identity(job) is None

        # Shared endpoint: no physical Server evidence at all.
        rows[(project_id, session_id)] = _unit_lifecycle_row(
            project_id=project_id, session_id=session_id, epoch=2, instance="w-unit",
            pid=9101, birth="start_epoch_ms:111", host="127.0.0.1", port=31001,
            ownership="shared")
        assert daemon._durable_job_owned_server_identity(job) is None

        # A persisted hostname in the owned endpoint is not trustworthy identity.
        rows[(project_id, session_id)] = _unit_lifecycle_row(
            project_id=project_id, session_id=session_id, epoch=2, instance="w-unit",
            pid=9101, birth="start_epoch_ms:111", host="localhost", port=31001)
        assert daemon._durable_job_owned_server_identity(job) is None

        # A live registered context present (even if mismatched) is not this path.
        from comsol_mcp._session_context import SessionContextMissing

        with pytest.raises(SessionContextMissing):
            daemon.session_registry.get(project_id, session_id)
        # Malformed bindings never take the durable fallback.
        broken = _unit_job_binding(project_id, session_id, epoch=0)
        assert daemon._job_registered_session_context_missing(broken) is False
        broken_kind = _unit_job_binding(project_id, session_id)
        broken_kind["metadata"]["runtime_binding"]["kind"] = "default_backend"
        assert daemon._job_registered_session_context_missing(broken_kind) is False
    finally:
        daemon.close()


def test_durable_independence_requires_job_time_identity_and_an_unchanged_row(tmp_path, monkeypatch):
    """Missing, blank, malformed, impossible, changed, or damaged evidence fails closed.

    The reviewer gap is that a persisted row can pass structural validation while
    naming no trustworthy physical Server, and that the latest row says nothing
    about the Server that accepted an older job.  Both are checked here as
    rejection branches only; no route pass is claimed.
    """
    daemon = _unit_daemon(tmp_path)
    try:
        project_id, session_id = "P-unit", "S-unit"
        rows: dict[tuple[str, str], dict] = {}
        read_rows = lambda p, s: rows.get((p, s))
        monkeypatch.setattr(daemon.session_lifecycle, "get", read_rows)

        def row(**over):
            base = {"project_id": project_id, "session_id": session_id, "epoch": 2,
                    "instance": "w-unit", "pid": 9101, "birth": "start_epoch_ms:111",
                    "host": "127.0.0.1", "port": 31001}
            base.update(over)
            return _unit_lifecycle_row(**base)

        rows[(project_id, session_id)] = row()

        # A job accepted before the job-time identity existed has no evidence.
        legacy = _unit_job_binding(project_id, session_id, with_server_identity=False)
        assert daemon._durable_job_owned_server_identity(legacy) is None

        job = _unit_job_binding(project_id, session_id)
        assert daemon._durable_job_owned_server_identity(job) is not None

        # Blank or non-launcher birth forms in the job-time record.
        for bad in (" ", "", "111", "start_epoch_ms:0", "start_epoch_ms:abc",
                    " start_epoch_ms:111", "start_epoch_ms:111 ", "start_epoch_ms:-3"):
            broken = _unit_job_binding(project_id, session_id, birth=bad)
            assert daemon._durable_job_owned_server_identity(broken) is None, bad

        # Blank or padded Worker instance and project identifiers.
        for bad_id in (" ", "", "w-unit ", " w-unit"):
            broken = _unit_job_binding(project_id, session_id, instance=bad_id)
            assert daemon._durable_job_owned_server_identity(broken) is None, bad_id
            assert daemon._job_registered_session_context_missing(broken) is False, bad_id
        blank_project = _unit_job_binding(" ", session_id)
        assert daemon._durable_job_owned_server_identity(blank_project) is None

        # A listener inventory the owned-Server launcher could not have produced.
        for bad_listeners in ([], [{"host": "10.0.0.1", "port": 31001}],
                              [{"host": "::1", "port": 31001}],
                              [{"host": "localhost", "port": 31001}],
                              [{"host": "127.0.0.1", "port": 0}],
                              [{"host": "127.0.0.1", "port": 70000}],
                              [{"host": " ", "port": 31001}]):
            broken = _unit_job_binding(project_id, session_id)
            broken["metadata"]["runtime_binding"]["server_identity"]["listeners"] = bad_listeners
            assert daemon._durable_job_owned_server_identity(broken) is None, bad_listeners
        for bad_peer in ({}, {"host": "10.0.0.1", "port": 31001},
                         {"host": "127.0.0.1", "port": 39999}, {"host": "x", "port": 31001}):
            broken = _unit_job_binding(project_id, session_id)
            broken["metadata"]["runtime_binding"]["server_identity"]["observed_peer"] = bad_peer
            assert daemon._durable_job_owned_server_identity(broken) is None, bad_peer
        for bad_runtime in (None, "", " ", "other-runtime"):
            broken = _unit_job_binding(project_id, session_id, runtime_id=bad_runtime)
            assert daemon._durable_job_owned_server_identity(broken) is None, bad_runtime

        # No row at all, or a row that cannot be read.
        rows.pop((project_id, session_id))
        assert daemon._durable_job_owned_server_identity(job) is None
        rows[(project_id, session_id)] = row()
        assert daemon._durable_job_owned_server_identity(job) is not None
        monkeypatch.setattr(daemon.session_lifecycle, "get",
                            lambda p, s: (_ for _ in ()).throw(RuntimeError("damaged row")))
        assert daemon._durable_job_owned_server_identity(job) is None
        monkeypatch.setattr(daemon.session_lifecycle, "get", read_rows)

        # The row names a different physical Server than the job-time record:
        # changed, replaced, stale, or structurally valid but blank birth.
        for variant in (row(pid=9102), row(birth="start_epoch_ms:999"), row(birth=" "),
                        row(port=31009), row(host="10.0.0.1"), row(host="localhost")):
            rows[(project_id, session_id)] = variant
            assert daemon._durable_job_owned_server_identity(job) is None, variant

        # A row whose runtime identity differs from the job-time runtime.
        drifted = row()
        drifted["runtime_id"] = "other-runtime"
        drifted["server_process_identity"]["runtime_id"] = "other-runtime"
        rows[(project_id, session_id)] = drifted
        assert daemon._durable_job_owned_server_identity(job) is None
    finally:
        daemon.close()
