"""Focused T32/T41 checks; all resources are task-owned test resources."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from comsol_mcp import _code_identity, _control_client, _control_daemon, _java_worker, _lock_coordination
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._managed_backend import ManagedBackend


@pytest.fixture
def canonical(monkeypatch, tmp_path):
    monkeypatch.delenv("COMSOL_MCP_LOCK_ROOT", raising=False)
    monkeypatch.delenv("COMSOL_MCP_LEGACY_LOCKS_RECONCILED", raising=False)
    monkeypatch.setattr(_lock_coordination, "_user_home", lambda: tmp_path / "user")
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: ())
    return tmp_path / "user" / ".comsol-mcp" / "locks"


def test_default_root_ignores_tmpdir_and_explicit_overrides_are_isolated(canonical, monkeypatch, tmp_path):
    paths = _java_worker.JavaWorkerPaths(tmp_path, tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "one"))
    first = paths.resolved_global_lock_root
    monkeypatch.setenv("TMPDIR", str(tmp_path / "two"))
    assert paths.resolved_global_lock_root == first == canonical / "worker-endpoints"
    assert _lock_coordination.lock_root() == canonical
    explicit = _java_worker.JavaWorkerPaths(tmp_path, tmp_path, global_lock_root=tmp_path / "explicit")
    assert explicit.resolved_global_lock_root == tmp_path / "explicit"
    monkeypatch.setenv("COMSOL_MCP_LOCK_ROOT", str(tmp_path / "operator"))
    assert _lock_coordination.lock_root() == tmp_path / "operator"
    assert paths.resolved_global_lock_root == tmp_path / "operator" / "worker-endpoints"
    assert explicit.resolved_global_lock_root == tmp_path / "explicit"


def _fake_backend(tmp_path):
    return ManagedBackend(tmp_path, None, registry={}, project_root=tmp_path)


def test_backend_can_reach_worker_with_empty_legacy_namespace(canonical, monkeypatch, tmp_path):
    legacy = tmp_path / "empty-legacy"
    legacy.mkdir()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy, tmp_path / "absent"))
    monkeypatch.setenv("COMSOL_ROOT", str(tmp_path))
    monkeypatch.setenv("COMSOL_JAVA_HOME", str(tmp_path))

    class Worker:
        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("reached worker")

    monkeypatch.setattr(_java_worker, "PersistentJavaWorker", Worker)
    backend = _fake_backend(tmp_path / "backend")
    try:
        with pytest.raises(RuntimeError, match="reached worker"):
            backend.connect({"host": "127.0.0.1", "port": 65001}, "op", None)
    finally:
        if backend.server_lock is not None:
            backend.server_lock.close()
        backend.close()


def test_worker_can_reach_rpc_with_empty_legacy_namespace(canonical, monkeypatch, tmp_path):
    legacy = tmp_path / "empty-legacy"
    legacy.mkdir()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy, tmp_path / "absent"))
    worker = _java_worker.PersistentJavaWorker(_java_worker.JavaWorkerPaths(tmp_path, tmp_path), state_dir=tmp_path / "state")
    calls = []
    def request(body, **_kwargs):
        calls.append(body)
        return {"status": "SUCCEEDED", "request_id": body["request_id"]}
    monkeypatch.setattr(worker, "_request", request)
    assert worker.submit("connect", {"host": "127.0.0.1", "port": 65001}, request_id="clean")["status"] == "SUCCEEDED"
    assert len(calls) == 1


def test_worker_connect_accepts_minimal_paths_without_explicit_lock_root(canonical, monkeypatch, tmp_path):
    worker = _java_worker.PersistentJavaWorker(_java_worker.JavaWorkerPaths(tmp_path, tmp_path), state_dir=tmp_path / "state")
    worker.paths = SimpleNamespace()
    monkeypatch.setattr(worker, "_request", lambda body, **_kwargs: {"status": "SUCCEEDED", "request_id": body["request_id"]})
    assert worker.submit("connect", {"host": "127.0.0.1", "port": 65001})["status"] == "SUCCEEDED"


def test_backend_lock_is_shared_across_tmpdirs(canonical, monkeypatch, tmp_path):
    monkeypatch.setenv("COMSOL_ROOT", str(tmp_path))
    monkeypatch.setenv("COMSOL_JAVA_HOME", str(tmp_path))

    class Worker:
        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("test stops after acquiring server lock")

    monkeypatch.setattr(_java_worker, "PersistentJavaWorker", Worker)
    first = _fake_backend(tmp_path / "backend1")
    second = _fake_backend(tmp_path / "backend2")
    try:
        monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp1"))
        with pytest.raises(RuntimeError, match="test stops"):
            first.connect({"host": "127.0.0.1", "port": 65001}, "op", None)
        assert Path(first.server_lock.handle.name).parent == canonical
        monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp2"))
        with pytest.raises(ExecutionContractError) as refusal:
            second.connect({"host": "127.0.0.1", "port": 65001}, "op", None)
        assert refusal.value.code == "ENGINE_BUSY"
    finally:
        if first.server_lock is not None:
            first.server_lock.close()
        if second.server_lock is not None:
            second.server_lock.close()
        first.close()
        second.close()


def test_separate_processes_share_canonical_server_lock(canonical, monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX flock process test; Windows covered by native platform matrix")
    script = r'''
import sys
from pathlib import Path
from comsol_mcp import _lock_coordination as locks
from comsol_mcp._managed_backend import ProcessLock
locks._user_home = lambda: Path(sys.argv[1])
root = locks.lock_root()
locks.prepare_lock_root(root)
held = ProcessLock(root / "server-test.lock")
print(str(root), flush=True)
sys.stdin.readline()
held.close()
'''
    env = dict(os.environ, TMPDIR=str(tmp_path / "tmp1"), PYTHONDONTWRITEBYTECODE="1")
    env.pop("COMSOL_MCP_LOCK_ROOT", None)
    child = subprocess.Popen([sys.executable, "-c", script, str(tmp_path / "user")],
                             env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == str(canonical)
        monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp2"))
        from comsol_mcp._managed_backend import ProcessLock
        with pytest.raises(ExecutionContractError) as refusal:
            ProcessLock(_lock_coordination.lock_root() / "server-test.lock")
        assert refusal.value.code == "ENGINE_BUSY"
    finally:
        child.communicate("done\n", timeout=10)
    assert child.returncode == 0


@pytest.mark.parametrize("worker", [False, True], ids=["backend", "worker"])
def test_known_legacy_lock_fails_closed_without_modification(canonical, monkeypatch, tmp_path, worker):
    endpoint = "127.0.0.1:65001"
    legacy = tmp_path / "legacy"
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    digest = hashlib.sha256(endpoint.encode()).hexdigest()
    target = legacy / ("worker-endpoints" if worker else "") / f"{'endpoint' if worker else 'server'}-{digest}.lock"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"legacy-owned")
    before = target.stat()
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock(endpoint, worker=worker)
    assert refusal.value.code == "ENGINE_BUSY"
    assert target.read_bytes() == b"legacy-owned"
    assert target.stat().st_ino == before.st_ino
    with pytest.raises(ExecutionContractError) as override_refusal:
        _lock_coordination.check_legacy_lock(endpoint, worker=worker, explicit_root=True)
    assert override_refusal.value.code == "ENGINE_BUSY"


@pytest.mark.parametrize("worker", [False, True], ids=["backend-flock", "worker-fcntl"])
def test_live_legacy_owner_is_not_touched(canonical, monkeypatch, tmp_path, worker):
    if os.name == "nt":
        pytest.skip("POSIX live-lock fixture")
    legacy = tmp_path / "legacy-live"
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    endpoint = "127.0.0.1:65001"
    digest = hashlib.sha256(endpoint.encode()).hexdigest()
    path = legacy / ("worker-endpoints" if worker else "") / f"{'endpoint' if worker else 'server'}-{digest}.lock"
    path.parent.mkdir(parents=True)
    path.touch()
    script = r'''
import fcntl, sys
with open(sys.argv[1], 'r+') as handle:
    (fcntl.lockf if sys.argv[2] == 'worker' else fcntl.flock)(handle, fcntl.LOCK_EX)
    print('held', flush=True)
    sys.stdin.readline()
'''
    child = subprocess.Popen([sys.executable, "-c", script, str(path), "worker" if worker else "backend"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        with pytest.raises(ExecutionContractError) as refusal:
            _lock_coordination.check_legacy_lock(endpoint, worker=worker)
        assert refusal.value.code == "ENGINE_BUSY"
        assert child.poll() is None and path.exists()
    finally:
        child.communicate("done\n", timeout=10)
    assert child.returncode == 0


def test_real_workers_with_distinct_tmpdirs_share_endpoint_lock(canonical, monkeypatch, tmp_path):
    comsol = Path("/Applications/COMSOL64/Multiphysics")
    jdk = Path("/Library/Java/JavaVirtualMachines/amazon-corretto-11.jdk/Contents/Home")
    if not (comsol / "bin" / "comsolclientpath.txt").is_file() or not (jdk / "bin" / "javac").is_file():
        pytest.skip("local COMSOL classpath/JDK needed for the Worker lock self-test")
    first_tmp, second_tmp = tmp_path / "tmp1", tmp_path / "tmp2"
    first_tmp.mkdir()
    second_tmp.mkdir()
    paths = _java_worker.JavaWorkerPaths(comsol, jdk, project_root=tmp_path)
    first = _java_worker.PersistentJavaWorker(paths, state_dir=tmp_path / "worker1")
    second = _java_worker.PersistentJavaWorker(paths, state_dir=tmp_path / "worker2")
    try:
        monkeypatch.setenv("TMPDIR", str(first_tmp))
        first.start()
        monkeypatch.setenv("TMPDIR", str(second_tmp))
        second.start()
        assert paths.resolved_global_lock_root == canonical / "worker-endpoints"
        held = first.submit("lock_selftest", {"port": 65001}, request_id="t32-first", rpc_timeout_s=3)
        rejected = second.submit("lock_selftest", {"port": 65001}, request_id="t32-second", rpc_timeout_s=3)
        assert held["status"] == "SUCCEEDED"
        assert rejected["status"] == "FAILED"
        assert rejected["failure"]["code"] == "ENGINE_BUSY"
    finally:
        second.close()
        first.close()


def test_worker_submit_refuses_known_legacy_endpoint_before_rpc(canonical, monkeypatch, tmp_path):
    legacy = tmp_path / "legacy"
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    digest = hashlib.sha256(b"127.0.0.1:65001").hexdigest()
    path = legacy / "worker-endpoints" / f"endpoint-{digest}.lock"
    path.parent.mkdir(parents=True)
    path.touch()
    worker = _java_worker.PersistentJavaWorker(_java_worker.JavaWorkerPaths(tmp_path, tmp_path), state_dir=tmp_path / "state")
    monkeypatch.setattr(worker, "_request", lambda *a, **k: pytest.fail("must refuse before Worker RPC"))
    with pytest.raises(_java_worker.JavaWorkerError) as refusal:
        worker.submit("connect", {"host": "127.0.0.1", "port": 65001})
    assert refusal.value.reply["code"] == "ENGINE_BUSY"


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("reconciled", [False, True])
def test_any_legacy_entry_refuses_even_if_unrelated_or_declared_reconciled(canonical, monkeypatch, tmp_path, worker, reconciled):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "unrelated-entry").touch()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    if reconciled:
        monkeypatch.setenv("COMSOL_MCP_LEGACY_LOCKS_RECONCILED", "1")
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock("127.0.0.1:65001", worker=worker)
    assert refusal.value.code == "ENGINE_BUSY"


@pytest.mark.parametrize("worker", [False, True])
def test_unreadable_legacy_root_fails_closed(canonical, monkeypatch, tmp_path, worker):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    monkeypatch.setattr(_lock_coordination.os, "scandir", lambda _root: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock("127.0.0.1:65001", worker=worker)
    assert refusal.value.code == "PERMISSION_DENIED"


def test_explicit_lock_root_does_not_bypass_legacy_fence(canonical, monkeypatch, tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "old-owner").touch()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    monkeypatch.setenv("COMSOL_MCP_LOCK_ROOT", str(tmp_path / "explicit"))
    monkeypatch.setenv("COMSOL_MCP_LEGACY_LOCKS_RECONCILED", "1")
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock("127.0.0.1:65001", worker=True)
    assert refusal.value.code == "ENGINE_BUSY"


def test_legacy_root_discovery_failure_is_denied(canonical, monkeypatch):
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (_ for _ in ()).throw(OSError()))
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock("127.0.0.1:65001", worker=False)
    assert refusal.value.code == "PERMISSION_DENIED"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink fixture")
def test_legacy_root_symlink_is_not_treated_as_empty(canonical, monkeypatch, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    legacy = tmp_path / "legacy"
    legacy.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.check_legacy_lock("127.0.0.1:65001", worker=False)
    assert refusal.value.code == "ENGINE_BUSY"


@pytest.mark.parametrize("bad", ["missing", "root", "source"])
def test_existing_worker_without_exact_lock_and_source_binding_is_not_adopted(canonical, monkeypatch, tmp_path, bad):
    paths = _java_worker.JavaWorkerPaths(tmp_path, tmp_path)
    worker = _java_worker.PersistentJavaWorker(paths, state_dir=tmp_path / "state")
    worker.state_dir.mkdir()
    endpoint = worker.state_dir / "worker_endpoint.json"
    data = {"pid": 1234, "port": 12345, "token": "synthetic", "generation": 1,
            "process_start_epoch_ms": 123, "server_lock_root": str(paths.resolved_global_lock_root),
            "worker_source_sha256": "a" * 64}
    if bad == "missing":
        del data["server_lock_root"]
    elif bad == "root":
        data["server_lock_root"] = str(tmp_path / "other-root")
    else:
        data["worker_source_sha256"] = "b" * 64
    endpoint.write_text(json.dumps(data))
    monkeypatch.setattr(_java_worker, "process_identity", lambda pid: {"alive": True, "start_epoch_ms": 123})
    monkeypatch.setattr(worker, "health", lambda **kwargs: pytest.fail("unverified Worker must not be adopted"))
    with pytest.raises(_java_worker.JavaWorkerError, match="do not adopt or replace"):
        worker._attach_existing(endpoint, expected_source_sha256="a" * 64)
    assert endpoint.exists() and worker._port is None


def test_connected_existing_worker_checks_migration_before_adoption(canonical, monkeypatch, tmp_path):
    paths = _java_worker.JavaWorkerPaths(tmp_path, tmp_path)
    worker = _java_worker.PersistentJavaWorker(paths, state_dir=tmp_path / "state")
    worker.state_dir.mkdir()
    endpoint = worker.state_dir / "worker_endpoint.json"
    endpoint.write_text(json.dumps({"pid": 1234, "port": 12345, "token": "synthetic", "generation": 1,
        "process_start_epoch_ms": 123, "server_lock_root": str(paths.resolved_global_lock_root),
        "worker_source_sha256": "a" * 64}))
    monkeypatch.setattr(_java_worker, "process_identity", lambda pid: {"alive": True, "start_epoch_ms": 123})
    monkeypatch.setattr(worker, "health", lambda **kwargs: {"connected": True, "server": "127.0.0.1:65001"})
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "old-owner").touch()
    monkeypatch.setattr(_lock_coordination, "_legacy_roots", lambda: (legacy,))
    with pytest.raises(_java_worker.JavaWorkerError, match="do not adopt or replace"):
        worker._attach_existing(endpoint, expected_source_sha256="a" * 64)
    assert endpoint.exists() and worker._port is None


def test_lock_root_rejects_nonprivate_or_symlink(canonical, tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX ownership and mode check")
    canonical.mkdir(parents=True, mode=0o700)
    canonical.chmod(0o755)
    with pytest.raises(ExecutionContractError) as refusal:
        _lock_coordination.prepare_lock_root(canonical)
    assert refusal.value.code == "PERMISSION_DENIED"
    link = tmp_path / "link"
    link.symlink_to(canonical, target_is_directory=True)
    with pytest.raises(ExecutionContractError):
        _lock_coordination.prepare_lock_root(link)


def test_daemon_health_exposes_immutable_code_identity(tmp_path):
    daemon = _control_daemon.ControlDaemon(tmp_path, registry={})
    try:
        health = daemon.dispatch({"operation": "session_health", "arguments": {}, "execution": {}})
        server = daemon.dispatch({"operation": "server_info", "arguments": {}, "execution": {}})
        assert health["data"]["code_identity"] == server["data"]["code_identity"] == _code_identity.LOADED_CODE_IDENTITY
    finally:
        daemon.close()


def test_source_upgrade_does_not_change_imported_snapshot(tmp_path):
    module = tmp_path / "identity.py"
    module.write_text(Path(_code_identity.__file__).read_text())
    source = tmp_path / "example.py"
    source.write_text("VERSION = 1\n")
    spec = importlib.util.spec_from_file_location("isolated_code_identity", module)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    original = loaded.LOADED_CODE_IDENTITY
    source.write_text("VERSION = 2\n")
    assert loaded.LOADED_CODE_IDENTITY == original
    assert loaded.package_code_identity(tmp_path) != original


def test_json_catalog_change_updates_new_loaded_code_identity(tmp_path):
    module = tmp_path / "identity.py"
    module.write_text(Path(_code_identity.__file__).read_text())
    catalog = tmp_path / "schemas" / "catalog.json"
    catalog.parent.mkdir()
    catalog.write_text('{"version": 1}')
    spec = importlib.util.spec_from_file_location("isolated_catalog_identity", module)
    first = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(first)
    original = first.LOADED_CODE_IDENTITY
    catalog.write_text('{"version": 2}')
    second = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(second)
    assert first.LOADED_CODE_IDENTITY == original
    assert second.LOADED_CODE_IDENTITY != original
    cache = tmp_path / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "ignored.json").write_text('{"ignored": true}')
    assert second.package_code_identity(tmp_path) == second.LOADED_CODE_IDENTITY


def test_control_endpoint_has_exact_scm_four_field_schema(monkeypatch, tmp_path):
    seen = []
    health = []
    class Listener:
        server_port = 12345
        def __init__(self, *_args):
            pass
        def serve_forever(self):
            seen.append(set(json.loads((tmp_path / "control.json").read_text())))
            health.append(daemon.dispatch({"operation": "session_health", "arguments": {}, "execution": {}}))
    daemon = _control_daemon.ControlDaemon(tmp_path, registry={})
    monkeypatch.setattr(_control_daemon, "ThreadingHTTPServer", Listener)
    monkeypatch.setattr(_control_daemon, "process_identity", lambda pid: {"start_epoch_ms": 123})
    try:
        _control_daemon._serve_control_listener(tmp_path, daemon, "synthetic", None, None, None)
        assert seen == [{"port", "token", "pid", "process_start_epoch_ms"}]
        assert health[0]["data"]["control_pid"] == os.getpid()
        assert health[0]["data"]["control_start_epoch_ms"] == 123
    finally:
        daemon.close()


def test_endpoint_with_unknown_process_birth_is_not_published(monkeypatch, tmp_path):
    closed = []
    class Listener:
        server_port = 12345
        def __init__(self, *_args):
            pass
        def server_close(self):
            closed.append(True)
    daemon = _control_daemon.ControlDaemon(tmp_path, registry={})
    monkeypatch.setattr(_control_daemon, "ThreadingHTTPServer", Listener)
    monkeypatch.setattr(_control_daemon, "process_identity", lambda pid: {"start_epoch_ms": None})
    try:
        with pytest.raises(RuntimeError, match="endpoint was not published"):
            _control_daemon._serve_control_listener(tmp_path, daemon, "synthetic", None, None, None)
        assert closed == [True] and not (tmp_path / "control.json").exists()
    finally:
        daemon.close()


def _endpoint():
    return {"pid": 1234, "process_start_epoch_ms": 123, "port": 4321, "token": "synthetic"}


def test_matching_auto_daemon_is_reused(monkeypatch, tmp_path):
    endpoint = _endpoint()
    monkeypatch.setattr(_control_client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(_control_client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(_control_client, "_request", lambda *a: {"success": True, "data": {
        "code_identity": _control_client.LOADED_CODE_IDENTITY, "control_pid": 1234, "control_start_epoch_ms": 123}})
    monkeypatch.setattr(_control_client, "_spawn_control_daemon", lambda *a: pytest.fail("must not spawn"))
    assert _control_client.ensure_control() is endpoint


@pytest.mark.parametrize("field,value", [("control_pid", 9999), ("control_start_epoch_ms", 9999)])
def test_matching_code_with_different_authenticated_owner_is_not_reused(monkeypatch, tmp_path, field, value):
    endpoint = _endpoint()
    health = {"code_identity": _control_client.LOADED_CODE_IDENTITY, "control_pid": 1234,
              "control_start_epoch_ms": 123, field: value}
    monkeypatch.setattr(_control_client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(_control_client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(_control_client, "_request", lambda *a: {"success": True, "data": health})
    monkeypatch.setattr(_control_client, "_spawn_control_daemon", lambda *a: pytest.fail("must not spawn"))
    with pytest.raises(_control_client.ControlCodeIdentityError):
        _control_client.ensure_control()


@pytest.mark.parametrize("field", ["pid", "process_start_epoch_ms"])
@pytest.mark.parametrize("value", [None, True, "1234", 1234.0])
def test_malformed_endpoint_owner_never_matches_health(field, value):
    endpoint = _endpoint()
    endpoint[field] = value
    health = {"success": True, "data": {"code_identity": _control_client.LOADED_CODE_IDENTITY,
                                        "control_pid": 1234, "control_start_epoch_ms": 123}}
    with pytest.raises(_control_client.ControlCodeIdentityError):
        _control_client._require_matching_code(health, endpoint)


@pytest.mark.parametrize("observed,jobs", [
    ("sha256:" + "0" * 64, ["busy-job"]),
    ("sha256:" + "0" * 64, []),
    (None, []),
    ("malformed", None),
], ids=["busy-mismatch", "idle-mismatch", "legacy", "malformed"])
def test_mismatch_or_legacy_daemon_is_neither_reused_nor_replaced(monkeypatch, tmp_path, observed, jobs):
    endpoint = _endpoint()
    monkeypatch.setattr(_control_client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(_control_client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(_control_client, "_request", lambda *a: {"success": True, "data": {"code_identity": observed, "active_jobs": jobs}})
    monkeypatch.setattr(_control_client, "_spawn_control_daemon", lambda *a: pytest.fail("must not spawn"))
    with pytest.raises(_control_client.ControlCodeIdentityError) as refusal:
        _control_client.ensure_control()
    assert "owner_pid=1234" in str(refusal.value)
    assert "owner_start_epoch_ms=123" in str(refusal.value)
    assert "no further replacement" in str(refusal.value)
    assert "synthetic" not in str(refusal.value)


def test_spawned_daemon_with_mismatched_code_is_not_attached(monkeypatch, tmp_path):
    endpoint = _endpoint()
    reads = iter([None, endpoint])
    monkeypatch.setattr(_control_client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(_control_client, "_read_endpoint", lambda home: next(reads))
    monkeypatch.setattr(_control_client, "_request", lambda *a: {"success": True, "data": {"code_identity": "sha256:" + "1" * 64}})
    spawned = []
    monkeypatch.setattr(_control_client, "_spawn_control_daemon", lambda *a: spawned.append(True))
    with pytest.raises(_control_client.ControlCodeIdentityError):
        _control_client.ensure_control()
    assert spawned == [True]
