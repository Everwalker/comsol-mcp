"""Control routing regressions. No test in this module contacts COMSOL."""
from contextlib import nullcontext

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._managed_backend import ManagedBackend, EXTERNAL_CHANGE_DETECTION_CAPABILITY
from comsol_mcp._operation_store import OperationStore


@pytest.mark.parametrize("target", ["component", "dataset"])
@pytest.mark.parametrize("mode", ["missing", "empty", "malformed", "refused", "unknown"])
def test_node_inspect_checks_remote_collection_before_tagged_lookup(tmp_path, target, mode):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []
    missing = "no_such_component" if target == "component" else "no_such_dataset"

    def handle(name):
        return {"$worker_handle": name, "generation": 71, "java_type": "ModelEntityList"}

    def transport(body, **_kwargs):
        kind, receiver, method, args = (body.get("type"), body.get("handle"),
                                        body.get("method"), body.get("args", []))
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model")
        elif (receiver, method, args) == ("model", "result", []):
            value = handle("result")
        elif (receiver, method) in {("model", "component"), ("result", "dataset")} and args == []:
            value = handle("collection")
        elif (receiver, method) == ("collection", "tags"):
            if mode == "unknown":
                return {**reply, "ok": False, "status": "FAILED", "failure": {
                    "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}}
            if mode == "refused":
                # Verbatim pre-invocation gate envelope the compiled Worker
                # publishes when its own METHODS allow-list refuses a name:
                # nothing reached Method.invoke(...), so the engine execution
                # state is observed and unchanged.
                return {**reply, "ok": False, "status": "FAILED", "failure": {
                    "code": "METHOD_REJECTED", "execution_state_unknown": False,
                    "post_dispatch": False, "safe_retry": False,
                    "allowlist_rejected": True, "pre_invocation_refusal": True}}
            value = {"missing": ["existing"], "empty": [], "malformed": "not-a-list"}[mode]
        else:
            raise AssertionError(f"blind tagged lookup or unexpected call: {calls[-1]}")
        return {**reply, "ok": True, "status": "SUCCEEDED", "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    backend = object.__new__(ManagedBackend)
    backend.worker = worker
    segments = ([{"collection": "component", "tag": missing}] if target == "component" else
                [{"accessor": "result"}, {"collection": "dataset", "tag": missing}])
    run = lambda: backend._dispatch_with_witness(
        "node.inspect", lambda: backend._run_g2_action(
            "node.inspect", "Model", {"path": {"segments": segments}}, "job"), effect="inspect")

    if mode == "unknown":
        with pytest.raises(JavaWorkerError) as raised:
            run()
        assert _worker_failure_unknown(raised.value)
        assert calls[-1][1:3] == ("collection", "tags")
    else:
        envelope = run()
        assert envelope["success"] is False
        assert envelope["error"]["code"] == ("NODE_NOT_FOUND" if mode in {"missing", "empty"} else "ENGINE_CALL_FAILED")
        assert envelope["error"]["stage"] == "validation"
        if mode in {"missing", "empty"}:
            assert f"the engine reports {target}=" in envelope["error"]["message"]
        witness = envelope["data"]["witness"]
        assert witness["mutation_issued"] is False and witness.get("unknown_worker_replies", 0) == 0
    assert not any(method == target and args == [missing] for _, _, method, args in calls)


def test_node_inspect_rejects_malformed_allowlist_refusal_as_unknown(tmp_path):
    """A refusal claim without the full pre-invocation proof must stay unresolved."""
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []

    def handle(name):
        return {"$worker_handle": name, "generation": 71, "java_type": "ModelEntityList"}

    def transport(body, **_kwargs):
        kind, receiver, method, args = (body.get("type"), body.get("handle"),
                                        body.get("method"), body.get("args", []))
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model")
        elif (receiver, method) == ("model", "component") and args == []:
            value = handle("collection")
        elif (receiver, method) == ("collection", "tags"):
            # Names an allow-list gate code but omits post_dispatch and both
            # pre-invocation markers, so nothing proves the engine was spared.
            return {**reply, "ok": False, "status": "FAILED", "failure": {
                "code": "METHOD_REJECTED", "execution_state_unknown": False}}
        else:
            raise AssertionError(f"blind tagged lookup or unexpected call: {calls[-1]}")
        return {**reply, "ok": True, "status": "SUCCEEDED", "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    backend = object.__new__(ManagedBackend)
    backend.worker = worker
    run = lambda: backend._dispatch_with_witness(
        "node.inspect", lambda: backend._run_g2_action(
            "node.inspect", "Model", {"path": {"segments": [
                {"collection": "component", "tag": "no_such_component"}]}}, "job"), effect="inspect")

    with worker.operation_context("malformed-allowlist-refusal"):
        with pytest.raises(JavaWorkerError) as raised:
            run()
        assert _worker_failure_unknown(raised.value) is True
        assert raised.value.reply["execution_state_unknown"] is True
        assert raised.value.reply["safe_retry"] is False
        assert worker.__dict__.get("_unknown_operations") == {
            "malformed-allowlist-refusal": raised.value}
        observed = len(calls)
        with pytest.raises((JavaWorkerError, ExecutionContractError)) as blocked:
            run()
        assert _worker_failure_unknown(blocked.value) is True
        assert len(calls) == observed


def test_node_inspect_stops_on_unknown_remote_accessor(tmp_path):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []
    def transport(body, **_kwargs):
        calls.append(body)
        reply = {"request_id": body["request_id"], "type": body["type"]}
        if body["type"] == "model":
            return {**reply, "ok": True, "status": "SUCCEEDED", "result": {
                "$worker_handle": "model", "generation": 71, "java_type": "Model"}}
        assert body["method"] == "result"
        return {**reply, "ok": False, "status": "FAILED", "failure": {
            "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}}

    backend = object.__new__(ManagedBackend)
    backend.worker = _persistent_worker_with_stub(tmp_path, transport)
    with pytest.raises((JavaWorkerError, ExecutionContractError)) as raised:
        backend._dispatch_with_witness("node.inspect", lambda: backend._run_g2_action(
            "node.inspect", "Model", {"path": {"segments": [
                {"accessor": "result"}, {"collection": "dataset", "tag": "missing"}]}}, "job"),
            effect="inspect")
    assert _worker_failure_unknown(raised.value)
    assert [body.get("method") for body in calls] == [None, "result"]


@pytest.mark.parametrize("operation", ["dataset.inspect", "study.inspect", "plot.view_manage", "plot.update"])
@pytest.mark.parametrize("fault", ["missing", "unknown"])
def test_g3_inspectors_refuse_missing_remote_children_before_get(tmp_path, operation, fault):
    from comsol_mcp import _g3_results, _g3_w16, _g3_w18
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []
    missing = "no_such_child"

    def handle(name):
        return {"$worker_handle": name, "generation": 71, "java_type": "Feature"}

    def transport(body, **_kwargs):
        kind, receiver, method, args = (body.get("type"), body.get("handle"),
                                        body.get("method"), body.get("args", []))
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model")
        elif (receiver, method) == ("model", "result"):
            value = handle("result")
        elif (receiver, method) in {("model", "view"), ("model", "study"),
                                    ("result", "dataset"), ("plot", "feature")} and args == []:
            value = handle("children")
        elif (receiver, method) == ("result", "tags") and operation == "plot.update":
            value = ["pg1"]
        elif (receiver, method, args) == ("result", "get", ["pg1"]):
            value = handle("plot")
        elif (receiver, method) == ("children", "tags"):
            if fault == "unknown":
                return {**reply, "ok": False, "status": "FAILED", "failure": {
                    "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}}
            value = []
        else:
            raise AssertionError(f"unexpected or blind child get: {calls[-1]}")
        return {**reply, "ok": True, "status": "SUCCEEDED", "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    path = {"segments": [{"accessor": "result"}, {"collection": "dataset", "tag": missing}]}
    callbacks = {
        "dataset.inspect": lambda: _g3_results.dataset_inspect(worker, "Model", {"path": path}),
        "study.inspect": lambda: _g3_w16.study_inspect(worker, "Model", {"path": {
            "segments": [{"collection": "study", "tag": missing}]}}),
        "plot.view_manage": lambda: _g3_w18.plot_view_manage(worker, "Model", {"action": "inspect", "path": missing}),
        "plot.update": lambda: _g3_w18.plot_update(worker, "Model", {"path": f"pg1/{missing}", "properties": {}}),
    }
    run = lambda: ManagedBackend._dispatch_with_witness(operation, callbacks[operation], effect="inspect")
    if fault == "unknown":
        with pytest.raises((JavaWorkerError, ExecutionContractError)) as raised:
            run()
        assert _worker_failure_unknown(raised.value)
        assert calls[-1][1:3] == ("children", "tags")
    elif operation == "plot.view_manage":
        envelope = run()
        assert envelope["success"] is False
        assert envelope["error"]["code"] == "NODE_NOT_FOUND"
        assert envelope["error"]["stage"] == "validation"
        witness = envelope["data"]["witness"]
        assert witness["mutation_issued"] is False
        assert witness.get("unknown_worker_replies", 0) == 0
    else:
        envelope = run()
        assert envelope["success"] is False and envelope["error"]["code"] == "NODE_NOT_FOUND"
        assert envelope["error"]["stage"] == "validation"
        assert envelope["data"]["witness"].get("unknown_worker_replies", 0) == 0
    assert not any(method == "get" and args == [missing] for _, _, method, args in calls)


def test_managed_worker_handle_remains_valid_after_extraneous_task_generation(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from comsol_mcp._java_worker import JavaWorkerPaths, PersistentJavaWorker, RemoteJava

    frames = []
    class Stream:
        def write(self, data):
            self.body = json.loads(data)
            if "type" in self.body: frames.append(self.body)
            return len(data)
        def flush(self): pass
        def readline(self):
            if "type" not in self.body: return b'{"ok":true,"type":"authenticated","generation":1}\n'
            return json.dumps({"ok": True, "request_id": self.body["request_id"], "type": "call",
                               "status": "SUCCEEDED", "result": "value", "generation": 99}).encode() + b"\n"
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, *_args): pass
        def makefile(self, *_args): return Stream()
    monkeypatch.setattr("comsol_mcp._java_worker.socket.create_connection", lambda *_a, **_kw: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk", project_root=tmp_path),
                                  state_dir=tmp_path / "worker")
    worker._port, worker._generation, worker._token = 32123, 1, "synthetic"
    worker.state_dir.mkdir()
    endpoint = worker.state_dir / "worker_endpoint.json"
    endpoint.write_text('{"generation":1}')
    backend = ManagedBackend(tmp_path / "backend", SimpleNamespace(get_metadata=lambda *_: None),
                             worker=worker, project_root=tmp_path, registry={})
    handle = RemoteJava(backend.worker, "model", 1)
    try:
        assert handle._call("first") == "value"
        assert handle._call("second") == "value"
        assert [frame["method"] for frame in frames] == ["first", "second"]
        assert worker.generation == json.loads(endpoint.read_text())["generation"] == 1
    finally:
        backend.close()


def test_connect_does_not_publish_success_when_final_worker_health_is_unknown(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerPaths, PersistentJavaWorker

    worker = PersistentJavaWorker(JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk", project_root=tmp_path),
                                  state_dir=tmp_path / "worker")
    worker._generation, worker._port = 1, 32123
    monkeypatch.setattr(worker, "start", lambda: None)
    frames = []
    def request(body, **_kwargs):
        frames.append(body["type"])
        reply = {"ok": True, "status": "HEALTHY", "generation": 1, "instance_id": "synthetic",
                 "connected": True, "server": "127.0.0.1:32001"}
        if len(frames) == 3:
            reply["execution_state_unknown"] = True
        return reply
    monkeypatch.setattr(worker, "_request", request)
    backend = ManagedBackend(tmp_path / "backend", SimpleNamespace(get_metadata=lambda *_: None),
                             worker=worker, project_root=tmp_path, registry={})
    try:
        with pytest.raises(JavaWorkerError) as raised:
            backend.connect({"host": "127.0.0.1", "port": 32001}, "connect-unknown", None)
        assert raised.value.execution_state_unknown is True
        assert raised.value.reply["status"] == "HEALTHY"
        assert raised.value.reply["server"] == "127.0.0.1:32001"
        assert backend.cached["connected"] is False
        assert backend.service is None
        with worker.operation_context("connect-unknown"):
            with pytest.raises(JavaWorkerError) as blocked:
                worker.health()
            assert blocked.value is raised.value
        assert frames == ["health", "health", "health"]
    finally:
        backend.close()


def test_loopback_nested_health_unknown_stops_managed_connect(tmp_path, monkeypatch):
    import json
    import socket
    import threading
    from types import SimpleNamespace
    from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerPaths, PersistentJavaWorker

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(3)
    listener.settimeout(3)
    frames, errors = [], []

    def serve():
        try:
            for index in range(3):
                conn, _ = listener.accept()
                with conn, conn.makefile("rwb") as stream:
                    assert json.loads(stream.readline())["token"] == "synthetic"
                    stream.write(b'{"ok":true,"type":"authenticated","generation":1}\n')
                    stream.flush()
                    request = json.loads(stream.readline())
                    frames.append(request["type"])
                    reply = {"ok": True, "status": "HEALTHY", "generation": 1,
                             "instance_id": "synthetic", "connected": True,
                             "server": "127.0.0.1:32001"}
                    if index == 2:
                        reply["details"] = {"execution_state_unknown": True}
                    stream.write(json.dumps(reply).encode() + b"\n")
                    stream.flush()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    worker = PersistentJavaWorker(JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk", project_root=tmp_path),
                                  state_dir=tmp_path / "worker")
    worker._generation, worker._port, worker._token = 1, listener.getsockname()[1], "synthetic"
    monkeypatch.setattr(worker, "start", lambda: None)
    backend = ManagedBackend(tmp_path / "backend", SimpleNamespace(get_metadata=lambda *_: None),
                             worker=worker, project_root=tmp_path, registry={})
    try:
        with pytest.raises(JavaWorkerError) as raised:
            backend.connect({"host": "127.0.0.1", "port": 32001}, "loopback-health", None)
        assert raised.value.execution_state_unknown is True
        assert raised.value.reply["details"]["execution_state_unknown"] is True
        assert backend.cached["connected"] is False
        assert backend.service is None
        with worker.operation_context("loopback-health"):
            with pytest.raises(JavaWorkerError) as blocked:
                worker.health()
            assert blocked.value is raised.value
        thread.join(timeout=3)
        assert not thread.is_alive() and not errors
        assert frames == ["health", "health", "health"]
    finally:
        backend.close()
        listener.close()
        thread.join(timeout=3)


def test_connect_session_rejects_unknown_connect_result_before_followup_health(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerPaths, PersistentJavaWorker
    from comsol_mcp._managed_backend import SessionConnectFailure
    from comsol_mcp._session_context import CanonicalSocket, SessionRuntimeConfig

    worker = PersistentJavaWorker(JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk", project_root=tmp_path),
                                  state_dir=tmp_path / "worker")
    worker._generation, worker._port = 1, 32123
    frames, health = [], []
    def request(body, **_kwargs):
        frames.append(body["type"])
        return {"ok": True, "status": "SUCCEEDED", "type": "connect", "request_id": body["request_id"],
                "result": {"connected": True, "server": "127.0.0.1:32001", "generation": 2,
                           "instance_id": "synthetic", "engine_version": "6.4.0.293",
                           "execution_state_unknown": True}}
    def metadata():
        health.append("health")
        return {"instance_id": "synthetic", "generation": 1, "connected": False, "server": ""}
    monkeypatch.setattr(worker, "_request", request)
    monkeypatch.setattr(worker, "runtime_metadata", metadata)
    monkeypatch.setattr("comsol_mcp._java_worker.check_legacy_lock", lambda *_args, **_kwargs: None)
    runtime = SessionRuntimeConfig(runtime_id="synthetic", comsol_version="6.4.0.293",
        installation_root=tmp_path / "comsol", java_executable=tmp_path / "jdk/bin/java",
        classpath=(tmp_path / "synthetic.jar",), preferences_dir=tmp_path / "preferences",
        session_state_root=tmp_path / "sessions")
    backend = ManagedBackend(tmp_path / "backend", SimpleNamespace(get_metadata=lambda *_: None),
                             registry={}, project_root=tmp_path,
                             session_peer_observer=lambda *_: CanonicalSocket("127.0.0.1", 32001))
    try:
        with pytest.raises(SessionConnectFailure) as raised:
            backend.connect_session(runtime=runtime, project_id="project", session_id="session",
                host="127.0.0.1", port=32001, operation_id="connect-op", request_id="connect-request",
                event_callback=None, existing_worker=worker)
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN" and raised.value.uncertain
        assert backend.cached["connected"] is False
        assert frames == ["connect"] and health == ["health"]
        with worker.operation_context("connect-op"):
            with pytest.raises(JavaWorkerError):
                worker.health()
        assert frames == ["connect"]
    finally:
        backend.close()


@pytest.mark.parametrize("consumer", ["runtime", "export", "runtime_control"])
def test_runtime_metadata_consumers_do_not_downgrade_unknown(tmp_path, monkeypatch, consumer):
    from types import SimpleNamespace
    from comsol_mcp import _g3_exports, _g3_runtime, _runtime_control, _runtime_installation
    from comsol_mcp._java_worker import JavaWorkerError

    error = JavaWorkerError("health unresolved", reply={"status": "HEALTHY", "execution_state_unknown": True})
    def unknown():
        raise error
    worker = SimpleNamespace(runtime_metadata=unknown, paths=SimpleNamespace(comsol_root=tmp_path))
    if consumer == "runtime":
        invoke = lambda: _g3_runtime._worker_identity(worker)
    elif consumer == "export":
        invoke = lambda: _g3_exports._runtime_identity(worker, {"runtime_identity": {"connected": True}})
    else:
        monkeypatch.setattr(_runtime_installation, "runtime_id_for_root", lambda _root: "runtime-test")
        invoke = lambda: _runtime_control._validate_bound_runtime(
            worker, SimpleNamespace(endpoint_key="127.0.0.1:1"), "runtime-test")
    with pytest.raises(JavaWorkerError) as raised:
        invoke()
    assert raised.value is error


@pytest.mark.parametrize("platform", ["posix", "windows"])
@pytest.mark.parametrize("primary", [False, True])
def test_project_root_scope_reports_unconfirmed_release(tmp_path, monkeypatch, platform, primary):
    import os
    from types import SimpleNamespace
    from comsol_mcp import _project_root as project_root

    if platform == "posix" and os.name == "nt":
        pytest.skip("POSIX directory descriptors are unavailable")
    store = OperationStore(tmp_path / "operations.sqlite3")
    backend = ManagedBackend(tmp_path / "backend", store, registry={})
    stages = []
    try:
        with monkeypatch.context() as injection:
            if platform == "posix":
                binding = project_root.open_project_root_binding(tmp_path)
                descriptor = binding._fd
                os_close = project_root.os.close

                def fail_close(fd):
                    if fd == descriptor:
                        os_close(fd)
                        raise OSError("injected root close failure")
                    return os_close(fd)

                injection.setattr(project_root.os, "close", fail_close)
            else:
                def fail_close(_handle):
                    raise OSError("injected root close failure")

                binding = project_root.ProjectRootBinding(
                    tmp_path, (1, 2), api=SimpleNamespace(close=fail_close), handles=[object()])
            binding._artifact_local_stage_receipt = stages.append
            with pytest.raises(ExecutionContractError) as raised:
                with backend.project_root_scope(binding):
                    if primary:
                        raise RuntimeError("injected publication failure")
            assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
            assert raised.value.details["cleanup_status"] == "UNCONFIRMED"
            assert stages == ["ROOT_RELEASE_UNCONFIRMED"]
    finally:
        backend.close()
        store.close()


@pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("failure", ["posix_close", "helper_raises"])
def test_project_root_scope_preserves_interrupt_on_unconfirmed_release(
        tmp_path, monkeypatch, interrupt_type, failure):
    import os
    from comsol_mcp import _project_root as project_root

    if os.name == "nt":
        pytest.skip("POSIX directory descriptors are unavailable")
    store = OperationStore(tmp_path / "operations.sqlite3")
    backend = ManagedBackend(tmp_path / "backend", store, registry={})
    binding = project_root.open_project_root_binding(tmp_path)
    stages = []
    binding._artifact_local_stage_receipt = stages.append
    interruption = interrupt_type("injected interruption")
    try:
        with monkeypatch.context() as injection:
            if failure == "posix_close":
                descriptor = binding._fd
                os_close = project_root.os.close

                def fail_close(fd):
                    if fd == descriptor:
                        os_close(fd)
                        raise OSError("injected root close failure")
                    return os_close(fd)

                injection.setattr(project_root.os, "close", fail_close)
            else:
                def fail_helper(binding, primary_error):
                    assert primary_error is interruption
                    binding.close()
                    raise OSError("injected close helper failure")

                injection.setattr(project_root, "close_binding_releasing", fail_helper)
            with pytest.raises(interrupt_type) as raised:
                with backend.project_root_scope(binding):
                    raise interruption
        assert raised.value is interruption
        assert stages == ["ROOT_RELEASE_UNCONFIRMED"]
    finally:
        backend.close()
        store.close()


def test_project_root_scope_preserves_interrupt_on_clean_release(tmp_path):
    from comsol_mcp import _project_root as project_root

    store = OperationStore(tmp_path / "operations.sqlite3")
    backend = ManagedBackend(tmp_path / "backend", store, registry={})
    binding = project_root.open_project_root_binding(tmp_path)
    stages = []
    binding._artifact_local_stage_receipt = stages.append
    interruption = KeyboardInterrupt("injected interruption")
    try:
        with pytest.raises(KeyboardInterrupt) as raised:
            with backend.project_root_scope(binding):
                raise interruption
        assert raised.value is interruption
        assert stages == ["ROOT_RELEASE_CONFIRMED"]
    finally:
        backend.close()
        store.close()


@pytest.mark.parametrize("failure", ["directory", "publication", "metadata"])
def test_artifact_register_wrapper_classifies_local_failure_by_stage(tmp_path, monkeypatch, failure):
    from comsol_mcp import _artifact_store as artifacts
    from tests.test_artifact_preview import _new_daemon

    daemon, project_id, root = _new_daemon(tmp_path)
    (root / "inputs" / "fixture.bin").write_bytes(b"fix9a local registration")
    key = "fix9a-" + failure
    if failure == "directory":
        def fail_directory(*args, **kwargs):
            raise artifacts._RegisteredDirectoryFailure(
                PermissionError("injected directory failure"), created=1, create_attempted=True)
        monkeypatch.setattr(artifacts, "_ensure_pinned_registered_directory", fail_directory)
    elif failure == "publication":
        publish = artifacts._publish_project_chunks_no_clobber
        def fail_after_publication(*args, **kwargs):
            publish(*args, **kwargs)
            raise OSError("injected after publication")
        monkeypatch.setattr(artifacts, "_publish_project_chunks_no_clobber", fail_after_publication)
    else:
        def fail_metadata(*args, **kwargs):
            raise OSError("injected metadata failure")
        monkeypatch.setattr(daemon.store, "register_artifact_if_absent", fail_metadata)
    try:
        result = daemon.dispatch({
            "operation": "operation_call",
            "arguments": {"operation_id": "artifact.register", "arguments": {
                "project_id": project_id, "idempotency_key": key,
                "path": "inputs/fixture.bin", "role": "test", "classification": "synthetic"}},
            "execution": {"project_id": project_id, "request_id": key, "idempotency_key": key},
        })
        assert result["success"] is False, result
        job = daemon.store.job(result["execution"]["job_id"])
        events = daemon.store.events(job["job_id"])
        assert not [event for event in events if event["event"] == "worker_request"]
        stages = [event["metadata"] for event in events if event["event"] == "ArtifactRegisterLocalStage"]
        assert stages[-1]["stage"] == "ROOT_RELEASE_CONFIRMED"
        assert stages[-1]["worker_dispatch"] == "NO_WORKER_DISPATCH"
        assert result["error"]["safe_retry"] is False
        if failure == "directory":
            assert job["status"] == "FAILED"
            assert result["error"]["code"] == "ARTIFACT_DIRECTORY_ERROR"
            assert result["data"]["engine_dispatched"] is False
            assert result["data"]["directory_creation"] == "MAY_REMAIN"
            assert result["data"]["directory_handles"] == "RELEASED"
            assert stages[-1]["publication"] == "NOT_STARTED"
        else:
            assert job["status"] == "UNKNOWN"
            assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
            assert stages[-1]["publication"] in {"IN_PROGRESS", "COMPLETE"}
    finally:
        daemon.close()


def test_g3_save_directory_failure_after_worker_stays_unknown(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from comsol_mcp import _artifact_store as artifacts
    from comsol_mcp import _g3_managed_models as models
    from comsol_mcp._execution_contract import ExecutionContractError
    from comsol_mcp._project_root import open_project_root_binding
    from tests.test_t37_remaining_call_sites_batch2 import _context

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "out").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    context = _context(root, store, binding)
    calls = []

    class Model:
        @property
        def java(self):
            return self

        def _call(self, method, *args):
            if method == "getFilePath":
                return ""
            assert method == "saveModelPackage"
            calls.append(method)
            Path(args[0]).write_bytes(b"synthetic model copy")
            return {"saved": True}

    monkeypatch.setattr(models, "_model_state", lambda *_: (None, None, None))
    def fail(*_args, **_kwargs):
        raise artifacts._RegisteredDirectoryFailure(PermissionError("injected"), created=1, create_attempted=True)
    monkeypatch.setattr(artifacts, "_ensure_pinned_registered_directory", fail)
    worker = SimpleNamespace(client=lambda: SimpleNamespace(model=lambda _tag: Model()))
    try:
        with pytest.raises(ExecutionContractError) as raised:
            models.save_model(worker, "m", {"destination": "out/example.mph", "overwrite": False,
                                           "_managed_context": context})
        assert calls == ["saveModelPackage"]
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert raised.value.details["safe_retry"] is False
    finally:
        binding.close()
        store.close()


class Snapshot:
    def model_snapshot(self, tag):
        return {"model_tag": tag, "fingerprint": "fp", "external_event_counter": 0}


class EmptyInventoryModel:
    def func(self): return self
    def component(self): return self
    def tags(self): return []


@pytest.mark.parametrize("reply_kind", ["terminal", "unknown", "nested-unknown", "running", "timeout", "malformed", "mismatch"])
def test_validation_refusal_requires_terminal_worker_reads(monkeypatch, reply_kind):
    from comsol_mcp._execution_contract import PreWriteRefusal
    from comsol_mcp._java_worker import JavaWorkerTimeout, PersistentJavaWorker

    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._known_requests = {}
    monkeypatch.setattr(worker, "_emit_request_event", lambda *args, **kwargs: None)
    def request(body, **kwargs):
        if reply_kind == "timeout":
            raise JavaWorkerTimeout("timeout", reply={"status": "UNKNOWN", "execution_state_unknown": True})
        reply = {"request_id": body["request_id"], "type": body["type"], "ok": True,
                 "status": "RUNNING" if reply_kind == "running" else "SUCCEEDED", "result": []}
        if reply_kind == "unknown":
            reply.update(ok=False, status="FAILED", failure={"code": "ENGINE_CALL_FAILED", "execution_state_unknown": True})
        elif reply_kind == "nested-unknown":
            reply.update(ok=False, status="FAILED", failure={"code": "ENGINE_CALL_FAILED",
                         "details": {"execution_state_unknown": True}})
        elif reply_kind == "malformed":
            reply.pop("ok")
        elif reply_kind == "mismatch":
            reply["request_id"] = "different-request"
        return reply
    monkeypatch.setattr(worker, "_request", request)
    def callback():
        try:
            worker.submit("call", {"method": "getOuterSolnum", "args": []})
        except JavaWorkerTimeout:
            pass  # exercise a swallowed ambiguous read before the validation error
        raise PreWriteRefusal("SOLUTION_AXIS_METADATA_UNAVAILABLE", "axis unavailable")
    if reply_kind == "terminal":
        result = ManagedBackend._dispatch_with_witness("result.at_points", callback, effect="evaluate")
        assert result["success"] is False
        assert result["error"]["code"] == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
        assert result["error"]["message"] == "axis unavailable"
    else:
        with pytest.raises(ExecutionContractError) as raised:
            ManagedBackend._dispatch_with_witness("result.at_points", callback, effect="evaluate")
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert raised.value.details["witness"]["unknown_worker_replies"] == 1


def test_success_shaped_callback_cannot_hide_unresolved_worker_reply(monkeypatch):
    from comsol_mcp._java_worker import PersistentJavaWorker

    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._known_requests = {}
    monkeypatch.setattr(worker, "_emit_request_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "_request", lambda body, **kwargs: {
        "request_id": body["request_id"], "type": body["type"], "status": "RUNNING", "ok": True})
    def callback():
        worker.submit("call", {"method": "getOuterSolnum", "args": []})
        return {"status": {"ok": True}}
    with pytest.raises(ExecutionContractError) as raised:
        ManagedBackend._dispatch_with_witness("result.at_points", callback, effect="evaluate")
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["witness"]["unknown_worker_replies"] == 1


@pytest.mark.parametrize("finish", [False, True])
def test_managed_callback_cannot_finish_while_bounded_worker_request_is_active(monkeypatch, finish):
    from comsol_mcp._java_worker import PersistentJavaWorker
    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._known_requests = {"active": {"request_id": "active", "type": "call"}}
    monkeypatch.setattr(worker, "_emit_request_event", lambda *args, **kwargs: None)
    frames = []
    def request(body, **_kwargs):
        frames.append(body["type"])
        reply = {"request_id": body["request_id"], "type": "call", "ok": True}
        if body["type"] == "status" and finish:
            reply.update(status="SUCCEEDED", result=None)
        else:
            reply["status"] = "RUNNING"
        return reply
    monkeypatch.setattr(worker, "_request", request)
    def callback():
        assert worker.submit("call", {}, request_id="active", queue_timeout_s=0)["status"] == "RUNNING"
        if finish:
            assert worker.status("active")["status"] == "SUCCEEDED"
        return {"status": {"ok": True}}
    if finish:
        assert ManagedBackend._dispatch_with_witness("result.at_points", callback, effect="evaluate")["success"] is True
        assert frames == ["call", "status"]
    else:
        with pytest.raises(ExecutionContractError) as raised:
            ManagedBackend._dispatch_with_witness("result.at_points", callback, effect="evaluate")
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert raised.value.details["witness"]["active_worker_requests"] == ["active"]
        assert "unknown_worker_replies" not in raised.value.details["witness"]
        assert frames == ["call"]


def test_external_change_capability_is_explicitly_scope_limited(tmp_path):
    backend = ManagedBackend(tmp_path, OperationStore(tmp_path / "operations.sqlite3"))
    try:
        capability = backend.cached["external_change_detection"]
        assert capability == EXTERNAL_CHANGE_DETECTION_CAPABILITY
        assert capability["coverage"] == "validated V1: tag+label+file_path+time_modified+parameters; otherwise UNKNOWN"
        assert capability["status"] == "SCOPED_EVIDENCE_ONLY"
        assert capability["event_notifications"] == "UNVERIFIED"
        assert capability["full_model_property_coverage"] == "UNVERIFIED"
        assert capability["cas_guarantee"] == "NONE"
        assert capability["evidence_source"].endswith("142300Z-external-api")
        assert capability["evidence_environment"] == "macOS arm64; COMSOL 6.4.0.293"
        assert capability["other_platforms_or_versions"] == "UNVERIFIED"
        capability["event_notifications"] = "mutated-test-value"
        assert EXTERNAL_CHANGE_DETECTION_CAPABILITY["event_notifications"] == "UNVERIFIED"
    finally:
        backend.store.close()


def test_unbound_visible_load_is_permitted_but_model_reads_still_require_ref(tmp_path):
    service = ExecutionService(SessionLedger("s", "srv"), Snapshot(), project_root=tmp_path)
    calls = []
    callback = lambda args: calls.append(args) or {"success": True, "data": {}}
    for operation in ("load_visible_main_model", "load_current_main_model", "start_visible_main_workflow"):
        assert service.execute_legacy(operation, callback, {})["success"]
    with pytest.raises(ExecutionContractError, match="model_ref"):
        service.execute_legacy("get_parameters", callback, {})
    assert len(calls) == 3


def test_unconnected_local_workflow_tools_and_path_boundary(tmp_path):
    calls = []
    registry = {name: lambda args: calls.append(args) or {"success": True, "data": args}
                for name in ("workflow_info", "check_server_port", "mcp_tool_audit", "configure_single_main_workflow")}
    daemon = ControlDaemon(tmp_path, registry=registry)
    daemon.backend.project_root = tmp_path
    try:
        for name in registry:
            assert daemon.dispatch({"operation": name})["success"]
        denied = daemon.dispatch({"operation": "configure_single_main_workflow",
                                  "arguments": {"current_main_model_path": str(tmp_path.parent / "outside.mph")}})
        assert denied["error"]["code"] == "PERMISSION_DENIED"
        assert len(calls) == 4
    finally:
        daemon.close()


def test_async_public_study_uses_serial_synchronous_callback(tmp_path, monkeypatch):
    service = ExecutionService(SessionLedger("s", "srv"), Snapshot(), project_root=tmp_path)
    ref = service.bind_model("m")["execution"]["model_ref"]
    calls = []
    daemon = ControlDaemon(tmp_path, service=service, registry={
        "run_study_async": lambda args: pytest.fail("legacy background thread path must not run"),
        "run_study": lambda args: calls.append(args) or {"success": True, "data": {}}})
    class Worker:
        def client(self): return self
        def model(self, _tag): return EmptyInventoryModel()
        def operation_context(self, *_args, **_kwargs): return nullcontext()
    import comsol_mcp._server as server
    monkeypatch.setattr(server, "_current_model", getattr(server, "_current_model", None))
    daemon.backend.worker = Worker()
    try:
        result = daemon.dispatch({"operation": "run_study_async", "arguments": {"study_tag": "std1"},
                                  "execution": {"model_ref": ref, "expected_revision": 0}})
        assert result["success"] and calls == [{"study_tag": "std1"}]
    finally:
        daemon.close()


def test_private_w21_stage_marker_binds_project_reply_without_changing_generic_calls(tmp_path):
    service = ExecutionService(SessionLedger("s", "srv"), Snapshot(), project_root=tmp_path)
    store = OperationStore(tmp_path / "operations.sqlite3")
    calls = []
    backend = ManagedBackend(tmp_path, store, service=service,
                             registry={"run_study": lambda args: calls.append(args) or {"success": True, "data": {}}})
    try:
        ref = service.bind_model("m")["execution"]["model_ref"]
        key = backend._model_project_key(ref)
        store.put_metadata("revisions", key, {"project_id": "project-a", "model_ref": ref, "revision": 0})
        marker = {
            "attempt_id": "attempt-a", "phase": "solve", "project_id": "project-a",
            "model_ref": ref, "expected_revision": 0, "request_id": "attempt-a:solve",
            "operation_id": "operation-a", "binding_sha256": "a" * 64,
            "study_tag": "std1",
        }
        class Worker:
            generation = 71
            model_generation = 71
            model_generation_offset = 0

            def client(self):
                return self

            def model(self, _tag):
                generation = self.model_generation + self.model_generation_offset
                return type("BoundModel", (EmptyInventoryModel,), {"_handle": "model-h", "_generation": generation})()

            def operation_context(self, *_args, **_kwargs):
                return nullcontext()

        worker = Worker()
        backend.worker = worker
        execution = {
            "project_id": "project-a", "session_id": "s", "model_ref": ref,
            "expected_revision": 0, "request_id": "attempt-a:solve",
            "_w21_stage_marker": marker,
        }
        result = backend.invoke("run_study", {"study_tag": "std1"}, execution, "operation-a", lambda _event: None)
        assert result["success"] is True
        assert result["execution"]["project_id"] == "project-a"
        assert result["execution"]["model_ref"] == ref
        assert calls == [{"study_tag": "std1"}]

        tampered = {**execution, "_w21_stage_marker": {**marker, "project_id": "project-b"}}
        with pytest.raises(ExecutionContractError, match="private W21 stage dispatch marker"):
            backend.invoke("run_study", {"study_tag": "std1"}, tampered, "operation-a", lambda _event: None)
        assert calls == [{"study_tag": "std1"}]

        worker.model_generation_offset = -1
        with pytest.raises(ExecutionContractError, match="different Worker handle or generation"):
            backend.invoke("run_study", {"study_tag": "std1"}, execution, "operation-a", lambda _event: None)
        assert calls == [{"study_tag": "std1"}]

        original_generation = Worker.generation
        worker.model_generation_offset = 0
        del Worker.generation
        try:
            with pytest.raises(ExecutionContractError, match="no current Worker generation"):
                backend.invoke("run_study", {"study_tag": "std1"}, execution, "operation-a", lambda _event: None)
            assert calls == [{"study_tag": "std1"}]
        finally:
            Worker.generation = original_generation
    finally:
        store.close()


def test_explicit_reconnect_starts_existing_worker_and_invalidates_old_epoch(tmp_path, monkeypatch):
    import comsol_mcp._server as srv
    from types import SimpleNamespace

    import comsol_mcp._managed_backend as managed_backend_module

    resolved_hosts = []
    def resolve_fixture_host(host):
        if host != "127.0.0.1":
            raise AssertionError(f"unexpected DNS fixture input: {host!r}")
        resolved_hosts.append(host)
        return "127.0.0.1"

    # Isolate only ManagedBackend.connect's deterministic numeric-loopback
    # canonicalization; leave the process-wide network guard installed.
    monkeypatch.setattr(
        managed_backend_module, "socket",
        SimpleNamespace(gethostbyname=resolve_fixture_host),
    )
    for name in ("_remote_client_factory", "_client", "_client_connected", "_connected_host", "_connected_port", "_server_started_by_mcp"):
        monkeypatch.setattr(srv, name, getattr(srv, name))
    class Worker:
        generation = 1
        starts = 0
        replacement_pending = False
        def start(self):
            self.starts += 1
            if self.replacement_pending:
                self.generation += 1
                self.replacement_pending = False
        def health(self): return {"connected": True, "server": "127.0.0.1:56388"}
        def runtime_metadata(self): return {"instance_id": "worker-" + str(self.generation), "generation": self.generation}
        def operation_context(self, *args, **kwargs): return nullcontext()
        def client(self): return self
        def backend_snapshot(self, tag):
            return {"model_tag": tag, "fingerprint": "fp", "external_event_counter": 0,
                    "server_instance_id": "127.0.0.1:56388", **self.runtime_metadata()}
    store = OperationStore(tmp_path / "operations.sqlite3")
    worker = Worker()
    backend = ManagedBackend(tmp_path, store, worker=worker)
    args = {"host": "127.0.0.1", "port": 56388}
    try:
        backend.connect(args, "first", lambda _: None)
        ref = backend.service.bind_model("m")["execution"]["model_ref"]
        worker.replacement_pending = True
        backend.connect(args, "explicit-recovery", lambda _: None)
        assert worker.starts == 2
        assert resolved_hosts == ["127.0.0.1", "127.0.0.1"]
        from comsol_mcp._execution_contract import model_ref_from_mapping
        with pytest.raises(ExecutionContractError, match="another session or server"):
            backend.service.inspect(model_ref_from_mapping(ref))
    finally:
        store.close()


def test_visible_workflow_start_uses_managed_connection_not_legacy_reconnect(tmp_path, monkeypatch):
    from comsol_mcp import _tools_workflow
    service = ExecutionService(SessionLedger("s", "srv"), Snapshot(), project_root=tmp_path)
    store = OperationStore(tmp_path / "operations.sqlite3")
    calls = []
    backend = ManagedBackend(tmp_path, store, service=service,
        registry={"start_visible_main_workflow": lambda args: pytest.fail("legacy lifecycle callback")})
    connection = {"success": True, "data": {"connected": True}}
    monkeypatch.setattr(backend, "connect", lambda *args: calls.append("managed-connect") or connection)
    def helper(**kwargs):
        assert kwargs["managed_connection"] is connection
        assert kwargs["action"] == "start_visible_main_workflow"
        calls.append("load-and-verify")
        return {"loaded": True}
    monkeypatch.setattr(_tools_workflow, "_start_visible_main_workflow_payload", helper)
    try:
        result = backend.invoke("start_visible_main_workflow_async", {}, {}, "op", lambda _: None)
        assert result["success"] and calls == ["managed-connect", "load-and-verify"]
    finally:
        store.close()


@pytest.mark.parametrize("operation", ["model_create", "model_load"])
def test_model_selection_binds_session_context_model_after_legacy_callback(tmp_path, monkeypatch, operation):
    """The real legacy selection callback and backend must share session-local model state."""
    from pathlib import Path

    from comsol_mcp._execution_contract import SessionLedger
    from comsol_mcp._session_context import (
        CanonicalSocket,
        SessionEndpointIdentity,
        SessionRuntimeConfig,
        SessionRuntimeContext,
        use_session_context,
    )
    import comsol_mcp._server as server_module

    class Worker:
        generation = 7

        def __init__(self):
            self.labels = {}
            self.calls = []

        def client(self):
            from comsol_mcp._java_worker import RemoteClient
            return RemoteClient(self)

        def operation_context(self, *_args, **_kwargs):
            return nullcontext()

        def model_snapshot(self, tag):
            return {"model_tag": tag, "fingerprint": f"fp:{tag}", "external_event_counter": 0}

        def submit(self, kind, payload, **_kwargs):
            self.calls.append((kind, dict(payload)))
            result = None
            if kind == "modelutil":
                method, args = payload["method"], payload.get("args", [])
                if method == "uniquetag":
                    result = "mcp1"
                elif method == "tags":
                    result = []
                elif method in {"create", "load"}:
                    tag = args[0]
                    self.labels[tag] = "Selected model" if method == "create" else Path(args[1]).stem
                    result = {"$worker_handle": f"model:{tag}", "generation": self.generation,
                              "java_type": "com.comsol.model.Model"}
                else:
                    raise AssertionError(f"unexpected modelutil method: {method}")
            elif kind == "call":
                tag = payload["handle"].removeprefix("model:")
                method, args = payload["method"], payload.get("args", [])
                if method == "label":
                    if args:
                        self.labels[tag] = args[0]
                    else:
                        result = self.labels[tag]
                elif method == "tag":
                    result = tag
                elif method == "getFilePath":
                    result = ""
                else:
                    raise AssertionError(f"unexpected model method: {method}")
            else:
                raise AssertionError(f"unexpected Worker command: {kind}")
            return {"ok": True, "status": "SUCCEEDED", "result": result}

    project_root = tmp_path / "workspace"
    project_root.mkdir()
    model_path = project_root / "input.mph"
    model_path.write_bytes(b"synthetic model path fixture")
    runtime = SessionRuntimeConfig(
        runtime_id="runtime-a", comsol_version="6.4.0.293",
        installation_root=tmp_path / "comsol", java_executable=tmp_path / "java",
        classpath=(tmp_path / "client.jar",), preferences_dir=tmp_path / "prefs",
        session_state_root=tmp_path / "session-state",
    )
    worker = Worker()
    service = ExecutionService(
        SessionLedger("session-a", "server-a", server_ownership="mcp_managed"),
        worker, project_root=project_root,
    )
    store = OperationStore(tmp_path / "operations.sqlite3")
    backend = ManagedBackend(
        tmp_path / "backend", store, service=service, worker=worker, project_root=project_root,
    )
    endpoint = SessionEndpointIdentity(
        "127.0.0.1", 1278, worker_epoch=1, observed_peer=CanonicalSocket("127.0.0.1", 1278),
    )
    context = SessionRuntimeContext(
        project_id="project-a", session_id="session-a", project_root=project_root,
        runtime=runtime, endpoint=endpoint, backend=backend, worker=worker,
        worker_instance_id="worker-a", service=service, client=worker.client(),
        client_connected=True, server_ownership="mcp_managed",
    )
    monkeypatch.setattr(server_module, "_current_model", None)
    monkeypatch.setattr(server_module, "_mcp_owned_model_tags", set())
    args = {"name": "Selected model"} if operation == "model_create" else {"path": "input.mph"}

    try:
        with use_session_context(context):
            result = backend.invoke(
                operation, args, {"project_id": "project-a", "session_id": "session-a"},
                f"op-{operation}", lambda _event: None,
            )
            selected_tag = result["data"]["model_tag"]
            assert result["success"] is True
            assert result["execution"]["model_ref"]["model_tag"] == selected_tag
            assert context.current_model._handle == f"model:{selected_tag}"
            assert context.owned_model_tags == {selected_tag}
            assert service.ledger.model_ownership[selected_tag] == "mcp_owned"
            assert any(kind == "call" and payload["method"] == "tag" for kind, payload in worker.calls)
        assert server_module._current_model is None
        assert selected_tag not in server_module._mcp_owned_model_tags
    finally:
        backend.close()
        store.close()
