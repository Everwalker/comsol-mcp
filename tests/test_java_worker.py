"""Control-plane tests for the persistent Java Worker; they never attach COMSOL."""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from pathlib import Path

import pytest

from comsol_mcp import _atomic_save, _java_worker as java_worker
from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerPaths, PersistentJavaWorker, RemoteClient, RemoteModel


DEFAULT_COMSOL = Path(r"C:\Program Files\COMSOL\COMSOL64\Multiphysics") if sys.platform == "win32" else Path("/Applications/COMSOL64/Multiphysics")
if sys.platform == "win32" and not DEFAULT_COMSOL.exists():
    DEFAULT_COMSOL = Path(r"C:\Program Files\COMSOL\COMSOL63\Multiphysics")
COMSOL_ROOT = Path(os.environ.get("COMSOL_ROOT", str(DEFAULT_COMSOL))).expanduser()
DEFAULT_JDK11 = Path(r"C:\Users\Everwalker\jdk11") if sys.platform == "win32" else Path("/Library/Java/JavaVirtualMachines/amazon-corretto-11.jdk/Contents/Home")
JDK11 = Path(
    os.environ.get("COMSOL_JAVA_HOME")
    or os.environ.get("JAVA_HOME")
    or str(DEFAULT_JDK11)
).expanduser()
JAVAC_NAME = "javac.exe" if sys.platform == "win32" else "javac"


def _worker_build_environment_available() -> bool:
    return (COMSOL_ROOT / "bin" / "comsolclientpath.txt").is_file() and (JDK11 / "bin" / JAVAC_NAME).is_file()


def _single_reply_socket(reply_factory):
    """Start a tiny token-authenticated endpoint for real Worker socket tests."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    requests = []
    errors = []

    def serve_once():
        try:
            conn, _ = listener.accept()
            with conn, conn.makefile("rwb") as stream:
                auth = json.loads(stream.readline())
                if not auth.get("token"):
                    raise AssertionError("Worker did not authenticate the socket request")
                stream.write(b'{"ok":true,"type":"authenticated","generation":5}\n')
                stream.flush()
                body = json.loads(stream.readline())
                requests.append(body)
                response = reply_factory(body)
                stream.write((json.dumps(response, separators=(",", ":")) + "\n").encode())
                stream.flush()
        except BaseException as exc:  # surfaced in the owning test thread below
            errors.append(exc)

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    return listener, thread, listener.getsockname()[1], requests, errors


@contextmanager
def _socket_backed_worker(tmp_path, reply_factory):
    listener, thread, port, requests, errors = _single_reply_socket(reply_factory)
    worker = PersistentJavaWorker(
        JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
        state_dir=tmp_path / "socket-worker-state",
    )
    worker._token = "socket-test-token"
    worker._port = port
    worker._generation = 5
    try:
        yield worker, requests
    finally:
        worker.close()
        listener.close()
        thread.join(timeout=2)
        if errors:
            raise AssertionError(f"fake Worker socket failed: {errors[0]}") from errors[0]


@pytest.mark.parametrize("damage", ["explicit", "nested_details", "nested_health", "missing_status", "invalid_ok", "invalid_connected", "missing_instance"])
def test_unverified_health_never_changes_memory_or_endpoint_generation(tmp_path, damage):
    def response(_body):
        reply = {"ok": True, "status": "HEALTHY", "generation": 99,
                 "connected": True, "instance_id": "unverified", "server": "127.0.0.1:32001"}
        if damage == "explicit":
            reply["execution_state_unknown"] = True
        elif damage == "nested_details":
            reply["details"] = {"execution_state_unknown": True}
        elif damage == "nested_health":
            reply["health"] = {"details": {"status": "UNKNOWN"}}
        elif damage == "missing_status":
            reply.pop("status")
        elif damage == "invalid_ok":
            reply["ok"] = False
        elif damage == "invalid_connected":
            reply["connected"] = "yes"
        else:
            reply.pop("instance_id")
        return reply

    with _socket_backed_worker(tmp_path, response) as (worker, received):
        endpoint = worker.state_dir / "worker_endpoint.json"
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        endpoint.write_text(json.dumps({"generation": 5}), encoding="utf-8")
        with worker.operation_context("unverified-health"):
            with pytest.raises(JavaWorkerError) as first:
                worker.runtime_metadata()
            assert first.value.execution_state_unknown is True
            with pytest.raises(JavaWorkerError) as blocked:
                worker.health()
            assert blocked.value is first.value
        assert worker.generation == 5
        assert json.loads(endpoint.read_text(encoding="utf-8"))["generation"] == 5
        assert [item["type"] for item in received] == ["health"]


@pytest.mark.parametrize("path", ["submit", "client"])
def test_connect_result_unknown_latches_before_identity_or_generation(tmp_path, path):
    def response(body):
        return {"ok": True, "type": "connect", "request_id": body["request_id"],
                "status": "SUCCEEDED", "result": {
                    "connected": True, "generation": 99, "instance_id": "unverified",
                    "server": "127.0.0.1:32001", "engine_version": "6.4.0.293",
                    "execution_state_unknown": True}}

    with _socket_backed_worker(tmp_path, response) as (worker, received):
        endpoint = worker.state_dir / "worker_endpoint.json"
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        endpoint.write_text(json.dumps({"generation": 5}), encoding="utf-8")
        events = []
        with worker.operation_context("unknown-connect", on_request_event=events.append):
            if path == "submit":
                result = worker.submit("connect", {}, request_id="connect-id", rpc_timeout_s=1)
                assert result["execution_state_unknown"] is True
            else:
                with pytest.raises(JavaWorkerError) as raised:
                    worker.client().connect(32001, "127.0.0.1", request_id="connect-id", rpc_timeout_s=1)
                assert raised.value.execution_state_unknown is True
            with pytest.raises(JavaWorkerError):
                worker.health()
        assert worker.generation == 5
        assert json.loads(endpoint.read_text(encoding="utf-8"))["generation"] == 5
        assert [item["type"] for item in received] == ["connect"]
        observed = next(event for event in events if event["phase"] == "observed")
        assert observed["status"] == "UNKNOWN"
        assert observed["reply"]["status"] == "SUCCEEDED"
        assert observed["reply"]["execution_state_unknown"] is True


def test_user_result_uncertainty_named_data_is_not_worker_uncertainty(tmp_path):
    payload = {"execution_state_unknown": True, "details": {"status": "UNKNOWN"}}
    def response(body):
        return {"ok": True, "type": body["type"], "request_id": body["request_id"],
                "status": "SUCCEEDED", "result": payload}
    with _socket_backed_worker(tmp_path, response) as (worker, received):
        with worker.operation_context("ordinary-result"):
            result = worker.submit("call", {"method": "getData"}, request_id="user-data", rpc_timeout_s=1)
            assert java_worker._decode_reply(result, worker) == payload
        assert len(received) == 1


@pytest.mark.parametrize("mode", ["RUNNING", "QUEUED", "missing_type", "invalid_ok", "explicit_unknown"])
def test_correlated_status_active_or_unknown_over_real_socket(tmp_path, mode):
    def response(body):
        reply = {"ok": True, "request_id": body["request_id"], "type": "call",
                 "status": mode if mode in {"RUNNING", "QUEUED"} else "RUNNING"}
        if mode == "missing_type":
            reply.pop("type")
        elif mode == "invalid_ok":
            reply["ok"] = False
        elif mode == "explicit_unknown":
            reply["details"] = {"execution_state_unknown": True}
        return reply
    with _socket_backed_worker(tmp_path, response) as (worker, received):
        worker._known_requests["original"] = {"request_id": "original", "type": "call"}
        with worker.operation_context("observe-status"):
            if mode in {"RUNNING", "QUEUED"}:
                assert worker.status("original")["status"] == mode
            else:
                with pytest.raises(JavaWorkerError) as first:
                    worker.status("original")
                assert first.value.execution_state_unknown is True
                with pytest.raises(JavaWorkerError) as blocked:
                    worker.status("original")
                assert blocked.value is first.value
        assert [item["type"] for item in received] == ["status"]


_WINDOWS_ACL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$acl = Get-Acl -LiteralPath $env:COMSOL_MCP_ENDPOINT_PATH
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$access = @(
    foreach ($ace in $acl.Access) {
        try {
            $sid = $ace.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value
        } catch {
            $sid = [string]$ace.IdentityReference.Value
        }
        [pscustomobject]@{
            sid = [string]$sid
            type = [string]$ace.AccessControlType
            rights = [int64]$ace.FileSystemRights
        }
    }
)
[pscustomobject]@{
    current_user_sid = [string]$identity.User.Value
    owner_sid = [string]$acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    access = $access
} | ConvertTo-Json -Compress -Depth 8
"""


def _windows_acl_metadata(endpoint: Path) -> dict:
    powershell = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    environment = dict(os.environ)
    environment["COMSOL_MCP_ENDPOINT_PATH"] = str(endpoint)
    completed = subprocess.run(
        [
            str(powershell),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _WINDOWS_ACL_SCRIPT,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
    )
    assert completed.returncode == 0, f"Get-Acl failed: {completed.stderr.strip()}"
    try:
        metadata = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Get-Acl returned invalid JSON: {completed.stdout!r}") from exc
    assert isinstance(metadata, dict)
    return metadata


def _set_windows_owner(path: Path, sid: str) -> None:
    powershell = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    environment = dict(os.environ)
    environment["COMSOL_MCP_OWNER_PATH"] = str(path)
    environment["COMSOL_MCP_OWNER_SID"] = sid
    script = r"""
$ErrorActionPreference = 'Stop'
$acl = Get-Acl -LiteralPath $env:COMSOL_MCP_OWNER_PATH
$acl.SetOwner([System.Security.Principal.SecurityIdentifier]$env:COMSOL_MCP_OWNER_SID)
Set-Acl -LiteralPath $env:COMSOL_MCP_OWNER_PATH -AclObject $acl
"""
    completed = subprocess.run(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
    )
    assert completed.returncode == 0, f"Set-Acl owner failed: {completed.stderr.strip()}"


def _validate_windows_endpoint_acl_metadata(endpoint: Path, metadata: dict) -> None:
    current_sid = metadata.get("current_user_sid")
    owner_sid = metadata.get("owner_sid")
    entries = metadata.get("access")
    assert isinstance(current_sid, str) and current_sid.startswith("S-1-")
    assert owner_sid in {current_sid, "S-1-5-18", "S-1-5-32-544"}
    assert isinstance(entries, list)
    safe_sids = {current_sid, "S-1-5-18", "S-1-5-32-544"}
    raw_safe_sids = safe_sids | {"S-1-3-4"}
    allow_entries = [entry for entry in entries if entry.get("type") == "Allow"]
    allow_sids = {entry.get("sid") for entry in allow_entries}
    assert allow_sids and allow_sids <= raw_safe_sids, f"unexpected endpoint Allow SIDs: {sorted(allow_sids)}"
    normalized_allow_sids = {owner_sid if sid == "S-1-3-4" else sid for sid in allow_sids}
    assert normalized_allow_sids <= safe_sids

    # OWNER RIGHTS and group membership are only metadata here. Opening the
    # actual endpoint with a writable handle proves the current token has the
    # required read/write access without modifying the file or simulating ACL
    # evaluation in Python.
    with endpoint.open("r+b"):
        pass


def _assert_windows_endpoint_acl(endpoint: Path) -> None:
    """Require the endpoint DACL to be limited to the worker's safe principals."""
    _validate_windows_endpoint_acl_metadata(endpoint, _windows_acl_metadata(endpoint))


@pytest.fixture(scope="module")
def worker(tmp_path_factory):
    if not _worker_build_environment_available():
        pytest.skip("COMSOL 6.4/JDK 11 local Worker build environment unavailable")
    instance = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11), state_dir=tmp_path_factory.mktemp("worker-state"))
    instance.start()
    yield instance
    instance.close()


def test_java_worker_is_loopback_authenticated_and_reports_health(worker):
    host, port = worker.endpoint
    assert host == "127.0.0.1"
    health = worker.health()
    assert health["status"] == "HEALTHY"
    assert health["instance_id"]
    assert "token" not in worker.runtime_metadata()
    with socket.create_connection((host, port), timeout=1) as conn, conn.makefile("rwb") as stream:
        stream.write(b'{"token":"wrong"}\n'); stream.flush()
        reply = json.loads(stream.readline())
    assert reply["code"] == "AUTH_FAILED"


def test_java_worker_keeps_original_request_queryable_after_nonblocking_submit(worker):
    request_id = "control-only-not-connected"
    submitted = worker.submit("model", {"tag": "not-connected"}, request_id=request_id, queue_timeout_s=0, rpc_timeout_s=1)
    assert submitted["request_id"] == request_id
    deadline = time.monotonic() + 2
    while True:
        try:
            status = worker.status(request_id)
        except JavaWorkerError as exc:
            assert exc.execution_state_unknown is True
            status = exc.reply
            break
        assert status["request_id"] == request_id
        assert status["status"] in {"QUEUED", "RUNNING"}
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert status["status"] == "FAILED"
    assert status["failure"]["code"] == "ENGINE_CALL_FAILED"
    assert status["failure"]["execution_state_unknown"] is True
    assert worker.health(timeout_s=1)["status"] == "HEALTHY"


@pytest.mark.parametrize(
    ("reply_kind", "known_before"),
    [("wrong_id", False), ("missing_id", False), ("wrong_id", True)],
)
def test_socket_worker_rejects_uncorrelated_task_replies_without_replay(
    tmp_path, reply_kind, known_before,
):
    request_id = "socket-correlation-control"
    events = []

    def response(body):
        reply = {"ok": True, "status": "SUCCEEDED", "generation": 99}
        if reply_kind == "wrong_id":
            reply["request_id"] = f"foreign-{body['request_id']}"
        return reply

    with _socket_backed_worker(tmp_path, response) as (worker, received):
        known_reply = {"request_id": request_id, "status": "SUCCEEDED", "result": {"kept": True}}
        if known_before:
            worker._known_requests[request_id] = known_reply
        with worker.operation_context("socket-correlation-operation", on_request_event=events.append):
            with pytest.raises(JavaWorkerError, match="request_id") as raised:
                worker.submit(
                    "model", {"tag": "no-engine"}, request_id=request_id,
                    queue_timeout_s=0, rpc_timeout_s=1,
                )

        assert raised.value.reply["execution_state_unknown"] is True
        assert received == [{
            "type": "model", "request_id": request_id, "tag": "no-engine",
            "queue_timeout_ms": 0,
        }]
        assert worker.generation == 5  # the uncorrelated generation 99 was ignored
        assert [event["phase"] for event in events] == ["submitted", "unresponsive"]
        assert not any(event["phase"] == "observed" for event in events)
        if known_before:
            assert worker._known_requests[request_id] is known_reply
        else:
            assert worker._known_requests[request_id] == {
                "request_id": request_id,
                "status": "UNKNOWN",
                "reason": (
                    "worker_response_request_id_mismatch" if reply_kind == "wrong_id"
                    else "worker_response_request_id_missing"
                ),
            }


@pytest.mark.parametrize("mode", ["explicit_unknown", "ambiguous", "timeout", "wait_unknown", "wait_ambiguous", "wait_wrong_type", "wait_timeout"])
def test_operation_fences_all_worker_requests_after_unresolved_reply(tmp_path, mode):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "operation-fence")
    requests = []
    events = []
    if mode == "wait_wrong_type":
        worker._known_requests["original"] = {"type": "call"}

    def request(body, **kwargs):
        requests.append(dict(body))
        if mode in {"timeout", "wait_timeout"}:
            raise java_worker.JavaWorkerTimeout("response timed out")
        if mode == "wait_unknown":
            return {"ok": True, "request_id": body["request_id"], "status": "RUNNING"}
        if mode == "wait_ambiguous":
            return {"ok": True, "request_id": body["request_id"], "status": "SUCCEEDED", "result": None}
        if mode == "wait_wrong_type":
            return {"ok": True, "request_id": body["request_id"], "type": "model",
                    "status": "SUCCEEDED", "result": None}
        failure = {"code": "ENGINE_CALL_FAILED"}
        if mode == "explicit_unknown":
            failure["execution_state_unknown"] = True
        return {"ok": False, "status": "FAILED", "type": body["type"],
                "request_id": body["request_id"], "failure": failure}

    worker._request = request
    with worker.operation_context("fenced", on_request_event=events.append):
        try:
            if mode.startswith("wait_"):
                worker.status("original")
            else:
                worker.submit("call", {"method": "getDoubleArray", "args": ["tlist"]})
        except JavaWorkerError:
            pass
        # Nested scopes share the first UNKNOWN; neither a new call nor a
        # health/status request can reach the transport or emit submitted.
        with worker.operation_context("nested", on_request_event=events.append):
            for later in (lambda: worker.submit("call", {"method": "getString"}),
                          worker.health, lambda: worker.status("original")):
                with pytest.raises(JavaWorkerError) as raised:
                    later()
                assert raised.value.execution_state_unknown is True
        with pytest.raises(JavaWorkerError):
            worker.submit("model", {"tag": "later"})
    with worker.operation_context("fenced", on_request_event=events.append):
        with pytest.raises(JavaWorkerError):
            worker.submit("model", {"tag": "reentered"})
    assert len(requests) == 1
    assert sum(event["phase"] == "submitted" for event in events) == (0 if mode.startswith("wait_") else 1)


def test_operation_allows_next_request_after_known_terminal_read_refusal(tmp_path):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "known-refusal")
    requests = []

    def request(body, **kwargs):
        requests.append(dict(body))
        if len(requests) == 1:
            return {"ok": False, "status": "FAILED", "type": body["type"],
                    "request_id": body["request_id"], "failure": {
                        "code": "ENGINE_CALL_FAILED", "execution_state_unknown": False}}
        return {"ok": True, "status": "SUCCEEDED", "type": body["type"],
                "request_id": body["request_id"], "result": "s"}

    worker._request = request
    with worker.operation_context("known-refusal"):
        assert worker.submit("call", {"method": "getDoubleArray"})["status"] == "FAILED"
        assert worker.submit("call", {"method": "getString"})["result"] == "s"
    assert len(requests) == 2


def test_unknown_authentication_reply_never_sends_the_worker_command(monkeypatch, tmp_path):
    writes = []

    class Stream:
        def write(self, value):
            writes.append(json.loads(value))
            return len(value)

        def flush(self): pass

        def readline(self):
            return b'{"ok":true,"execution_state_unknown":true}\n'

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): pass
        def makefile(self, *_args): return Stream()

    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "unknown-auth")
    worker._port, worker._token = 54321, "synthetic-token"
    with worker.operation_context("unknown-auth"):
        with pytest.raises(JavaWorkerError) as raised:
            worker.submit("call", {"method": "getType"})
        assert raised.value.execution_state_unknown is True
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"method": "getString"})
    assert len(writes) == 1 and "type" not in writes[0]


@pytest.mark.parametrize("require_source_binding", [False, True])
@pytest.mark.parametrize("auth", [
    None, [], "invalid-json", "timeout", {"ok": True, "type": "unexpected_type", "generation": 1},
    {"ok": 1, "type": "authenticated", "generation": 1},
    {"ok": "true", "type": "authenticated", "generation": 1},
    {"ok": True, "generation": 1},
    {"ok": True, "type": "authenticated"},
    {"ok": True, "type": "authenticated", "generation": True},
    {"ok": True, "type": "authenticated", "generation": 0},
    {"ok": True, "type": "authenticated", "generation": 1, "extra": "unexpected"},
    {"ok": True, "type": "authenticated", "generation": 1, "execution_state_unknown": True},
])
def test_malformed_authentication_latches_before_probe_or_command(monkeypatch, tmp_path, auth, require_source_binding):
    writes = []

    class Stream:
        def write(self, value):
            writes.append(json.loads(value))
            return len(value)

        def flush(self): pass

        def readline(self):
            if auth == "invalid-json": return b"{\n"
            if auth == "timeout": raise TimeoutError("synthetic timeout")
            return json.dumps(auth).encode() + b"\n"

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): pass
        def makefile(self, *_args): return Stream()

    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "malformed-auth")
    worker._port, worker._generation, worker._token = 54321, 1, "synthetic-token"
    with worker.operation_context("malformed-auth"):
        with pytest.raises(JavaWorkerError) as raised:
            worker._request({"type": "call", "request_id": "auth-test"}, timeout_s=1,
                            require_source_binding=require_source_binding)
        assert raised.value.execution_state_unknown is True
        assert raised.value.reply["transport_stage"] == "authentication"
        with pytest.raises(JavaWorkerError) as blocked:
            worker.submit("call", {"method": "getString"})
        assert blocked.value is raised.value
    assert len(writes) == 1 and "type" not in writes[0]


@pytest.mark.parametrize("has_result", [False, True])
@pytest.mark.parametrize("path", ["request", "submit", "decoder"])
def test_successful_reply_requires_result_but_accepts_explicit_null(tmp_path, has_result, path):
    def response(body):
        reply = {"ok": True, "type": body["type"], "request_id": body["request_id"],
                 "status": "SUCCEEDED"}
        if has_result:
            reply["result"] = None
        return reply

    scope = (_socket_backed_worker(tmp_path, response) if path != "decoder" else
             nullcontext((PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                               state_dir=tmp_path / "decoder-worker"), [])))
    with scope as (worker, received):
        body = {"type": "call", "request_id": "missing-result", "method": "getDoubleArray"}
        with worker.operation_context("result-check"):
            def invoke():
                if path == "request":
                    return java_worker._decode_reply(worker._request(body, timeout_s=1), worker)
                if path == "submit":
                    return java_worker._decode_reply(worker.submit("call", {"method": "getDoubleArray"},
                                                                   request_id="missing-result"), worker)
                return java_worker._decode_reply(response(body), worker)

            if has_result:
                assert invoke() is None
            else:
                with pytest.raises(JavaWorkerError) as raised:
                    invoke()
                assert raised.value.execution_state_unknown is True
                with pytest.raises(JavaWorkerError) as blocked:
                    worker.submit("call", {"method": "getString"})
                assert blocked.value is raised.value
        if path != "decoder":
            assert len(received) == 1


def test_submit_latches_missing_result_even_when_transport_is_overridden(tmp_path, monkeypatch):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "missing-result")
    frames = []
    def request(body, **_kwargs):
        frames.append(body)
        return {"ok": True, "type": body["type"], "request_id": body["request_id"], "status": "SUCCEEDED"}
    monkeypatch.setattr(worker, "_request", request)
    with worker.operation_context("missing-result"):
        reply = worker.submit("call", {"method": "getDoubleArray"})
        assert reply["execution_state_unknown"] is True
        with pytest.raises(JavaWorkerError) as raised:
            java_worker._decode_reply(reply, worker)
        assert raised.value.execution_state_unknown is True
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"method": "getString"})
    assert len(frames) == 1


@pytest.mark.parametrize("unknown_where", ["outer", "inner"])
def test_nested_witness_only_scopes_share_the_first_unknown(tmp_path, monkeypatch, unknown_where):
    from comsol_mcp._domain_outcome import witness_scope

    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "nested-witness")
    frames = []
    def request(body, **_kwargs):
        frames.append(body["method"])
        if body["method"] == "uncertain":
            return {"ok": False, "status": "FAILED", "type": body["type"],
                    "request_id": body["request_id"], "failure": {
                        "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}}
        return {"ok": True, "status": "SUCCEEDED", "type": body["type"],
                "request_id": body["request_id"], "result": None}
    monkeypatch.setattr(worker, "_request", request)
    with witness_scope() as outer:
        if unknown_where == "outer":
            worker.submit("call", {"method": "uncertain"})
        with witness_scope() as inner:
            if unknown_where == "inner":
                worker.submit("call", {"method": "uncertain"})
            else:
                with pytest.raises(JavaWorkerError):
                    worker.submit("call", {"method": "nested"})
            assert inner.unknown_worker_replies == 1
        assert outer.unknown_worker_replies == 1
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"method": "after_nested"})
    with witness_scope():
        assert worker.submit("call", {"method": "independent"})["result"] is None
    assert frames == ["uncertain", "independent"]


def test_independent_operation_ids_do_not_inherit_previous_unknown(tmp_path, monkeypatch):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "separate-operations")
    frames = []
    def request(body, **_kwargs):
        frames.append(body["method"])
        if body["method"] == "uncertain":
            return {"ok": False, "status": "FAILED", "type": body["type"],
                    "request_id": body["request_id"], "failure": {
                        "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}}
        return {"ok": True, "status": "SUCCEEDED", "type": body["type"],
                "request_id": body["request_id"], "result": None}
    monkeypatch.setattr(worker, "_request", request)
    with worker.operation_context("A"):
        worker.submit("call", {"method": "uncertain"})
    with worker.operation_context("B"):
        assert worker.submit("call", {"method": "independent"})["result"] is None
    with worker.operation_context("A"):
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"method": "reentered"})
    assert frames == ["uncertain", "independent"]


@pytest.mark.parametrize("kind", ["health", "status"])
def test_unresolved_control_reply_is_raised_with_original_evidence(tmp_path, monkeypatch, kind):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "unknown-control")
    frames = []
    def request(body, **_kwargs):
        frames.append(body)
        if kind == "health":
            return {"ok": True, "status": "HEALTHY", "instance_id": "synthetic", "execution_state_unknown": True}
        return {"ok": True, "status": "RUNNING", "request_id": body["request_id"]}
    monkeypatch.setattr(worker, "_request", request)
    with worker.operation_context("unknown-control"):
        with pytest.raises(JavaWorkerError) as raised:
            worker.runtime_metadata() if kind == "health" else worker.status("original")
        assert raised.value.execution_state_unknown is True
        assert raised.value.reply["status"] == ("HEALTHY" if kind == "health" else "RUNNING")
        with pytest.raises(JavaWorkerError) as blocked:
            worker.health()
        assert blocked.value is raised.value
    assert len(frames) == 1


def test_attaching_existing_worker_preserves_unknown_health_evidence(tmp_path, monkeypatch):
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
                                  state_dir=tmp_path / "existing")
    endpoint = tmp_path / "existing-endpoint.json"
    endpoint.write_text(json.dumps({"pid": 1234, "port": 32123, "token": "synthetic-token", "generation": 1,
                                    "server_lock_root": str(worker.paths.resolved_global_lock_root),
                                    "worker_source_sha256": "synthetic-hash"}))
    monkeypatch.setattr(java_worker, "process_identity", lambda _pid: {"alive": True, "start_epoch_ms": None})
    original = JavaWorkerError("health unresolved", reply={"status": "HEALTHY", "execution_state_unknown": True})
    def health(**_kwargs):
        raise original
    monkeypatch.setattr(worker, "health", health)
    with pytest.raises(JavaWorkerError) as raised:
        worker._attach_existing(endpoint, expected_source_sha256="synthetic-hash")
    assert raised.value.execution_state_unknown is True
    assert raised.value.reply == original.reply
    assert raised.value.__cause__ is original


def test_status_type_mismatch_preserves_original_request_and_blocks_later_calls(tmp_path):
    request_id = "original-worker-call"

    def response(body):
        return {"ok": True, "request_id": body["request_id"], "type": "model",
                "status": "SUCCEEDED", "result": None, "generation": 8}

    with _socket_backed_worker(tmp_path, response) as (worker, received):
        original = {"type": "call", "request_id": request_id, "status": "RUNNING"}
        worker._known_requests[request_id] = original
        with worker.operation_context("status-mismatch"):
            with pytest.raises(JavaWorkerError) as raised:
                worker.status(request_id)
            assert raised.value.execution_state_unknown is True
            with pytest.raises(JavaWorkerError):
                worker.submit("model", {"tag": "later"})
        assert worker._known_requests[request_id] is original
        assert len(received) == 1 and received[0]["type"] == "status"


def test_socket_worker_accepts_exact_request_id_and_caches_task_reply(tmp_path):
    request_id = "socket-correlation-exact"

    def response(body):
        return {
            "ok": True, "request_id": body["request_id"], "status": "RUNNING",
            "generation": 8,
        }

    with _socket_backed_worker(tmp_path, response) as (worker, received):
        reply = worker.submit(
            "model", {"tag": "no-engine"}, request_id=request_id,
            queue_timeout_s=0, rpc_timeout_s=1,
        )
        assert reply["request_id"] == request_id
        assert worker._known_requests[request_id] == response({"request_id": request_id})
        assert reply["execution_state_unknown"] is True and reply["safe_retry"] is False
        assert worker.generation == 5  # correlation alone does not validate this incomplete reply
        assert len(received) == 1


@pytest.mark.parametrize(
    ("request_kind", "request_id", "code"),
    [
        ("status", "missing-status-control", "REQUEST_NOT_FOUND"),
        ("submit", "conflict-control", "IDEMPOTENCY_KEY_CONFLICT"),
        ("unknown", "unknown-command-control", "UNKNOWN_COMMAND"),
    ],
)
def test_socket_worker_preserves_idless_protocol_rejection_diagnostics(
    tmp_path, request_kind, request_id, code,
):
    with _socket_backed_worker(
        tmp_path, lambda _body: {"ok": False, "code": code, "message": "protocol refusal"},
    ) as (worker, received):
        if request_kind == "status":
            with pytest.raises(JavaWorkerError) as raised:
                worker.status(request_id)
            reply = raised.value.reply
            assert raised.value.execution_state_unknown is True
        elif request_kind == "submit":
            reply = worker.submit(
                "model", {"tag": "different-body"}, request_id=request_id,
                queue_timeout_s=0, rpc_timeout_s=1,
            )
        else:
            reply = worker._request(
                {"type": "not_a_worker_command", "request_id": request_id},
                timeout_s=1,
            )
        assert reply["code"] == code
        assert request_id not in worker._known_requests
        assert len(received) == 1


def test_java_worker_persists_private_endpoint_metadata(worker, tmp_path_factory):
    # The endpoint has the token needed to reconnect after a control restart,
    # so it must be private and callers must never create a replacement to
    # replay an unknown request.
    endpoint = worker.state_dir / "worker_endpoint.json"
    saved = json.loads(endpoint.read_text())
    assert saved["host"] == "127.0.0.1"
    assert saved["port"] == worker.endpoint[1]
    assert len(saved["token"]) >= 32
    assert isinstance(saved["process_start_epoch_ms"], int)
    assert saved["process_start_epoch_ms"] > 0
    if sys.platform == "win32":
        _assert_windows_endpoint_acl(endpoint)
    else:
        assert endpoint.stat().st_mode & 0o077 == 0


def test_windows_acl_owner_rights_is_resolved_to_verified_owner(tmp_path):
    endpoint = tmp_path / "worker_endpoint.json"
    endpoint.write_bytes(b"{}\n")
    current_sid = "S-1-5-21-100-200-300-400"
    metadata = {
        "current_user_sid": current_sid,
        "owner_sid": "S-1-5-32-544",
        "access": [
            {"sid": "S-1-3-4", "type": "Allow"},
            {"sid": "S-1-5-18", "type": "Allow"},
            {"sid": "S-1-5-32-544", "type": "Allow"},
        ],
    }
    _validate_windows_endpoint_acl_metadata(endpoint, metadata)
    assert endpoint.read_bytes() == b"{}\n"


@pytest.mark.parametrize(
    "metadata",
    [
        {
            "current_user_sid": "S-1-5-21-100-200-300-400",
            "owner_sid": "S-1-5-21-foreign",
            "access": [{"sid": "S-1-5-21-100-200-300-400", "type": "Allow"}],
        },
        {
            "current_user_sid": "S-1-5-21-100-200-300-400",
            "owner_sid": "S-1-5-21-100-200-300-400",
            "access": [{"sid": "S-1-1-0", "type": "Allow"}],
        },
    ],
    ids=["foreign-owner", "everyone-allow"],
)
def test_windows_acl_metadata_rejects_foreign_owner_and_broad_allow(tmp_path, metadata):
    endpoint = tmp_path / "worker_endpoint.json"
    endpoint.write_bytes(b"{}\n")
    with pytest.raises(AssertionError):
        _validate_windows_endpoint_acl_metadata(endpoint, metadata)


def test_windows_jdk_executables_keep_space_containing_paths(monkeypatch, tmp_path):
    paths = JavaWorkerPaths(tmp_path / "COMSOL 6.4", tmp_path / "JDK 11", project_root=tmp_path, platform_name="nt")
    assert paths.executable("java").name == "java.exe"
    assert paths.executable("javac").name == "javac.exe"
    assert "JDK 11" in str(paths.executable("java"))


def test_windows_compile_uses_exe_semicolon_classpath_and_utf8_decoding(monkeypatch, tmp_path):
    root, jdk = tmp_path / "COMSOL 6.4", tmp_path / "JDK 11"
    (root / "bin").mkdir(parents=True); (root / "apiplugins").mkdir()
    (root / "bin" / "comsolclientpath.txt").write_text("client.jar\nsecond.jar\n")
    (root / "apiplugins" / "client.jar").write_bytes(b"jar")
    (root / "apiplugins" / "second.jar").write_bytes(b"jar")
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "java.exe").write_bytes(b"")
    (jdk / "bin" / "javac.exe").write_bytes(b"")
    observed = {}
    def compilation(command, **kwargs):
        observed.update(command=command, kwargs=kwargs)
        return SimpleNamespace(returncode=1, stdout="", stderr="编译失败")
    monkeypatch.setattr(java_worker.subprocess, "run", compilation)
    worker = PersistentJavaWorker(JavaWorkerPaths(root, jdk, project_root=tmp_path, platform_name="nt"), state_dir=tmp_path / "state with spaces")
    with pytest.raises(JavaWorkerError, match="编译失败"):
        worker.start()
    assert observed["command"][0].endswith("javac.exe")
    assert ";" in observed["command"][2]
    assert observed["kwargs"]["encoding"] == "utf-8"
    assert observed["kwargs"]["errors"] == "replace"


def test_windows_classpath_prefers_complete_apiplugins_without_scanning_plugins(tmp_path):
    root = tmp_path / "COMSOL 6.4"
    (root / "bin").mkdir(parents=True); (root / "plugins").mkdir(); (root / "apiplugins").mkdir()
    (root / "bin" / "comsolclientpath.txt").write_text("com.comsol.api_1.0.0.jar\n")
    expected = root / "apiplugins" / "com.comsol.api_1.0.0.jar"
    expected.write_bytes(b"api")
    (root / "plugins" / "unlisted.jar").write_bytes(b"must-not-be-scanned")
    (root / "plugins" / "com.comsol.api_1.0.0.jar").write_bytes(b"alternate-complete-single-entry")
    paths = JavaWorkerPaths(root, tmp_path / "JDK", project_root=tmp_path, platform_name="nt")
    classpath, _, count, _ = paths.classpath()
    assert classpath == str(expected)
    assert count == 1


def test_windows_classpath_uses_complete_plugins_only_when_apiplugins_is_incomplete(tmp_path):
    root = tmp_path / "COMSOL 6.4"
    (root / "bin").mkdir(parents=True); (root / "plugins").mkdir(); (root / "apiplugins").mkdir()
    (root / "bin" / "comsolclientpath.txt").write_text("first.jar\nsecond.jar\n")
    (root / "apiplugins" / "first.jar").write_bytes(b"partial")
    first, second = root / "plugins" / "first.jar", root / "plugins" / "second.jar"
    first.write_bytes(b"first"); second.write_bytes(b"second")
    paths = JavaWorkerPaths(root, tmp_path / "JDK", project_root=tmp_path, platform_name="nt")
    classpath, _, count, _ = paths.classpath()
    assert classpath == ";".join((str(first), str(second)))
    assert count == 2


def test_windows_classpath_rejects_partial_roots_instead_of_mixing(tmp_path):
    root = tmp_path / "COMSOL 6.4"
    (root / "bin").mkdir(parents=True); (root / "plugins").mkdir(); (root / "apiplugins").mkdir()
    (root / "bin" / "comsolclientpath.txt").write_text("first.jar\nsecond.jar\n")
    (root / "apiplugins" / "first.jar").write_bytes(b"first")
    (root / "plugins" / "second.jar").write_bytes(b"second")
    paths = JavaWorkerPaths(root, tmp_path / "JDK", project_root=tmp_path, platform_name="nt")
    with pytest.raises(JavaWorkerError, match="no complete official COMSOL classpath root"):
        paths.classpath()


def test_windows_classpath_missing_manifest_entry_fails_precisely(tmp_path):
    root = tmp_path / "COMSOL 6.4"
    (root / "bin").mkdir(parents=True); (root / "plugins").mkdir()
    (root / "bin" / "comsolclientpath.txt").write_text("missing.jar\n")
    paths = JavaWorkerPaths(root, tmp_path / "JDK", project_root=tmp_path, platform_name="nt")
    with pytest.raises(JavaWorkerError, match="missing.jar"):
        paths.classpath()


def test_reused_worker_pid_with_different_creation_time_is_stale(monkeypatch, tmp_path):
    endpoint = tmp_path / "worker_endpoint.json"
    endpoint.write_text(json.dumps({"pid": 4242, "port": 1, "token": "x" * 32,
                                    "generation": 5, "process_start_epoch_ms": 100}))
    probe = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    monkeypatch.setattr(java_worker, "process_identity", lambda pid: {"alive": True, "start_epoch_ms": 101})
    assert probe._attach_existing(endpoint) is None
    assert probe._next_generation == 6
    assert not endpoint.exists()


def test_windows_unverifiable_live_worker_never_starts_replacement(monkeypatch, tmp_path):
    endpoint = tmp_path / "worker_endpoint.json"
    endpoint.write_text(json.dumps({"pid": 4242, "port": 1, "token": "x" * 32,
                                    "generation": 5, "process_start_epoch_ms": 100}))
    probe = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    monkeypatch.setattr(java_worker, "process_identity", lambda pid: {"alive": True, "start_epoch_ms": None})
    probe.paths = JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path, platform_name="nt")
    with pytest.raises(JavaWorkerError, match="identity cannot be verified"):
        probe._attach_existing(endpoint)
    assert endpoint.exists()


def test_java_worker_reconnects_existing_endpoint_without_spawning_or_replaying(worker):
    reattached = PersistentJavaWorker(worker.paths, state_dir=worker.state_dir)
    observed = reattached.start()
    assert observed["status"] == "HEALTHY"
    assert reattached.endpoint == worker.endpoint
    assert reattached.generation == worker.generation
    # It attached to the existing child, therefore close must not own or kill it.
    reattached.close()
    assert worker.health(timeout_s=1)["status"] == "HEALTHY"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner semantics only")
def test_windows_existing_foreign_lock_root_is_rejected_without_takeover(tmp_path):
    lock_root = tmp_path / "foreign-lock-root"
    lock_root.mkdir()
    _set_windows_owner(lock_root, "S-1-5-32-544")
    assert _windows_acl_metadata(lock_root)["owner_sid"] == "S-1-5-32-544"
    paths = JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path, global_lock_root=lock_root)
    instance = PersistentJavaWorker(paths, state_dir=tmp_path / "worker-state")
    try:
        instance.start()
        rejected = instance.submit("lock_selftest", {"port": 65001}, request_id="foreign-root", rpc_timeout_s=1)
        assert rejected["status"] == "FAILED"
        assert rejected["failure"]["code"] == "PERMISSION_DENIED"
        assert _windows_acl_metadata(lock_root)["owner_sid"] == "S-1-5-32-544"
    finally:
        instance.close()


def test_dead_owned_worker_increments_generation_before_replacement(tmp_path):
    if not _worker_build_environment_available():
        pytest.skip("COMSOL 6.4/JDK 11 local Worker build environment unavailable")
    first = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11), state_dir=tmp_path)
    first.start(); previous_generation = first.generation; first.close()
    endpoint = tmp_path / "worker_endpoint.json"
    saved = json.loads(endpoint.read_text())
    # A stale endpoint's PID is intentionally made impossible here. A PID that
    # is alive but cannot serve its recorded endpoint is a reconciliation
    # blocker, never a reason to start another worker.
    saved["pid"] = 999999
    endpoint.write_text(json.dumps(saved))
    endpoint.chmod(0o600)
    replacement = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11), state_dir=tmp_path)
    try:
        replacement.start()
        assert replacement.generation == previous_generation + 1
    finally:
        replacement.close()


def test_same_request_id_with_different_body_is_rejected_without_replay(worker):
    request_id = "idempotency-conflict-control-only"
    worker.submit("model", {"tag": "first"}, request_id=request_id, queue_timeout_s=0, rpc_timeout_s=1)
    conflict = worker.submit("model", {"tag": "second"}, request_id=request_id, queue_timeout_s=0, rpc_timeout_s=1)
    assert conflict["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    with pytest.raises(JavaWorkerError) as raised:
        worker.status(request_id)
    assert raised.value.execution_state_unknown is True
    assert raised.value.reply["request_id"] == request_id


def test_unknown_command_is_rejected_and_parallel_control_queries_remain_responsive(worker):
    unknown = worker._request({"type": "not_a_worker_command"}, timeout_s=1)
    assert unknown["code"] == "UNKNOWN_COMMAND"
    codec = worker._request({"type": "codec_selftest"}, timeout_s=1)
    assert codec["result"]["kind"] == "map"
    assert codec["result"]["nested"] == {"value": 7}
    assert codec["result"]["array"] == ["x", 2]
    assert codec["result"]["nonfinite_rejected"] is True
    assert codec["result"]["nonfinite_rejected_count"] == 4
    assert codec["result"]["nonfinite_code"] == "NON_FINITE_JSON_VALUE"
    assert codec["result"]["finite_passed"] is True
    assert codec["result"]["structured_failure_verified"] is True
    reflection = worker._request({"type": "reflection_selftest"}, timeout_s=1)
    assert reflection["result"]["duplicate_interface_tag"] == "resolved"
    assert reflection["result"]["numerical_allowed"] is True
    assert reflection["result"]["selection_init_dimension"] == {
        "valid_2": True,
        "valid_3": True,
        "oversized_rejected": True,
        "negative_rejected": True,
        "fractional_rejected": True,
    }
    with ThreadPoolExecutor(max_workers=8) as executor:
        replies = list(executor.map(lambda _: worker.health(timeout_s=1), range(16)))
    assert all(reply["status"] == "HEALTHY" for reply in replies)

def test_operation_context_publishes_request_linkage_and_redacts_credentials(worker):
    events: list[dict] = []
    with worker.operation_context("op-worker-link", on_request_event=events.append):
        worker.submit("model", {"tag": "no-engine", "password": "do-not-log"},
                      request_id="linked-control-only", queue_timeout_s=0, rpc_timeout_s=1)
    assert events[0]["operation_id"] == "op-worker-link"
    assert events[0]["request_id"] == "linked-control-only"
    assert len(events[0]["request_hash"]) == 64
    assert events[0]["metadata"]["password"] == "<redacted>"
    assert any(event["phase"] == "observed" for event in events)


def test_generation_sync_updates_private_reconnect_record(tmp_path):
    endpoint = tmp_path / "worker_endpoint.json"
    endpoint.write_text(json.dumps({"generation": 1, "token": "x" * 32, "pid": 1, "port": 1}))
    endpoint.chmod(0o600)
    probe = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    probe._sync_generation({"generation": 2})
    assert probe.generation == 2
    assert json.loads(endpoint.read_text())["generation"] == 2


@pytest.mark.parametrize("status", ["RUNNING", "QUEUED"])
@pytest.mark.parametrize("queue_wait", [0, 0.01])
def test_bounded_submit_is_active_and_status_observes_same_request(tmp_path, monkeypatch, status, queue_wait):
    frames, events = [], []
    class Stream:
        def write(self, data):
            self.body = json.loads(data)
            if "type" in self.body:
                frames.append(self.body["type"])
            return len(data)
        def flush(self): pass
        def readline(self):
            if "type" not in self.body:
                return b'{"ok":true,"type":"authenticated","generation":1}\n'
            return json.dumps({"ok": True, "request_id": self.body["request_id"],
                               "type": "modelutil", "status": status}).encode() + b"\n"
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, *_args): pass
        def makefile(self, *_args): return Stream()
    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_a, **_kw: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    worker._port, worker._generation, worker._token = 32123, 1, "synthetic"
    with worker.operation_context("bounded", on_request_event=events.append):
        reply = worker.submit("modelutil", {"method": "tags", "args": []}, request_id="active",
                              queue_timeout_s=queue_wait, rpc_timeout_s=1)
        assert reply["status"] == status and "execution_state_unknown" not in reply
        assert java_worker._decode_reply(reply, worker) == reply
        assert worker.status("active")["status"] == status
    assert frames == ["modelutil", "status"]
    assert [event["status"] for event in events if event["phase"] == "observed"] == [status]


@pytest.mark.parametrize("damage", ["missing_ok", "explicit_unknown", "wrong_type"])
def test_bounded_submit_ambiguous_active_reply_fences_followup(tmp_path, damage):
    def response(body):
        reply = {"ok": True, "request_id": body["request_id"], "type": "call", "status": "RUNNING"}
        if damage == "missing_ok":
            reply.pop("ok")
        elif damage == "explicit_unknown":
            reply["details"] = {"execution_state_unknown": True}
        else:
            reply["type"] = "model"
        return reply
    with _socket_backed_worker(tmp_path, response) as (worker, frames):
        with worker.operation_context("ambiguous-active"):
            reply = worker.submit("call", {}, request_id="active", queue_timeout_s=0, rpc_timeout_s=1)
            assert reply["execution_state_unknown"] is True
            with pytest.raises(JavaWorkerError) as raised:
                worker.status("active")
            assert raised.value.execution_state_unknown is True
        assert [frame["type"] for frame in frames] == ["call"]


@pytest.mark.parametrize("kind", ["code_compile", "code_execute"])
@pytest.mark.parametrize("active", ["QUEUED", "RUNNING"])
@pytest.mark.parametrize("receipt", ["valid", "wrong_source", "binding_lost"])
def test_bounded_source_request_stays_active_until_bound_terminal_receipt(
    tmp_path, monkeypatch, kind, active, receipt,
):
    source = b"public class NewTask {}\n"
    digest = hashlib.sha256(source).hexdigest()
    frames, original, observations = [], {}, []
    class Stream:
        def write(self, data):
            body = json.loads(data)
            frame_type = body.get("type")
            if frame_type is None:
                self.reply = {"ok": True, "type": "authenticated", "generation": 1}
            elif frame_type == "source_binding_capabilities":
                frames.append(frame_type)
                self.reply = {"ok": True, "type": frame_type, "request_id": body["request_id"],
                              "status": "SUCCEEDED", "result": {
                                  "source_binding_protocol": 2,
                                  "worker_build_id": java_worker._SOURCE_BINDING_WORKER_BUILD_ID,
                                  "instance_id": "worker-source-test"}}
            elif frame_type == kind:
                frames.append(frame_type)
                original.update(body)
                self.reply = {"ok": True, "type": kind, "request_id": body["request_id"], "status": active}
            else:
                assert frame_type == "status"
                frames.append(frame_type)
                self.reply = {"ok": True, "type": kind, "request_id": body["request_id"], "status": active}
                if frames.count("status") == 2:
                    result = {"source_sha256": "other" if receipt == "wrong_source" else digest,
                              "entrypoint": "NewTask", "worker_build_id": original["expected_worker_build_id"],
                              "worker_instance_id": original["expected_worker_instance_id"]}
                    if kind == "code_execute":
                        result.update(executed=True, model_tag="m1")
                    else:
                        result["compiled"] = True
                    self.reply.update(status="SUCCEEDED", result=result)
            return len(data)
        def flush(self): pass
        def readline(self): return json.dumps(self.reply).encode() + b"\n"
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, *_args): pass
        def makefile(self, *_args): return Stream()
    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_a, **_kw: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    worker._port, worker._generation, worker._token = 32123, 1, "synthetic"
    body = {**java_worker._encode_source_snapshot("NewTask.java", source), "entrypoint": "NewTask",
            "expected_source_sha256": digest}
    if kind == "code_execute":
        body.update(tag="m1", arguments={})
    with worker.operation_context("source-operation", on_request_event=observations.append):
        reply = worker.submit(kind, body, request_id="source-active", queue_timeout_s=0, rpc_timeout_s=1)
        assert reply["status"] == active and "execution_state_unknown" not in reply
        assert "source_snapshot_b64" not in worker._source_request_bindings["source-active"]
        assert worker.status("source-active")["status"] == active
        if receipt == "binding_lost":
            del worker._source_request_bindings["source-active"]
        if receipt == "valid":
            terminal = worker.status("source-active")
            assert terminal["status"] == "SUCCEEDED" and terminal["_source_binding_verified"] is True
        else:
            with pytest.raises(JavaWorkerError) as raised:
                worker.status("source-active")
            assert raised.value.execution_state_unknown is True
            with pytest.raises(JavaWorkerError):
                worker.status("source-active")
    assert frames == ["source_binding_capabilities", kind, "status", "status"]
    assert next(event for event in observations if event["phase"] == "observed")["status"] == active


def test_timeout_retains_submitted_type_for_status_correlation(tmp_path, monkeypatch):
    frames = []
    class Stream:
        def write(self, data):
            self.body = json.loads(data)
            if "type" in self.body:
                frames.append(self.body["type"])
            return len(data)
        def flush(self): pass
        def readline(self):
            if "type" not in self.body:
                return b'{"ok":true,"type":"authenticated","generation":1}\n'
            if self.body["type"] == "call":
                raise socket.timeout()
            return json.dumps({"ok": True, "request_id": self.body["request_id"],
                               "type": "model", "status": "RUNNING"}).encode() + b"\n"
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, *_args): pass
        def makefile(self, *_args): return Stream()
    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_a, **_kw: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    worker._port, worker._generation, worker._token = 32123, 1, "synthetic"
    with worker.operation_context("original"):
        with pytest.raises(java_worker.JavaWorkerTimeout):
            worker.submit("call", {}, request_id="timed-out", rpc_timeout_s=1)
    assert worker._known_requests["timed-out"]["type"] == "call"
    with worker.operation_context("recovery"):
        with pytest.raises(JavaWorkerError) as raised:
            worker.status("timed-out")
        assert raised.value.execution_state_unknown is True
        assert raised.value.reply["code"] == "WORKER_RESPONSE_TYPE_MISMATCH"
    assert worker._known_requests["timed-out"]["type"] == "call"
    assert frames == ["call", "status"]


def test_wrong_initial_reply_type_cannot_poison_later_status_correlation(tmp_path, monkeypatch):
    frames = []
    class Stream:
        def write(self, data):
            self.body = json.loads(data)
            if "type" in self.body:
                frames.append(self.body["type"])
            return len(data)
        def flush(self): pass
        def readline(self):
            if "type" not in self.body:
                return b'{"ok":true,"type":"authenticated","generation":1}\n'
            return json.dumps({"ok": True, "request_id": self.body["request_id"],
                               "type": "model", "status": "RUNNING"}).encode() + b"\n"
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, *_args): pass
        def makefile(self, *_args): return Stream()
    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_a, **_kw: Connection())
    worker = PersistentJavaWorker(JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path), state_dir=tmp_path)
    worker._port, worker._generation, worker._token = 32123, 1, "synthetic"
    with worker.operation_context("initial"):
        reply = worker.submit("call", {}, request_id="wrong-type", queue_timeout_s=0, rpc_timeout_s=1)
        assert reply["execution_state_unknown"] is True
    assert worker._known_requests["wrong-type"]["type"] == "model"  # Untrusted observed reply.
    assert worker._known_request_type("wrong-type") == "call"  # Original submitted type.
    with worker.operation_context("recovery"):
        with pytest.raises(JavaWorkerError) as raised:
            worker.status("wrong-type")
        assert raised.value.reply["code"] == "WORKER_RESPONSE_TYPE_MISMATCH"
        assert raised.value.execution_state_unknown is True
    assert frames == ["call", "status"]


@pytest.mark.parametrize("location", ["top_level", "result", "both"])
@pytest.mark.parametrize("route", ["submit", "status"])
def test_application_result_generation_does_not_change_worker_identity(tmp_path, location, route):
    def response(body):
        result = {"sample": "ordinary application data"}
        if location in {"result", "both"}: result["generation"] = 99
        reply = {"ok": True, "request_id": body["request_id"], "type": "call", "status": "SUCCEEDED",
                 "result": result}
        if location in {"top_level", "both"}: reply["generation"] = 99
        return reply
    with _socket_backed_worker(tmp_path, response) as (worker, _frames):
        worker._generation = 1
        endpoint = worker.state_dir / "worker_endpoint.json"
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        endpoint.write_text('{"generation": 1}', encoding="utf-8")
        if route == "submit":
            reply = worker.submit("call", {}, request_id="data", rpc_timeout_s=1)
        else:
            assert worker._remember_submitted_request_type("data", "call")
            reply = worker.status("data", timeout_s=1)
        assert java_worker._decode_reply(reply, worker)["sample"] == "ordinary application data"
        assert worker.generation == json.loads(endpoint.read_text())["generation"] == 1


def test_active_connect_result_does_not_update_worker_identity(tmp_path):
    def response(body):
        return {"ok": True, "request_id": body["request_id"], "type": "connect", "status": "RUNNING",
                "generation": 99, "result": {"generation": 99}}
    with _socket_backed_worker(tmp_path, response) as (worker, _frames):
        worker._generation = 1
        endpoint = worker.state_dir / "worker_endpoint.json"
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        endpoint.write_text('{"generation": 1}', encoding="utf-8")
        reply = worker.submit("connect", {}, request_id="connecting", queue_timeout_s=0, rpc_timeout_s=1)
        assert reply["status"] == "RUNNING" and "execution_state_unknown" not in reply
        assert worker.generation == json.loads(endpoint.read_text())["generation"] == 1


@pytest.mark.parametrize("kind", ["health", "connect", "status_connect"])
def test_verified_worker_identity_updates_generation(tmp_path, kind):
    def response(body):
        if kind == "health":
            return {"ok": True, "status": "HEALTHY", "generation": 2, "connected": False,
                    "server": "", "instance_id": "synthetic"}
        return {"ok": True, "request_id": body["request_id"], "type": "connect", "status": "SUCCEEDED", "generation": 99,
                "result": {"connected": True, "server": "127.0.0.1:32001", "generation": 2,
                           "instance_id": "synthetic", "engine_version": "6.4.0.293"}}
    with _socket_backed_worker(tmp_path, response) as (worker, _frames):
        worker._generation = 1
        endpoint = worker.state_dir / "worker_endpoint.json"
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        endpoint.write_text('{"generation": 1}', encoding="utf-8")
        original_endpoint = endpoint.read_bytes()
        if kind == "health":
            worker.health()
        elif kind == "status_connect":
            assert worker._remember_submitted_request_type("connect", "connect")
            worker.status("connect", timeout_s=1)
        else:
            worker.submit("connect", {}, request_id="connect", rpc_timeout_s=1)
        expected_generation = 1 if kind == "status_connect" else 2
        assert worker.generation == json.loads(endpoint.read_text())["generation"] == expected_generation
        if kind == "status_connect":
            assert endpoint.read_bytes() == original_endpoint


class _SaveModel(RemoteModel):
    def __init__(self, project_root: Path, current_path: Path) -> None:
        self._worker = SimpleNamespace(generation=1, paths=JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=project_root))
        self._generation, self._handle, self.java_type = 1, "test", "test"
        self.current_path, self.raw_paths = current_path, []

    def _call(self, method, *args, **kwargs):
        assert method == "getFilePath"
        return str(self.current_path)

    def _raw_save(self, path: str, **kwargs):
        self.raw_paths.append(Path(path))
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("model.txt", "complete candidate")


def test_remote_model_save_never_uses_empty_path_as_in_place_bypass(tmp_path):
    destination = tmp_path / "current.mph"
    model = _SaveModel(tmp_path, destination)
    published = model.save("")
    assert published["path"] == str(destination)
    assert model.raw_paths and model.raw_paths[0] != destination
    assert model.raw_paths[0].name.startswith(".current.mph.")
    assert destination.is_file()


def test_remote_model_overwrite_does_not_clobber_new_concurrent_file(tmp_path, monkeypatch):
    destination = tmp_path / "current.mph"
    model = _SaveModel(tmp_path, destination)
    raw_save = model._raw_save

    def racing_save(path, **kwargs):
        with zipfile.ZipFile(destination, "w") as archive:
            archive.writestr("model.txt", "other writer")
        raw_save(path, **kwargs)

    monkeypatch.setattr(model, "_raw_save", racing_save)
    with pytest.raises(_atomic_save.AtomicSaveError) as raised:
        model.save(str(destination), overwrite=True)
    assert raised.value.publication_status == "unknown"
    assert raised.value.temporary_retained is True
    with zipfile.ZipFile(destination) as archive:
        assert archive.read("model.txt") == b"other writer"


def test_remote_model_save_rejects_paths_outside_configured_project_root(tmp_path):
    model = _SaveModel(tmp_path, tmp_path / "current.mph")
    with pytest.raises(Exception):
        model.save(str(tmp_path.parent / "outside.mph"))
    assert not model.raw_paths


def test_remote_model_save_case_copy_uses_no_clobber_python_policy_and_java_save_copy_true(tmp_path):
    class RawRemoteModel(RemoteModel):
        def __init__(self, project_root):
            self._worker = SimpleNamespace(generation=1, paths=JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=project_root))
            self._generation, self._handle, self.java_type = 1, "test", "test"
            self.calls = []
            self.source_paths = []

        def _call(self, method, *args):
            self.calls.append((method, args))
            if method == "getFilePath":
                return ""
            if method == "save" and args[1] is True:
                with zipfile.ZipFile(args[0], "w") as archive:
                    archive.writestr("model.txt", "case copy")
                return None
            if method == "save" and args[1] == "java":
                source_path = Path(args[0])
                self.source_paths.append(source_path)
                # Model the basename-derived public source identifier instead
                # of writing a fixed payload that would hide a temp-name bug.
                source_path.write_text(f"public class {source_path.stem} {{}}\n", encoding="utf-8")
                return None
            if method == "save" and args[1] == "m":
                source_path = Path(args[0])
                self.source_paths.append(source_path)
                source_path.write_text(f"function model = {source_path.stem}()\nend\n", encoding="utf-8")
                return None
            raise AssertionError((method, args))

    root = tmp_path.resolve()
    model = RawRemoteModel(root)
    destination = root / "case.mph"
    published = model.save(str(destination), True, overwrite=False)
    assert published["artifact"]["verified"] is True
    assert model.calls[-1][0] == "save"
    assert model.calls[-1][1][1] is True  # Java's boolean remains saveCopy=true.

    # The historical second-string overload remains a Java source export. It
    # is published as text and never passed through the MPH ZIP verifier.
    java_path = root / "Config.java"
    export = model.save(str(java_path), "java", overwrite=False)
    assert export["artifact"]["verified"] is True
    assert java_path.read_text(encoding="utf-8") == "public class Config {}\n"
    assert model.calls[-1][0] == "save"
    assert model.calls[-1][1][1] == "java"
    source_path = model.source_paths[-1]
    assert source_path.name == java_path.name
    assert source_path.parent != java_path.parent
    assert export["checkpoint"]["temporary_basename_matches"] is True
    assert export["checkpoint"]["source_basename"] == java_path.name
    assert export["checkpoint"]["temporary_directory_removed"] is True
    assert not source_path.parent.exists()

    java_path.write_text("old source", encoding="utf-8")
    replaced = model.save(str(java_path), "java", overwrite=True)
    assert java_path.read_text(encoding="utf-8") == "public class Config {}\n"
    assert replaced["checkpoint"]["publish_mode"] == "atomic_replace"
    assert model.source_paths[-1].name == java_path.name

    matlab_path = root / "Busbar.m"
    matlab_export = model.save(str(matlab_path), "m", overwrite=False)
    assert matlab_path.read_text(encoding="utf-8") == "function model = Busbar()\nend\n"
    assert model.source_paths[-1].name == matlab_path.name
    assert model.source_paths[-1].parent != matlab_path.parent
    assert matlab_export["checkpoint"]["temporary_basename_matches"] is True

    with pytest.raises(Exception):
        model.save(str(java_path), "java", overwrite=False)
    assert java_path.read_text(encoding="utf-8") == "public class Config {}\n"
    with pytest.raises(Exception):
        model.save(str(root.parent / "outside.java"), "java")

    # The legacy bool argument remains adapter-compatible: its value does not
    # become the Python overwrite policy or get passed as Java saveCopy=false.
    legacy_bool_path = root / "legacy-bool.mph"
    model.save(str(legacy_bool_path), False, overwrite=False)
    assert model.calls[-1][0] == "save"
    assert model.calls[-1][1][1] is True

    destination.write_bytes(b"preserve existing file")
    with pytest.raises(Exception):
        model.save(str(destination), True, overwrite=False)
    assert destination.read_bytes() == b"preserve existing file"

    model._call("save", str(java_path), "java")
    assert model.calls[-1] == ("save", (str(java_path), "java"))


def test_atomic_source_export_fsync_uses_windows_writable_handle_and_retains_failed_source(tmp_path, monkeypatch):
    destination = tmp_path / "Model.java"
    writable_handles = {}
    open_records = []
    real_fsync = _atomic_save.os.fsync
    real_path_open = Path.open

    def windows_fsync(fd):
        # Simulate the Windows FlushFileBuffers contract: syncing a source file
        # opened read-only is rejected; only the shared r+b helper is accepted.
        assert writable_handles.get(fd) == ("r+b", True)
        return real_fsync(fd)

    def tracked_open(path, mode="r", *args, **kwargs):
        handle = real_path_open(path, mode, *args, **kwargs)
        if path.name == destination.name:
            record = (mode, handle.writable())
            writable_handles[handle.fileno()] = record
            open_records.append(record)
        return handle

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr(_atomic_save.os, "fsync", windows_fsync)
    monkeypatch.setattr(_atomic_save, "_fsync_parent", lambda _path: True)

    published = java_worker._atomic_export_file(
        destination,
        lambda path: path.write_text(f"public class {path.stem} {{}}\n", encoding="utf-8"),
        tmp_path,
        overwrite=False,
    )
    assert published["artifact"]["verified"] is True
    assert ("r+b", True) in open_records

    failed_destination = tmp_path / "Broken.java"

    def partial_then_fail(path):
        path.write_text(f"public class {path.stem} {{", encoding="utf-8")
        raise RuntimeError("injected source-export failure")

    with pytest.raises(JavaWorkerError, match="temporary evidence retained at") as raised:
        java_worker._atomic_export_file(failed_destination, partial_then_fail, tmp_path, overwrite=False)
    retained_path = Path(str(raised.value).rsplit("temporary evidence retained at ", 1)[1])
    assert retained_path.name == failed_destination.name
    assert retained_path.is_file()
    assert "public class Broken" in retained_path.read_text(encoding="utf-8")
    assert not failed_destination.exists()


def test_remote_client_load_serializes_path_objects_as_strings(tmp_path):
    class Worker:
        generation = 1
        def __init__(self): self.payload = None
        def submit(self, kind, payload, **_kwargs):
            self.payload = (kind, payload)
            return {"ok": True, "status": "SUCCEEDED", "result": {"$worker_handle": "model", "generation": 1}}
    worker = Worker()
    RemoteClient(worker).load(tmp_path / "model.mph", tag="loaded")
    assert worker.payload == ("modelutil", {"method": "load", "args": ["loaded", str(tmp_path / "model.mph")]})


def test_java_worker_code_methods_forward_the_independently_observed_source_hash():
    source = "public class NewTask { // 温度\r\n}\r\n".encode("utf-8")
    digest = hashlib.sha256(source).hexdigest()
    encoded = base64.b64encode(source).decode("ascii")

    class Recorder:
        def __init__(self):
            self.calls = []

        def submit(self, kind, payload, **kwargs):
            self.calls.append((kind, dict(payload), dict(kwargs)))
            return {"ok": True}

    worker = Recorder()
    PersistentJavaWorker.compile_java(worker, "NewTask.java", "NewTask", source_bytes=source,
                                      expected_source_sha256=digest, request_id="compile-1")
    PersistentJavaWorker.execute_java(worker, "mcp1", "NewTask.java", "NewTask", {}, source_bytes=source,
                                      expected_source_sha256=digest, request_id="execute-1")
    assert worker.calls[0][0:2] == (
        "code_compile", {"source_name": "NewTask.java", "source_snapshot_b64": encoded, "entrypoint": "NewTask",
                         "expected_source_sha256": digest})
    assert worker.calls[1][0:2] == (
        "code_execute", {"tag": "mcp1", "source_name": "NewTask.java", "source_snapshot_b64": encoded,
                         "entrypoint": "NewTask", "arguments": {}, "expected_source_sha256": digest})


def test_code_submit_refuses_missing_hash_without_contacting_worker():
    worker = object.__new__(PersistentJavaWorker)
    worker._operation_context = threading.local()
    worker._on_request_event = None
    worker._known_requests = {}

    def no_network(*_args, **_kwargs):
        pytest.fail("a code request without an expected hash must stop before Worker contact")

    original = java_worker.socket.create_connection
    java_worker.socket.create_connection = no_network
    try:
        with pytest.raises(JavaWorkerError) as raised:
            worker.submit("code_execute", {"source_artifact": "/project/NewTask.java"}, request_id="missing-hash")
    finally:
        java_worker.socket.create_connection = original
    assert raised.value.reply["code"] == "SOURCE_HASH_REQUIRED"
    assert raised.value.reply["source_operation_dispatched"] is False
    assert raised.value.execution_state_unknown is False


@pytest.mark.parametrize("damage,code", [
    ("legacy_path", "SOURCE_SNAPSHOT_REQUIRED"),
    ("path_as_name", "SOURCE_SNAPSHOT_REQUIRED"),
    ("wrong_digest", "SOURCE_HASH_MISMATCH"),
    ("invalid_utf8", "SOURCE_SNAPSHOT_INVALID"),
])
def test_code_submit_rejects_invalid_v2_frames_before_contact(monkeypatch, damage, code):
    worker = object.__new__(PersistentJavaWorker)
    worker._operation_context = threading.local()
    worker._on_request_event = None
    worker._known_requests = {}
    source = b"public class NewTask {}\n" if damage != "invalid_utf8" else b"\xff"
    payload = {"source_name": "NewTask.java", "source_snapshot_b64": base64.b64encode(source).decode("ascii"),
               "expected_source_sha256": hashlib.sha256(source).hexdigest(), "entrypoint": "NewTask"}
    if damage == "legacy_path":
        payload["source_artifact"] = "/project/NewTask.java"
    elif damage == "path_as_name":
        payload["source_name"] = "/project/NewTask.java"
    elif damage == "wrong_digest":
        payload["expected_source_sha256"] = "a" * 64
    monkeypatch.setattr(java_worker.socket, "create_connection",
                        lambda *_args, **_kwargs: pytest.fail("invalid source frame reached the Worker"))
    with pytest.raises(JavaWorkerError) as raised:
        worker.submit("code_execute", payload, request_id="invalid-v2")
    assert raised.value.reply["code"] == code
    assert raised.value.reply["source_operation_dispatched"] is False
    assert raised.value.execution_state_unknown is False


@pytest.mark.parametrize("legacy", ["unsupported", "protocol_v1", "explicit_unknown"])
def test_old_worker_without_source_binding_capability_never_receives_code_request(monkeypatch, tmp_path, legacy):
    writes = []
    source = b"public class NewTask {}\n"

    class ScriptedStream:
        def __init__(self):
            self.replies = [b'{"ok":true,"type":"authenticated","generation":1}\n']

        def write(self, value):
            row = json.loads(value.decode("utf-8"))
            writes.append(row)
            if row.get("type") == "source_binding_capabilities":
                if legacy == "unsupported":
                    self.replies.append(b'{"ok":false,"code":"UNKNOWN_COMMAND"}\n')
                else:
                    self.replies.append(json.dumps({"ok": True, "type": row["type"],
                        "status": "SUCCEEDED", "request_id": row["request_id"], "result": {
                            "source_binding_protocol": 1 if legacy == "protocol_v1" else 2,
                            "worker_build_id": java_worker._SOURCE_BINDING_WORKER_BUILD_ID,
                            "instance_id": "legacy-worker"},
                        "execution_state_unknown": legacy == "explicit_unknown"}).encode() + b"\n")
            return len(value)

        def flush(self):
            return None

        def readline(self):
            return self.replies.pop(0)

    stream = ScriptedStream()

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): return None
        def makefile(self, *_args): return stream

    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    worker = object.__new__(PersistentJavaWorker)
    worker._port = 51321
    worker._token = "test-token"
    worker._startup_unknown = None
    worker._process_factory = None
    worker._original_process_factory = None
    worker._coupled_admission_owner = None
    worker._known_requests = {}
    worker._operation_context = threading.local()
    worker._on_request_event = None

    from comsol_mcp._domain_outcome import witness_scope
    with witness_scope() as witness:
        with pytest.raises(JavaWorkerError) as raised:
            PersistentJavaWorker.execute_java(
                worker, "mcp1", "NewTask.java", "NewTask", {}, source_bytes=source,
                expected_source_sha256=hashlib.sha256(source).hexdigest(), request_id="old-worker-code")
    reply = raised.value.reply
    assert reply["status"] == "UNKNOWN"
    assert reply["execution_state_unknown"] is True
    assert reply["safe_retry"] is False
    assert reply["transport_stage"] == "source_binding_probe_reply"
    assert reply["reason"] == "source_binding_capability_mismatch"
    assert "code" not in reply
    assert reply["failure"]["code"] == "WORKER_SOURCE_BINDING_UNAVAILABLE"
    assert reply["failure"]["execution_state_unknown"] is True
    assert reply["failure"]["safe_retry"] is False
    assert "source_operation_dispatched" not in reply
    assert "source_operation_dispatched" not in reply["failure"]
    assert [row.get("type") for row in writes] == [None, "source_binding_capabilities"]
    assert witness.mutation_issued is False


def test_source_binding_probe_and_code_request_share_one_authenticated_connection(monkeypatch, tmp_path):
    writes = []
    events = []
    connections = []
    source = "public class NewTask { // Ω\r\n}\r\n".encode("utf-8")
    source_digest = hashlib.sha256(source).hexdigest()

    class ScriptedStream:
        def __init__(self):
            self.replies = [b'{"ok":true,"type":"authenticated","generation":1}\n']

        def write(self, value):
            row = json.loads(value.decode("utf-8"))
            writes.append(row)
            if row.get("type") == "source_binding_capabilities":
                self.replies.append(json.dumps({"ok": True, "type": "source_binding_capabilities", "status": "SUCCEEDED",
                    "request_id": row["request_id"], "result": {
                        "source_binding_protocol": 2,
                        "worker_build_id": java_worker._SOURCE_BINDING_WORKER_BUILD_ID,
                        "instance_id": "worker-unique-7"}}).encode() + b"\n")
            elif row.get("type") == "code_execute":
                self.replies.append(json.dumps({"ok": True, "type": "code_execute", "status": "SUCCEEDED",
                    "request_id": row["request_id"], "result": {"executed": True,
                    "source_sha256": row["expected_source_sha256"], "entrypoint": row["entrypoint"],
                    "model_tag": row["tag"], "worker_build_id": row["expected_worker_build_id"],
                    "worker_instance_id": row["expected_worker_instance_id"]}}).encode() + b"\n")
            return len(value)

        def flush(self): return None
        def readline(self): return self.replies.pop(0)

    stream = ScriptedStream()

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): return None
        def makefile(self, *_args): return stream

    def connect(*_args, **_kwargs):
        connection = Connection()
        connections.append(connection)
        return connection

    monkeypatch.setattr(java_worker.socket, "create_connection", connect)
    worker = object.__new__(PersistentJavaWorker)
    worker._port = 51322
    worker._token = "test-token"
    worker._startup_unknown = None
    worker._process_factory = None
    worker._original_process_factory = None
    worker._coupled_admission_owner = None
    worker._known_requests = {}
    worker._operation_context = threading.local()
    worker._on_request_event = None
    worker.state_dir = tmp_path / "worker-state"
    from comsol_mcp._domain_outcome import witness_scope
    with worker.operation_context("bound-operation", on_request_event=events.append):
        with witness_scope() as witness:
            reply = PersistentJavaWorker.execute_java(
                worker, "mcp1", "NewTask.java", "NewTask", {}, source_bytes=source,
                expected_source_sha256=source_digest, request_id="bound-code")
    assert reply["ok"] is True
    assert len(connections) == 1
    assert [row.get("type") for row in writes] == [None, "source_binding_capabilities", "code_execute"]
    code_request = writes[-1]
    assert code_request["expected_worker_build_id"] == java_worker._SOURCE_BINDING_WORKER_BUILD_ID
    assert code_request["expected_worker_instance_id"] == "worker-unique-7"
    assert code_request["expected_source_sha256"] == source_digest
    assert code_request["source_name"] == "NewTask.java"
    assert base64.b64decode(code_request["source_snapshot_b64"], validate=True) == source
    assert "source_artifact" not in code_request
    assert [event["phase"] for event in events] == ["submitted", "observed"]
    assert events[0]["metadata"] == events[1]["metadata"]
    assert events[0]["request_hash"] == events[1]["request_hash"]
    assert events[0]["metadata"]["source_snapshot_b64"] == "<redacted>"
    assert events[1]["reply"]["result"]["worker_instance_id"] == "worker-unique-7"
    assert witness.mutation_issued is True


@pytest.mark.parametrize("mismatch", ["source_sha256", "entrypoint", "model_tag", "worker_build_id", "worker_instance_id", "missing_instance"])
def test_mismatched_execute_success_is_marked_unknown_before_observer_callbacks(monkeypatch, tmp_path, mismatch):
    writes = []
    events = []
    source = b"public class NewTask {}\n"
    source_digest = hashlib.sha256(source).hexdigest()

    class ScriptedStream:
        def __init__(self):
            self.replies = [b'{"ok":true,"type":"authenticated","generation":1}\n']

        def write(self, value):
            row = json.loads(value.decode("utf-8"))
            writes.append(row)
            if row.get("type") == "source_binding_capabilities":
                self.replies.append(json.dumps({"ok": True, "type": "source_binding_capabilities", "status": "SUCCEEDED",
                    "request_id": row["request_id"], "result": {
                        "source_binding_protocol": 2,
                        "worker_build_id": java_worker._SOURCE_BINDING_WORKER_BUILD_ID,
                        "instance_id": "worker-unique-8"}}).encode() + b"\n")
            elif row.get("type") == "code_execute":
                result = {"executed": True, "source_sha256": row["expected_source_sha256"],
                          "entrypoint": row["entrypoint"], "model_tag": row["tag"],
                          "worker_build_id": row["expected_worker_build_id"],
                          "worker_instance_id": row["expected_worker_instance_id"]}
                if mismatch == "missing_instance":
                    del result["worker_instance_id"]
                else:
                    result[mismatch] = "other"
                self.replies.append(json.dumps({"ok": True, "type": "code_execute", "status": "SUCCEEDED",
                    "request_id": row["request_id"], "source_operation_dispatched": False,
                    "result": result}).encode() + b"\n")
            return len(value)

        def flush(self): return None
        def readline(self): return self.replies.pop(0)

    stream = ScriptedStream()

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): return None
        def makefile(self, *_args): return stream

    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    worker = object.__new__(PersistentJavaWorker)
    worker._port = 51323
    worker._token = "test-token"
    worker._startup_unknown = None
    worker._process_factory = None
    worker._original_process_factory = None
    worker._coupled_admission_owner = None
    worker._known_requests = {}
    worker._operation_context = threading.local()
    worker._on_request_event = None
    worker.state_dir = tmp_path / "worker-state"

    from comsol_mcp._domain_outcome import witness_scope
    with worker.operation_context("mismatched-receipt", on_request_event=events.append):
        with witness_scope() as witness:
            reply = PersistentJavaWorker.execute_java(
                worker, "mcp1", "NewTask.java", "NewTask", {}, source_bytes=source,
                expected_source_sha256=source_digest, request_id="mismatch-execute")

    assert reply["ok"] is False and reply["status"] == "UNKNOWN"
    assert reply["execution_state_unknown"] is True and reply["safe_retry"] is False
    assert reply["failure"]["code"] == "WORKER_SOURCE_BINDING_MISMATCH"
    assert worker._known_requests["mismatch-execute"]["status"] == "UNKNOWN"
    observed = next(event for event in events if event["phase"] == "observed")
    assert observed["status"] == "UNKNOWN"
    assert observed["reply"]["failure"]["code"] == "WORKER_SOURCE_BINDING_MISMATCH"
    assert observed["metadata"]["source_snapshot_b64"] == "<redacted>"
    assert [row.get("type") for row in writes] == [None, "source_binding_capabilities", "code_execute"]
    assert witness.mutation_issued is True


def test_two_workers_cannot_own_the_same_global_endpoint_lock(tmp_path):
    if not _worker_build_environment_available():
        pytest.skip("COMSOL 6.4/JDK 11 local Worker build environment unavailable")
    lock_root = tmp_path / "global-endpoint-locks"
    paths = JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path, global_lock_root=lock_root)
    first = PersistentJavaWorker(paths, state_dir=tmp_path / "first")
    second = PersistentJavaWorker(paths, state_dir=tmp_path / "second")
    try:
        first.start(); second.start()
        held = first.submit("lock_selftest", {"port": 65001}, request_id="first-lock", rpc_timeout_s=1)
        rejected = second.submit("lock_selftest", {"port": 65001}, request_id="second-lock", rpc_timeout_s=1)
        assert held["status"] == "SUCCEEDED"
        assert rejected["status"] == "FAILED"
        assert rejected["failure"]["code"] == "ENGINE_BUSY"
    finally:
        second.close(); first.close()


# ---------------------------------------------------------------------------
# Allow-list consistency (C06): every engine method the G3 modules dispatch is
# in the worker's verified sets, and the model-util set stays minimal.
# ---------------------------------------------------------------------------

WORKER_SOURCE = Path(java_worker.__file__).resolve().parent / "worker_java" / "PersistentComsolWorker.java"
TABLE_API_JAVAP = (Path(__file__).resolve().parents[1]
                   / "evidence" / "phase4_3" / "runs"
                   / "independent_acceptance_20260922T004753Z" / "api_probe_table.javap.txt")

#: Names that would give a caller a global, cross-model side effect.  They must
#: never appear in MODEL_UTIL (the ModelUtil surface the worker exposes).
DANGEROUS_GLOBAL_METHODS = frozenset(
    {"clearAll", "shutdown", "quit", "exit", "stop", "disconnect", "restart", "killAll", "deleteAll"}
)

#: ``clearAll`` is the one reviewed non-global exception in METHODS: the product
#: only calls it on a *container* (a physics/mesh feature list) and re-reads the
#: container afterwards, and it is not a Model/ModelUtil method.
REVIEWED_CONTAINER_SCOPED = frozenset({"clearAll"})

#: Dispatched names that the installed API does not declare at all, so the probe
#: can only ever report "no such method".  They are kept out of the allow-list
#: test with their evidence instead of widening the worker surface (a whitelist
#: entry would have to be invented).
KNOWN_NON_API_PROBES = {
    # ``_g3_w14.py`` probes ``node.identifier()`` on a component node; javap of
    # apiplugins/com.comsol.api_1.0.0.jar shows neither ModelEntity nor
    # ComponentEntity declares identifier() (reported as a product-side gap).
    "identifier": "javap com.comsol.model.ModelEntity / ComponentEntity: no identifier() in 6.4.0.293",
}
KNOWN_NON_API_PROBE_SITES = {
    "identifier": {
        "_g2_engine.py:1230",
        "_g3_w14.py:2752",
        "_g3_w14.py:2800",
    },
}

#: Dispatched names that *are* real API methods but must stay out of the Java
#: allow-list until another module's refusal table is repaired.  ``objects``/
#: ``object`` exist on GeomObjectSelection (javap) and ``_g3_common`` probes
#: them, while ``_g3_w14.WORKER_UNAVAILABLE_METHODS`` still declares them
#: unavailable and its consistency test forbids the overlap -- so the selection
#: kinds needing them remain explicitly unusable instead of being half-enabled.
WITHHELD_PENDING_TABLE_REPAIR = {
    "objects": "GeomObjectSelection.objects(); blocked by _g3_w14.WORKER_UNAVAILABLE_METHODS",
    "object": "GeomObjectSelection.object(String[,int]); blocked by _g3_w14.WORKER_UNAVAILABLE_METHODS",
}
WITHHELD_PENDING_TABLE_REPAIR_SITES = {
    "objects": {
        "_g3_common.py:1335",
        "_g3_results.py:8860",
        "_g3_results.py:557",
        "_g3_model_domains.py:447",
    },
    "object": {
        "_g3_common.py:1338",
        "_g3_results.py:8864",
        "_g3_results.py:557",
    },
}

# ``index`` is deliberately outside METHODS and MODEL_UTIL. The Worker admits
# only ModelEntityList.index(String) through readModelEntityListIndex(), with
# exact receiver, descriptor, and argument checks.
SPECIAL_CASED_WORKER_METHODS = {
    "index": "exact read-only ModelEntityList.index(String) Worker path",
}

# Literal ``._call`` names from Python-only wrappers stay in the scanner
# inventory and are classified here by exact call site, never by method name.
# This describe_public entry is retained by the scanner; the assertion below
# identifies only _g2_public_api.py:432 as PersistentJavaWorker metadata.
# DesktopService._engine_call literals are orchestration operation names. The
# dynamic operation at _desktop_service.py:1536 is intentionally not inventoried.
KNOWN_NON_ENGINE_CALL_SITES = {
    "describe_public": {"_g2_public_api.py:432"},
    "desktop.binding.label_get": {"_desktop_service.py:1133"},
    "desktop.binding.label_set": {
        "_desktop_service.py:1145",
        "_desktop_service.py:1160",
    },
    "model.load": {"_desktop_service.py:1397"},
    "desktop.binding.resolve": {"_desktop_service.py:1541"},
    "GetCurrentProcessId": {"_windows_installer_context.py:391"},
    "GetCurrentProcess": {"_windows_installer_context.py:392"},
    "GetProcessTimes": {"_windows_installer_context.py:394"},
    "GetCurrentThread": {"_windows_installer_context.py:401"},
    "GetTokenInformation": {"_windows_installer_context.py:420"},
    "LookupPrivilegeValueW": {"_windows_installer_context.py:484"},
    "write": {"_windows_t037_qualification.py:507"},
    "flush": {"_windows_t037_qualification.py:510"},
    "seek": {
        "_windows_t037_qualification.py:512",
        "_windows_t037_qualification.py:537",
        "_windows_t037_qualification.py:708",
        "_windows_t037_qualification.py:711",
        "_windows_t037_qualification.py:716",
    },
    "tell": {
        "_windows_t037_qualification.py:531",
        "_windows_t037_qualification.py:540",
        "_windows_t037_qualification.py:714",
    },
    "read": {
        "_windows_t037_qualification.py:534",
        "_windows_t037_qualification.py:541",
        "_windows_t037_qualification.py:713",
        "_windows_t037_qualification.py:716",
    },
}

# javap confirms NodeGroup.members(). The Worker currently has no exact gate
# for it; this one optional defensive probe is caught and represented as
# pre_members=None. Ownership excludes _g2_general_remove.py, so keep the
# limitation visible and exempt only this exact site in the assertion below.
KNOWN_UNIMPLEMENTED_WORKER_PROBES = {
    "members": {"_g2_general_remove.py:226"},
}

# These names are optional probes or legacy tree accessors.  A Worker
# receiver refuses them; local receivers are restricted at their call site.
# Keep each exception tied to the exact reviewed dispatch locations.
EXACT_LOCAL_ACCESSOR_PROBE_SITES = {
    "geometry": {"_g2_engine.py:132", "_g2_engine.py:180", "_g2_engine.py:195"},
    "plotGroup": {"_g2_engine.py:132", "_g2_engine.py:180", "_g2_engine.py:195"},
    "field": {"_g3_w15.py:2595"},
    "prop": {"_g3_w15.py:2595"},
    "errors": {"_g3_w16.py:812"},
    "isBuilt": {"_g3_w16.py:812"},
    "message": {"_g3_w16.py:812"},
    "status": {"_g3_w16.py:812"},
    "warnings": {"_g3_w16.py:812"},
    "getFrequencies": {"_probe_manage.py:154"},
    "getFrequency": {"_probe_manage.py:154"},
    "getFrequencyValues": {"_probe_manage.py:154"},
    "getParameterValues": {"_probe_manage.py:154"},
    "getParameters": {"_probe_manage.py:154"},
}

# Unlike the probes above this is a mutating solver operation.  It can only
# reach a local receiver: the production path explicitly refuses RemoteJava
# before the call because the current Worker does not expose runFromTo.
EXACT_LOCAL_ONLY_OPERATION_SITES = {"runFromTo": {"_g3_w16.py:3497"}}


def _allowlist_block(name: str) -> set[str]:
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    import re as _re

    declaration = _re.compile(
        rf"(?m)^[ \t]*private[ \t]+static[ \t]+final[ \t]+Set<String>[ \t]+"
        rf"{_re.escape(name)}[ \t]*=[ \t]*new HashSet<>\(Arrays\.asList\("
    )
    matches = list(declaration.finditer(source))
    assert len(matches) == 1, f"expected one exact Java allow-list declaration for {name!r}, found {len(matches)}"
    start = matches[0].start()
    end = source.index("));", start)
    return set(_re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)"', source[start:end]))


_PRIVATE_WORKER_HELPERS = frozenset({
    "entity_identity",
    "release_handles",
    "remove_if_same_entity",
})
_NAMED_DISPATCH_HELPERS = frozenset({"_call", "_engine_call", "call_probe"})
_EXPECTED_DYNAMIC_DISPATCH_LINES = {
    "_desktop_service.py": (1536,),
    "_g2_engine.py": (132, 1714, 180, 1046, 1064, 2291, 195, 1016, 1450, 1661,
                       230, 1221, 389, 390, 1183, 1194),
    "_g2_public_api.py": (488,),
    "_g3_common.py": (782, 797, 1765),
    "_g3_model_domains.py": (594, 849, 471),
    "_g3_results.py": (636, 12639, 597, 690, 701, 2724, 7238, 13297, 13591, 13991, 557, 3821),
    "_g3_solver_ops.py": (284,),
    "_g3_w13.py": (2366, 313, 317, 2420, 2633, 2292, 3127),
    "_g3_w14.py": (2525, 3080, 3120, 1113, 2289, 2452, 3023, 3133, 3145, 2601, 3562, 3675, 3625),
    "_g3_w15.py": (2595, 766),
    "_g3_w16.py": (250, 3497, 812, 1466),
    "_g3_w20_validation.py": (937,),
    "_java_worker.py": (3580,),
    "_model_ops.py": (1392, 286, 1405),
    "_probe_manage.py": (154,),
    "_w23_basis_v2_provenance.py": (45, 170, 184),
}


def _bound_call_context(
    tree: ast.AST,
) -> tuple[dict[int, ast.ClassDef], dict[int, dict[str, tuple[int, str]]]]:
    """Map calls to their enclosing class and its bound helper signatures."""
    class ContextVisitor(ast.NodeVisitor):
        def __init__(self):
            self.class_stack: list[ast.ClassDef] = []
            self.call_classes: dict[int, ast.ClassDef] = {}
            self.method_positions: dict[int, dict[str, tuple[int, str]]] = {}

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.class_stack.append(node)
            positions: dict[str, tuple[int, str]] = {}
            for method in node.body:
                if (not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                        or method.name not in _NAMED_DISPATCH_HELPERS):
                    continue
                parameters = method.args.posonlyargs + method.args.args
                if parameters and parameters[0].arg in {"self", "cls"}:
                    parameters = parameters[1:]
                preferred = next((index for index, parameter in enumerate(parameters)
                                  if parameter.arg in {"method", "name", "operation"}), 0)
                parameter_name = parameters[preferred].arg if parameters else "method"
                positions[method.name] = (preferred, parameter_name)
            if positions:
                self.method_positions[id(node)] = positions
            self.generic_visit(node)
            self.class_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            if self.class_stack:
                self.call_classes[id(node)] = self.class_stack[-1]
            self.generic_visit(node)

    visitor = ContextVisitor()
    visitor.visit(tree)
    return visitor.call_classes, visitor.method_positions


def _literal_method_argument(call: ast.Call, position: int,
                             keyword_names: tuple[str, ...] = ("method",)) -> str | None:
    """Read one literal positional or named method argument."""
    if len(call.args) > position:
        method = call.args[position]
    else:
        method = next((keyword.value for keyword in call.keywords
                       if keyword.arg in keyword_names), None)
    if isinstance(method, ast.Constant) and isinstance(method.value, str):
        return method.value
    return None


def _bound_call_method_position(
    call: ast.Call,
    call_classes: dict[int, ast.ClassDef],
    method_positions: dict[int, dict[str, tuple[int, str]]],
) -> tuple[int, str]:
    """Resolve the method argument for a bound dispatch helper call."""
    receiver = call.func.value
    if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"}:
        enclosing_class = call_classes.get(id(call))
        if enclosing_class is not None:
            class_positions = method_positions.get(id(enclosing_class), {})
            return class_positions.get(call.func.attr, (0, "method"))
    return 0, "method"


_BINDING_UNKNOWN = object()
_BINDING_EMPTY = object()
_BINDING_UNREACHABLE = object()
_MUTABLE_METHODS = frozenset({"clear", "pop", "popitem", "setdefault", "update", "append",
                              "extend", "insert", "remove", "sort", "reverse"})


class _FiniteStrings(frozenset):
    """A finite set of possible scalar strings, distinct from a runtime set."""


class _FiniteSequence:
    """A finite sequence with a known element domain and optional exact items."""

    def __init__(self, element, exact_items: tuple[object, ...] | None = None,
                 *, mutable: bool = False):
        self.element = element
        self.exact_items = exact_items
        self.mutable = mutable

    def __repr__(self) -> str:
        return (f"_FiniteSequence(element={self.element!r}, exact_items={self.exact_items!r}, "
                f"mutable={self.mutable})")


def _sequence_element(value):
    if isinstance(value, _FiniteSequence):
        return value.element
    if isinstance(value, tuple):
        result = _BINDING_EMPTY
        for item in value:
            result = _join_dispatch_values(result, item)
        return result
    return _BINDING_UNKNOWN


def _dispatch_value_contains_alias(value, aliases: set[int], seen: set[int]) -> bool:
    """Check whether a tracked container still contains a mutated object."""
    identity = id(value)
    if identity in aliases:
        return True
    if identity in seen:
        return False
    seen.add(identity)
    if isinstance(value, dict):
        return any(_dispatch_value_contains_alias(item, aliases, seen)
                   for item in value.values())
    if isinstance(value, _FiniteSequence):
        if (_dispatch_value_contains_alias(value.element, aliases, seen)
                or (value.exact_items is not None
                    and _dispatch_value_contains_alias(value.exact_items, aliases, seen))):
            return True
    elif isinstance(value, (tuple, frozenset)):
        return any(_dispatch_value_contains_alias(item, aliases, seen) for item in value)
    return False


def _invalidate_dispatch_aliases(environment: dict[str, object], affected: set[int],
                                 preserve: set[str] | None = None) -> None:
    """Invalidate direct aliases and every tracked container that holds them."""
    preserved = preserve or set()
    for name, value in tuple(environment.items()):
        if name not in preserved and _dispatch_value_contains_alias(value, affected, set()):
            environment[name] = _BINDING_UNKNOWN


def _dispatch_access_value(node: ast.AST, environment: dict[str, object]):
    """Resolve a literal container access used as a mutation target."""
    if isinstance(node, ast.Name):
        return environment.get(node.id, _BINDING_UNKNOWN)
    if isinstance(node, ast.Attribute):
        base = _dispatch_access_value(node.value, environment)
        return base.get(node.attr, _BINDING_UNKNOWN) if isinstance(base, dict) else _BINDING_UNKNOWN
    if isinstance(node, ast.Subscript):
        base = _dispatch_access_value(node.value, environment)
        if isinstance(node.slice, ast.Constant):
            key = node.slice.value
        elif isinstance(node.slice, ast.Name):
            key = environment.get(node.slice.id, _BINDING_UNKNOWN)
            if isinstance(key, _FiniteStrings) and len(key) == 1:
                key = next(iter(key))
        else:
            key = _BINDING_UNKNOWN
        if isinstance(base, dict) and key is not _BINDING_UNKNOWN:
            return base.get(key, _BINDING_UNKNOWN)
        if isinstance(base, tuple) and type(key) is int and -len(base) <= key < len(base):
            return base[key]
        if (isinstance(base, _FiniteSequence) and base.exact_items is not None
                and type(key) is int and -len(base.exact_items) <= key < len(base.exact_items)):
            return base.exact_items[key]
    return _BINDING_UNKNOWN


def _nested_mutable_dispatch_ids(value, seen: set[int] | None = None) -> set[int]:
    """Collect mutable objects reachable from a container when an access is dynamic."""
    seen = set() if seen is None else seen
    identity = id(value)
    if identity in seen:
        return set()
    seen.add(identity)
    found: set[int] = set()
    if isinstance(value, dict):
        found.add(identity)
        for item in value.values():
            found.update(_nested_mutable_dispatch_ids(item, seen))
    elif isinstance(value, _FiniteSequence):
        if value.mutable:
            found.add(identity)
        found.update(_nested_mutable_dispatch_ids(value.element, seen))
        if value.exact_items is not None:
            found.update(_nested_mutable_dispatch_ids(value.exact_items, seen))
    elif isinstance(value, (tuple, frozenset)):
        for item in value:
            found.update(_nested_mutable_dispatch_ids(item, seen))
    return found


def _join_dispatch_values(left, right):
    """Join only values the small source interpreter can prove finite."""
    if left is _BINDING_EMPTY:
        return right
    if right is _BINDING_EMPTY:
        return left
    if left is _BINDING_UNKNOWN or right is _BINDING_UNKNOWN:
        return _BINDING_UNKNOWN
    if isinstance(left, _FiniteStrings) and isinstance(right, _FiniteStrings):
        return _FiniteStrings(left | right)
    if isinstance(left, _FiniteStrings) or isinstance(right, _FiniteStrings):
        return _BINDING_UNKNOWN
    if isinstance(left, (tuple, _FiniteSequence)) and isinstance(right, (tuple, _FiniteSequence)):
        if isinstance(left, tuple) and isinstance(right, tuple) and len(left) == len(right):
            return tuple(_join_dispatch_values(a, b) for a, b in zip(left, right))
        left_exact = left if isinstance(left, tuple) else left.exact_items
        right_exact = right if isinstance(right, tuple) else right.exact_items
        exact = left_exact if left_exact == right_exact else None
        return _FiniteSequence(
            _join_dispatch_values(_sequence_element(left), _sequence_element(right)),
            exact,
            mutable=(isinstance(left, _FiniteSequence) and left.mutable)
                    or (isinstance(right, _FiniteSequence) and right.mutable),
        )
    if type(left) is frozenset and type(right) is frozenset:
        return left if left == right else _BINDING_UNKNOWN
    if isinstance(left, dict) and isinstance(right, dict):
        return {key: _join_dispatch_values(left.get(key, _BINDING_EMPTY),
                                           right.get(key, _BINDING_EMPTY))
                for key in left.keys() | right.keys()}
    if left == right:
        return left
    return _BINDING_UNKNOWN


def _bind_dispatch_target(target: ast.AST, value, environment: dict[str, object]) -> None:
    if isinstance(target, ast.Name):
        environment[target.id] = value
    elif isinstance(target, (ast.Tuple, ast.List)):
        pairs = _dispatch_unpack_pairs(target, value)
        if pairs is None:
            _invalidate_dispatch_target(target, environment)
        else:
            for element, element_value in pairs:
                _bind_dispatch_target(element, element_value, environment)
    else:
        _invalidate_dispatch_target(target, environment)


def _dispatch_unpack_pairs(target: ast.AST, value) -> list[tuple[ast.AST, object]] | None:
    """Pair unpacking sub-targets with interpreter values when the arity is provable."""
    if isinstance(value, tuple):
        elements: tuple[object, ...] | None = value
    elif isinstance(value, _FiniteSequence) and value.exact_items is not None:
        elements = value.exact_items
    else:
        return None
    starred = [index for index, element in enumerate(target.elts)
               if isinstance(element, ast.Starred)]
    if len(starred) > 1:
        return None
    if not starred:
        return (list(zip(target.elts, elements))
                if len(target.elts) == len(elements) else None)
    star = starred[0]
    if len(elements) < len(target.elts) - 1:
        return None
    extra = len(elements) - (len(target.elts) - 1)
    pairs: list[tuple[ast.AST, object]] = []
    for index, element in enumerate(target.elts):
        if index == star:
            # Python binds a starred target to a fresh mutable list, so the
            # capture holds exactly the extra items in a tracked mutable sequence.
            captured = elements[star:star + extra]
            pairs.append((element.value,
                          _FiniteSequence(_sequence_element(captured), captured, mutable=True)))
        elif index < star:
            pairs.append((element, elements[index]))
        else:
            pairs.append((element, elements[index + extra - 1]))
    return pairs


def _invalidate_dispatch_target(target: ast.AST, environment: dict[str, object]) -> None:
    """Fail closed every name, unpacking element, and tracked container a target touches."""
    if isinstance(target, ast.Name):
        environment[target.id] = _BINDING_UNKNOWN
    elif isinstance(target, ast.Starred):
        _invalidate_dispatch_target(target.value, environment)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _invalidate_dispatch_target(element, environment)
    elif isinstance(target, (ast.Subscript, ast.Attribute)):
        current = _dispatch_access_value(target.value, environment)
        if isinstance(current, dict) or (isinstance(current, _FiniteSequence) and current.mutable):
            affected = {id(current)}
        else:
            root = target.value
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            current = environment.get(root.id) if isinstance(root, ast.Name) else None
            affected = _nested_mutable_dispatch_ids(current)
        _invalidate_dispatch_aliases(environment, affected)


def _dispatch_pattern_bound_names(pattern: ast.pattern) -> list[str]:
    """Names a match case binds to unknown values when its pattern matches."""
    names: list[str] = []
    for item in ast.walk(pattern):
        if isinstance(item, (ast.MatchAs, ast.MatchStar)) and item.name is not None:
            names.append(item.name)
        elif isinstance(item, ast.MatchMapping) and item.rest is not None:
            names.append(item.rest)
    return names


def _dispatch_unpack_ast_pairs(target: ast.AST,
                               value_expr: ast.AST) -> list[tuple[ast.AST, ast.AST]] | None:
    """Pair unpacking sub-targets with sub-expressions for literal tuple/list right sides."""
    if not isinstance(value_expr, (ast.Tuple, ast.List)):
        return None
    elements = value_expr.elts
    starred = [index for index, element in enumerate(target.elts)
               if isinstance(element, ast.Starred)]
    if len(starred) > 1 or any(isinstance(element, ast.Starred) for element in elements):
        return None
    if not starred:
        return (list(zip(target.elts, elements))
                if len(target.elts) == len(elements) else None)
    star = starred[0]
    if len(elements) < len(target.elts) - 1:
        return None
    extra = len(elements) - (len(target.elts) - 1)
    pairs: list[tuple[ast.AST, ast.AST]] = []
    for index, element in enumerate(target.elts):
        if index == star:
            # A starred target captures a fresh list, not a tuple; pair it with
            # an ast.List of exactly the extra captured sub-expressions.
            middle = elements[star:star + extra]
            pairs.append((element.value, ast.List(elts=list(middle), ctx=ast.Load())))
        elif index < star:
            pairs.append((element, elements[index]))
        else:
            pairs.append((element, elements[index + extra - 1]))
    return pairs


def _dispatch_target_binding_entries(target: ast.AST,
                                     value_expr: ast.AST | None) -> list[tuple[str, ast.AST | None]]:
    """Yield (bound name, provable value expression) for every name a target form binds."""
    entries: list[tuple[str, ast.AST | None]] = []

    def collect(node: ast.AST, expression: ast.AST | None) -> None:
        if isinstance(node, ast.Name):
            entries.append((node.id, expression))
        elif isinstance(node, ast.Starred):
            collect(node.value, None)
        elif isinstance(node, (ast.Tuple, ast.List)):
            pairs = _dispatch_unpack_ast_pairs(node, expression) if expression is not None else None
            if pairs is None:
                for element in node.elts:
                    collect(element, None)
            else:
                for element, element_expression in pairs:
                    collect(element, element_expression)

    collect(target, value_expr)
    return entries


def _dispatch_guard_root_name(node: ast.AST) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _dispatch_target_binds_guarded(target: ast.AST, names: set[str]) -> bool:
    """Match guarded names in tuple, list, starred, and nested attribute/subscript targets."""
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_dispatch_target_binds_guarded(item, names) for item in target.elts)
    if isinstance(target, ast.Starred):
        return _dispatch_target_binds_guarded(target.value, names)
    return _dispatch_guard_root_name(target) in names


def _dispatch_pattern_binds_guarded(pattern: ast.pattern, names: set[str]) -> bool:
    return any(
        (isinstance(item, (ast.MatchAs, ast.MatchStar)) and item.name in names)
        or (isinstance(item, ast.MatchMapping) and item.rest in names)
        for item in ast.walk(pattern)
    )


def _dispatch_guarded_binding_nodes(nodes: list[ast.AST], names: set[str]) -> list[ast.AST]:
    """Return every node in nodes whose effect rebinds one of the guarded names."""
    bindings: list[ast.AST] = []
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.Delete)):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = [node.target]
        else:
            targets = []
        if any(_dispatch_target_binds_guarded(target, names) for target in targets):
            bindings.append(node)
            continue
        if isinstance(node, (ast.For, ast.AsyncFor)):
            if _dispatch_target_binds_guarded(node.target, names):
                bindings.append(node)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            if any(item.optional_vars is not None
                   and _dispatch_target_binds_guarded(item.optional_vars, names)
                   for item in node.items):
                bindings.append(node)
        elif isinstance(node, ast.Match):
            if any(_dispatch_pattern_binds_guarded(case.pattern, names) for case in node.cases):
                bindings.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imported_names = {
                alias.asname or (alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name)
                for alias in node.names
            }
            if imported_names & names:
                bindings.append(node)
        elif isinstance(node, ast.ExceptHandler) and node.name in names:
            bindings.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in names:
                bindings.append(node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and names.intersection(node.names):
            bindings.append(node)
    return bindings


def _dispatch_name_rebound_in_function(function_node: ast.AST, names: set[str],
                                       allowed_ids: set[int]) -> bool:
    """True when the function binds a guarded name outside the explicitly allowed nodes."""
    candidates = [node for node in ast.walk(function_node) if id(node) not in allowed_ids]
    return bool(_dispatch_guarded_binding_nodes(candidates, names))


def _dispatch_statement_bound_names(node: ast.AST) -> list[str]:
    """Return every simple name an assignment-style statement binds in its own scope.

    The forms cover plain assignment, ``del``, annotated, augmented, and walrus
    assignment, tuple/list/starred unpacking, for and with targets, match captures,
    and except names. Python treats ``del name`` as a local binding too, so omitting
    it would hide a shadowed dispatch helper (R42-7).
    """
    targets: list[ast.AST] = []
    if isinstance(node, (ast.Assign, ast.Delete)):
        targets = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr,
                           ast.For, ast.AsyncFor)):
        targets = [node.target]
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
    names = [name for target in targets
             for name, _expression in _dispatch_target_binding_entries(target, None)]
    if isinstance(node, ast.Match):
        names.extend(name for case in node.cases
                     for name in _dispatch_pattern_bound_names(case.pattern))
    elif isinstance(node, ast.ExceptHandler) and node.name is not None:
        names.append(node.name)
    return names


def _dispatch_definition_bindings(scope_root: ast.AST) -> list[tuple[str, ast.AST]]:
    """(name, statement) for each def/async def/class that binds a name in this scope.

    A ``def`` or ``class`` statement in a function body is an assignment in that body's
    scope, while its own body is a separate scope, so the walk stops at each nested
    function or class instead of reading through it. Callers still need the statement to
    tell a genuine helper definition from a class or coroutine rebind (R42-7).
    """
    bindings: list[tuple[str, ast.AST]] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bindings.append((child.name, child))
                continue
            visit(child)

    visit(scope_root)
    return bindings


class _DispatchBindingScanner:
    """Conservative finite-string analysis for Java Worker dispatch names.

    The interpreter follows literals, local assignments, branches, finite
    loops, mapping lookups, and statically resolved function arguments and
    returns. Unsupported expressions stay UNKNOWN; they are never silently
    dropped from the inventory.
    """

    def __init__(self, sources: dict[str, str]):
        self.sources = sources
        self.trees = {path: ast.parse(source, filename=path)
                      for path, source in sources.items()}
        self.functions: list[dict[str, object]] = []
        self.functions_by_path_name: dict[tuple[str, str], list[dict[str, object]]] = {}
        self.functions_by_class_name: dict[tuple[int, str], list[dict[str, object]]] = {}
        self.classes_by_path_name: dict[tuple[str, str], ast.ClassDef] = {}
        self.function_for_node: dict[tuple[str, int], dict[str, object]] = {}
        self.function_for_call: dict[tuple[str, int], dict[str, object]] = {}
        self.class_for_call: dict[tuple[str, int], ast.ClassDef] = {}
        self.call_infos: list[tuple[str, ast.Call, dict[str, object] | None]] = []
        self.callers: dict[int, list[tuple[str, ast.Call, dict[str, object] | None]]] = {}
        self.escaped_functions: set[int] = set()
        self.method_positions: dict[int, dict[str, tuple[int, str]]] = {}
        self.imports: dict[str, dict[str, tuple[str, str]]] = {path: {} for path in sources}
        self.globals: dict[str, dict[str, object]] = {}
        self.local_exemptions: dict[str, str] = {}
        self.open_proxy_sinks: dict[str, str] = {}
        self._environment_cache: dict[tuple[int, frozenset[str]], dict[str, object]] = {}
        self._parameter_cache: dict[tuple[int, str], object] = {}
        self._global_scalar_cache: dict[tuple[str, str], object] = {}
        self._global_table_cache: dict[tuple[str, str], object] = {}
        self._dispatch_alias_cache: dict[
            tuple[str, int | None], tuple[dict[str, frozenset[str]], set[str], set[str]]
        ] = {}
        self._module_rebind_cache: dict[str, set[str]] = {}
        self._scope_parent_cache: dict[str, dict[int, ast.AST]] = {}
        self._collect_source_index()

    def _collect_source_index(self) -> None:
        for path, tree in self.trees.items():
            classes: list[ast.ClassDef] = []
            functions: list[ast.AST] = []
            function_infos: list[dict[str, object]] = []

            class Index(ast.NodeVisitor):
                def visit_ClassDef(inner, node):
                    classes.append(node)
                    self.classes_by_path_name[(path, node.name)] = node
                    classes_stack.append(node)
                    inner.generic_visit(node)
                    classes_stack.pop()

                def visit_FunctionDef(inner, node):
                    info = {"path": path, "node": node,
                            "class": classes_stack[-1] if classes_stack else None,
                            "parents": tuple(functions_stack),
                            "name": node.name}
                    self.functions.append(info)
                    self.functions_by_path_name.setdefault((path, node.name), []).append(info)
                    if info["class"] is not None:
                        self.functions_by_class_name.setdefault((id(info["class"]), node.name), []).append(info)
                    self.function_for_node[(path, id(node))] = info
                    functions.append(node)
                    function_infos.append(info)
                    functions_stack.append(node.name)
                    inner.generic_visit(node)
                    functions_stack.pop()
                    function_infos.pop()

                visit_AsyncFunctionDef = visit_FunctionDef

                def visit_Call(inner, node):
                    if classes_stack:
                        self.class_for_call[(path, id(node))] = classes_stack[-1]
                    if function_infos:
                        self.function_for_call[(path, id(node))] = function_infos[-1]
                    self.call_infos.append((path, node, function_infos[-1] if function_infos else None))
                    inner.generic_visit(node)

            classes_stack: list[ast.ClassDef] = []
            functions_stack: list[str] = []
            Index().visit(tree)

            for node in tree.body:
                if isinstance(node, ast.ImportFrom):
                    base = path.rsplit("/", 1)[0] if "/" in path else ""
                    if node.level:
                        parts = base.split("/") if base else []
                        for _ in range(max(0, node.level - 1)):
                            if parts:
                                parts.pop()
                        if node.module:
                            parts.extend(node.module.split("."))
                        module_base = "/".join(parts)
                    elif node.module and node.module.startswith("comsol_mcp."):
                        module_base = node.module.removeprefix("comsol_mcp.").replace(".", "/")
                    elif node.module == "comsol_mcp":
                        module_base = ""
                    else:
                        continue
                    module = self._source_module_path(module_base)
                    if node.module is not None and module is not None:
                        for item in node.names:
                            self.imports[path][item.asname or item.name] = (module, item.name)
                    elif node.module is None:
                        for item in node.names:
                            child_path = self._source_module_path("/".join(filter(None, (module_base, item.name))))
                            if child_path is not None:
                                self.imports[path][item.asname or item.name] = (child_path, "*")
                            elif module is not None:
                                self.imports[path][item.asname or item.name] = (module, item.name)
                elif isinstance(node, ast.Import):
                    for item in node.names:
                        module_name = item.name
                        if module_name == "comsol_mcp":
                            module_base = ""
                        elif module_name.startswith("comsol_mcp."):
                            module_base = module_name.removeprefix("comsol_mcp.").replace(".", "/")
                        else:
                            continue
                        module = self._source_module_path(module_base)
                        if module is not None:
                            self.imports[path][item.asname or module_name.split(".")[0]] = (module, "*")
            self.globals[path] = self._literal_globals(path, tree)

            _call_classes, positions = _bound_call_context(tree)
            self.method_positions.update(positions)

        for path, call, caller in self.call_infos:
            for target in self._function_targets(caller, call, path):
                self.callers.setdefault(id(target["node"]), []).append((path, call, caller))
        self._collect_function_escapes()

    def _source_module_path(self, module_base: str) -> str | None:
        candidates = [f"{module_base}.py" if module_base else "__init__.py",
                      f"{module_base}/__init__.py" if module_base else "__init__.py"]
        return next((candidate for candidate in candidates if candidate in self.sources), None)

    def _collect_function_escapes(self) -> None:
        """Mark function values used outside statically indexed direct calls."""
        for path, tree in self.trees.items():
            parents = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[id(child)] = parent

            def mark(targets) -> None:
                self.escaped_functions.update(id(target["node"]) for target in targets)

            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    parent = parents.get(id(node))
                    if isinstance(parent, ast.Call) and parent.func is node:
                        continue
                    targets = list(self.functions_by_path_name.get((path, node.id), ()))
                    imported = self.imports[path].get(node.id)
                    if imported and imported[1] != "*":
                        targets.extend(self.functions_by_path_name.get(imported, ()))
                    if targets:
                        mark(targets)
                elif isinstance(node, ast.Attribute):
                    parent = parents.get(id(node))
                    if isinstance(parent, ast.Call) and parent.func is node:
                        continue
                    if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}:
                        mark(info for info in self.functions
                             if info["path"] == path and info["class"] is not None
                             and info["name"] == node.attr)
                    elif isinstance(node.value, ast.Name):
                        imported = self.imports[path].get(node.value.id)
                        if imported and imported[1] == "*":
                            mark(self.functions_by_path_name.get((imported[0], node.attr), ()))

            for call_path, call, caller in self.call_infos:
                if call_path != path or not isinstance(call.func, ast.Name) or call.func.id != "getattr":
                    continue
                if not call.args or not isinstance(call.args[0], ast.Name):
                    continue
                receiver = call.args[0].id
                if receiver in {"self", "cls"} and caller and caller["class"] is not None:
                    owner = caller["class"]
                    if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
                        mark(self.functions_by_class_name.get((id(owner), call.args[1].value), ()))
                    else:
                        mark(info for info in self.functions
                             if info["path"] == path and info["class"] is owner)
                else:
                    imported = self.imports[path].get(receiver)
                    if imported and imported[1] == "*":
                        if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
                            mark(self.functions_by_path_name.get((imported[0], call.args[1].value), ()))
                        else:
                            mark(info for info in self.functions if info["path"] == imported[0])

    def _literal_value(self, node: ast.AST, path: str, seen: set[str] | None = None):
        seen = set() if seen is None else seen
        if isinstance(node, ast.Constant):
            return _FiniteStrings({node.value}) if isinstance(node.value, str) else node.value
        if isinstance(node, ast.Set):
            values = [self._literal_value(item, path, seen) for item in node.elts]
            if all(isinstance(value, _FiniteStrings) and len(value) == 1 for value in values):
                return frozenset(next(iter(value)) for value in values)
            return _BINDING_UNKNOWN
        if isinstance(node, ast.Tuple):
            values = tuple(self._literal_value(item, path, seen) for item in node.elts)
            return _BINDING_UNKNOWN if _BINDING_UNKNOWN in values else values
        if isinstance(node, ast.List):
            values = tuple(self._literal_value(item, path, seen) for item in node.elts)
            element = _sequence_element(values)
            return _FiniteSequence(element, values, mutable=True)
        if isinstance(node, ast.Dict):
            result = {}
            for key_node, value_node in zip(node.keys, node.values):
                key = self._literal_value(key_node, path, seen)
                value = self._literal_value(value_node, path, seen)
                if not isinstance(key, _FiniteStrings) or len(key) != 1:
                    return _BINDING_UNKNOWN
                result[next(iter(key))] = value
            return result
        if isinstance(node, ast.Name):
            if node.id in seen:
                return _BINDING_UNKNOWN
            imported = self.imports[path].get(node.id)
            if imported:
                return self._raw_global_value(imported[0], imported[1], seen | {node.id})
            return self._raw_global_value(path, node.id, seen | {node.id})
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            imported = self.imports[path].get(node.value.id)
            if imported and imported[1] == "*":
                return self._raw_global_value(imported[0], node.attr, seen)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"set", "frozenset", "tuple", "list"}:
                if not node.args:
                    return tuple()
                value = self._literal_value(node.args[0], path, seen)
                if (node.func.id in {"set", "frozenset"} and type(value) is frozenset
                        and all(type(item) is str for item in value)):
                    return value
                if node.func.id in {"set", "frozenset"} and isinstance(value, _FiniteStrings):
                    return frozenset(value) if len(value) == 1 else _BINDING_UNKNOWN
                if isinstance(value, tuple):
                    if node.func.id in {"set", "frozenset"}:
                        if all(isinstance(item, _FiniteStrings) and len(item) == 1 for item in value):
                            return frozenset(next(iter(item)) for item in value)
                        return _BINDING_UNKNOWN
                    return value
            if node.func.id == "dict" and not node.args:
                return {}
            class_node = self.classes_by_path_name.get((path, node.func.id))
            if class_node is not None:
                fields = [item.target.id for item in class_node.body
                          if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)]
                values = {}
                for index, field in enumerate(fields):
                    if index < len(node.args):
                        values[field] = self._literal_value(node.args[index], path, seen)
                for keyword in node.keywords:
                    if keyword.arg in fields:
                        values[keyword.arg] = self._literal_value(keyword.value, path, seen)
                return values if values else _BINDING_UNKNOWN
        return _BINDING_UNKNOWN

    def _literal_globals(self, path: str, tree: ast.Module) -> dict[str, object]:
        result: dict[str, object] = {}
        for _ in range(3):
            self.globals[path] = result
            for statement in tree.body:
                if isinstance(statement, ast.Assign):
                    targets = statement.targets
                elif isinstance(statement, ast.AnnAssign):
                    targets = [statement.target]
                else:
                    continue
                value = self._literal_value(statement.value, path)
                if value is _BINDING_UNKNOWN:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name):
                        result[target.id] = value
        return result

    def _raw_global_value(self, path: str, name: str, seen: set[str] | None = None):
        seen = set() if seen is None else seen
        if name in self.globals.get(path, {}):
            return self.globals[path][name]
        tree = self.trees.get(path)
        if tree is None:
            return _BINDING_UNKNOWN
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
                value_node = statement.value
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
                value_node = statement.value
            else:
                continue
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                return self._literal_value(value_node, path, seen | {name})
        return _BINDING_UNKNOWN

    def _closed_global_scalar(self, path: str, name: str):
        """Read an immutable module binding only when no source write can rebind it."""
        cache_key = (path, name)
        if cache_key not in self._global_scalar_cache:
            self._global_scalar_cache[cache_key] = self._compute_closed_global_scalar(path, name)
        return self._global_scalar_cache[cache_key]

    def _compute_closed_global_scalar(self, path: str, name: str):
        tree = self.trees.get(path)
        if tree is None:
            return None
        definitions = []
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                continue
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                definitions.append(statement)
        value = self._raw_global_value(path, name)
        immutable = (
            isinstance(value, _FiniteStrings)
            or type(value) in {str, bool, int, float, type(None)}
            or type(value) is frozenset and all(type(item) in {str, int, bool, type(None)} for item in value)
            or type(value) is tuple and all(
                isinstance(item, _FiniteStrings)
                or type(item) in {str, bool, int, float, type(None)}
                or type(item) is frozenset and all(type(part) in {str, int, bool, type(None)} for part in item)
                for item in value
            )
        )
        if len(definitions) != 1 or not immutable:
            return None

        parents = {id(child): parent for parent in ast.walk(tree)
                   for child in ast.iter_child_nodes(parent)}

        def enclosing_function(node):
            parent = parents.get(id(node))
            while parent is not None:
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return parent
                parent = parents.get(id(parent))
            return None

        for node in ast.walk(tree):
            if not isinstance(node, ast.Name) or node.id != name or not isinstance(node.ctx, (ast.Store, ast.Del)):
                continue
            parent = parents.get(id(node))
            if parent in definitions:
                continue
            function_scope = enclosing_function(node)
            if function_scope is None:
                class_scope = parent
                while class_scope is not None and not isinstance(class_scope, ast.ClassDef):
                    class_scope = parents.get(id(class_scope))
                if class_scope is None:
                    return None
                continue
            if any(isinstance(item, ast.Global) and name in item.names
                   and enclosing_function(item) is function_scope
                   for item in ast.walk(function_scope)):
                return None

        # Dynamic access to a module namespace can rebind any name without a
        # syntactic Name(Store) for that binding.
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in {"globals", "exec", "eval"} for node in ast.walk(tree)):
            return None
        # An importing module can rebind this attribute, including through an
        # escaped module alias or setattr.  A direct read of another attribute
        # is harmless; all unproved uses of the module object fail closed.
        for other_path, imports in self.imports.items():
            aliases = {alias for alias, target in imports.items() if target == (path, "*")}
            if not aliases:
                continue
            if "*" in aliases:
                return None
            other_tree = self.trees[other_path]
            other_parents = {id(child): parent for parent in ast.walk(other_tree)
                             for child in ast.iter_child_nodes(parent)}
            for node in ast.walk(other_tree):
                if not isinstance(node, ast.Name) or node.id not in aliases or not isinstance(node.ctx, ast.Load):
                    continue
                parent = other_parents.get(id(node))
                if not isinstance(parent, ast.Attribute) or parent.value is not node:
                    return None
                if parent.attr == "__dict__" or (parent.attr == name and isinstance(parent.ctx, (ast.Store, ast.Del))):
                    return None
        return value

    def _global_value(self, path: str, name: str, seen: set[str] | None = None):
        """Resolve only closed immutable globals or closed literal mappings."""
        value = self._raw_global_value(path, name, seen)
        if value is _BINDING_UNKNOWN:
            return value
        if type(value) is dict:
            closed = self._closed_global_table(path, name)
            if (isinstance(closed, dict)
                    and all(self._immutable_dispatch_value(item) for item in closed.values())):
                return closed
            return _BINDING_UNKNOWN
        if isinstance(value, _FiniteSequence) or type(value) is list:
            return _BINDING_UNKNOWN
        if (isinstance(value, _FiniteStrings) or type(value) in {str, bool, int, float, type(None)}
                or type(value) in {tuple, frozenset}):
            return value if self._closed_global_scalar(path, name) is not None else _BINDING_UNKNOWN
        return value

    @staticmethod
    def _immutable_dispatch_value(value) -> bool:
        if isinstance(value, _FiniteStrings):
            return all(type(item) is str for item in value)
        if type(value) in {str, bool, int, float, type(None)}:
            return True
        if type(value) in {tuple, frozenset}:
            return all(_DispatchBindingScanner._immutable_dispatch_value(item) for item in value)
        return False

    @staticmethod
    def _parameters(function: dict[str, object]) -> list[ast.arg]:
        args = function["node"].args
        return args.posonlyargs + args.args + args.kwonlyargs

    @staticmethod
    def _positional_parameters(function: dict[str, object]) -> list[ast.arg]:
        args = function["node"].args
        return args.posonlyargs + args.args

    @staticmethod
    def _bound_parameter_names(function: dict[str, object]) -> set[str]:
        """Every name a signature binds locally, including its *args and **kwargs names."""
        arguments = function["node"].args
        names = {argument.arg for argument
                 in arguments.posonlyargs + arguments.args + arguments.kwonlyargs}
        if arguments.vararg is not None:
            names.add(arguments.vararg.arg)
        if arguments.kwarg is not None:
            names.add(arguments.kwarg.arg)
        return names

    def _parameter_dependencies(self, function: dict[str, object], expression: ast.AST | None) -> set[str]:
        """Find formal parameters that can feed an expression through local bindings."""
        if expression is None:
            return set()
        parameters = {item.arg for item in self._parameters(function)}
        needed = {node.id for node in ast.walk(expression) if isinstance(node, ast.Name)}
        changed = True
        while changed:
            changed = False
            for node in ast.walk(function["node"]):
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
                    targets, value = [node.target], node.value
                elif isinstance(node, ast.AugAssign):
                    targets, value = [node.target], node.value
                elif isinstance(node, (ast.For, ast.AsyncFor)):
                    if ({child.id for child in ast.walk(node.target) if isinstance(child, ast.Name)}
                            & needed):
                        names = {child.id for child in ast.walk(node.iter) if isinstance(child, ast.Name)}
                        if not names <= needed:
                            needed.update(names)
                            changed = True
                    continue
                else:
                    continue
                if value is None:
                    continue
                target_names = {child.id for target in targets for child in ast.walk(target)
                                if isinstance(child, ast.Name)}
                if target_names & needed:
                    names = {child.id for child in ast.walk(value) if isinstance(child, ast.Name)}
                    if not names <= needed:
                        needed.update(names)
                        changed = True
        return needed & parameters

    def _function_targets(self, caller: dict[str, object] | None, call: ast.Call,
                          path: str) -> list[dict[str, object]]:
        targets = []
        if isinstance(call.func, ast.Name):
            name = call.func.id
            imported = self.imports[path].get(name)
            target_path, target_name = imported if imported else (path, name)
            targets = list(self.functions_by_path_name.get((target_path, target_name), ()))
            if caller:
                nested_parents = tuple(caller["parents"]) + (caller["name"],)
                nested = [info for info in targets if info["parents"] == nested_parents]
                module_level = [info for info in targets if not info["parents"]]
                targets = nested or module_level or targets
        elif isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
            if call.func.value.id in {"self", "cls"} and caller and caller["class"] is not None:
                owner = caller["class"]
                targets = list(self.functions_by_class_name.get((id(owner), call.func.attr), ()))
            elif call.func.value.id in self.imports[path]:
                target_path, _symbol = self.imports[path][call.func.value.id]
                targets = list(self.functions_by_path_name.get((target_path, call.func.attr), ()))
        return targets

    def _call_inputs(self, caller: dict[str, object] | None, call: ast.Call,
                     path: str, environment: dict[str, object], stack: set[tuple[int, str]]):
        result = []
        for target in self._function_targets(caller, call, path):
            params = self._parameters(target)
            positional_params = self._positional_parameters(target)
            offset = 1 if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id in {"self", "cls"} else 0
            values = {}
            keywords = {item.arg: item.value for item in call.keywords if item.arg}
            first_star_arg = next((index for index, item in enumerate(call.args)
                                   if isinstance(item, ast.Starred)), None)
            has_star_keywords = any(item.arg is None for item in call.keywords)
            for index, parameter in enumerate(params):
                actual_index = index - offset if index < len(positional_params) else -1
                positional_is_fixed = (actual_index >= 0 and actual_index < len(call.args)
                                       and (first_star_arg is None or actual_index < first_star_arg))
                if positional_is_fixed:
                    actual = call.args[actual_index]
                    values[parameter.arg] = self._eval(actual, path, caller, environment, stack)
                elif parameter.arg in keywords:
                    values[parameter.arg] = self._eval(keywords[parameter.arg], path, caller, environment, stack)
                elif (actual_index >= 0 and (first_star_arg is not None and first_star_arg <= actual_index)) or has_star_keywords:
                    values[parameter.arg] = _BINDING_UNKNOWN
            result.append((target, values))
        return result

    @staticmethod
    def _invalidate_mutable_call_arguments(expression: ast.AST, environment: dict[str, object]) -> None:
        """Drop tracked mutable values passed to calls with unproved effects."""
        def root_name(node: ast.AST) -> str | None:
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            return node.id if isinstance(node, ast.Name) else None

        affected: set[int] = set()

        def collect_mutable(value, seen: set[int]) -> bool:
            identity = id(value)
            if identity in seen:
                return identity in affected
            seen.add(identity)
            if isinstance(value, dict):
                affected.add(identity)
                for item in value.values():
                    collect_mutable(item, seen)
                return True
            if isinstance(value, _FiniteSequence):
                nested = collect_mutable(value.element, seen)
                if value.exact_items is not None:
                    for item in value.exact_items:
                        nested = collect_mutable(item, seen) or nested
                if value.mutable or nested:
                    affected.add(identity)
                return value.mutable or nested
            if isinstance(value, (tuple, frozenset)):
                nested = False
                for item in value:
                    nested = collect_mutable(item, seen) or nested
                if nested:
                    affected.add(identity)
                return nested
            return False

        pure_attributes = {"get", "items", "keys", "values", "copy"}
        for child in ast.walk(expression):
            if not isinstance(child, ast.Call):
                continue
            if isinstance(child.func, ast.Attribute) and child.func.attr in pure_attributes:
                receiver_name = root_name(child.func.value)
                receiver = environment.get(receiver_name) if receiver_name else None
                if (type(receiver) is dict and not child.keywords
                        and all(isinstance(arg, ast.Constant) and type(arg.value) in {str, int, bool, type(None)}
                                for arg in child.args)):
                    continue
            # An opaque call can mutate a captured local container without
            # receiving it as an explicit argument (for example, a closure).
            # Invalidate all tracked mutable locals unless the call is a
            # proven read on a tracked literal dictionary.
            for tracked in tuple(environment.values()):
                collect_mutable(tracked, set())
            if isinstance(child.func, ast.Attribute):
                receiver_name = root_name(child.func.value)
                receiver = environment.get(receiver_name) if receiver_name else None
                collect_mutable(receiver, set())
            for argument in [*child.args, *(item.value for item in child.keywords)]:
                argument_name = root_name(argument)
                value = environment.get(argument_name) if argument_name else None
                collect_mutable(value, set())
        _invalidate_dispatch_aliases(environment, affected)

    @staticmethod
    def _nested_nonlocal_names(function: dict[str, object] | None) -> set[str]:
        """Find outer bindings that a nested closure can rebind."""
        if function is None:
            return set()
        function_node = function["node"]
        names: set[str] = set()
        for node in ast.walk(function_node):
            if node is function_node or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names.update(name for declaration in ast.walk(node)
                         if isinstance(declaration, ast.Nonlocal) for name in declaration.names)
        return names

    @staticmethod
    def _call_is_proven_pure(call: ast.Call, environment: dict[str, object]) -> bool:
        if (isinstance(call.func, ast.Name)
                and call.func.id in {"str", "set", "frozenset", "tuple", "list", "dict"}
                and not any(isinstance(argument, ast.Starred) for argument in call.args)
                and not any(keyword.arg is None for keyword in call.keywords)):
            return True
        if isinstance(call.func, ast.Attribute) and call.func.attr in {"get", "items", "keys", "values", "copy"}:
            receiver = call.func.value
            while isinstance(receiver, (ast.Attribute, ast.Subscript)):
                receiver = receiver.value
            receiver_value = environment.get(receiver.id) if isinstance(receiver, ast.Name) else None
            return (type(receiver_value) is dict and not call.keywords
                    and all(isinstance(argument, ast.Constant)
                            and type(argument.value) in {str, int, bool, type(None)}
                            for argument in call.args))
        return False

    def _invalidate_captured_nonlocals(self, expression: ast.AST | None,
                                       function: dict[str, object] | None,
                                       environment: dict[str, object]) -> None:
        if expression is None or function is None:
            return
        calls = [node for node in ast.walk(expression) if isinstance(node, ast.Call)]
        if not any(not self._call_is_proven_pure(call, environment) for call in calls):
            return
        for name in self._nested_nonlocal_names(function):
            if name in environment:
                environment[name] = _BINDING_UNKNOWN

    def _invalidate_call_effects(self, expression: ast.AST | None, path: str,
                                 function: dict[str, object] | None,
                                 environment: dict[str, object],
                                 stack: set[tuple[int, str]]) -> None:
        if expression is None:
            return
        self._invalidate_mutable_call_arguments(expression, environment)
        self._invalidate_captured_nonlocals(expression, function, environment)

    def _eval_with_call_effects(self, node: ast.AST | None, path: str,
                                function: dict[str, object] | None,
                                environment: dict[str, object],
                                stack: set[tuple[int, str]]):
        """Invalidate aliases before evaluating expressions with unproved calls."""
        self._invalidate_call_effects(node, path, function, environment, stack)
        return self._eval(node, path, function, environment, stack)

    @staticmethod
    def _invalidate_mutable_access_sources(expression: ast.AST,
                                           environment: dict[str, object]) -> None:
        """Drop containers when an expression may yield a nested mutable alias."""
        def root_name(node: ast.AST) -> str | None:
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            return node.id if isinstance(node, ast.Name) else None

        affected: set[int] = set()
        for node in ast.walk(expression):
            access = None
            if isinstance(node, ast.Subscript):
                access = node.value
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in {"get", "setdefault"}):
                access = node.func.value
            elif isinstance(node, ast.Attribute) and node.attr in _MUTABLE_METHODS:
                access = node.value
            root = root_name(access) if access is not None else None
            value = environment.get(root) if root else None
            if isinstance(value, dict) or (isinstance(value, _FiniteSequence) and value.mutable):
                affected.add(id(value))
        _invalidate_dispatch_aliases(environment, affected)

    def _parameter_default(self, function: dict[str, object], parameter: str):
        args = function["node"].args
        positional = args.posonlyargs + args.args
        positional_index = next((i for i, item in enumerate(positional) if item.arg == parameter), None)
        if positional_index is not None:
            default_start = len(positional) - len(args.defaults)
            if positional_index >= default_start:
                return args.defaults[positional_index - default_start]
        for item, default in zip(args.kwonlyargs, args.kw_defaults):
            if item.arg == parameter:
                return default
        return None

    def _condition(self, node: ast.AST, path: str, function: dict[str, object] | None,
                   environment: dict[str, object], stack: set[tuple[int, str]]) -> bool | None:
        self._invalidate_call_effects(node, path, function, environment, stack)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = self._condition(node.operand, path, function, environment, stack)
            return None if value is None else not value
        if isinstance(node, ast.BoolOp):
            values = [self._condition(item, path, function, environment, stack) for item in node.values]
            if isinstance(node.op, ast.And):
                if False in values:
                    return False
                return True if all(value is True for value in values) else None
            if True in values:
                return True
            return False if all(value is False for value in values) else None
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], (ast.In, ast.NotIn)):
                return None
            left = self._eval(node.left, path, function, environment, stack)
            right = self._eval(node.comparators[0], path, function, environment, stack)
            left_values = tuple(left) if isinstance(left, _FiniteStrings) else (left,)
            right_values = tuple(right) if isinstance(right, _FiniteStrings) else (right,)
            if (left is _BINDING_UNKNOWN or right is _BINDING_UNKNOWN
                    or left is _BINDING_EMPTY or right is _BINDING_EMPTY):
                return None
            outcomes = set()
            for first in left_values:
                for second in right_values:
                    try:
                        if isinstance(node.ops[0], ast.Is):
                            if ((first is not None and type(first) is not bool)
                                    or (second is not None and type(second) is not bool)):
                                return None
                            outcomes.add(first is second)
                        elif isinstance(node.ops[0], ast.IsNot):
                            if ((first is not None and type(first) is not bool)
                                    or (second is not None and type(second) is not bool)):
                                return None
                            outcomes.add(first is not second)
                        elif isinstance(node.ops[0], ast.Eq):
                            outcomes.add(first == second)
                        elif isinstance(node.ops[0], ast.NotEq):
                            outcomes.add(first != second)
                        else:
                            return None
                    except (TypeError, ValueError):
                        return None
            return outcomes.pop() if len(outcomes) == 1 else None
        value = self._eval(node, path, function, environment, stack)
        if value is _BINDING_UNKNOWN or value is _BINDING_EMPTY:
            return None
        if isinstance(value, _FiniteStrings):
            truth = {bool(item) for item in value}
            return truth.pop() if len(truth) == 1 else None
        if isinstance(value, (tuple, dict, frozenset)) or value is None or type(value) in {str, bool, int, float}:
            return bool(value)
        return None

    def _eval(self, node: ast.AST | None, path: str, function: dict[str, object] | None,
              environment: dict[str, object], stack: set[tuple[int, str]]):
        if node is None:
            return _BINDING_UNKNOWN
        if isinstance(node, ast.Constant):
            return _FiniteStrings({node.value}) if isinstance(node.value, str) else node.value
        if isinstance(node, ast.Name):
            if node.id in environment:
                return environment[node.id]
            imported = self.imports[path].get(node.id)
            if imported:
                return self._global_value(imported[0], imported[1])
            return self._global_value(path, node.id)
        if isinstance(node, ast.NamedExpr):
            value = self._eval(node.value, path, function, environment, stack)
            _bind_dispatch_target(node.target, value, environment)
            return value
        if isinstance(node, ast.Set):
            values = [self._eval(item, path, function, environment, stack) for item in node.elts]
            if all(isinstance(value, _FiniteStrings) and len(value) == 1 for value in values):
                return frozenset(next(iter(value)) for value in values)
            return _BINDING_UNKNOWN
        if isinstance(node, ast.Tuple):
            return tuple(self._eval(item, path, function, environment, stack) for item in node.elts)
        if isinstance(node, ast.List):
            values = tuple(self._eval(item, path, function, environment, stack) for item in node.elts)
            return _FiniteSequence(_sequence_element(values), values, mutable=True)
        if isinstance(node, ast.Dict):
            values = {}
            for key_node, value_node in zip(node.keys, node.values):
                key = self._eval(key_node, path, function, environment, stack)
                if not isinstance(key, _FiniteStrings) or len(key) != 1:
                    return _BINDING_UNKNOWN
                values[next(iter(key))] = self._eval(value_node, path, function, environment, stack)
            return values
        if isinstance(node, ast.IfExp):
            decision = self._condition(node.test, path, function, environment, stack)
            if decision is True:
                return self._eval(node.body, path, function, environment, stack)
            if decision is False:
                return self._eval(node.orelse, path, function, environment, stack)
            return _join_dispatch_values(
                self._eval(node.body, path, function, environment, stack),
                self._eval(node.orelse, path, function, environment, stack),
            )
        if isinstance(node, ast.BoolOp):
            result = _BINDING_EMPTY
            for item in node.values:
                result = _join_dispatch_values(result, self._eval(item, path, function, environment, stack))
            return result
        if isinstance(node, ast.Subscript):
            base = self._eval(node.value, path, function, environment, stack)
            key = self._eval(node.slice, path, function, environment, stack)
            if isinstance(base, dict) and isinstance(key, _FiniteStrings):
                result = _BINDING_EMPTY
                for item in key:
                    if item in base:
                        result = _join_dispatch_values(result, base[item])
                return result if result is not _BINDING_EMPTY else _BINDING_UNKNOWN
            if isinstance(base, tuple) and isinstance(key, int) and -len(base) <= key < len(base):
                return base[key]
            if (isinstance(base, _FiniteSequence) and base.exact_items is not None
                    and isinstance(key, int) and -len(base.exact_items) <= key < len(base.exact_items)):
                return base.exact_items[key]
            return _BINDING_UNKNOWN
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                imported = self.imports[path].get(node.value.id)
                if imported and imported[1] == "*":
                    return self._global_value(imported[0], node.attr)
            base = self._eval(node.value, path, function, environment, stack)
            return base.get(node.attr, _BINDING_UNKNOWN) if isinstance(base, dict) else _BINDING_UNKNOWN
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "str" and node.args:
                value = self._eval(node.args[0], path, function, environment, stack)
                return value if isinstance(value, _FiniteStrings) and all(type(item) is str for item in value) else _BINDING_UNKNOWN
            if isinstance(node.func, ast.Name) and node.func.id in {"set", "frozenset", "tuple", "list"}:
                value = self._eval(node.args[0], path, function, environment, stack) if node.args else tuple()
                if (node.func.id in {"set", "frozenset"} and type(value) is frozenset
                        and all(type(item) is str for item in value)):
                    return value
                if node.func.id in {"set", "frozenset"} and isinstance(value, _FiniteStrings):
                    return frozenset(value) if len(value) == 1 else _BINDING_UNKNOWN
                if node.func.id == "tuple" and isinstance(value, _FiniteSequence):
                    return value.exact_items if value.exact_items is not None else _BINDING_UNKNOWN
                if node.func.id == "list" and isinstance(value, _FiniteSequence):
                    return _FiniteSequence(value.element, value.exact_items, mutable=True)
                if isinstance(value, tuple):
                    if node.func.id in {"set", "frozenset"}:
                        if all(isinstance(item, _FiniteStrings) and len(item) == 1 for item in value):
                            return frozenset(next(iter(item)) for item in value)
                        return _BINDING_UNKNOWN
                    if node.func.id == "list":
                        return _FiniteSequence(_sequence_element(value), value, mutable=True)
                    return value
            if isinstance(node.func, ast.Attribute):
                base = self._eval(node.func.value, path, function, environment, stack)
                if (node.func.attr == "copy" and type(base) is dict
                        and not node.args and not node.keywords):
                    return dict(base)
                if node.func.attr == "get" and isinstance(base, dict) and node.args:
                    key = self._eval(node.args[0], path, function, environment, stack)
                    default = self._eval(node.args[1], path, function, environment, stack) if len(node.args) > 1 else _BINDING_EMPTY
                    if isinstance(key, _FiniteStrings):
                        result = _BINDING_EMPTY
                        for item in key:
                            result = _join_dispatch_values(result, base.get(item, default))
                        return result
                if node.func.attr in {"items", "keys", "values"} and isinstance(base, dict):
                    if node.func.attr == "items":
                        return tuple((_FiniteStrings({key}), value) for key, value in base.items())
                    if node.func.attr == "keys":
                        return tuple(_FiniteStrings({key}) for key in base)
                    return tuple(base.values())
            if function is not None:
                result = _BINDING_EMPTY
                saw_target = False
                for target, inputs in self._call_inputs(function, node, path, environment, stack):
                    saw_target = True
                    marker = (id(target["node"]), "return")
                    if len(stack) >= 16 or any(node_id == marker[0] for node_id, _kind in stack):
                        result = _join_dispatch_values(result, _BINDING_UNKNOWN)
                        continue
                    return_nodes = self._simple_return_nodes(target["node"])
                    if not return_nodes or any(not self._simple_return_expression(item.value)
                                               for item in return_nodes):
                        result = _join_dispatch_values(result, _BINDING_UNKNOWN)
                        continue
                    _end, returned_values = self._analyze_function(
                        target, inputs, stack | {marker}
                    )
                    for returned in returned_values:
                        result = _join_dispatch_values(result, returned)
                if result is not _BINDING_EMPTY:
                    return result
                if saw_target:
                    return _BINDING_UNKNOWN
            return _BINDING_UNKNOWN
        return _BINDING_UNKNOWN

    @staticmethod
    def _simple_return_nodes(function_node: ast.AST) -> list[ast.Return]:
        class ReturnVisitor(ast.NodeVisitor):
            def __init__(self):
                self.nodes: list[ast.Return] = []

            def visit_Return(self, node):
                self.nodes.append(node)

            def visit_FunctionDef(self, node):
                if node is function_node:
                    for statement in node.body:
                        self.visit(statement)

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node):
                return

        visitor = ReturnVisitor()
        visitor.visit(function_node)
        return visitor.nodes

    @staticmethod
    def _simple_return_expression(expression: ast.AST | None) -> bool:
        if expression is None:
            return False
        allowed = (ast.Constant, ast.Name, ast.Tuple, ast.List, ast.Set, ast.Dict,
                   ast.IfExp, ast.BoolOp, ast.Subscript, ast.Attribute, ast.UnaryOp)
        for node in ast.walk(expression):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {"str", "set", "frozenset", "tuple", "list"}:
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "items", "keys", "values"}:
                    continue
                return False
            if isinstance(node, ast.expr) and not isinstance(node, allowed):
                return False
        return True

    def _block(self, statements: list[ast.stmt], path: str, function: dict[str, object] | None,
               environment: dict[str, object], stack: set[tuple[int, str]], returns: list[object]):
        state = environment.copy()
        for statement in statements:
            if isinstance(statement, ast.Assign):
                value = self._eval_with_call_effects(statement.value, path, function, state, stack)
                if (isinstance(value, dict)
                        or (isinstance(value, _FiniteSequence) and value.mutable)):
                    if not isinstance(statement.value, (ast.Name, ast.Dict)):
                        self._invalidate_mutable_access_sources(statement.value, state)
                    if isinstance(statement.value, ast.Subscript):
                        value = _BINDING_UNKNOWN
                if isinstance(statement.value, ast.Call):
                    self._invalidate_mutable_call_arguments(statement.value, state)
                    is_shallow_dict_copy = (
                        isinstance(statement.value.func, ast.Attribute)
                        and statement.value.func.attr == "copy"
                        and not statement.value.args and not statement.value.keywords
                        and type(value) is dict
                    )
                    if ((isinstance(value, dict) or (isinstance(value, _FiniteSequence) and value.mutable))
                            and not is_shallow_dict_copy):
                        value = _BINDING_UNKNOWN
                elif (isinstance(statement.value, ast.Attribute)
                      and statement.value.attr in _MUTABLE_METHODS):
                    self._invalidate_mutable_access_sources(statement.value, state)
                for target in statement.targets:
                    _bind_dispatch_target(target, value, state)
            elif isinstance(statement, ast.Delete):
                # ``del NAME`` removes the value a later read could see, so the interpreter
                # must not keep certifying the previous one (R42-7).
                for target in statement.targets:
                    _invalidate_dispatch_target(target, state)
            elif isinstance(statement, ast.AnnAssign):
                value = self._eval_with_call_effects(statement.value, path, function, state, stack)
                if (isinstance(value, dict)
                        or (isinstance(value, _FiniteSequence) and value.mutable)):
                    if not isinstance(statement.value, (ast.Name, ast.Dict)):
                        self._invalidate_mutable_access_sources(statement.value, state)
                    if isinstance(statement.value, ast.Subscript):
                        value = _BINDING_UNKNOWN
                if isinstance(statement.value, ast.Call):
                    self._invalidate_mutable_call_arguments(statement.value, state)
                    is_shallow_dict_copy = (
                        isinstance(statement.value.func, ast.Attribute)
                        and statement.value.func.attr == "copy"
                        and not statement.value.args and not statement.value.keywords
                        and type(value) is dict
                    )
                    if ((isinstance(value, dict) or (isinstance(value, _FiniteSequence) and value.mutable))
                            and not is_shallow_dict_copy):
                        value = _BINDING_UNKNOWN
                elif (isinstance(statement.value, ast.Attribute)
                      and statement.value.attr in _MUTABLE_METHODS):
                    self._invalidate_mutable_access_sources(statement.value, state)
                _bind_dispatch_target(statement.target, value, state)
            elif isinstance(statement, ast.If):
                decision = self._condition(statement.test, path, function, state, stack)
                if decision is True:
                    state = self._block(statement.body, path, function, state, stack, returns)
                    continue
                if decision is False:
                    state = self._block(statement.orelse, path, function, state, stack, returns)
                    continue
                left = self._block(statement.body, path, function, state, stack, returns)
                right = self._block(statement.orelse, path, function, state, stack, returns)
                state = {key: _join_dispatch_values(left.get(key, _BINDING_EMPTY),
                                                    right.get(key, _BINDING_EMPTY))
                         for key in left.keys() | right.keys()}
            elif isinstance(statement, (ast.For, ast.AsyncFor)):
                values = self._eval_with_call_effects(statement.iter, path, function, state, stack)
                if isinstance(values, dict):
                    values = tuple(_FiniteStrings({key}) for key in values)
                if type(values) is frozenset:
                    values = tuple(_FiniteStrings({value}) for value in values)
                elif isinstance(values, _FiniteStrings):
                    values = _BINDING_UNKNOWN
                item_value = _BINDING_EMPTY
                if isinstance(values, _FiniteSequence):
                    item_value = values.element
                elif isinstance(values, tuple):
                    for value in values:
                        item_value = _join_dispatch_values(item_value, value)
                else:
                    item_value = _BINDING_UNKNOWN
                inner = state.copy()
                _bind_dispatch_target(statement.target, item_value, inner)
                body = self._block(statement.body, path, function, inner, stack, returns)
                state = {key: _join_dispatch_values(state.get(key, _BINDING_EMPTY),
                                                    body.get(key, _BINDING_EMPTY))
                         for key in state.keys() | body.keys()}
                state = self._block(statement.orelse, path, function, state, stack, returns)
            elif isinstance(statement, ast.Try):
                normal = self._block(statement.body, path, function, state, stack, returns)
                normal = self._block(statement.orelse, path, function, normal, stack, returns)
                branches = [normal]
                branches.extend(self._block(handler.body, path, function, state, stack, returns)
                                for handler in statement.handlers)
                merged = branches[0]
                for branch in branches[1:]:
                    merged = {key: _join_dispatch_values(merged.get(key, _BINDING_EMPTY),
                                                         branch.get(key, _BINDING_EMPTY))
                              for key in merged.keys() | branch.keys()}
                state = self._block(statement.finalbody, path, function, merged, stack, returns)
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    self._eval_with_call_effects(item.context_expr, path, function, state, stack)
                    if item.optional_vars is not None:
                        _bind_dispatch_target(item.optional_vars, _BINDING_UNKNOWN, state)
                state = self._block(statement.body, path, function, state, stack, returns)
            elif isinstance(statement, ast.Match):
                self._eval_with_call_effects(statement.subject, path, function, state, stack)
                pattern_branches = [state]
                for case in statement.cases:
                    inner = state.copy()
                    for bound_name in _dispatch_pattern_bound_names(case.pattern):
                        inner[bound_name] = _BINDING_UNKNOWN
                    if case.guard is not None:
                        self._eval_with_call_effects(case.guard, path, function, inner, stack)
                    pattern_branches.append(
                        self._block(case.body, path, function, inner, stack, returns))
                merged = pattern_branches[0]
                for branch in pattern_branches[1:]:
                    merged = {key: _join_dispatch_values(merged.get(key, _BINDING_EMPTY),
                                                         branch.get(key, _BINDING_EMPTY))
                              for key in merged.keys() | branch.keys()}
                state = merged
            elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
                call = statement.value
                if isinstance(call.func, ast.Attribute) and call.func.attr == "update" and isinstance(call.func.value, ast.Name):
                    current = state.get(call.func.value.id)
                    if isinstance(current, dict):
                        if call.args or any(keyword.arg is None for keyword in call.keywords):
                            self._invalidate_mutable_call_arguments(call, state)
                        else:
                            updated = dict(current)
                            for keyword in call.keywords:
                                if keyword.arg:
                                    updated[keyword.arg] = self._eval(keyword.value, path, function, state, stack)
                            aliases = {name for name, value in state.items() if value is current}
                            _invalidate_dispatch_aliases(state, {id(current)}, preserve=aliases)
                            for name in aliases:
                                state[name] = updated
                    else:
                        self._invalidate_mutable_call_arguments(call, state)
                elif (isinstance(call.func, ast.Attribute) and call.func.attr == "append"
                      and isinstance(call.func.value, ast.Name)):
                    current = state.get(call.func.value.id)
                    if isinstance(current, _FiniteSequence) and current.mutable and len(call.args) == 1:
                        appended = self._eval(call.args[0], path, function, state, stack)
                        exact = (current.exact_items + (appended,)
                                 if current.exact_items is not None else None)
                        updated = _FiniteSequence(
                            _join_dispatch_values(current.element, appended), exact, mutable=True
                        )
                        aliases = {name for name, value in state.items() if value is current}
                        _invalidate_dispatch_aliases(state, {id(current)}, preserve=aliases)
                        for name in aliases:
                            state[name] = updated
                    else:
                        self._invalidate_mutable_call_arguments(call, state)
                else:
                    self._eval_with_call_effects(call, path, function, state, stack)
                    self._invalidate_mutable_call_arguments(call, state)
            elif isinstance(statement, ast.Return):
                returns.append(self._eval_with_call_effects(statement.value, path, function, state, stack))
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            else:
                self._invalidate_mutable_call_arguments(statement, state)
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.expr):
                        self._eval_with_call_effects(child, path, function, state, stack)
                stored_names = {child.id for child in ast.walk(statement)
                                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)}
                mutated_ids = {
                    id(state[name]) for name in stored_names
                    if isinstance(state.get(name), dict)
                    or (isinstance(state.get(name), _FiniteSequence) and state[name].mutable)
                }
                for name in stored_names:
                    state[name] = _BINDING_UNKNOWN
                for name, value in tuple(state.items()):
                    if id(value) in mutated_ids:
                        state[name] = _BINDING_UNKNOWN
        return state

    def _analyze_function(self, function: dict[str, object], inputs: dict[str, object] | None = None,
                          stack: set[tuple[int, str]] | None = None):
        inputs = {} if inputs is None else inputs
        stack = set() if stack is None else stack
        marker = (id(function["node"]), "environment")
        if marker in stack:
            return {}, [_BINDING_UNKNOWN]
        stack = stack | {marker}
        environment = {}
        for parameter in self._parameters(function):
            if parameter.arg in inputs:
                value = inputs[parameter.arg]
            else:
                default = self._parameter_default(function, parameter.arg)
                value = (self._eval(default, function["path"], None,
                                    {}, stack)
                         if default is not None else _BINDING_UNKNOWN)
            environment[parameter.arg] = value
        returns: list[object] = []
        end = self._block(function["node"].body, function["path"], function,
                          environment, stack, returns)
        return end, returns

    def _function_environment(self, function: dict[str, object], stack: set[tuple[int, str]] | None = None,
                              needed_parameters: set[str] | None = None):
        stack = set() if stack is None else stack
        needed_parameters = ({parameter.arg for parameter in self._parameters(function)}
                             if needed_parameters is None else needed_parameters)
        needed_key = frozenset(needed_parameters)
        cacheable = not stack
        cache_key = (id(function["node"]), needed_key)
        if cacheable and cache_key in self._environment_cache:
            return self._environment_cache[cache_key]
        inputs = {}
        for parameter in self._parameters(function):
            inputs[parameter.arg] = (self._parameter_values(function, parameter.arg, stack)
                                     if parameter.arg in needed_parameters else _BINDING_UNKNOWN)
        environment = self._analyze_function(function, inputs, stack)[0]
        if cacheable:
            self._environment_cache[cache_key] = environment
        return environment

    def _parameter_values(self, function: dict[str, object], parameter: str,
                          stack: set[tuple[int, str]]):
        marker = (id(function["node"]), parameter)
        if (len(stack) > 32 or
                any(node_id == id(function["node"]) for node_id, _kind in stack)):
            return _BINDING_UNKNOWN
        if id(function["node"]) in self.escaped_functions:
            return _BINDING_UNKNOWN
        cache_key = (id(function["node"]), parameter)
        if not stack and cache_key in self._parameter_cache:
            return self._parameter_cache[cache_key]
        values = _BINDING_EMPTY
        params = self._parameters(function)
        index = next((i for i, item in enumerate(params) if item.arg == parameter), None)
        if index is None:
            return _BINDING_UNKNOWN
        for caller_path, call, caller in self.callers.get(id(function["node"]), []):
            offset = (1 if isinstance(call.func, ast.Attribute)
                      and isinstance(call.func.value, ast.Name)
                      and call.func.value.id in {"self", "cls"} else 0)
            positional_count = len(self._positional_parameters(function))
            actual_index = index - offset if index < positional_count else -1
            first_star_arg = next((i for i, item in enumerate(call.args)
                                   if isinstance(item, ast.Starred)), None)
            has_star_keywords = any(item.arg is None for item in call.keywords)
            positional_is_fixed = (actual_index >= 0 and actual_index < len(call.args)
                                   and (first_star_arg is None or actual_index < first_star_arg))
            actual = (call.args[actual_index] if positional_is_fixed
                      else next((item.value for item in call.keywords if item.arg == parameter), None))
            if actual is None:
                if ((actual_index >= 0 and first_star_arg is not None and first_star_arg <= actual_index)
                        or has_star_keywords):
                    values = _join_dispatch_values(values, _BINDING_UNKNOWN)
                    continue
                default = self._parameter_default(function, parameter)
                if default is None:
                    continue
                actual_value = self._eval(default, function["path"], None,
                                          {}, stack | {marker})
                values = _join_dispatch_values(values, actual_value)
                continue
            if isinstance(actual, ast.Starred):
                values = _join_dispatch_values(values, _BINDING_UNKNOWN)
                continue
            needed = self._parameter_dependencies(caller, actual) if caller else set()
            caller_env = self._function_environment(caller, stack | {marker}, needed) if caller else {}
            actual_value = self._eval(actual, caller_path, caller, caller_env, stack | {marker})
            values = _join_dispatch_values(values, actual_value)
        result = values if values is not _BINDING_EMPTY else _BINDING_UNKNOWN
        if not stack:
            self._parameter_cache[cache_key] = result
        return result

    def _closed_global_table(self, path: str, name: str):
        """Read a literal global mapping only if source has no write/alias path."""
        cache_key = (path, name)
        if cache_key not in self._global_table_cache:
            self._global_table_cache[cache_key] = self._compute_closed_global_table(path, name)
        return self._global_table_cache[cache_key]

    def _compute_closed_global_table(self, path: str, name: str):
        tree = self.trees.get(path)
        if tree is None:
            return None
        definitions: list[ast.AST] = []
        initializer: ast.AST | None = None
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
                value = statement.value
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
                value = statement.value
            else:
                continue
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                definitions.append(statement)
                initializer = value
        table = self._raw_global_value(path, name)
        if (len(definitions) != 1 or not isinstance(initializer, ast.Dict)
                or type(table) is not dict):
            return None
        parents = {id(child): parent for parent in ast.walk(tree)
                   for child in ast.iter_child_nodes(parent)}
        pure_attributes = {"get", "items", "keys", "values", "copy"}

        def safe_read(reference, reference_path, reference_parents):
            parent = reference_parents.get(id(reference))
            if (isinstance(parent, ast.Subscript) and parent.value is reference
                    and isinstance(parent.ctx, ast.Load)):
                return True
            if (isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension))
                    and parent.iter is reference):
                return True
            if isinstance(parent, ast.Compare) and (parent.left is reference or reference in parent.comparators):
                return True
            if (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
                    and parent.func.id == "sorted" and len(parent.args) == 1
                    and parent.args[0] is reference and not parent.keywords
                    and self._builtin_binding_unshadowed(reference_path, parent, "sorted")):
                return True
            return (isinstance(parent, ast.Attribute) and parent.value is reference
                    and parent.attr in pure_attributes
                    and isinstance(reference_parents.get(id(parent)), ast.Call)
                    and reference_parents[id(parent)].func is parent
                    and not reference_parents[id(parent)].keywords)

        for node in ast.walk(tree):
            if id(node) in {id(definitions[0]), id(initializer)}:
                continue
            if isinstance(node, ast.Name) and node.id == name:
                parent = parents.get(id(node))
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    if parent is not definitions[0]:
                        return None
                    continue
                if not isinstance(node.ctx, ast.Load):
                    continue
                if safe_read(node, path, parents):
                    continue
                return None
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
                base = node.value
                while isinstance(base, (ast.Attribute, ast.Subscript)):
                    base = base.value
                if isinstance(base, ast.Name) and base.id == name:
                    return None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                base = node.func.value
                while isinstance(base, (ast.Attribute, ast.Subscript)):
                    base = base.value
                if (isinstance(base, ast.Name) and base.id == name
                        and node.func.attr in {"clear", "pop", "popitem", "setdefault", "update", "append", "extend", "remove", "sort", "reverse"}):
                    return None
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in {"globals", "exec", "eval"}):
                return None

        for other_path, imports in self.imports.items():
            tree = self.trees[other_path]
            imported_aliases = [alias for alias, target in imports.items()
                                if target == (path, name)]
            module_aliases = [alias for alias, target in imports.items()
                              if target == (path, "*")]
            if "*" in module_aliases:
                return None
            if not imported_aliases and not module_aliases:
                continue
            other_parents = {id(child): parent for parent in ast.walk(tree)
                             for child in ast.iter_child_nodes(parent)}
            for node in ast.walk(tree):
                if (isinstance(node, ast.Name) and node.id in module_aliases
                        and isinstance(node.ctx, ast.Load)):
                    parent = other_parents.get(id(node))
                    if not isinstance(parent, ast.Attribute) or parent.value is not node or parent.attr == "__dict__":
                        return None
                if isinstance(node, ast.Name) and node.id in imported_aliases:
                    if isinstance(node.ctx, (ast.Store, ast.Del)):
                        return None
                    if isinstance(node.ctx, ast.Load) and not safe_read(node, other_path, other_parents):
                        return None
                elif (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                      and node.value.id in module_aliases and node.attr == name):
                    if isinstance(node.ctx, (ast.Store, ast.Del)) or not safe_read(
                            node, other_path, other_parents):
                        return None
        return table

    def _builtin_binding_unshadowed(self, path: str, occurrence: ast.AST, name: str) -> bool:
        tree = self.trees.get(path)
        if tree is None:
            return False
        parents = {id(child): parent for parent in ast.walk(tree)
                   for child in ast.iter_child_nodes(parent)}

        def enclosing_function(node):
            parent = parents.get(id(node))
            while parent is not None:
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return parent
                parent = parents.get(id(parent))
            return None

        scope = enclosing_function(occurrence)
        while scope is not None:
            positional = scope.args.posonlyargs + scope.args.args
            parameters = [*positional, *scope.args.kwonlyargs]
            parameters.extend(argument for argument in (scope.args.vararg, scope.args.kwarg)
                              if argument is not None)
            if any(argument.arg == name for argument in parameters):
                return False
            if any(isinstance(node, ast.Global) and name in node.names
                   and enclosing_function(node) is scope for node in ast.walk(scope)):
                scope = enclosing_function(scope)
                continue
            for node in ast.walk(scope):
                if node is not scope and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if enclosing_function(node) is scope and node.name == name:
                        return False
                    continue
                if (isinstance(node, ast.Name) and node.id == name
                        and isinstance(node.ctx, (ast.Store, ast.Del))
                        and enclosing_function(node) is scope):
                    return False
                if isinstance(node, (ast.Import, ast.ImportFrom)) and enclosing_function(node) is scope:
                    if any(alias.name == "*" or (alias.asname or alias.name.split(".")[0]) == name
                           for alias in node.names):
                        return False
            scope = enclosing_function(scope)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if enclosing_function(node) is None and node.name == name:
                    return False
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                if enclosing_function(node) is None and any(
                        alias.name == "*" or (alias.asname or alias.name.split(".")[0]) == name
                        for alias in node.names):
                    return False
            elif isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                if enclosing_function(node) is None:
                    class_scope = parents.get(id(node))
                    while class_scope is not None and not isinstance(class_scope, ast.ClassDef):
                        class_scope = parents.get(id(class_scope))
                    if class_scope is None:
                        return False
        return True

    def _closed_mapping_field_values(self, path: str, name: str, field: str):
        table = self._closed_global_table(path, name)
        if not isinstance(table, dict):
            return None
        values = _BINDING_EMPTY
        for row in table.values():
            if not isinstance(row, dict) or field not in row:
                continue
            value = row[field]
            if isinstance(value, _FiniteStrings):
                values = _join_dispatch_values(values, value)
            elif value is None or value is _BINDING_EMPTY:
                continue
            else:
                return None
        return values if isinstance(values, _FiniteStrings) else None

    def _closed_mapping_values(self, path: str, name: str):
        """Return string values from a literal mapping after the same closure checks."""
        table = self._closed_global_table(path, name)
        if not isinstance(table, dict) or not table:
            return None
        values = _BINDING_EMPTY
        for value in table.values():
            if not isinstance(value, _FiniteStrings) or not value:
                return None
            values = _join_dispatch_values(values, value)
        return values if isinstance(values, _FiniteStrings) else None

    def _closed_engine_value_getters(self):
        getters = self._closed_mapping_field_values(
            "_g2_contract.py", "ENGINE_VALUE_SPECS", "getter"
        )
        if not isinstance(getters, _FiniteStrings) or not getters:
            return None
        spec_function = next((item["node"] for item in self.functions_by_path_name.get(
            ("_g2_contract.py", "engine_value_spec"), ())), None)
        schema_function = next((item["node"] for item in self.functions_by_path_name.get(
            ("_g2_contract.py", "property_schema_from_engine"), ())), None)
        lookup = any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                     and node.func.attr == "get" and ast.unparse(node.func.value) == "ENGINE_VALUE_SPECS"
                     and node.args and ast.unparse(node.args[0]) == "value_type.strip()"
                     for node in ast.walk(spec_function)) if spec_function else False
        copies_spec = any(isinstance(node, ast.Return) and isinstance(node.value, ast.Call)
                          and ast.unparse(node.value.func) == "dict"
                          and node.value.args and ast.unparse(node.value.args[0]) == "spec"
                          for node in ast.walk(spec_function)) if spec_function else False
        copies_spec = copies_spec or any(
            isinstance(node, ast.Return) and isinstance(node.value, ast.IfExp)
            and isinstance(node.value.body, ast.Call)
            and ast.unparse(node.value.body.func) == "dict"
            and node.value.body.args and ast.unparse(node.value.body.args[0]) == "spec"
            and isinstance(node.value.orelse, ast.Constant) and node.value.orelse.value is None
            for node in ast.walk(spec_function)
        ) if spec_function else False
        metadata_link = False
        if schema_function is not None:
            assigned_spec = any(isinstance(node, ast.Assign) and len(node.targets) == 1
                                and ast.unparse(node.targets[0]) == "spec"
                                and isinstance(node.value, ast.Call)
                                and ast.unparse(node.value.func) == "engine_value_spec"
                                and node.value.args
                                and ast.unparse(node.value.args[0]) == "row.get('value_type')"
                                for node in ast.walk(schema_function))
            known_branch = next((node for node in ast.walk(schema_function)
                                 if isinstance(node, ast.If) and ast.unparse(node.test) == "spec is not None"), None)
            stores_getter = (known_branch is not None and any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                and child.func.attr == "update" and child.args and isinstance(child.args[0], ast.Dict)
                and any(isinstance(key, ast.Constant) and key.value == "getter"
                        and ast.unparse(value) == "spec['getter']"
                        for key, value in zip(child.args[0].keys, child.args[0].values))
                and any(isinstance(key, ast.Constant) and key.value == "metadata_status"
                        and isinstance(value, ast.Constant) and value.value == "KNOWN"
                        for key, value in zip(child.args[0].keys, child.args[0].values))
                for child in ast.walk(known_branch)))
            unknown_branch = next((node for node in ast.walk(schema_function)
                                   if isinstance(node, ast.If) and ast.unparse(node.test) == "spec is not None"), None)
            clears_getter = (unknown_branch is not None and any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                and child.func.attr == "update" and child.args and isinstance(child.args[0], ast.Dict)
                and any(isinstance(key, ast.Constant) and key.value == "getter"
                        and isinstance(value, ast.Constant) and value.value is None
                        for key, value in zip(child.args[0].keys, child.args[0].values))
                and any(isinstance(key, ast.Constant) and key.value == "metadata_status"
                        and isinstance(value, ast.Constant) and value.value == "UNKNOWN"
                        for key, value in zip(child.args[0].keys, child.args[0].values))
                for statement in unknown_branch.orelse for child in ast.walk(statement)))
            metadata_link = assigned_spec and stores_getter and clears_getter
        return getters if lookup and copies_spec and metadata_link else None

    @staticmethod
    def _reject_branch_terminates(statements: list[ast.stmt]) -> bool:
        for statement in statements:
            if isinstance(statement, (ast.Raise, ast.Return, ast.Break, ast.Continue)):
                return True
            if (isinstance(statement, ast.If) and statement.orelse
                    and _DispatchBindingScanner._reject_branch_terminates(statement.body)
                    and _DispatchBindingScanner._reject_branch_terminates(statement.orelse)):
                return True
        return False

    def _literal_method_guard(self, site: dict[str, object], dispatch_call: ast.Call,
                              method_node: ast.AST | None) -> _FiniteStrings | None:
        """Prove a direct name is restricted by a dominating literal reject guard."""
        function = site["function"]
        if (function is None or not isinstance(method_node, ast.Name)
                or not self._simple_return_expression(method_node)):
            return None
        function_node = function["node"]
        # A str subclass can override hash/equality and pass a membership
        # check for a different underlying method name.  Only a dominating
        # exact built-in str type check makes the literal set a value bound.
        builtin_names = {"type", "str"}
        for scope in (None, function):
            for node in self._scope_nodes(site["path"], scope):
                if (isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
                        and node.id in builtin_names):
                    return None
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    if any(alias.name == "*" or (alias.asname or alias.name.split(".")[0]) in builtin_names
                           for alias in node.names):
                        return None
                if isinstance(node, (ast.Global, ast.Nonlocal)) and builtin_names.intersection(node.names):
                    return None
        args = function_node.args
        parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        parameters.extend(arg for arg in (args.vararg, args.kwarg) if arg is not None)
        if any(arg.arg in builtin_names for arg in parameters):
            return None
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
               and node.name in builtin_names for node in ast.walk(self.trees[site["path"]])):
            return None

        candidates: list[tuple[ast.If, ast.If]] = []
        for parent in ast.walk(function_node):
            for field in ("body", "orelse", "finalbody"):
                statements = getattr(parent, field, None)
                if not isinstance(statements, list):
                    continue
                call_index = next((index for index, statement in enumerate(statements)
                                   if any(child is dispatch_call for child in ast.walk(statement))), None)
                if call_index is None:
                    continue
                preceding = statements[:call_index]
                for index, guard in enumerate(preceding):
                    if not isinstance(guard, ast.If):
                        continue
                    for type_guard in preceding[:index]:
                        if not isinstance(type_guard, ast.If):
                            continue
                        test = type_guard.test
                        if (not type_guard.orelse
                                and isinstance(test, ast.Compare) and len(test.ops) == 1
                                and isinstance(test.ops[0], ast.IsNot)
                                and len(test.comparators) == 1
                                and isinstance(test.comparators[0], ast.Name)
                                and test.comparators[0].id == "str"
                                and isinstance(test.left, ast.Call)
                                and isinstance(test.left.func, ast.Name)
                                and test.left.func.id == "type"
                                and len(test.left.args) == 1 and not test.left.keywords
                                and isinstance(test.left.args[0], ast.Name)
                                and test.left.args[0].id == method_node.id
                                and self._reject_branch_terminates(type_guard.body)):
                            candidates.append((type_guard, guard))

        for type_guard, guard in candidates:
            test = guard.test
            if (not isinstance(test, ast.Compare) or len(test.ops) != 1
                    or not isinstance(test.ops[0], ast.NotIn)
                    or len(test.comparators) != 1
                    or not isinstance(test.left, ast.Name)
                    or test.left.id != method_node.id):
                continue
            choices = test.comparators[0]
            if not isinstance(choices, (ast.Set, ast.Tuple, ast.List)) or not choices.elts:
                continue
            if any(not isinstance(item, ast.Constant) or type(item.value) is not str
                   for item in choices.elts):
                continue
            if not self._reject_branch_terminates(guard.body):
                continue
            if not self._binding_is_stable_to_call(
                    function_node, {method_node.id}, set(), dispatch_call,
                    start_after=type_guard):
                continue
            return _FiniteStrings(item.value for item in choices.elts)
        return None

    def _closed_runtime_guard(self, site: dict[str, object], dispatch_call: ast.Call,
                              method_node: ast.AST | None):
        """Return finite successful names only when a source guard proves them."""
        literal_guard = self._literal_method_guard(site, dispatch_call, method_node)
        if literal_guard is not None:
            return literal_guard
        path, line = site["path"], site["line"]
        function = site["function"]
        if path == "_g2_engine.py" and line in {132, 180, 195}:
            accessors = self._global_value("_g2_contract.py", "ACCESSOR_METHODS")
            assert isinstance(accessors, frozenset) and all(type(item) is str for item in accessors)
            contract_class = self.classes_by_path_name.get(("_g2_contract.py", "NodePath"))
            from_wire = (self.functions_by_class_name.get((id(contract_class), "from_wire"), [None])[0]
                         if contract_class is not None else None)
            assert from_wire is not None
            from_wire_body = from_wire["node"]
            collection_rejected = any(
                isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.NotIn)
                and ast.unparse(node.test.left) == "collection"
                and ast.unparse(node.test.comparators[0]) == "ACCESSOR_METHODS"
                and any(isinstance(child, ast.Raise) for statement in node.body
                        for child in ast.walk(statement))
                for node in ast.walk(from_wire_body)
            )
            collection_segment = next((node for node in ast.walk(from_wire_body)
                                       if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                                       and node.func.id == "NodeSegment"
                                       and any(keyword.arg == "collection" and ast.unparse(keyword.value) == "collection"
                                               for keyword in node.keywords)), None)
            collection_guard = next((node for node in ast.walk(from_wire_body)
                                     if isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                                     and ast.unparse(node.test.left) == "collection"
                                     and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.NotIn)
                                     and len(node.test.comparators) == 1
                                     and ast.unparse(node.test.comparators[0]) == "ACCESSOR_METHODS"
                                     and any(isinstance(child, ast.Raise) for statement in node.body
                                             for child in ast.walk(statement))), None)
            collection_segment_built = collection_segment is not None
            collection_type_guard = next((node for node in ast.walk(from_wire_body)
                                          if isinstance(node, ast.If)
                                          and ast.unparse(node.test) == "type(collection) is not str"
                                          and any(isinstance(child, ast.Raise)
                                                  for statement in node.body for child in ast.walk(statement))), None)
            guards_dominate_segment = any(
                isinstance(statements, list)
                and collection_type_guard in statements and collection_guard in statements
                and any(any(child is collection_segment for child in ast.walk(statement))
                        for statement in statements)
                and statements.index(collection_type_guard) < statements.index(collection_guard)
                < next(index for index, statement in enumerate(statements)
                       if any(child is collection_segment for child in ast.walk(statement)))
                for parent in ast.walk(from_wire_body)
                for statements in (getattr(parent, "body", None), getattr(parent, "orelse", None))
            )
            collection_rebound = any(
                isinstance(node, ast.Name) and node.id in {"collection", "ACCESSOR_METHODS"}
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and collection_type_guard.end_lineno < node.lineno < collection_segment.lineno
                or isinstance(node, (ast.Import, ast.ImportFrom))
                and collection_type_guard.end_lineno < node.lineno < collection_segment.lineno
                and any((alias.asname or alias.name.split(".")[0]) in {"collection", "ACCESSOR_METHODS"}
                        or alias.name == "*" for alias in node.names)
                for node in ast.walk(from_wire_body)
            ) if collection_type_guard is not None and collection_segment is not None else True
            ordered_guard = (collection_guard is not None and collection_segment is not None
                             and collection_type_guard is not None
                             and not collection_type_guard.orelse and not collection_guard.orelse
                             and self._reject_branch_terminates(collection_type_guard.body)
                             and self._reject_branch_terminates(collection_guard.body)
                             and guards_dominate_segment and not collection_rebound
                             and collection_type_guard.lineno < collection_guard.lineno < collection_segment.lineno)
            assert collection_rejected and collection_segment_built and ordered_guard, (
                "NodePath.from_wire no longer rejects collection before constructing its segment"
            )

            def exact_raise_guard(function_node: ast.AST, test_source: str) -> ast.If | None:
                return next((node for node in ast.walk(function_node)
                             if isinstance(node, ast.If) and ast.unparse(node.test) == test_source
                             and any(isinstance(child, ast.Raise) for statement in node.body
                                     for child in ast.walk(statement))), None)

            def entity_parent_has_guarded_collection() -> bool:
                entity_parent = next((item["node"] for item in self.functions_by_path_name.get(
                    (path, "_entity_parent"), ())), None)
                if entity_parent is None:
                    return False
                parsed_assignment = next((node for node in ast.walk(entity_parent)
                    if isinstance(node, ast.Assign) and len(node.targets) == 1
                    and ast.unparse(node.targets[0]) == "parsed"
                    and isinstance(node.value, ast.Call)
                    and ast.unparse(node.value.func) == "NodePath.from_wire"
                    and node.value.args and ast.unparse(node.value.args[0]) == "path"
                    ), None)
                leaf_assignment = next((node for node in ast.walk(entity_parent)
                    if isinstance(node, ast.Assign) and len(node.targets) == 1
                    and ast.unparse(node.targets[0]) == "leaf"
                    and ast.unparse(node.value) == "parsed.segments[-1]"), None)
                parsed_from_wire = parsed_assignment is not None
                leaf_from_parsed = leaf_assignment is not None
                guarded_call = next((node for node in ast.walk(entity_parent)
                                     if isinstance(node, ast.Call)
                                     and isinstance(node.func, ast.Name) and node.func.id == "_call"
                                     and len(node.args) > 1
                                     and ast.unparse(node.args[1]) == "leaf.collection"), None)
                stable = (guarded_call is not None and parsed_assignment is not None
                          and leaf_assignment is not None
                          and self._binding_is_stable_to_call(
                              entity_parent, {"parsed", "leaf"},
                              {id(parsed_assignment), id(leaf_assignment)}, guarded_call,
                              safe_copy_call_args=frozenset({"parsed.segments[:-1]"})))
                no_collection = exact_raise_guard(entity_parent, "leaf.collection is None")
                return (parsed_from_wire and leaf_from_parsed and no_collection is not None
                        and no_collection.lineno < site["line"]
                        and stable
                        and site["expression"] == "leaf.collection")

            if line == 132:
                assert function is not None and function["name"] == "_entity_parent"
                assert entity_parent_has_guarded_collection(), (
                    "guarded leaf.collection was rebound, aliased, or passed to a mutator before dispatch"
                )
                return _FiniteStrings(accessors)

            if line == 180:
                prepare = function["node"] if function and function["name"] == "prepare_node_action" else None
                validate = next((item["node"] for item in self.functions_by_path_name.get(
                    (path, "validate_node_action"), ())), None)
                validate_create = next((node for node in ast.walk(validate)
                                        if isinstance(node, ast.If)
                                        and ast.unparse(node.test) == "operation == 'node.create'"), None) if validate else None
                node_create_guard = (exact_raise_guard(validate_create,
                                                       "body['collection'] not in ACCESSOR_METHODS")
                                     if validate_create else None)
                node_create_type_guard = (exact_raise_guard(validate_create,
                                                            "type(body['collection']) is not str")
                                          if validate_create else None)
                body_assignment = next((node for node in ast.walk(prepare)
                                        if isinstance(node, ast.Assign) and len(node.targets) == 1
                                        and ast.unparse(node.targets[0]) == "body"
                                        and isinstance(node.value, ast.Call)
                                        and ast.unparse(node.value.func) == "validate_node_action"
                    ), None) if prepare else None
                collection_reassigned = any(
                    isinstance(node, ast.Subscript) and ast.unparse(node) == "body['collection']"
                    and isinstance(node.ctx, ast.Store)
                    for node in ast.walk(validate)
                ) if validate else True
                create_branch = next((node for node in ast.walk(prepare)
                                      for site_call in self._calls_at(path, line)
                                      if isinstance(node, ast.If)
                                      and ast.unparse(node.test) == "operation == 'node.create'"
                                      and any(child is site_call for child in ast.walk(node))), None) if prepare else None
                create_call = self._calls_at(path, line)[0] if len(self._calls_at(path, line)) == 1 else None
                body_stable = (create_branch is not None and create_call is not None
                               and prepare is not None and body_assignment is not None
                               and self._binding_is_stable_to_call(
                                   create_branch, {"body"}, set(), create_call,
                                   safe_copy_call_args=frozenset({"body['parent']"}))
                               # R42-7: no statement anywhere else in prepare may rebind the
                               # guarded body, including tuple/list unpacking before this branch.
                               and not _dispatch_name_rebound_in_function(
                                   prepare, {"body"}, {id(body_assignment)}))
                assert (node_create_guard is not None and node_create_type_guard is not None
                        and node_create_guard in validate_create.body and node_create_type_guard in validate_create.body
                        and not node_create_type_guard.orelse and not node_create_guard.orelse
                        and self._reject_branch_terminates(node_create_type_guard.body)
                        and self._reject_branch_terminates(node_create_guard.body)
                        and node_create_type_guard.lineno < node_create_guard.lineno and body_assignment is not None
                        and body_assignment.lineno < line and not collection_reassigned
                        and create_branch is not None and body_stable
                        and site["expression"] == "body['collection']"), (
                    "guarded body['collection'] was rebound, aliased, or mutated before dispatch"
                )
                return _FiniteStrings(accessors)

            prepare = function["node"] if function and function["name"] == "prepare_node_action" else None
            copy_branch = next((node for node in ast.walk(prepare)
                                if isinstance(node, ast.If)
                                and ast.unparse(node.test) == "operation == 'node.copy'"
                                and any(getattr(child, "lineno", None) == line for child in ast.walk(node))), None) if prepare else None
            leaf_assignment = next((node for node in ast.walk(copy_branch)
                                    if isinstance(node, ast.Assign) and isinstance(node.targets[0], (ast.Tuple, ast.List))
                                    and [ast.unparse(item) for item in node.targets[0].elts] == ["source_parent", "source_list", "leaf"]
                                    and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == "_entity_parent"
                ), None) if copy_branch else None
            copy_call = self._calls_at(path, line)[0] if len(self._calls_at(path, line)) == 1 else None
            leaf_stable = (copy_branch is not None and leaf_assignment is not None and copy_call is not None
                           and self._binding_is_stable_to_call(
                               prepare, {"leaf"}, {id(leaf_assignment)}, copy_call)) if prepare else False
            assert (copy_branch is not None and leaf_assignment is not None
                    and leaf_assignment.lineno < line
                    and leaf_stable
                    and entity_parent_has_guarded_collection() and site["expression"] == "leaf.collection")
            return _FiniteStrings(accessors)

        if path == "_model_ops.py" and line == 286:
            function_node = function["node"] if function else None
            if (function is None or function["name"] != "_resolve_model_result_entity"
                    or site["expression"] != "collection"):
                return None
            branch = next((node for node in ast.walk(function_node)
                           if isinstance(node, ast.If) and ast.unparse(node.test) == "kind == 'solution'"), None) if function_node else None
            statements = branch.orelse if branch else []
            map_index = next((index for index, node in enumerate(statements)
                              if isinstance(node, ast.Assign) and len(node.targets) == 1
                              and ast.unparse(node.targets[0]) == "collection"), None)
            map_node = statements[map_index].value if map_index is not None else None
            if (not isinstance(map_node, ast.Call) or not isinstance(map_node.func, ast.Attribute)
                    or map_node.func.attr != "get" or not isinstance(map_node.func.value, ast.Dict)
                    or not map_node.args or ast.unparse(map_node.args[0]) != "kind"):
                return None
            try:
                collection_map = {ast.literal_eval(key): ast.literal_eval(value)
                                  for key, value in zip(map_node.func.value.keys, map_node.func.value.values)}
            except (TypeError, ValueError):
                return None
            guard_index = next((index for index, node in enumerate(statements)
                                if isinstance(node, ast.If) and ast.unparse(node.test) == "collection is None"
                                and any(isinstance(child, ast.Raise) for statement in node.body
                                        for child in ast.walk(statement))), None)
            dispatch_index = next((index for index, node in enumerate(statements)
                                   if any(isinstance(child, ast.Call) and ast.unparse(child.func) == "_engine_call"
                                          and len(child.args) > 1 and ast.unparse(child.args[1]) == "collection"
                                          for child in ast.walk(node))), None)
            if (collection_map != {"dataset": "dataset", "feature": "numerical"}
                    or guard_index is None or dispatch_index is None
                    or not map_index < guard_index < dispatch_index):
                return None
            return _FiniteStrings(collection_map.values())

        if path == "_g3_common.py" and line in {782, 797}:
            field = "collection" if line == 782 else "accessor"
            expected_function = "accessor_container" if line == 782 else "child_node"
            if (function is None or function["name"] != expected_function
                    or site["expression"] != f"spec['{field}']"):
                return None
            table = self._closed_mapping_field_values("_g3_common.py", "COLLECTION_SPECS", field)
            spec_function = next((item["node"] for item in self.functions_by_path_name.get(
                (path, "collection_spec"), ())), None)
            closed_lookup = False
            if spec_function is not None:
                lookup = any(isinstance(node, ast.Assign) and len(node.targets) == 1
                             and ast.unparse(node.targets[0]) == "spec"
                             and isinstance(node.value, ast.Call)
                             and ast.unparse(node.value.func) == "COLLECTION_SPECS.get"
                             and node.value.args and ast.unparse(node.value.args[0]) == "collection"
                             for node in ast.walk(spec_function))
                rejects_missing = any(isinstance(node, ast.If)
                                      and ast.unparse(node.test) == "spec is None"
                                      and any(isinstance(child, ast.Raise)
                                              for statement in node.body for child in ast.walk(statement))
                                      for node in ast.walk(spec_function))
                returns_spec = any(isinstance(node, ast.Return) and ast.unparse(node.value) == "spec"
                                   for node in ast.walk(spec_function))
                closed_lookup = lookup and rejects_missing and returns_spec
            spec_assignment = next((node for node in ast.walk(function["node"])
                                    if isinstance(node, ast.Assign) and len(node.targets) == 1
                                    and ast.unparse(node.targets[0]) == "spec"
                                    and isinstance(node.value, ast.Call)
                                    and ast.unparse(node.value.func) == "collection_spec"
                                    and node.value.args and ast.unparse(node.value.args[0]) == "collection"), None)
            calls = self._calls_at(path, line)
            stable = (len(calls) == 1 and spec_assignment is not None
                      and self._binding_is_stable_to_call(
                          function["node"], {"spec"}, {id(spec_assignment)}, calls[0]))
            if closed_lookup and stable and isinstance(table, _FiniteStrings):
                return table

        if path == "_g3_w13.py" and line in {2633, 3127}:
            metric_values = self._closed_mapping_values("_g3_common.py", "MEASURE_METRICS")
            metric_table = self._closed_global_table("_g3_common.py", "MEASURE_METRICS")
            if not isinstance(metric_table, dict) or not isinstance(metric_values, _FiniteStrings):
                return None
            if line == 2633:
                if (function is None or function["name"] != "selection_measure"
                        or site["expression"] != "getter"):
                    return None
                body = function["node"]
                metric_assignment = next((node for node in ast.walk(body)
                                          if isinstance(node, ast.Assign) and len(node.targets) == 1
                                          and isinstance(node.targets[0], ast.Name)
                                          and node.targets[0].id == "metrics"
                                          and isinstance(node.value, ast.Call)
                                          and ast.unparse(node.value.func) == "require_string_array"
                                          and len(node.value.args) == 2
                                          and ast.unparse(node.value.args[0]) == "args['metrics']"), None)
                unsupported_assignment = next((node for node in ast.walk(body)
                                                if isinstance(node, ast.Assign) and len(node.targets) == 1
                                                and isinstance(node.targets[0], ast.Name)
                                                and node.targets[0].id == "unsupported"
                                                and isinstance(node.value, ast.ListComp)
                                                and len(node.value.generators) == 1
                                                and ast.unparse(node.value.generators[0].target) == "name"
                                                and ast.unparse(node.value.generators[0].iter) == "metrics"
                                                and ast.unparse(node.value.elt) == "name"
                                                and len(node.value.generators[0].ifs) == 1
                                                and ast.unparse(node.value.generators[0].ifs[0]) == "name not in MEASURE_METRICS"), None)
                unsupported_guard = next((node for node in ast.walk(body)
                                          if isinstance(node, ast.If)
                                          and ast.unparse(node.test) == "unsupported"
                                          and any(isinstance(child, ast.Raise)
                                                  for statement in node.body for child in ast.walk(statement))), None)
                loop = next((node for node in ast.walk(body)
                             if isinstance(node, ast.For) and ast.unparse(node.target) == "name"
                             and ast.unparse(node.iter) == "metrics"
                             and any(isinstance(child, ast.Call) and child.lineno == line
                                     for statement in node.body for child in ast.walk(statement))), None)
                metrics_stores = [node for node in ast.walk(body)
                                  if isinstance(node, ast.Name) and node.id == "metrics"
                                  and isinstance(node.ctx, ast.Store)]
                if (metric_assignment is not None and unsupported_assignment is not None
                        and unsupported_guard is not None and loop is not None
                        and metric_assignment.lineno < unsupported_assignment.lineno < unsupported_guard.lineno < loop.lineno
                        and metrics_stores == [metric_assignment.targets[0]]):
                    return metric_values
            else:
                if (function is None or function["name"] != "selection_validate"
                        or site["expression"] != "MEASURE_METRICS[name]"):
                    return None
                body = function["node"]
                measure_copy_assignment = next((node for node in ast.walk(body)
                                                if isinstance(node, ast.Assign) and len(node.targets) == 1
                                                and isinstance(node.targets[0], ast.Name)
                                                and node.targets[0].id == "measures"
                                                and isinstance(node.value, ast.Call)
                                                and ast.unparse(node.value.func) == "require_mapping"
                                                and len(node.value.args) == 2
                                                and ast.unparse(node.value.args[0]) == "measures"), None)
                measure_initial_assignment = next((node for node in ast.walk(body)
                                                   if isinstance(node, ast.Assign) and len(node.targets) == 1
                                                   and isinstance(node.targets[0], ast.Name)
                                                   and node.targets[0].id == "measures"
                                                   and isinstance(node.value, ast.Call)
                                                   and isinstance(node.value.func, ast.Attribute)
                                                   and node.value.func.attr == "get"
                                                   and ast.unparse(node.value.func.value) == "expectations"
                                                   and node.value.args
                                                   and ast.unparse(node.value.args[0]) == "'measures'"), None)
                validation_loop = next((node for node in ast.walk(body)
                                        if isinstance(node, ast.For)
                                        and ast.unparse(node.target) == "(name, row)"
                                        and isinstance(node.iter, ast.Call)
                                        and ast.unparse(node.iter) == "measures.items()"), None)
                membership_guard = next((node for node in ast.walk(body)
                                         if isinstance(node, ast.If)
                                         and ast.unparse(node.test) == "name not in MEASURE_METRICS"
                                         and any(isinstance(child, ast.Raise)
                                                 for statement in node.body for child in ast.walk(statement))), None)
                closed_mapping_copy = any(isinstance(node, ast.Return)
                                          and isinstance(node.value, ast.Call)
                                          and ast.unparse(node.value.func) == "dict"
                                          and node.value.args and ast.unparse(node.value.args[0]) == "value"
                                          for info in self.functions_by_path_name.get(("_g3_common.py", "require_mapping"), ())
                                          for node in ast.walk(info["node"]))
                same_name_loop = any(isinstance(node, ast.For)
                                     and ast.unparse(node.target) == "(name, payload)"
                                     and ast.unparse(node.iter) == "measures.items()"
                                     and any(isinstance(child, ast.Call) and child.lineno == line
                                             for statement in node.body for child in ast.walk(statement))
                                     for node in ast.walk(body))
                measures_stores = [node for node in ast.walk(body)
                                   if isinstance(node, ast.Name) and node.id == "measures"
                                   and isinstance(node.ctx, ast.Store)]
                measures_assignments = [node for node in ast.walk(body)
                                         if isinstance(node, ast.Assign) and len(node.targets) == 1
                                         and ast.unparse(node.targets[0]) == "measures"]
                if (measure_copy_assignment is not None and measure_initial_assignment is not None
                        and validation_loop is not None
                        and membership_guard is not None and same_name_loop and closed_mapping_copy
                        and measure_initial_assignment.lineno < measure_copy_assignment.lineno
                        and validation_loop.lineno > measure_copy_assignment.lineno
                        and validation_loop.lineno < membership_guard.lineno < line
                        and measures_assignments == [measure_initial_assignment, measure_copy_assignment]
                        and all(store is assignment.targets[0]
                                for store, assignment in zip(measures_stores, measures_assignments))):
                    return metric_values

        if path == "_g3_w14.py" and line == 2289:
            metric_table = self._closed_global_table("_g3_common.py", "MEASURE_METRICS")
            metric_values = self._closed_mapping_values("_g3_common.py", "MEASURE_METRICS")
            if (function is None or function["name"] != "_measure_rows"
                    or site["expression"] != "getter" or not isinstance(metric_table, dict)
                    or not isinstance(metric_values, _FiniteStrings)):
                return None
            callers = self.callers.get(id(function["node"]), [])
            call_proofs = []
            for caller_path, call, caller in callers:
                if (caller_path != "_g3_w14.py" or caller is None
                        or caller["name"] != "geometry_measure"
                        or len(call.args) < 2 or ast.unparse(call.args[1]) != "metrics"):
                    return None
                caller_body = caller["node"]
                metrics_assignment = next((node for node in ast.walk(caller_body)
                                           if isinstance(node, ast.Assign) and len(node.targets) == 1
                                           and ast.unparse(node.targets[0]) == "metrics"
                                           and isinstance(node.value, ast.Call)
                                           and ast.unparse(node.value.func) == "require_string_array"
                                           and node.value.args and ast.unparse(node.value.args[0]) == "query.get('metrics', ['volume', 'area', 'bounding_box', 'n_entities'])"), None)
                validate_loop = next((node for node in ast.walk(caller_body)
                                      if isinstance(node, ast.For) and ast.unparse(node.target) == "name"
                                      and ast.unparse(node.iter) == "metrics"
                                      and any(isinstance(child, ast.If)
                                              and ast.unparse(child.test) == "name not in MEASURE_METRICS"
                                              and any(isinstance(descendant, ast.Raise)
                                                      for statement in child.body
                                                      for descendant in ast.walk(statement))
                                              for statement in node.body for child in ast.walk(statement))), None)
                metrics_stores = [node for node in ast.walk(caller_body)
                                  if isinstance(node, ast.Name) and node.id == "metrics"
                                  and isinstance(node.ctx, ast.Store)]
                if (metrics_assignment is None or validate_loop is None
                        or metrics_assignment.lineno >= validate_loop.lineno
                        or validate_loop.lineno >= call.lineno
                        or metrics_stores != [metrics_assignment.targets[0]]):
                    return None
                call_proofs.append(call.lineno)
            helper_body = function["node"]
            copied_metrics = any(isinstance(node, ast.Assign) and len(node.targets) == 1
                                 and ast.unparse(node.targets[0]) == "requested"
                                 and isinstance(node.value, ast.Call)
                                 and ast.unparse(node.value.func) == "list"
                                 and node.value.args and ast.unparse(node.value.args[0]) == "metrics"
                                 for node in ast.walk(helper_body))
            if sorted(call_proofs) == [2198, 2246] and copied_metrics:
                return metric_values

        if path == "_g3_w16.py" and line == 1466:
            getters = self._closed_engine_value_getters()
            if (function is None or function["name"] != "_probe_property_table"
                    or site["expression"] != "str(spec['getter'])"
                    or not isinstance(getters, _FiniteStrings)):
                return None
            body = function["node"]
            spec_assignment = next((node for node in ast.walk(body)
                                    if isinstance(node, ast.Assign) and len(node.targets) == 1
                                    and ast.unparse(node.targets[0]) == "spec"
                                    and isinstance(node.value, ast.Call)
                                    and ast.unparse(node.value.func) == "engine_value_spec"
                                    and len(node.value.args) == 1
                                    and ast.unparse(node.value.args[0]) == "row.get('value_type')"), None)
            validated_spec_store = next((node for node in ast.walk(body)
                                         if isinstance(node, ast.Assign)
                                         and len(node.targets) == 1
                                         and ast.unparse(node.targets[0]) == "schemas[name]"
                                         and isinstance(node.value, ast.Dict)
                                         and any(isinstance(key, ast.Constant) and key.value == "_validated_spec"
                                                 and isinstance(value, ast.IfExp)
                                                 and ast.unparse(value.test) == "known"
                                                 and ast.unparse(value.body) == "spec"
                                                 and isinstance(value.orelse, ast.Constant)
                                                 and value.orelse.value is None
                                                 for key, value in zip(node.value.keys, node.value.values))), None)
            spec_retrieved = next((node for node in ast.walk(body)
                                   if isinstance(node, ast.Assign) and len(node.targets) == 1
                                   and ast.unparse(node.targets[0]) == "spec"
                                   and isinstance(node.value, ast.Call)
                                   and isinstance(node.value.func, ast.Attribute)
                                   and node.value.func.attr == "get"
                                   and ast.unparse(node.value.func.value) == "schema"
                                   and node.value.args
                                   and ast.unparse(node.value.args[0]) == "'_validated_spec'"), None)
            rejects_unknown = any(isinstance(node, ast.If)
                                  and isinstance(node.test, ast.UnaryOp)
                                  and isinstance(node.test.op, ast.Not)
                                  and isinstance(node.test.operand, ast.Call)
                                  and ast.unparse(node.test.operand.func) == "isinstance"
                                  and len(node.test.operand.args) == 2
                                  and ast.unparse(node.test.operand.args[0]) == "spec"
                                  and ast.unparse(node.test.operand.args[1]) == "Mapping"
                                  and any(isinstance(child, ast.Continue)
                                          for statement in node.body for child in ast.walk(statement))
                                  for node in ast.walk(body))
            call = [node for node in self._calls_at(path, line)
                    if isinstance(node.func, ast.Name) and node.func.id == "call_probe"]
            if (spec_assignment is not None and validated_spec_store is not None
                    and spec_retrieved is not None and rejects_unknown and len(call) == 1
                    and spec_assignment.lineno < validated_spec_store.lineno < spec_retrieved.lineno < line):
                return getters

        if path == "_g3_results.py" and line == 13297:
            if (function is None or function["name"] != "_direct_binding_properties"
                    or site["expression"] != "method"):
                return None
            body = function["node"]
            method_map = next((node for node in ast.walk(body)
                               if isinstance(node, ast.Assign) and len(node.targets) == 1
                               and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "methods"
                               and isinstance(node.value, ast.Dict)), None)
            if method_map is None:
                return None
            values = _BINDING_EMPTY
            for value in method_map.value.values:
                if (not isinstance(value, ast.Tuple) or not value.elts
                        or not isinstance(value.elts[0], ast.Constant)
                        or type(value.elts[0].value) is not str):
                    return None
                values = _join_dispatch_values(values, _FiniteStrings({value.elts[0].value}))
            selected_spec = next((node for node in ast.walk(body)
                                  if isinstance(node, ast.Assign) and len(node.targets) == 1
                                  and ast.unparse(node.targets[0]) == "spec"
                                  and isinstance(node.value, ast.IfExp)
                                  and isinstance(node.value.test, ast.Compare)
                                  and ast.unparse(node.value.test) == "type(value_type) is str"
                                  and isinstance(node.value.body, ast.Call)
                                  and ast.unparse(node.value.body.func) == "methods.get"
                                  and ast.unparse(node.value.body.args[0]) == "value_type"
                                  and isinstance(node.value.orelse, ast.Constant)
                                  and node.value.orelse.value is None), None)
            rejects_missing = any(isinstance(node, ast.If)
                                  and ast.unparse(node.test) == "spec is None"
                                  and any(isinstance(child, ast.Raise)
                                          for statement in node.body for child in ast.walk(statement))
                                  for node in ast.walk(body))
            unpacks_method = any(isinstance(node, ast.Assign)
                                 and len(node.targets) == 1
                                 and isinstance(node.targets[0], ast.Tuple)
                                 and [ast.unparse(item) for item in node.targets[0].elts]
                                 == ["method", "rank", "scalar"]
                                 and ast.unparse(node.value) == "spec"
                                 for node in ast.walk(body))
            if (selected_spec is not None and rejects_missing and unpacks_method
                    and isinstance(values, _FiniteStrings)
                    and method_map.lineno < selected_spec.lineno < line):
                return values
        return None

    def _private_worker_helper_exemption(self, site: dict[str, object]) -> str | None:
        """Exempt only the RemoteJava same-worker identity call after its type guard."""
        function = site["function"]
        if (site["path"] != "_g3_results.py" or site["line"] != 13771
                or site["helper"] != "_call" or site["expression"] != "'entity_identity'"
                or function is None or function["name"] != "_require_direct_entity_reference"):
            return None
        body = function["node"]
        if not any(isinstance(node, ast.ImportFrom) and node.level == 1
                   and node.module == "_java_worker"
                   and any(alias.name == "RemoteJava" for alias in node.names)
                   for node in ast.walk(body)):
            return None
        call = next((node for node in self._calls_at(site["path"], site["line"])
                     if isinstance(node.func, ast.Name) and node.func.id == "_call"
                     and len(node.args) >= 4 and ast.unparse(node.args[0]) == "original._worker"
                     and isinstance(node.args[1], ast.Constant)
                     and node.args[1].value == "entity_identity"
                     and tuple(ast.unparse(arg) for arg in node.args[2:4]) == ("original", "current")), None)
        outer_test = "isinstance(original, RemoteJava) or isinstance(current, RemoteJava)"
        same_worker_test = (
            "not isinstance(original, RemoteJava) or not isinstance(current, RemoteJava) "
            "or original._worker is not current._worker"
        )
        for outer in ast.walk(body):
            if not isinstance(outer, ast.If) or ast.unparse(outer.test) != outer_test:
                continue
            guard_index = next((index for index, statement in enumerate(outer.body)
                                if isinstance(statement, ast.If)
                                and ast.unparse(statement.test) == same_worker_test
                                and any(isinstance(child, ast.Raise)
                                        for child in ast.walk(statement))), None)
            call_index = next((index for index, statement in enumerate(outer.body)
                               if call is not None and any(child is call for child in ast.walk(statement))), None)
            if guard_index is not None and call_index is not None and guard_index < call_index:
                return "RemoteJava receiver types and shared Worker are checked before dispatch"
        return None

    def _calls_at(self, path: str, line: int) -> list[ast.Call]:
        return [node for call_path, node, _function in self.call_infos
                if call_path == path and node.lineno == line]

    def _open_proxy_sink(self, site: dict[str, object]) -> str | None:
        """Record exact open proxy sinks without claiming a local method guard."""
        function = site["function"]
        class_node = function["class"] if function else None
        if (site["path"] == "_java_worker.py" and site["line"] == 3580
                and function is not None and function["name"] == "__getattr__"
                and class_node is not None and class_node.name == "RemoteJava"
                and site["expression"] == "method"):
            worker_source = WORKER_SOURCE.read_text(encoding="utf-8")
            # R44-1: the gate now throws the Worker's private pre-invocation
            # refusal type so the generic handler can report it as determinate.
            # The security property asserted here is unchanged and strictly
            # stronger than before: an unlisted name is still refused before
            # any reflection, and the refusal is now provably pre-invocation.
            assert ('if (!METHODS.contains(method)) throw new WorkerGateRejection("METHOD_REJECTED");'
                    in worker_source), "Worker METHODS rejection gate changed"
            assert "private static final class WorkerGateRejection extends SecurityException" in worker_source, (
                "Worker pre-invocation refusal type changed"
            )
            assert 'catch (WorkerGateRejection gate) { state.fail(gateRefusal(gate)); }' in worker_source, (
                "Worker pre-invocation refusal handler changed"
            )
            assert "throw new SecurityException(" not in worker_source, (
                "a raw SecurityException refusal must not reappear at a Worker gate"
            )
            worker_gateway = self.trees.get("_g2_engine.py")
            assert worker_gateway is not None and any(
                isinstance(node, ast.FunctionDef) and node.name == "_call"
                and any(isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                        and child.func.id == "getattr" and len(child.args) >= 2
                        and ast.unparse(child.args[0]) == "node"
                        and ast.unparse(child.args[1]) == "method"
                        for child in ast.walk(node))
                and any(isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                        and child.func.id == "callback" for child in ast.walk(node))
                for node in ast.walk(worker_gateway)
            ), "_g2_engine._call no longer follows the exact getattr/callback route"
            worker_call = next((info["node"] for info in self.functions
                                if info["path"] == site["path"] and info["class"] is class_node
                                and info["name"] == "_call"), None)
            assert isinstance(worker_call, ast.FunctionDef), "RemoteJava._call implementation is missing"
            submit = next((node for node in ast.walk(worker_call)
                           if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                           and node.func.attr == "submit" and ast.unparse(node.func.value) == "self._worker"
                           and len(node.args) >= 2 and isinstance(node.args[0], ast.Constant)
                           and node.args[0].value == "call" and isinstance(node.args[1], ast.Dict)), None)
            assert submit is not None, "RemoteJava._call no longer submits a 'call' command through self._worker"
            assert any(
                isinstance(key, ast.Constant) and key.value == "method"
                and isinstance(value, ast.Name) and value.id == "method"
                for key, value in zip(submit.args[1].keys, submit.args[1].values)
            ), "RemoteJava._call no longer forwards the dynamic name as the Worker method field"
            forwards_method = any(
                isinstance(node, ast.Return) and isinstance(node.value, ast.Lambda)
                and isinstance(node.value.body, ast.Call)
                and ast.unparse(node.value.body.func) == "self._call"
                and node.value.body.args and ast.unparse(node.value.body.args[0]) == "method"
                for node in ast.walk(function["node"])
            )
            remote_init = next((info["node"] for info in self.functions
                                if info["path"] == site["path"] and info["class"] is class_node
                                and info["name"] == "__init__"), None)
            binds_worker = isinstance(remote_init, ast.FunctionDef) and any(
                isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], (ast.Tuple, ast.List))
                and node.targets[0].elts and ast.unparse(node.targets[0].elts[0]) == "self._worker"
                and isinstance(node.value, (ast.Tuple, ast.List))
                and node.value.elts and ast.unparse(node.value.elts[0]) == "worker"
                for node in ast.walk(remote_init)
            )
            decoder = next((item["node"] for item in self.functions_by_path_name.get(
                (site["path"], "_decode_d2_typed_value"), ())), None)
            constructs_remote = decoder is not None and any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "RemoteJava" and node.args
                and isinstance(node.args[0], ast.Name) and node.args[0].id == "worker"
                for node in ast.walk(decoder)
            )
            assert forwards_method, "RemoteJava.__getattr__ no longer forwards the requested name to RemoteJava._call"
            assert binds_worker, "RemoteJava no longer binds the constructor's PersistentJavaWorker to self._worker"
            assert constructs_remote, "typed Worker handle decoding no longer constructs RemoteJava with the Worker"
            return "RemoteJava forwards method through PersistentJavaWorker.submit('call'); Worker METHODS gates that route"

        # _FencedNativeMethod.__call__ has an exact local method-name guard,
        # but this scanner does not prove that guard at this dynamic call site.
        # Keep the expression unresolved instead of treating Worker METHODS
        # alone as sufficient evidence.
        return None

    def _local_helper_exemption(self, site: dict[str, object]) -> str | None:
        function = site["function"]
        class_node = function["class"] if function else None
        if (site["path"] != "_desktop_service.py" or site["line"] != 1536
                or function is None or function["name"] != "_engine_snapshot"
                or class_node is None or class_node.name != "DesktopCoordinator"
                or site["expression"] != "operation"):
            return None
        engine_snapshot = function["node"]
        coordinator_engine_call = next((info["node"] for info in
                                        self.functions_by_class_name.get((id(class_node), "_engine_call"), ())), None)
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr == "_engine_call" and node.args
                   and isinstance(node.args[0], ast.Name) and node.args[0].id == "operation"
                   for node in ast.walk(engine_snapshot))
        assert isinstance(coordinator_engine_call, ast.FunctionDef) and any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "engine_queue" and node.args
            and isinstance(node.args[0], ast.Name) and node.args[0].id == "operation"
            for node in ast.walk(coordinator_engine_call)
        )
        return "DesktopCoordinator forwards a managed queue operation, not a Java Worker method"

    def _scope_nodes(self, path: str, function: dict[str, object] | None) -> list[ast.AST]:
        root = function["node"] if function else self.trees[path]
        result: list[ast.AST] = []

        class ScopeVisitor(ast.NodeVisitor):
            def visit_FunctionDef(inner, node):
                if node is root:
                    result.append(node)
                    for child in node.body:
                        inner.visit(child)

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(inner, node):
                if node is root:
                    result.append(node)
                    for child in node.body:
                        inner.visit(child)

            def generic_visit(inner, node):
                result.append(node)
                super().generic_visit(node)

        visitor = ScopeVisitor()
        if isinstance(root, ast.Module):
            result.append(root)
            for statement in root.body:
                if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    visitor.visit(statement)
        else:
            visitor.visit(root)
        return result

    def _imported_dispatch_helper(self, path: str, name: str) -> str | None:
        if name in _NAMED_DISPATCH_HELPERS:
            return name
        imported = self.imports[path].get(name)
        if imported and imported[1] in _NAMED_DISPATCH_HELPERS:
            return imported[1]
        return None

    def _local_imported_dispatch_helpers(self, path: str, nodes: list[ast.AST]) -> dict[str, str]:
        """Resolve dispatch-helper imports declared inside a function scope."""
        result: dict[str, str] = {}
        for node in nodes:
            if not isinstance(node, ast.ImportFrom):
                continue
            module_path = self._imported_module_path(path, node)
            if module_path is None:
                continue
            for item in node.names:
                helper = self._imported_dispatch_helper(module_path, item.name)
                if helper is not None:
                    result[item.asname or item.name] = helper
        return result

    def _imported_module_path(self, path: str, node: ast.ImportFrom) -> str | None:
        """Resolve an ImportFrom to a scanned module path, honouring its relative level."""
        base = path.rsplit("/", 1)[0] if "/" in path else ""
        parts = base.split("/") if base else []
        for _ in range(max(0, node.level - 1)):
            if parts:
                parts.pop()
        if node.module:
            parts.extend(node.module.split("."))
        return self._source_module_path("/".join(filter(None, parts)))

    def _defines_dispatch_helper(self, module_path: str, name: str, depth: int = 0) -> bool:
        """True when the scanned module itself defines or re-imports that dispatch helper."""
        if name not in _NAMED_DISPATCH_HELPERS or depth > 4:
            return False
        if any(info["path"] == module_path and info["class"] is None and info["name"] == name
               for info in self.functions):
            return True
        imported = self.imports[module_path].get(name)
        if imported is not None and imported[1] == name:
            return self._defines_dispatch_helper(imported[0], name, depth + 1)
        return False

    def _import_binds_dispatch_helper(self, path: str, node: ast.AST,
                                      alias: ast.alias) -> bool:
        """True only when an import really binds a dispatch helper to this name (R42-7).

        ``import os as _call`` or an import from a module that never defines the helper
        replaces the helper name with an unrelated object and must fail closed.
        """
        if not isinstance(node, ast.ImportFrom):
            return False
        module_path = self._imported_module_path(path, node)
        return module_path is not None and self._defines_dispatch_helper(module_path, alias.name)

    def _helper_candidate_names(self, path: str) -> set[str]:
        """Helper names and known import aliases that resolve in this module's scopes."""
        names = set(_NAMED_DISPATCH_HELPERS)
        names.update(name for name in self.imports[path]
                     if self._imported_dispatch_helper(path, name) is not None)
        return names

    def _scope_parents(self, path: str) -> dict[int, ast.AST]:
        """Child-to-parent map for one parsed module, built once per module."""
        cached = self._scope_parent_cache.get(path)
        if cached is None:
            tree = self.trees[path]
            cached = {id(child): parent for parent in ast.walk(tree)
                      for child in ast.iter_child_nodes(parent)}
            self._scope_parent_cache[path] = cached
        return cached

    def _enclosing_function_scopes(self, path: str, function: dict[str, object]
                                   ) -> tuple[dict[str, object], ...]:
        """Function scopes whose bindings this scope captures, innermost scope first.

        Class bodies are stepped over because Python does not treat class-scope names
        as closure variables for the functions defined inside them (R42-7).
        """
        parents = self._scope_parents(path)
        chain: list[dict[str, object]] = []
        current = parents.get(id(function["node"]))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                info = self.function_for_node.get((path, id(current)))
                if info is not None:
                    chain.append(info)
            current = parents.get(id(current))
        return tuple(chain)

    def _globally_rebound_helper_names(self, path: str, candidates: set[str]) -> set[str]:
        """Names a function rebinds in module scope through a ``global`` declaration.

        ``global NAME`` followed by a binding for NAME replaces the module name for every
        scope in the module, exactly like a module-level assignment (R42-7).
        """
        rebound: set[str] = set()
        for info in self.functions:
            if info["path"] != path:
                continue
            declared: set[str] = set()
            bound: set[str] = set()
            for node in self._scope_nodes(path, info):
                if isinstance(node, ast.Global):
                    declared.update(node.names)
                else:
                    bound.update(_dispatch_statement_bound_names(node))
            bound.update(name for name, _statement in _dispatch_definition_bindings(info["node"]))
            rebound.update(declared & bound & candidates)
        return rebound

    def _module_helper_rebindings(self, path: str) -> set[str]:
        """Helper, known alias, or probe names rebound at module level by any binding form.

        A module-level function definition or a real import of a helper is legitimate; any
        other binding form replaces the global name for every scope in the module and for
        every module that imports it, so each such name must fail closed. A module-level
        ``class``, an ``async def``, an ``import`` of an unrelated object, and a ``del``
        all replace the name that way (R42-7).
        """
        cached = self._module_rebind_cache.get(path)
        if cached is not None:
            return cached
        candidates = self._helper_candidate_names(path) | {"_probe_snapshot"}
        rebound: set[str] = set()
        for node in self._scope_nodes(path, None):
            rebound.update(name for name in _dispatch_statement_bound_names(node)
                           if name in candidates)
        for name, statement in _dispatch_definition_bindings(self.trees[path]):
            if name in candidates and not isinstance(statement, ast.FunctionDef):
                rebound.add(name)
        for node in self._scope_nodes(path, None):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for alias in node.names:
                bound_name = (alias.asname or alias.name.split(".")[0]
                              if isinstance(node, ast.Import) else alias.name)
                if bound_name in candidates and not self._import_binds_dispatch_helper(path, node, alias):
                    rebound.add(bound_name)
        rebound.update(self._globally_rebound_helper_names(path, candidates))
        self._module_rebind_cache[path] = rebound
        return rebound

    @staticmethod
    def _nested_expression_scope_binds(parents: dict[int, ast.AST], node: ast.AST,
                                       name: str) -> bool:
        """True when an enclosing lambda parameter or comprehension target binds the name."""
        current = parents.get(id(node))
        while current is not None and not isinstance(
                current, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(current, ast.Lambda):
                arguments = current.args
                parameters = [*(arguments.posonlyargs or []), *(arguments.args or []),
                              *(arguments.kwonlyargs or [])]
                if arguments.vararg is not None:
                    parameters.append(arguments.vararg)
                if arguments.kwarg is not None:
                    parameters.append(arguments.kwarg)
                if any(parameter.arg == name for parameter in parameters):
                    return True
            elif isinstance(current, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                for generator in current.generators:
                    if any(bound.id == name for bound in ast.walk(generator.target)
                           if isinstance(bound, ast.Name)):
                        return True
            current = parents.get(id(current))
        return False

    def _dispatch_aliases(self, path: str, function: dict[str, object] | None
                          ) -> tuple[dict[str, frozenset[str]], set[str], set[str]]:
        scope_key = (path, id(function["node"]) if function else None)
        cached = self._dispatch_alias_cache.get(scope_key)
        if cached is not None:
            return cached
        nodes = self._scope_nodes(path, function)
        assigned: set[str] = set()
        assignments: list[tuple[ast.AST, str, ast.AST | None, str | None]] = []
        declared_global: set[str] = set()
        declared_nonlocal: set[str] = set()
        local_imports = self._local_imported_dispatch_helpers(path, nodes)

        def record(node: ast.AST, target: ast.AST, value_expr: ast.AST | None) -> None:
            for name, entry_expression in _dispatch_target_binding_entries(target, value_expr):
                assigned.add(name)
                assignments.append((node, name, entry_expression, None))

        for node in nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    record(node, target, node.value)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
                record(node, node.target, node.value)
            elif isinstance(node, ast.AugAssign):
                record(node, node.target, None)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                record(node, node.target, None)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        record(node, item.optional_vars, None)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    for name in _dispatch_pattern_bound_names(case.pattern):
                        assigned.add(name)
                        assignments.append((node, name, None, None))
            elif isinstance(node, ast.ExceptHandler) and node.name is not None:
                assigned.add(node.name)
                assignments.append((node, node.name, None, None))
            elif isinstance(node, ast.Import):
                for item in node.names:
                    name = item.asname or item.name.split(".")[0]
                    assigned.add(name)
                    assignments.append((node, name, None, None))
            elif isinstance(node, ast.ImportFrom):
                for item in node.names:
                    name = item.asname or item.name
                    assigned.add(name)
                    assignments.append((node, name, None, local_imports.get(name)))
            elif isinstance(node, ast.Delete):
                # Python treats ``del NAME`` as a binding in the enclosing scope, so the
                # name no longer refers to the module dispatch helper (R42-7).
                for name in _dispatch_statement_bound_names(node):
                    assigned.add(name)
                    assignments.append((node, name, None, None))
            elif isinstance(node, ast.Global):
                declared_global.update(node.names)
            elif isinstance(node, ast.Nonlocal):
                declared_nonlocal.update(node.names)

        if function is not None:
            # A def/async def/class statement inside a function body binds its name in
            # that function scope, exactly like an assignment (R42-7).
            assigned.update(name for name, _statement in _dispatch_definition_bindings(function["node"]))
        # A global or nonlocal statement redirects an existing binding instead of
        # introducing a local one, so it is not ordinary local shadowing (R42-7).
        global_rebound = declared_global & set(assigned)
        assigned.difference_update(declared_global | declared_nonlocal)

        aliases = {helper: frozenset({helper}) for helper in _NAMED_DISPATCH_HELPERS}
        aliases.update({name: frozenset({helper}) for name in self.imports[path]
                        if (helper := self._imported_dispatch_helper(path, name)) is not None})
        unknown: set[str] = set()
        captured_scopes = (self._enclosing_function_scopes(path, function)
                           if function is not None else ())
        # A nested function captures the enclosing function's parameters, locals, and any
        # helper alias established there, so those names stay meaningful in this scope.
        for scope in reversed(captured_scopes):
            captured_aliases, captured_unknown, _captured_shadowed = self._dispatch_aliases(path, scope)
            aliases.update(captured_aliases)
            unknown.update(name for name in captured_unknown if name in aliases)
        if function is not None:
            for parameter_name in self._bound_parameter_names(function):
                aliases.pop(parameter_name, None)
                unknown.discard(parameter_name)
        for name in assigned | declared_nonlocal | global_rebound:
            aliases.pop(name, None)

        def rhs_helpers(expression: ast.AST | None) -> tuple[set[str], bool]:
            if isinstance(expression, ast.Name):
                return set(aliases.get(expression.id, ())), expression.id in unknown
            if isinstance(expression, ast.IfExp):
                body, body_unknown = rhs_helpers(expression.body)
                other, other_unknown = rhs_helpers(expression.orelse)
                return body | other, body_unknown or other_unknown or not body or not other
            if isinstance(expression, ast.Attribute) and expression.attr in _NAMED_DISPATCH_HELPERS:
                # A bound method alias has a different call signature; record
                # the helper but leave its invocation unresolved below.
                return {expression.attr}, True
            return set(), False

        for _node, target, expression, imported_helper in assignments:
            if imported_helper is not None:
                aliases[target] = frozenset(set(aliases.get(target, ())) | {imported_helper})
        for _ in range(len(assignments) + 1):
            changed = False
            for _node, target, expression, imported_helper in assignments:
                if imported_helper is not None:
                    continue
                helpers, uncertain = rhs_helpers(expression)
                if helpers:
                    combined = set(aliases.get(target, ())) | helpers
                    if aliases.get(target) != frozenset(combined):
                        aliases[target] = frozenset(combined)
                        changed = True
                    if uncertain and target not in unknown:
                        unknown.add(target)
                        changed = True
                elif target in aliases and target not in unknown:
                    unknown.add(target)
                    changed = True
            if not changed:
                break
        # A dispatch helper or known import alias that no longer maps to a helper in this
        # scope was shadowed by a parameter or local binding; keep it visible (R42-7).
        candidate_helpers = set(_NAMED_DISPATCH_HELPERS)
        candidate_helpers.update(name for name in self.imports[path]
                                 if self._imported_dispatch_helper(path, name) is not None)
        candidate_helpers.update(target for _node, target, _expression, imported_helper in assignments
                                 if imported_helper is not None)
        bound = set(assigned)
        if function is not None:
            bound.update(self._bound_parameter_names(function))
        rebound = self._module_helper_rebindings(path)
        foreign_rebound: set[str] = set()
        for name, (imported_path, imported_name) in self.imports[path].items():
            if (imported_name in _NAMED_DISPATCH_HELPERS
                    and imported_name in self._module_helper_rebindings(imported_path)):
                foreign_rebound.add(name)
        for name in rebound | foreign_rebound:
            aliases.pop(name, None)
        shadowed = {name for name in candidate_helpers if name not in aliases}
        shadowed.update(name for name in bound | rebound | foreign_rebound
                        if name == "_probe_snapshot" and name not in aliases)
        # A closure reads the enclosing function's binding, so a helper name shadowed there
        # stays shadowed here unless this scope imports the helper again itself (R42-7).
        reestablished = {target for _node, target, _expression, imported_helper in assignments
                         if imported_helper is not None}
        for scope in captured_scopes:
            _scope_aliases, _scope_unknown, scope_shadowed = self._dispatch_aliases(path, scope)
            for name in scope_shadowed:
                if name in reestablished or name in declared_global:
                    continue
                shadowed.add(name)
                aliases.pop(name, None)
                unknown.discard(name)
        result = aliases, unknown, shadowed
        self._dispatch_alias_cache[scope_key] = result
        return result

    def _dispatch_callee(self, path: str, function: dict[str, object] | None,
                         callee: ast.AST) -> tuple[frozenset[str], bool] | None:
        if isinstance(callee, ast.Attribute) and callee.attr in _NAMED_DISPATCH_HELPERS:
            return frozenset({callee.attr}), False
        if not isinstance(callee, ast.Name):
            return None
        aliases, unknown, shadowed = self._dispatch_aliases(path, function)
        if callee.id in shadowed:
            return None
        helpers = aliases.get(callee.id)
        if helpers:
            return helpers, callee.id in unknown
        return None

    def _dispatch_alias_escapes(self, path: str, tree: ast.AST) -> list[dict[str, object]]:
        parents = {id(child): parent for parent in ast.walk(tree)
                   for child in ast.iter_child_nodes(parent)}
        scopes = [None] + [function for function in self.functions if function["path"] == path]
        escapes: list[dict[str, object]] = []
        seen: set[tuple[int, str]] = set()
        for function in scopes:
            for node in self._scope_nodes(path, function):
                if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
                    continue
                kind = self._dispatch_callee(path, function, node)
                if kind is None:
                    continue
                parent = parents.get(id(node))
                if isinstance(parent, ast.Call) and parent.func is node:
                    continue
                if isinstance(parent, ast.Assign) and parent.value is node and all(
                    isinstance(target, ast.Name)
                    and self._dispatch_callee(path, function, target) is not None
                    for target in parent.targets
                ):
                    continue
                if isinstance(parent, (ast.AnnAssign, ast.NamedExpr)) and parent.value is node:
                    if isinstance(parent.target, ast.Name) and self._dispatch_callee(
                            path, function, parent.target) is not None:
                        continue
                marker = (id(node), node.id)
                if marker in seen:
                    continue
                seen.add(marker)
                escapes.append({
                    "path": path, "line": node.lineno, "helper": "dispatch_helper_escape",
                    "expression": node.id, "value": _BINDING_UNKNOWN,
                    "function": function, "literal": False,
                    "classification": "helper_escape", "inventory_kind": "escape",
                    "unresolved_reason": "dispatch helper reference escapes a statically recognized direct call",
                })
        return escapes

    @staticmethod
    def _binding_is_stable_to_call(function_node: ast.AST, names: set[str],
                                   initial_bindings: set[int], dispatch_call: ast.Call,
                                   *, safe_copy_call_args: frozenset[str] = frozenset(),
                                   start_after: ast.AST | None = None) -> bool:
        """Reject rebinding, mutation, aliases, or mutation-capable calls before dispatch."""
        dispatch_position = (dispatch_call.lineno, dispatch_call.col_offset)
        guard_end = ((getattr(start_after, "end_lineno", getattr(start_after, "lineno", 0)),
                      getattr(start_after, "end_col_offset", getattr(start_after, "col_offset", 0)))
                     if start_after is not None else None)
        if any(isinstance(node, (ast.Global, ast.Nonlocal)) and names.intersection(node.names)
               for node in ast.walk(function_node)):
            return False

        def root_name(node: ast.AST) -> str | None:
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            return node.id if isinstance(node, ast.Name) else None

        def references_guarded_name(node: ast.AST) -> bool:
            return any(isinstance(child, ast.Name) and child.id in names
                       for child in ast.walk(node))

        def guarded_references_are_safe(node: ast.AST) -> bool:
            parents = {id(child): parent for parent in ast.walk(node)
                       for child in ast.iter_child_nodes(parent)}
            roots = []
            for child in ast.walk(node):
                if root_name(child) not in names:
                    continue
                parent = parents.get(id(child))
                if parent is not None and root_name(parent) in names:
                    continue
                roots.append(ast.unparse(child))
            return all(reference in safe_copy_call_args for reference in roots)

        def binds_guarded_name(target: ast.AST) -> bool:
            return _dispatch_target_binds_guarded(target, names)

        def captures_guarded_name(pattern: ast.pattern) -> bool:
            return _dispatch_pattern_binds_guarded(pattern, names)

        for node in ast.walk(function_node):
            node_position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
            if guard_end is not None and node_position <= guard_end:
                continue
            if node_position >= dispatch_position:
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign, ast.Delete)):
                if id(node) in initial_bindings:
                    continue
                targets = (node.targets if isinstance(node, ast.Assign) else
                           node.targets if isinstance(node, ast.Delete) else [node.target])
                for target in targets:
                    if binds_guarded_name(target):
                        return False
                value = getattr(node, "value", None)
                contains_dispatch = (value is not None and any(
                    child is dispatch_call for child in ast.walk(value)
                ))
                if value is not None and not contains_dispatch:
                    if (references_guarded_name(value)
                            and not guarded_references_are_safe(value)):
                        return False
            elif isinstance(node, (ast.For, ast.AsyncFor)) and binds_guarded_name(node.target):
                return False
            elif isinstance(node, (ast.With, ast.AsyncWith)) and any(
                    item.optional_vars is not None and binds_guarded_name(item.optional_vars)
                    for item in node.items):
                return False
            elif isinstance(node, ast.Match) and any(
                    captures_guarded_name(case.pattern) for case in node.cases):
                return False
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                imported_names = {
                    alias.asname or (alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name)
                    for alias in node.names
                }
                if imported_names & names:
                    return False
            elif isinstance(node, ast.ExceptHandler) and node.name in names:
                return False
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node is not function_node and node.name in names:
                    return False
            elif isinstance(node, ast.Call) and node is not dispatch_call:
                if isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval"}:
                    return False
                if root_name(node.func) in names:
                    return False
                for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                    if (not references_guarded_name(argument)
                            or guarded_references_are_safe(argument)):
                        continue
                    return False
        return True

    def _resolve(self, node: ast.AST | None, path: str, function: dict[str, object] | None,
                 environment: dict[str, object]):
        return self._eval(node, path, function, environment, set())

    def scan(self):
        found: dict[str, set[str]] = {}
        unresolved: list[dict[str, object]] = []
        all_sites: list[dict[str, object]] = []
        for path, tree in self.trees.items():
            call_classes, method_positions = _bound_call_context(tree)
            shadowed_sites: list[dict[str, object]] = []
            parents = {id(child): parent for parent in ast.walk(tree)
                       for child in ast.iter_child_nodes(parent)}
            candidate_names = self._helper_candidate_names(path) | {"_probe_snapshot"}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                receiver = None
                function = self.function_for_call.get((path, id(node)))
                callee = self._dispatch_callee(path, function, node.func)
                if (isinstance(node.func, ast.Name)
                        and (callee is not None or node.func.id in candidate_names)
                        and self._nested_expression_scope_binds(parents, node, node.func.id)):
                    # R42-7: a lambda parameter or comprehension target shadows the helper
                    # or alias name inside the call's own expression scope.
                    shadowed_sites.append({
                        "path": path, "line": node.lineno, "helper": node.func.id,
                        "expression": ast.unparse(node), "receiver": None, "function": function,
                        "literal": False, "value": _BINDING_UNKNOWN, "resolved_helpers": [],
                        "classification": "shadowed_dispatch_helper",
                        "unresolved_reason": ("dispatch helper or known alias name is shadowed by "
                                              "a lambda parameter or comprehension target of an "
                                              "enclosing expression scope"),
                    })
                    continue
                if isinstance(node.func, ast.Name) and callee is not None:
                    position, keyword_names = 1, ("method", "name", "operation")
                    receiver = node.args[0] if node.args else None
                elif isinstance(node.func, ast.Attribute) and callee is not None:
                    position, parameter = _bound_call_method_position(node, call_classes, method_positions)
                    keyword_names = (parameter, "method", "name", "operation")
                    receiver = node.func.value
                elif isinstance(node.func, ast.Name) and node.func.id == "_probe_snapshot":
                    if len(node.args) > 1:
                        for item in ast.walk(node.args[1]):
                            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                                found.setdefault(item.value, set()).add(f"{path}:{node.lineno}")
                    continue
                elif (isinstance(node.func, ast.Name)
                      and node.func.id in self._dispatch_aliases(path, function)[2]):
                    # R42-7: a parameter or local binding shadowed a dispatch helper or known
                    # alias; record the call as unresolved instead of dropping it silently.
                    shadowed_sites.append({
                        "path": path, "line": node.lineno, "helper": node.func.id,
                        "expression": ast.unparse(node), "receiver": None, "function": function,
                        "literal": False, "value": _BINDING_UNKNOWN, "resolved_helpers": [],
                        "classification": "shadowed_dispatch_helper",
                        "unresolved_reason": ("dispatch helper or known alias name is shadowed by "
                                              "a parameter or local binding; the call target is "
                                              "not the proven dispatch helper"),
                    })
                    continue
                else:
                    continue
                method_node = (node.args[position] if len(node.args) > position else
                               next((item.value for item in node.keywords
                                     if item.arg in keyword_names), None))
                location = f"{path}:{node.lineno}"
                literal = isinstance(method_node, ast.Constant) and type(method_node.value) is str
                site = {"path": path, "line": node.lineno, "helper": (
                    node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                ), "expression": ast.unparse(method_node) if method_node is not None else "<missing>",
                    "value": _BINDING_UNKNOWN, "receiver": receiver, "function": function,
                    "literal": literal,
                    "resolved_helpers": sorted(callee[0]) if callee else [],
                    "alias_uncertain": callee[1] if callee else False}
                local_reason = self._local_helper_exemption(site)
                if local_reason:
                    self.local_exemptions[location] = local_reason
                    site["classification"] = "local_helper"
                    all_sites.append(site)
                    continue
                if site["alias_uncertain"]:
                    site["classification"] = "uncertain_dispatch_alias"
                    site["unresolved_reason"] = "dispatch alias has a non-helper, bound, or unresolved reaching assignment"
                    all_sites.append(site)
                    unresolved.append(site)
                    continue
                if not literal:
                    open_reason = self._open_proxy_sink(site)
                    if open_reason:
                        self.open_proxy_sinks[location] = open_reason
                        site["classification"] = "conditional_worker_gate"
                        all_sites.append(site)
                        continue
                    guarded_values = self._closed_runtime_guard(site, node, method_node)
                    if guarded_values is not None:
                        site["value"] = guarded_values
                        site["classification"] = "closed_runtime_guard"
                value = site["value"]
                if not literal and site.get("classification") != "closed_runtime_guard":
                    needed = self._parameter_dependencies(function, method_node) if function else set()
                    environment = (self._function_environment(function, needed_parameters=needed)
                                   if function else {})
                    value = self._resolve(method_node, path, function, environment)
                    site["value"] = value
                elif literal:
                    value = _FiniteStrings({method_node.value})
                    site["value"] = value
                if value is _BINDING_UNKNOWN or value is _BINDING_EMPTY:
                    all_sites.append(site)
                    unresolved.append(site)
                    continue
                if not isinstance(value, _FiniteStrings) or not all(type(item) is str for item in value):
                    all_sites.append(site)
                    unresolved.append(site)
                    continue
                site["value"] = value
                private_helper_reason = self._private_worker_helper_exemption(site)
                if private_helper_reason is not None and value <= _PRIVATE_WORKER_HELPERS:
                    site["classification"] = "private_worker_helper"
                    site["exemption_reason"] = private_helper_reason
                    all_sites.append(site)
                    continue
                all_sites.append(site)
                for name in value:
                    found.setdefault(name, set()).add(location)
            alias_escapes = self._dispatch_alias_escapes(path, tree)
            all_sites.extend(alias_escapes)
            unresolved.extend(alias_escapes)
            # Emit shadowed-helper records after the tree walk so they follow the
            # call sites they shadow in source order.
            all_sites.extend(shadowed_sites)
            unresolved.extend(shadowed_sites)
        return found, unresolved, all_sites, self.open_proxy_sinks


def _scan_dispatched_engine_sources(sources: dict[str, str]):
    scanner = _DispatchBindingScanner(sources)
    found, unresolved, sites, open_proxy_sinks = scanner.scan()
    return found, unresolved, sites, scanner.local_exemptions, open_proxy_sinks


def _dispatched_engine_methods_from_sources(sources: dict[str, str]) -> dict[str, set[str]]:
    """Return every statically resolved method; unknown dynamic sites fail closed."""
    found, unresolved, sites, local_exemptions, open_proxy_sinks = _scan_dispatched_engine_sources(sources)
    if "_desktop_service.py" in sources:
        assert local_exemptions == {
            "_desktop_service.py:1536":
                "DesktopCoordinator forwards a managed queue operation, not a Java Worker method",
        }, f"local helper exemptions changed: {local_exemptions}"
        assert open_proxy_sinks == {
            "_java_worker.py:3580":
                "RemoteJava forwards method through PersistentJavaWorker.submit('call'); Worker METHODS gates that route",
        }, f"open proxy sink inventory changed: {open_proxy_sinks}"
        dynamic_sites = [site for site in sites
                         if not site["literal"] and site.get("inventory_kind") != "escape"]
        expected_sites = sorted((path, line) for path, lines in _EXPECTED_DYNAMIC_DISPATCH_LINES.items()
                                for line in lines)
        actual_sites = sorted((site["path"], site["line"]) for site in dynamic_sites)
        assert actual_sites == expected_sites, (
            f"dynamic dispatch inventory changed: expected {expected_sites}, found {actual_sites}"
        )
        assert len(dynamic_sites) == 72 and len(set(actual_sites)) == 72
        private_helper_sites = {
            f"{site['path']}:{site['line']}": sorted(site["value"])
            for site in sites if site.get("classification") == "private_worker_helper"
        }
        assert private_helper_sites == {"_g3_results.py:13771": ["entity_identity"]}, (
            f"private Worker helper exemptions changed: {private_helper_sites}"
        )
        for name, expected in KNOWN_NON_ENGINE_CALL_SITES.items():
            assert found.get(name, set()) == expected, (
                f"non-engine method {name!r} gained or lost a call site: {found.get(name, set())}"
            )
        for name, expected in KNOWN_NON_API_PROBE_SITES.items():
            assert found.get(name, set()) == expected, (
                f"known non-API probe {name!r} gained or lost a call site: {found.get(name, set())}"
            )
        for name, expected in WITHHELD_PENDING_TABLE_REPAIR_SITES.items():
            assert found.get(name, set()) == expected, (
                f"withheld probe {name!r} gained or lost a call site: {found.get(name, set())}"
            )
        for name, expected in KNOWN_UNIMPLEMENTED_WORKER_PROBES.items():
            assert found.get(name, set()) == expected, (
                f"unimplemented Worker probe {name!r} gained or lost a call site"
            )
        for inventory in (EXACT_LOCAL_ACCESSOR_PROBE_SITES, EXACT_LOCAL_ONLY_OPERATION_SITES):
            for name, expected in inventory.items():
                assert found.get(name, set()) == expected, (
                    f"local-only accessor/probe/operation {name!r} gained or lost a call site"
                )
        worker_methods = _allowlist_block("METHODS")
        outside_worker_methods: dict[str, set[str]] = {}
        for site in dynamic_sites:
            if site.get("classification") in {
                "local_helper", "conditional_worker_gate", "private_worker_helper",
            } or not isinstance(site["value"], _FiniteStrings):
                continue
            for name in site["value"] - worker_methods:
                outside_worker_methods.setdefault(name, set()).add(f"{site['path']}:{site['line']}")
        unresolved_summary = [
            f"{site['path']}:{site['line']} {site['helper']}({site['expression']})"
            + (f" [{site['unresolved_reason']}]" if site.get("unresolved_reason") else "")
            for site in unresolved
        ]
        reviewed_outside = {**EXACT_LOCAL_ACCESSOR_PROBE_SITES, **EXACT_LOCAL_ONLY_OPERATION_SITES}
        assert not unresolved and outside_worker_methods == reviewed_outside, (
            "dynamic dispatch is not fully fail-closed; unresolved sites="
            f"{unresolved_summary}; names outside Worker METHODS="
            f"{ {name: sorted(locations) for name, locations in outside_worker_methods.items()} }"
        )
    else:
        assert not unresolved, "unresolved dynamic Worker dispatch sites: " + repr([
            f"{site['path']}:{site['line']} {site['helper']}({site['expression']})"
            for site in unresolved
        ])
    shadowed_site_count = sum(1 for site in sites
                              if site.get("classification") == "shadowed_dispatch_helper")
    shadowed_unresolved_count = sum(1 for site in unresolved
                                    if site.get("classification") == "shadowed_dispatch_helper")
    assert shadowed_site_count == shadowed_unresolved_count, (
        "each shadowed dispatch helper call must keep one unresolved record"
    )
    return found


def _dispatched_engine_methods() -> dict[str, set[str]]:
    """Scan every Python source under comsol_mcp, including nested packages."""
    return _dispatched_engine_methods_from_sources(_protected_excluded_package_sources())


def _protected_excluded_package_sources() -> dict[str, str]:
    """Read every eligible package source, keeping the protected-path exclusion."""
    package = Path(java_worker.__file__).resolve().parent
    sources = {
        path.relative_to(package).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(package.rglob("*.py"))
        if not any(part == "UNKNOWN_FROZEN" or any(
            pattern in part.lower() for pattern in ("licenseinfo", ".lic", ".key", ".p12", ".pfx", "credential")
        ) for part in path.relative_to(package).parts)
    }
    assert "_w21_state_transfer.py" in sources
    assert {"lan.py", "_lan_host.py", "_lan_legacy.py", "_lan_transfer.py", "_lan_unsaved.py"} <= sources.keys()
    assert len(sources) == 222, (
        f"expected all 222 eligible comsol_mcp Python files, found {len(sources)}"
    )
    return sources


def test_dispatched_engine_method_scan_exempts_only_known_worker_helpers():
    source = "\n".join((
        '_call(original._worker, "entity_identity", left, right)',
        '_call(original._worker, "release_handles", handles)',
        '_call(original._worker, "remove_if_same_entity", original, current)',
        '_call(original._worker, "notAWorkerHelper", value)',
        '_call(original, "notAJavaMethod", value)',
        '_call(worker, "entity_identity", left, right)',
        '_call(original, "release_handles", handles)',
        '_call(original, "remove_if_same_entity", original, current)',
        'original._worker._call("entity_identity", left, right)',
        'original._worker._call("release_handles", handles)',
        'original._worker._call("remove_if_same_entity", original, current)',
        'ordinary._call("entity_identity", left, right)',
        '(node if enabled else fallback)._call("notAWorkerHelperBound")',
    ))
    methods = _dispatched_engine_methods_from_sources({"synthetic.py": source})
    assert methods == {
        "entity_identity": {"synthetic.py:1", "synthetic.py:6", "synthetic.py:9", "synthetic.py:12"},
        "release_handles": {"synthetic.py:2", "synthetic.py:7", "synthetic.py:10"},
        "remove_if_same_entity": {"synthetic.py:3", "synthetic.py:8", "synthetic.py:11"},
        "notAWorkerHelper": {"synthetic.py:4"},
        "notAJavaMethod": {"synthetic.py:5"},
        "notAWorkerHelperBound": {"synthetic.py:13"},
    }


@pytest.mark.parametrize(("source", "name"), [
    (
        '_call(\n'
        '    receiver,\n'
        '    "r39_scanner_negative_multiline",\n'
        ')',
        "r39_scanner_negative_multiline",
    ),
    (
        "_engine_call(receiver, 'r39_scanner_negative_single_quote')",
        "r39_scanner_negative_single_quote",
    ),
    (
        'call_probe(receiver if enabled else fallback, '
        '"r39_scanner_negative_conditional_receiver")',
        "r39_scanner_negative_conditional_receiver",
    ),
    (
        "_engine_call(receiver, method='r39_scanner_negative_keyword_method')",
        "r39_scanner_negative_keyword_method",
    ),
])
def test_dispatched_engine_method_scanner_detects_literal_call_forms(source, name):
    methods = _dispatched_engine_methods_from_sources({"synthetic.py": source})
    assert methods == {name: {"synthetic.py:1"}}


@pytest.mark.parametrize(("source", "name"), [
    (
        "receiver._call('r39_scanner_negative_bound_call')",
        "r39_scanner_negative_bound_call",
    ),
    (
        '(receiver if enabled else fallback)._call(\n'
        '    "r39_scanner_negative_bound_conditional_receiver",\n'
        ')',
        "r39_scanner_negative_bound_conditional_receiver",
    ),
    (
        "receiver._engine_call('r39_scanner_negative_bound_engine_call')",
        "r39_scanner_negative_bound_engine_call",
    ),
    (
        "receiver.call_probe('r39_scanner_negative_bound_call_probe')",
        "r39_scanner_negative_bound_call_probe",
    ),
])
def test_dispatched_engine_method_scanner_detects_all_bound_attribute_helpers(source, name):
    methods = _dispatched_engine_methods_from_sources({"synthetic.py": source})
    assert methods == {name: {"synthetic.py:1"}}


def test_dispatched_engine_method_scanner_uses_bound_helper_signature():
    source = "\n".join((
        "class Wrapper:",
        "    def _call(self, receiver, method):",
        "        return getattr(receiver, method)",
        "    def run(self, receiver):",
        "        return self._call(receiver, 'r39_scanner_negative_bound_signature')",
    ))
    methods = _dispatched_engine_methods_from_sources({"synthetic.py": source})
    assert methods == {"r39_scanner_negative_bound_signature": {"synthetic.py:5"}}


def test_dispatched_engine_method_scanner_ignores_dynamic_bound_operation_name():
    source = "receiver._engine_call(operation, arguments)"
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources({"synthetic.py": source})
    assert [(site["line"], site["expression"]) for site in unresolved] == [(1, "operation")]


def _assert_worker_method_subset(names: set[str], worker_methods: set[str]) -> None:
    missing = names - worker_methods
    assert not missing, f"dispatch names are absent from Worker METHODS: {sorted(missing)}"


@pytest.mark.parametrize(("source", "expected"), [
    (
        'def run(node):\n'
        '    method = "r39_scanner_negative_dynamic_variable"\n'
        '    _call(node, method)\n',
        {"r39_scanner_negative_dynamic_variable"},
    ),
    (
        'def run(node, enabled):\n'
        '    method = "tag" if enabled else "r39_scanner_negative_dynamic_ternary"\n'
        '    _call(node, method)\n',
        {"tag", "r39_scanner_negative_dynamic_ternary"},
    ),
    (
        'def forward(node, method):\n'
        '    _call(node, method)\n'
        'def run(node):\n'
        '    forward(node, "r39_scanner_negative_dynamic_wrapper")\n',
        {"r39_scanner_negative_dynamic_wrapper"},
    ),
])
def test_dispatched_engine_method_scanner_resolves_unallowlisted_dynamic_sources(source, expected):
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources({"synthetic.py": source})
    assert not unresolved
    names = set(found)
    assert names == expected
    with pytest.raises(AssertionError, match="absent from Worker METHODS"):
        _assert_worker_method_subset(names, _allowlist_block("METHODS"))


def test_dispatched_engine_method_scanner_tracks_helper_aliases_and_escapes():
    source = (
        "def run(node, method):\n"
        "    dispatch = _call\n"
        "    dispatch(node, method)\n"
    )
    _found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1
    assert unresolved[0]["line"] == 3
    assert unresolved[0]["expression"] == "method"
    assert sites[0]["resolved_helpers"] == ["_call"]

    imported = {
        "_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
        "synthetic.py": (
            "from ._g2_engine import _call as native_call\n"
            "def run(node, method):\n"
            "    native_call(node, method)\n"
        ),
    }
    _found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(imported)
    assert len(unresolved) == 1
    assert unresolved[0]["path"] == "synthetic.py" and unresolved[0]["line"] == 3
    assert sites[0]["resolved_helpers"] == ["_call"]

    local_import = {
        "_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
        "synthetic.py": (
            "def run(node, method):\n"
            "    from ._g2_engine import _call as native_call\n"
            "    native_call(node, method)\n"
        ),
    }
    _found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(local_import)
    assert len(unresolved) == 1
    assert unresolved[0]["path"] == "synthetic.py" and unresolved[0]["line"] == 3
    assert sites[0]["resolved_helpers"] == ["_call"]

    finite_alias = {
        "synthetic.py": (
            "def run(node):\n"
            "    dispatch = _call\n"
            "    dispatch(node, 'r39_scanner_negative_dynamic_alias')\n"
        )
    }
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(finite_alias)
    assert not unresolved
    assert found == {"r39_scanner_negative_dynamic_alias": {"synthetic.py:3"}}
    assert sites[0]["resolved_helpers"] == ["_call"]

    bound_alias = {
        "synthetic.py": (
            "def run(node, method):\n"
            "    dispatch = node._call\n"
            "    dispatch(method, 'mispositioned')\n"
        )
    }
    _found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(bound_alias)
    assert len(unresolved) == 1
    assert unresolved[0]["classification"] == "uncertain_dispatch_alias"
    assert unresolved[0]["line"] == 3

    escaping = {"synthetic.py": "def publish(registry):\n    registry.append(_call)\n"}
    _found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(escaping)
    assert len(unresolved) == 1
    assert unresolved[0]["classification"] == "helper_escape"
    assert unresolved[0]["line"] == 2
    assert sites[0]["inventory_kind"] == "escape"

    rebound = {
        "synthetic.py": (
            "def run(node, method, other):\n"
            "    dispatch = _call\n"
            "    dispatch = other\n"
            "    dispatch(node, method)\n"
        )
    }
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(rebound)
    assert unresolved and unresolved[0]["classification"] == "uncertain_dispatch_alias"


@pytest.mark.parametrize("source", [
    (
        "def passthrough(node, method):\n"
        "    return _call(node, method)\n"
    ),
    (
        "def passthrough(node, receiver, method):\n"
        "    return _call(node, getattr(receiver, method))\n"
    ),
])
def test_dispatched_engine_method_scanner_fails_closed_on_open_passthrough_and_getattr(source):
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources({"synthetic.py": source})
    assert unresolved, "an open passthrough/getattr path must not disappear from the inventory"
    assert all(site["path"] == "synthetic.py" for site in unresolved)


@pytest.mark.parametrize("source", [
    (
        'def run(node, suffix):\n'
        '    method = "getArea"\n'
        '    method += suffix\n'
        '    _call(node, method)\n'
    ),
    (
        'def run(node, suffix, repeat):\n'
        '    method = "getArea"\n'
        '    while repeat:\n'
        '        method = suffix\n'
        '    _call(node, method)\n'
    ),
    (
        'def run(node, supplied):\n'
        '    methods = ["getArea"]\n'
        '    alias = methods\n'
        '    alias += [supplied]\n'
        '    for method in methods:\n'
        '        _call(node, method)\n'
    ),
])
def test_dispatched_engine_method_scanner_does_not_keep_pre_rebinding_finite_value(source):
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources({"synthetic.py": source})
    assert len(unresolved) == 1
    assert unresolved[0]["expression"] == "method"


def test_dispatched_engine_method_scanner_invalidates_mutated_dict_aliases():
    source = (
        "def run(node, supplied):\n"
        "    methods = {'method': 'getArea'}\n"
        "    alias = methods\n"
        "    alias['method'] = supplied\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize("mutation", [
    pytest.param("if alias.update(**payload) is None:\n    pass", id="if-test"),
    pytest.param("while alias.update(**payload) is None:\n    break", id="while-test"),
    pytest.param("assert alias.update(**payload) is None", id="assert-test"),
    pytest.param("for _ in (alias.update(**payload),):\n    pass", id="for-iter"),
    pytest.param("updated = alias.update(**payload) if True else None", id="conditional-expression"),
    pytest.param("updated = {'result': alias.update(**payload)}", id="nested-container-expression"),
    pytest.param(
        "nested = {'methods': methods}\n"
        "if nested['methods'].update(**payload) is None:\n"
        "    pass",
        id="nested-container-alias-condition",
    ),
])
def test_dispatched_engine_method_scanner_fails_closed_on_mutating_expressions(mutation):
    source = "\n".join((
        "def run(node, payload):",
        "    methods = {'method': 'getArea'}",
        "    alias = methods",
        *(f"    {line}" for line in mutation.splitlines()),
        "    method = methods['method']",
        "    _call(node, method)",
        "",
    ))
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found

    dispatched = []
    namespace = {"_call": lambda receiver, method: dispatched.append((receiver, method))}
    exec(compile(source, "synthetic.py", "exec"), namespace)
    receiver = object()
    namespace["run"](receiver, {"method": "r39_runtime_payload_method"})
    assert dispatched == [(receiver, "r39_runtime_payload_method")]


@pytest.mark.parametrize("update", [
    "alias.update({'method': supplied})",
    "alias.update(supplied_mapping)",
    "alias.update(**supplied_mapping)",
])
def test_dispatched_engine_method_scanner_invalidates_dict_update_aliases(update):
    source = (
        "def run(node, supplied, supplied_mapping):\n"
        "    methods = {'method': 'getArea'}\n"
        "    alias = methods\n"
        f"    {update}\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found


def test_dispatched_engine_method_scanner_keeps_known_keyword_update_finite():
    source = (
        "def run(node):\n"
        "    methods = {'method': 'getArea'}\n"
        "    alias = methods\n"
        "    alias.update(method='getArea')\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getArea": {"synthetic.py:6"}}


@pytest.mark.parametrize("mutation_lines", [
    ("alias['outer']['method'] = supplied",),
    ("nested = methods['outer']", "nested['method'] = supplied"),
])
def test_dispatched_engine_method_scanner_invalidates_nested_dict_mutation_aliases(mutation_lines):
    source = "\n".join((
        "def run(node, supplied):",
        "    methods = {'outer': {'method': 'getArea'}}",
        "    alias = methods",
        *(f"    {line}" for line in mutation_lines),
        "    method = methods['outer']['method']",
        "    _call(node, method)",
        "",
    ))
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize(("setup", "mutation", "method_expression"), [
    pytest.param(
        "methods = {'outer': {'method': 'getArea'}}",
        "for alias in methods.values():\n    alias['method'] = supplied",
        "methods['outer']['method']",
        id="dict-values",
    ),
    pytest.param(
        "methods = {'outer': {'method': 'getArea'}}",
        "for _key, alias in methods.items():\n    alias['method'] = supplied",
        "methods['outer']['method']",
        id="dict-items",
    ),
    pytest.param(
        "methods = {'outer': {'method': 'getArea'}}",
        "copied = methods.copy()\ncopied['outer']['method'] = supplied",
        "methods['outer']['method']",
        id="shallow-copy-nested-subscript",
    ),
    pytest.param(
        "methods = {'outer': {'method': 'getArea'}}",
        "copied = methods.copy()\nfor alias in copied.values():\n    alias['method'] = supplied",
        "methods['outer']['method']",
        id="shallow-copy-values",
    ),
    pytest.param(
        "methods = [{'outer': {'method': 'getArea'}}]",
        "for group in methods:\n    alias = group['outer']\n    alias['method'] = supplied",
        "methods[0]['outer']['method']",
        id="nested-dict-in-list",
    ),
    pytest.param(
        "methods = ({'outer': {'method': 'getArea'}},)",
        "for group in methods:\n    alias = group['outer']\n    alias['method'] = supplied",
        "methods[0]['outer']['method']",
        id="nested-dict-in-tuple",
    ),
    pytest.param(
        "methods = ([{'outer': {'method': 'getArea'}}],)",
        "for group in methods:\n    for item in group:\n        alias = item['outer']\n        alias['method'] = supplied",
        "methods[0][0]['outer']['method']",
        id="nested-list-tuple-iteration",
    ),
])
def test_dispatched_engine_method_scanner_fails_closed_on_nested_mutable_aliases(
        setup, mutation, method_expression):
    source = "\n".join((
        "def run(node, supplied):",
        f"    {setup}",
        *(f"    {line}" for line in mutation.splitlines()),
        f"    method = {method_expression}",
        "    _call(node, method)",
        "",
    ))
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found

    dispatched = []
    namespace = {"_call": lambda receiver, method: dispatched.append((receiver, method))}
    exec(compile(source, "synthetic.py", "exec"), namespace)
    receiver = object()
    runtime_method = "r39_runtime_mutable_alias_method"
    namespace["run"](receiver, runtime_method)
    assert dispatched == [(receiver, runtime_method)]


def test_dispatched_engine_method_scanner_keeps_read_only_shallow_copy_finite():
    source = (
        "def run(node):\n"
        "    methods = {'outer': {'method': 'getArea'}}\n"
        "    copied = methods.copy()\n"
        "    method = copied['outer']['method']\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getArea": {"synthetic.py:5"}}


@pytest.mark.parametrize(("source", "id"), [
    pytest.param(
        "methods = {'method': 'getArea'}\n"
        "def poison(supplied):\n"
        "    methods['method'] = supplied\n"
        "def run(node, supplied):\n"
        "    poison(supplied)\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n",
        "global-item-write",
    ),
    pytest.param(
        "methods = {'method': 'getArea'}\n"
        "replacement = 'r39_runtime_global_payload'\n"
        "def poison():\n"
        "    methods['method'] = replacement\n"
        "def run(node):\n"
        "    poison()\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n",
        "global-noarg-write",
    ),
    pytest.param(
        "methods = {'method': 'getArea'}\n"
        "def poison(supplied):\n"
        "    alias = methods\n"
        "    alias['method'] = supplied\n"
        "def run(node, supplied):\n"
        "    poison(supplied)\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n",
        "global-alias-write",
    ),
    pytest.param(
        "methods = {'method': 'getArea'}\n"
        "def mutate(table, supplied):\n"
        "    table['method'] = supplied\n"
        "def run(node, supplied):\n"
        "    mutate(methods, supplied)\n"
        "    method = methods['method']\n"
        "    _call(node, method)\n",
        "global-escape-to-mutator",
    ),
    pytest.param(
        "methods = {'outer': {'method': 'getArea'}}\n"
        "def poison(supplied):\n"
        "    methods.get('outer')['method'] = supplied\n"
        "def run(node, supplied):\n"
        "    poison(supplied)\n"
        "    method = methods.get('outer')['method']\n"
        "    _call(node, method)\n",
        "global-nested-get-write",
    ),
])
def test_dispatched_engine_method_scanner_rejects_open_mutable_global_tables(source, id):
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1, id
    assert unresolved[0]["expression"] == "method", id
    assert "getArea" not in found, id


@pytest.mark.parametrize("mutator", [
    (
        "from ._tables import methods as imported_methods\n"
        "def poison(supplied):\n"
        "    imported_methods['method'] = supplied\n"
    ),
    (
        "from . import _tables as imported_tables\n"
        "def poison(supplied):\n"
        "    imported_tables.methods['method'] = supplied\n"
    ),
    (
        "from . import _tables as imported_tables\n"
        "def poison(supplied):\n"
        "    alias = imported_tables\n"
        "    alias.methods['method'] = supplied\n"
    ),
])
def test_dispatched_engine_method_scanner_rejects_cross_module_global_table_writes(mutator):
    sources = {
        "_tables.py": "methods = {'method': 'getArea'}\n",
        "_mutator.py": mutator,
        "synthetic.py": (
            "from ._tables import methods\n"
            "from ._mutator import poison\n"
            "def run(node, supplied):\n"
            "    poison(supplied)\n"
            "    method = methods['method']\n"
            "    _call(node, method)\n"
        ),
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert len(unresolved) == 1
    assert unresolved[0]["path"] == "synthetic.py"
    assert unresolved[0]["expression"] == "method"
    assert "getArea" not in found


def test_dispatched_engine_method_scanner_keeps_closed_literal_global_mapping_finite():
    sources = {
        "synthetic.py": (
            "methods = {'method': 'getArea'}\n"
            "METHOD = 'getVolume'\n"
            "def run(node):\n"
            "    method = methods.get('method')\n"
            "    _call(node, method)\n"
            "    _call(node, METHOD)\n"
        )
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert not unresolved
    assert found == {
        "getArea": {"synthetic.py:5"},
        "getVolume": {"synthetic.py:6"},
    }


@pytest.mark.parametrize("source", [
    (
        "method = 'getArea'\n"
        "replacement = 'r39_runtime_global_payload'\n"
        "def poison(supplied):\n"
        "    global method\n"
        "    method = supplied\n"
        "def run(node, supplied):\n"
        "    poison(supplied)\n"
        "    _call(node, method)\n"
    ),
    (
        "method = 'getArea'\n"
        "replacement = 'r39_runtime_global_payload'\n"
        "def poison():\n"
        "    global method\n"
        "    method = replacement\n"
        "def run(node):\n"
        "    poison()\n"
        "    _call(node, method)\n"
    ),
])
def test_dispatched_engine_method_scanner_rejects_global_scalar_rebinding(source):
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1
    assert unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize("mutation", [
    "tables.method = supplied",
    "alias = tables; alias.method = supplied",
    "setattr(tables, 'method', supplied)",
])
def test_dispatched_engine_method_scanner_rejects_cross_module_scalar_rebinding(mutation):
    sources = {
        "_tables.py": "method = 'getArea'\n",
        "_mutator.py": (
            "from . import _tables as tables\n"
            "def poison(supplied):\n"
            f"    {mutation}\n"
        ),
        "synthetic.py": (
            "from . import _tables as tables\n"
            "from ._mutator import poison\n"
            "def run(node, supplied):\n"
            "    poison(supplied)\n"
            "    method = tables.method\n"
            "    _call(node, method)\n"
        ),
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert len(unresolved) == 1 and unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize("alias", ["poison", "callback"])
def test_dispatched_engine_method_scanner_rejects_nonlocal_scalar_rebinding(alias):
    source = "\n".join((
        "def run(node, supplied):",
        "    method = 'getArea'",
        "    def poison():",
        "        nonlocal method",
        "        method = supplied",
        *( ["    callback = poison"] if alias == "callback" else [] ),
        f"    {alias}()",
        "    _call(node, method)",
        "",
    ))
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1
    assert unresolved[0]["expression"] == "method"
    assert "getArea" not in found


def test_dispatched_engine_method_scanner_does_not_treat_fake_get_closures_as_pure():
    source = (
        "class FakeMapping:\n"
        "    method: str\n"
        "    def get(self, key):\n"
        "        return 'getArea'\n"
        "mapping = FakeMapping(method='getArea')\n"
        "def run(node):\n"
        "    method = mapping.get('method')\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert len(unresolved) == 1
    assert unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize("terminator", ["raise ValueError()", "return"])
def test_dispatched_engine_method_scanner_proves_dominating_literal_reject_guard(terminator):
    source = (
        "def run(node, method):\n"
        "    if type(method) is not str:\n"
        "        raise TypeError()\n"
        "    if method not in {'getArea', 'getVolume'}:\n"
        f"        {terminator}\n"
        "    _call(node, method)\n"
    )
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getArea": {"synthetic.py:6"}, "getVolume": {"synthetic.py:6"}}
    assert sites[0]["classification"] == "closed_runtime_guard"


@pytest.mark.parametrize("source", [
    (
        "def run(node, method):\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method, type):\n"
        "    if type(method) is not str:\n"
        "        raise TypeError()\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method, supplied):\n"
        "    if type(method) is not str:\n"
        "        raise TypeError()\n"
        "    else:\n"
        "        method = supplied\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method, enabled):\n"
        "    if enabled:\n"
        "        if method not in {'getArea'}:\n"
        "            raise ValueError()\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method):\n"
        "    if method not in {'getArea'}:\n"
        "        pass\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method, supplied):\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    method = supplied\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method):\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    from r39_guard_payload import candidate as method\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method):\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    alias = method\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node):\n"
        "    global method\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    mutate_global()\n"
        "    _call(node, method)\n"
    ),
    (
        "def run(node, method):\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        "    exec(\"method = 'unlisted'\")\n"
        "    _call(node, method)\n"
    ),
])
def test_dispatched_engine_method_scanner_rejects_non_dominating_or_unstable_literal_guards(source):
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert unresolved and unresolved[0]["expression"] == "method"
    assert "getArea" not in found


@pytest.mark.parametrize("intervening", [
    "method = supplied",
    "from r39_guard_payload import candidate as method",
    "import r39_guard_payload as method",
    "alias = method",
    "exec(\"method = 'unlisted'\")",
])
def test_dispatched_engine_method_scanner_rejects_rebinding_after_exact_type_guard(intervening):
    source = (
        "def run(node, method, supplied):\n"
        "    if type(method) is not str:\n"
        "        raise TypeError()\n"
        "    if method not in {'getArea'}:\n"
        "        raise ValueError()\n"
        f"    {intervening}\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert unresolved and "getArea" not in found


def test_dispatched_engine_method_scanner_keeps_shifted_unguarded_local_sink_unresolved():
    source = "\n" * 581 + (
        "def __call__(self):\n"
        "    _call(self.receiver, self.method)\n"
    )
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"_g3_results.py": source}
    )
    assert len(unresolved) == 1
    assert unresolved[0]["line"] == 583
    assert unresolved[0]["expression"] == "self.method"


def test_dispatched_engine_method_scanner_rejects_new_unknown_generic_helper_caller():
    source = (
        "def forward(node, method='getArea'):\n"
        "    _call(node, method)\n"
        "def known(node):\n"
        "    forward(node, 'getArea')\n"
        "def unknown(node, method):\n"
        "    forward(node, method)\n"
    )
    _found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources({"synthetic.py": source})
    assert unresolved and unresolved[0]["path"] == "synthetic.py"
    assert unresolved[0]["expression"] == "method"

    omitted_default = (
        "def forward(node, method='getArea'):\n"
        "    _call(node, method)\n"
        "def caller(node):\n"
        "    forward(node)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": omitted_default}
    )
    assert not unresolved and found == {"getArea": {"synthetic.py:2"}}


def test_dispatched_engine_method_scanner_rejects_unrelated_accessor_guard():
    engine_lines = [""] * 125 + [
        "def _entity_parent(path):",
        "    parsed = NodePath.from_wire(path)",
        "    leaf = parsed.segments[-1]",
        "    if leaf.collection is None:",
        "        raise ValueError()",
        "    parent = object()",
        "    _call(parent, leaf.collection)",
    ]
    contract = (
        'ACCESSOR_METHODS = frozenset({"tag"})\n'
        "def unrelated(collection):\n"
        "    if collection not in ACCESSOR_METHODS:\n"
        "        raise ValueError()\n"
        "class NodePath:\n"
        "    @classmethod\n"
        "    def from_wire(cls, value):\n"
        "        return value\n"
    )
    scanner = _DispatchBindingScanner({
        "_g2_engine.py": "\n".join(engine_lines),
        "_g2_contract.py": contract,
    })
    with pytest.raises(AssertionError, match="NodePath.from_wire"):
        scanner.scan()


@pytest.mark.parametrize("tail", [
    "        if enabled:\n            if collection not in ACCESSOR_METHODS:\n                raise ValueError()\n",
    "        if collection not in ACCESSOR_METHODS:\n            raise ValueError()\n        import payload as collection\n",
    "        if collection not in ACCESSOR_METHODS:\n            raise ValueError()\n        collection = supplied\n",
])
def test_dispatched_engine_method_scanner_rejects_bypassed_nodepath_guard(tail):
    engine = "\n".join([""] * 125 + [
        "def _entity_parent(path):",
        "    parsed = NodePath.from_wire(path)",
        "    leaf = parsed.segments[-1]",
        "    if leaf.collection is None:",
        "        raise ValueError()",
        "    parent = object()",
        "    _call(parent, leaf.collection)",
    ])
    contract = (
        'ACCESSOR_METHODS = frozenset({"geometry"})\n'
        "class NodePath:\n"
        "    @classmethod\n"
        "    def from_wire(cls, value):\n"
        "        collection = value['collection']\n"
        "        if type(collection) is not str:\n"
        "            raise ValueError()\n"
        + tail + "        return NodeSegment(collection=collection)\n"
    )
    scanner = _DispatchBindingScanner({"_g2_engine.py": engine, "_g2_contract.py": contract})
    with pytest.raises(AssertionError, match="NodePath.from_wire"):
        scanner.scan()


def test_dispatched_engine_method_scanner_rejects_guarded_leaf_rebinding_and_aliasing():
    contract = (
        'ACCESSOR_METHODS = frozenset({"geometry", "plotGroup"})\n'
        "class NodeSegment:\n"
        "    def __init__(self, *, collection):\n"
        "        self.collection = collection\n"
        "class NodePath:\n"
        "    @classmethod\n"
        "    def from_wire(cls, value):\n"
        "        collection = value[\"collection\"]\n"
        "        if type(collection) is not str:\n"
        "            raise ValueError()\n"
        "        if collection not in ACCESSOR_METHODS:\n"
        "            raise ValueError()\n"
        "        return cls([NodeSegment(collection=collection)])\n"
    )
    for intervening in (
        "leaf.collection = caller_supplied_method; parent = object()",
        "leaf_alias = leaf; leaf_alias.collection = caller_supplied_method; parent = object()",
        "import r39_guard_payload as leaf",
        "for leaf in candidates: pass",
        "with manager as leaf: pass",
        "match candidate:\n        case leaf: pass",
    ):
        lines = [""] * (125 - intervening.count("\n")) + [
            "def _entity_parent(path):",
            "    parsed = NodePath.from_wire(path)",
            "    leaf = parsed.segments[-1]",
            "    if leaf.collection is None:",
            "        raise ValueError()",
            f"    {intervening}",
            "    _call(parent, leaf.collection)",
        ]
        scanner = _DispatchBindingScanner({
            "_g2_engine.py": "\n".join(lines),
            "_g2_contract.py": contract,
        })
        with pytest.raises(AssertionError, match="guarded leaf.collection"):
            scanner.scan()


R42_7_NODEPATH_CONTRACT = (
    'ACCESSOR_METHODS = frozenset({"geometry", "plotGroup"})\n'
    "class NodeSegment:\n"
    "    def __init__(self, *, collection):\n"
    "        self.collection = collection\n"
    "class NodePath:\n"
    "    @classmethod\n"
    "    def from_wire(cls, value):\n"
    '        collection = value["collection"]\n'
    "        if type(collection) is not str:\n"
    "            raise ValueError()\n"
    "        if collection not in ACCESSOR_METHODS:\n"
    "            raise ValueError()\n"
    "        return cls([NodeSegment(collection=collection)])\n"
)


# Mirrors the reviewed prepare_node_action flow with its three guard-proven dispatch
# lines at their exact reviewed line numbers (132, 180, and 195).
R42_7_ENGINE_LINES_HEAD = [
    "def _model(worker, model_tag):",
    "    return worker.model(model_tag)",
    "",
    "def resolve_node_path(model, path):",
    "    return model",
    "",
    "def validate_node_action(operation, arguments):",
    "    body = dict(arguments)",
    "    if operation == 'node.create':",
    "        if type(body['collection']) is not str:",
    "            raise ValueError()",
    "        if body['collection'] not in ACCESSOR_METHODS:",
    "            raise ValueError()",
    "    return body",
    "",
    *[""] * 110,
    "def _entity_parent(worker, model_tag, path):",
    "    parsed = NodePath.from_wire(path)",
    "    leaf = parsed.segments[-1]",
    "    if leaf.collection is None:",
    "        raise ValueError()",
    "    parent = resolve_node_path(_model(worker, model_tag), path)",
    "    container = _call(parent, leaf.collection)",
    "    return path, container, leaf",
    "",
    "",
    "def prepare_node_action(worker, model_tag, operation, arguments):",
    "    body = validate_node_action(operation, arguments)",
    '    prepared = {"body": body}',
    "",
    *[""] * 38,
    "    if operation == 'node.create':",
    "        parent = resolve_node_path(_model(worker, model_tag), body['parent'])",
    "        container = _call(parent, body['collection'])",
    "",
    *[""] * 10,
    "    elif operation == 'node.copy':",
    "        source_parent, source_list, leaf = _entity_parent(worker, model_tag, body['source'])",
    "        target = resolve_node_path(_model(worker, model_tag), body['target_parent'])",
    "        container = _call(target, leaf.collection)",
    "        prepared['container'] = container",
    "    return prepared",
]


def _r42_7_engine(variant: list[str] | None = None) -> str:
    lines = list(R42_7_ENGINE_LINES_HEAD)
    if variant is not None:
        # Replace the prepared statement (line 138) without shifting the reviewed
        # dispatch lines, consuming blank padding after it.
        lines = lines[:137] + variant + lines[137 + len(variant):]
    return "\n".join(lines) + "\n"


def test_dispatched_engine_method_scanner_proves_prepared_guard_chain_for_synthetic_engine():
    methods = _dispatched_engine_methods_from_sources({
        "_g2_engine.py": _r42_7_engine(),
        "_g2_contract.py": R42_7_NODEPATH_CONTRACT,
    })
    assert methods == {
        "geometry": {"_g2_engine.py:132", "_g2_engine.py:180", "_g2_engine.py:195"},
        "plotGroup": {"_g2_engine.py:132", "_g2_engine.py:180", "_g2_engine.py:195"},
    }


@pytest.mark.parametrize("variant", [
    ('    body, prepared = {"collection": "clearAll", "parent": {"segments": []}}, {}',),
    ('    body, prepared, extra = {"collection": "clearAll", "parent": {"segments": []}}, {}, []',),
    ('    [body, prepared] = {"collection": "clearAll", "parent": {"segments": []}}, {}',),
    ('    head, *body = {"segments": []}, {"collection": "clearAll"}',),
    ('    body, (inner, prepared) = "getArea", ({}, {})',),
    ('    body = {"collection": "clearAll", "parent": {"segments": []}}',),
    ('    body["cell"]["inner"] = {"collection": "clearAll"}',),
    ('    for body in {"collection": "clearAll"}:', "        pass"),
    ("    with manager() as body:", "        pass"),
    ("    match arguments:", "        case {**body}:", "            pass"),
])
def test_dispatched_engine_method_scanner_fails_closed_on_prepared_rebinding_variants(variant):
    engine = _r42_7_engine(list(variant))
    with pytest.raises(AssertionError, match=r"guarded body\['collection'\] was rebound"):
        _dispatched_engine_methods_from_sources({
            "_g2_engine.py": engine,
            "_g2_contract.py": R42_7_NODEPATH_CONTRACT,
        })


def test_dispatched_engine_method_scanner_proves_original_prepared_flow_package_wide():
    sources = _protected_excluded_package_sources()
    engine_lines = sources["_g2_engine.py"].splitlines(keepends=True)
    assert engine_lines[139] == '    prepared: dict[str, Any] = {"body": body}\n', (
        "the reviewed prepare_node_action prepared-body statement changed"
    )
    methods = _dispatched_engine_methods_from_sources(sources)
    assert any(location == "_g2_engine.py:180"
               for locations in methods.values() for location in locations), (
        "the exact original package body must keep the guarded dispatch at _g2_engine.py:180"
    )
    mutated = dict(sources)
    mutated["_g2_engine.py"] = "".join(
        engine_lines[:139]
        + ['    body, prepared = {"collection": "clearAll", "parent": {"segments": []}}, {}\n']
        + engine_lines[140:]
    )
    with pytest.raises(AssertionError, match=r"guarded body\['collection'\] was rebound"):
        _dispatched_engine_methods_from_sources(mutated)


@pytest.mark.parametrize("intervening", [
    "body, prepared = ({'collection': 'clearAll'}, {})",
    "[body, prepared] = [{'collection': 'clearAll'}, {}]",
    "head, *body = [{}, 'clearAll']",
        "body, (inner, prepared) = supplied, ({}, {})",
    "body['cell']['inner'] = supplied",
    "del body, prepared",
        "for first, *body in candidates:\n        pass",
        "with candidates() as (body, extra):\n        pass",
        "match candidates:\n        case [body, *_]:\n            pass",
])
def test_dispatched_engine_method_scanner_fails_closed_on_unpacking_target_rebinding(intervening):
    source = (
        "def run(node, body, supplied, candidates):\n"
        "    if type(body) is not str:\n"
        "        raise TypeError()\n"
        "    if body not in {'getArea', 'getVolume'}:\n"
        "        raise ValueError()\n"
        f"    {intervening}\n"
        "    _call(node, body)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert unresolved and unresolved[0]["expression"] == "body"
    assert "getArea" not in found and "getVolume" not in found


def test_dispatched_engine_method_scanner_proves_literal_guard_survives_post_call_unpacking():
    source = (
        "def run(node, body):\n"
        "    if type(body) is not str:\n"
        "        raise TypeError()\n"
        "    if body not in {'getArea', 'getVolume'}:\n"
        "        raise ValueError()\n"
        "    _call(node, body)\n"
        "    body, prepared = ({}, {}), {}\n"
    )
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getArea": {"synthetic.py:6"}, "getVolume": {"synthetic.py:6"}}
    assert sites[0]["classification"] == "closed_runtime_guard"


@pytest.mark.parametrize(("sources", "helper"), [
    ({"synthetic.py": 'def route(_call, node):\n    _call(node, "clearAll")\n'}, "_call"),
    ({"synthetic.py": 'def route(_engine_call, node, method):\n    _engine_call(node, method)\n'},
     "_engine_call"),
    ({"synthetic.py": 'def route(call_probe, node):\n    call_probe(node, "getArea")\n'},
     "call_probe"),
    ({"_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
      "synthetic.py": 'from ._g2_engine import _call as native_call\n'
                      'def route(native_call, node):\n    native_call(node, "getArea")\n'},
     "native_call"),
    ({"synthetic.py": 'def route(node):\n    _call = lambda n, m: None\n    _call(node, "getArea")\n'},
     "_call"),
])
def test_dispatched_engine_method_scanner_reports_shadowed_dispatch_helper_calls(sources, helper):
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1
    assert shadowed[0]["helper"] == helper
    assert shadowed[0]["path"] == "synthetic.py"
    assert shadowed[0]["line"] == len(sources["synthetic.py"].splitlines())
    assert len(sites) == 1
    assert sites[0]["classification"] == "shadowed_dispatch_helper"


@pytest.mark.parametrize(("source", "helper"), [
    ('def route(node, supplied):\n    _call, other = supplied\n    _call(node, "clearAll")\n',
     "_call"),
    ('def route(node, supplied):\n    [_call, other] = supplied\n    _call(node, "clearAll")\n',
     "_call"),
    ('def route(node, supplied):\n    _engine_call, other = supplied\n'
     '    _engine_call(node, "clearAll")\n', "_engine_call"),
    ('def route(node, supplied):\n    other, *_call = supplied\n    _call(node, "clearAll")\n',
     "_call"),
    ('def route(node, candidates):\n    for _call, other in candidates:\n'
     '        _call(node, "clearAll")\n', "_call"),
    ('from ._g2_engine import _call as native_call\n'
     'def route(node, supplied):\n    native_call, other = supplied\n'
     '    native_call(node, "clearAll")\n', "native_call"),
])
def test_dispatched_engine_method_scanner_fails_closed_on_helper_name_rebound_by_unpacking(
        source, helper):
    sources = {"synthetic.py": source}
    if helper == "native_call":
        sources["_g2_engine.py"] = "def _call(node, method, *args):\n    return None\n"
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["helper"] == helper
    assert len(sites) == 1 and len(unresolved) == 1


@pytest.mark.parametrize("intervening", [
    "other, method = supplied",
    "other, *method = supplied",
    "[method, other] = supplied",
    "(method, (third, other)) = supplied",
    "for other, method in supplied:\n        pass",
    "with manager() as (method, other):\n        pass",
    'match supplied:\n        case {"m": method}:\n            pass',
])
def test_dispatched_engine_method_scanner_fails_closed_on_stale_method_after_unpacking(intervening):
    source = (
        "def route(node, supplied):\n"
        '    method = "getArea"\n'
        f"    {intervening}\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    assert unresolved and unresolved[0]["expression"] == "method"


@pytest.mark.parametrize("source", [
    # One item captured by the star, target after the star (reviewed crash).
    'def run(node):\n    first, *middle, method = (1, 2, "getArea")\n    _call(node, method)\n',
    # Zero items captured by the star, target after the star.
    'def run(node):\n    first, *middle, method = (1, "getArea")\n    _call(node, method)\n',
    # Star at the beginning with multiple targets after the star.
    'def run(node):\n    *leading, first, method = (1, 2, "getArea")\n    _call(node, method)\n',
    # Multiple captured items and no targets after the star.
    'def run(node):\n    method, *tail = ("getArea", 1, 2)\n    _call(node, method)\n',
    # Zero captured items and no targets after the star.
    'def run(node):\n    method, *tail = ("getArea",)\n    _call(node, method)\n',
    # Zero captured items with multiple targets after the star.
    'def run(node):\n    first, *middle, second, method = ("a", "b", "getArea")\n    _call(node, method)\n',
    # One captured item with multiple targets after the star.
    'def run(node):\n    first, *middle, second, method = ("a", "x", "b", "getArea")\n    _call(node, method)\n',
])
def test_dispatched_engine_method_scanner_resolves_starred_unpacking_positions(source):
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved, "valid starred unpacking must resolve instead of crashing"
    assert found == {"getArea": {"synthetic.py:3"}}


def test_dispatched_engine_method_scanner_keeps_starred_capture_contents_finite():
    source = (
        "def run(node):\n"
        '    head, *methods = ("skip", "getArea", "getVolume")\n'
        "    method = methods[1]\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getVolume": {"synthetic.py:4"}}


def test_dispatched_engine_method_scanner_tracks_append_through_starred_capture_alias():
    source = (
        "def run(node):\n"
        '    first, *methods, last = ("x", "getArea", "y")\n'
        "    alias = methods\n"
        '    alias.append("getVolume")\n'
        "    method = methods[1]\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"getVolume": {"synthetic.py:6"}}

    for mutation, runtime_method in (("methods[0] = supplied", "supplied"),
                                     ("methods.extend([supplied])", "getArea")):
        mutating = (
            "def run(node, supplied):\n"
            '    first, *methods, last = ("x", "getArea", "y")\n'
            f"    {mutation}\n"
            "    method = methods[0]\n"
            "    _call(node, method)\n"
        )
        found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
            {"synthetic.py": mutating}
        )
        assert found == {}, "a finite capture must not survive an untracked mutation"
        assert unresolved and unresolved[0]["expression"] == "method"

        dispatched: list[str] = []
        namespace = {"_call": lambda _receiver, method: dispatched.append(method)}
        exec(compile(mutating, "synthetic.py", "exec"), namespace)
        namespace["run"](object(), "supplied")
        assert dispatched == [runtime_method]


def test_dispatched_engine_method_scanner_fails_closed_on_method_rebound_by_star_capture():
    source = (
        "def run(node):\n"
        '    method = "getArea"\n'
        '    first, *method = ("x", "y")\n'
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    assert unresolved and unresolved[0]["expression"] == "method"


@pytest.mark.parametrize("right_side", ["(_call, 1, 2)", "(_call, 2)"])
def test_dispatched_engine_method_scanner_tracks_helper_alias_through_starred_unpacking(right_side):
    source = (
        "def run(node, method):\n"
        f"    helper, *unused, other = {right_side}\n"
        "    helper(node, method)\n"
    )
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    dispatch_sites = [site for site in sites if site.get("inventory_kind") != "escape"]
    assert len(dispatch_sites) == 1
    assert dispatch_sites[0]["expression"] == "method"
    assert dispatch_sites[0]["resolved_helpers"] == ["_call"]
    escapes = [site for site in sites if site.get("inventory_kind") == "escape"]
    assert len(escapes) == 1 and escapes[0]["line"] == 2
    assert len(unresolved) == 2


def test_dispatched_engine_method_scanner_fails_closed_on_helper_stored_into_mutable_unpack_source():
    source = (
        "def run(node, method, supplied):\n"
        "    helpers = [_call]\n"
        "    helper, *unused = helpers\n"
        "    helpers[0] = supplied\n"
        "    helper(node, method)\n"
    )
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    escapes = [site for site in unresolved if site.get("classification") == "helper_escape"]
    assert len(escapes) == 1 and escapes[0]["line"] == 2


def test_dispatched_engine_method_scanner_fails_closed_on_unpacked_container_targets():
    sources = [
        ("def route(node, supplied):\n"
         '    lookup = {"method": "getArea"}\n'
         '    other, lookup["method"] = supplied\n'
         '    _call(node, lookup["method"])\n'),
        ("def route(node, supplied):\n"
         '    holder = {"method": "getArea"}\n'
         "    other, holder.method = supplied\n"
         "    _call(node, holder.method)\n"),
    ]
    for source in sources:
        found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
            {"synthetic.py": source}
        )
        assert found == {}
        assert unresolved


def test_dispatched_engine_method_scanner_fails_closed_on_local_alias_rebound_by_unpacking():
    source = (
        "def route(node, supplied):\n"
        "    probe = _call\n"
        "    probe, other = supplied\n"
        '    probe(node, "clearAll")\n'
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    assert unresolved and unresolved[0]["classification"] == "uncertain_dispatch_alias"


def test_dispatched_engine_method_scanner_fails_closed_on_module_level_helper_rebinding():
    source = ('_call = lambda node, method, *args: None\n'
              'def route(node):\n'
              '    _call(node, "clearAll")\n')
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["helper"] == "_call"


def test_dispatched_engine_method_scanner_keeps_module_definitions_and_imports_legitimate():
    sources = {
        "_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
        "synthetic.py": "from ._g2_engine import _call as native_call\n"
                        "def route(node):\n    native_call(node, \"clearAll\")\n",
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert not unresolved
    assert found == {"clearAll": {"synthetic.py:3"}}


def test_dispatched_engine_method_scanner_fails_closed_on_imported_alias_after_module_rebind():
    sources = {
        "_g2_engine.py": "def _call(node, method, *args):\n    return None\n"
                         "_call = lambda node, method, *args: None\n",
        "synthetic.py": "from ._g2_engine import _call as native_call\n"
                        "def route(node):\n    native_call(node, \"clearAll\")\n",
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["helper"] == "native_call"


def test_dispatched_engine_method_scanner_fails_closed_on_lambda_parameter_shadowing():
    source = (
        "def route(node, body):\n"
        "    if type(body) is not str:\n"
        "        raise TypeError()\n"
        "    if body not in {'getArea', 'getVolume'}:\n"
        "        raise ValueError()\n"
        "    d = lambda _call: _call(node, body)\n"
        "    return d\n"
    )
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["helper"] == "_call"
    assert shadowed[0]["line"] == 6
    assert len(sites) == 1


def test_dispatched_engine_method_scanner_fails_closed_on_nested_lambda_and_comprehension():
    lambda_source = ('def route(node):\n'
                     '    d = lambda n: (lambda _call: _call(node, "clearAll"))(n)\n'
                     '    return d\n')
    comprehension_source = ('def route(node, probes):\n'
                            '    results = [_call(node, "clearAll") for _call in probes]\n'
                            '    return results\n')
    alias_source = ("from ._g2_engine import _call as native_call\n"
                    "def route(node):\n"
                    '    d = lambda native_call: native_call(node, "clearAll")\n'
                    "    return d\n")
    for source, engine in ((lambda_source, False), (comprehension_source, False),
                           (alias_source, True)):
        sources = {"synthetic.py": source}
        if engine:
            sources["_g2_engine.py"] = "def _call(node, method, *args):\n    return None\n"
        found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
        assert found == {}
        assert [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]


def test_dispatched_engine_method_scanner_keeps_lambdas_without_helper_shadowing_resolved():
    source = ('def route(node):\n'
              '    d = lambda n: _call(n, "clearAll")\n'
              '    return d\n')
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert not unresolved
    assert found == {"clearAll": {"synthetic.py:2"}}
    control = ('def route(node, body):\n'
               '    d = lambda helper: helper(node, "clearAll")\n'
               '    return d\n')
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": control}
    )
    assert not unresolved and found == {}


@pytest.mark.parametrize(("sources", "helper", "line"), [
    ({"synthetic.py": 'def route(node):\n'
                      '    def _call(n, m): pass\n'
                      '    _call(node, "clearAll")\n'}, "_call", 3),
    ({"synthetic.py": 'def route(node):\n'
                      '    class _call:\n'
                      '        def __init__(self, n, m): pass\n'
                      '    _call(node, "clearAll")\n'}, "_call", 4),
    ({"synthetic.py": 'def outer(_call, node):\n'
                      '    def inner(): _call(node, "clearAll")\n'
                      '    inner()\n'}, "_call", 2),
    ({"synthetic.py": 'def outer(node):\n'
                      '    _call = lambda n, m: None\n'
                      '    def inner(): _call(node, "clearAll")\n'
                      '    inner()\n'}, "_call", 3),
    ({"synthetic.py": 'def route(node):\n'
                      '    del _call\n'
                      '    _call(node, "clearAll")\n'}, "_call", 3),
    ({"_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
      "synthetic.py": "from ._g2_engine import _call as native_call\n"
                      "def route(node):\n"
                      "    def native_call(n, m): pass\n"
                      '    native_call(node, "clearAll")\n'}, "native_call", 4),
    ({"synthetic.py": "class Wrapper:\n"
                      "    def run(self, node):\n"
                      "        def _engine_call(n, m): pass\n"
                      '        _engine_call(node, "clearAll")\n'}, "_engine_call", 4),
    ({"synthetic.py": "def route(node):\n"
                      "    def _call(n, m): pass\n"
                      '    def inner(): _call(node, "clearAll")\n'
                      "    inner()\n"}, "_call", 3),
    ({"synthetic.py": "async def outer(node):\n"
                      "    async def _engine_call(n, m): pass\n"
                      '    _engine_call(node, "clearAll")\n'}, "_engine_call", 3),
])
def test_dispatched_engine_method_scanner_fails_closed_on_nested_scope_helper_shadowing(
        sources, helper, line):
    """A nested def/class, an enclosing shadow, or a local del must never certify a call."""
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1
    assert shadowed[0]["path"] == "synthetic.py"
    assert shadowed[0]["helper"] == helper
    assert shadowed[0]["line"] == line
    assert len(sites) == 1 and len(unresolved) == 1


@pytest.mark.parametrize(("sources", "helper", "line"), [
    ({"synthetic.py": "class _call:\n    def __init__(self, n, m): pass\n"
                      '_call(node, "clearAll")\n'}, "_call", 3),
    ({"synthetic.py": "import os as _call\n_call(node, \"clearAll\")\n"}, "_call", 2),
    ({"synthetic.py": "from os.path import join as _engine_call\n"
                      '_engine_call(node, "clearAll")\n'}, "_engine_call", 2),
    ({"synthetic.py": "async def _call(node, method, *args):\n    return None\n"
                      '_call(node, "clearAll")\n'}, "_call", 3),
    ({"synthetic.py": "from ._nowhere import call_probe\ncall_probe(node, \"clearAll\")\n"},
     "call_probe", 2),
    ({"synthetic.py": "del _call\n_call(node, \"clearAll\")\n"}, "_call", 2),
])
def test_dispatched_engine_method_scanner_fails_closed_on_module_level_helper_shadowing(
        sources, helper, line):
    """Only a module-level function def or a real helper import may own a helper name."""
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1
    assert shadowed[0]["helper"] == helper and shadowed[0]["line"] == line
    assert len(sites) == 1 and len(unresolved) == 1


def test_dispatched_engine_method_scanner_respects_global_and_nonlocal_helper_declarations():
    global_read = ('def uses_global(node):\n'
                   '    global _call\n'
                   '    return _call(node, "clearAll")\n')
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": global_read}
    )
    assert not unresolved and found == {"clearAll": {"synthetic.py:3"}}

    global_in_closure = ('def outer(node):\n'
                         '    _call = lambda n, m: None\n'
                         '    def inner():\n'
                         '        global _call\n'
                         '        result = _call(node, "clearAll")\n'
                         '    inner()\n')
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": global_in_closure}
    )
    assert not unresolved and found == {"clearAll": {"synthetic.py:5"}}

    nonlocal_shadow = ('def outer(node):\n'
                       '    _call = lambda n, m: None\n'
                       '    def inner():\n'
                       '        nonlocal _call\n'
                       '        _call(node, "clearAll")\n'
                       '    inner()\n')
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": nonlocal_shadow}
    )
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["line"] == 5
    assert len(sites) == 1


def test_dispatched_engine_method_scanner_fails_closed_on_global_helper_rebind():
    source = ("def patch():\n"
              "    global _call\n"
              "    _call = lambda node, method, *args: None\n"
              "def route(node):\n"
              '    _call(node, "clearAll")\n')
    found, unresolved, sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    shadowed = [site for site in unresolved
                if site["classification"] == "shadowed_dispatch_helper"]
    assert len(shadowed) == 1 and shadowed[0]["helper"] == "_call" and shadowed[0]["line"] == 5
    assert len(sites) == 1


def test_dispatched_engine_method_scanner_keeps_helper_imports_and_reexports_legitimate():
    sources = {
        "_g2_engine.py": "def _call(node, method, *args):\n    return None\n",
        "_mid.py": "from ._g2_engine import _call\n",
        "direct.py": "from ._g2_engine import _call\n_call(node, \"clearAll\")\n",
        "reexport.py": "from ._mid import _call\n_call(node, \"clearAll\")\n",
        "aliased.py": "from ._g2_engine import _call as engine_call\n"
                      "engine_call(node, \"clearAll\")\n",
    }
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(sources)
    assert not unresolved
    assert found == {"clearAll": {"direct.py:2", "reexport.py:2", "aliased.py:2"}}


@pytest.mark.parametrize("intervening", ["del method", "del method, other"])
def test_dispatched_engine_method_scanner_fails_closed_on_stale_method_after_del(intervening):
    source = (
        "def run(node, method, other):\n"
        '    method = "getArea"\n'
        "    other = method\n"
        f"    {intervening}\n"
        "    _call(node, method)\n"
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": source}
    )
    assert found == {}
    assert unresolved and unresolved[0]["expression"] == "method"

    control = ('def run(node):\n'
               '    method = "getArea"\n'
               '    del method\n'
               '    method = "getVolume"\n'
               '    _call(node, method)\n')
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(
        {"synthetic.py": control}
    )
    assert not unresolved and found == {"getVolume": {"synthetic.py:5"}}


def test_full_package_scan_fails_closed_on_nested_scope_helper_shadowing():
    sources = _protected_excluded_package_sources()
    mutated = dict(sources)
    mutated["_g3_w16.py"] = (
        mutated["_g3_w16.py"].rstrip("\n")
        + "\n\ndef _r42_nested_shadow_probe(node):\n"
        + "    def _call(node, method, *args):\n"
        + "        return None\n"
        + '    _call(node, "clearAll")\n'
    )
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(mutated)
    shadowed = [site for site in unresolved
                if site.get("classification") == "shadowed_dispatch_helper"]
    assert [(site["path"], site["helper"]) for site in shadowed] == [("_g3_w16.py", "_call")], (
        "a nested def shadowing _call inside a package module must fail closed"
    )
    assert "clearAll" not in found


def test_full_package_scan_fails_closed_on_module_level_helper_rebind():
    sources = _protected_excluded_package_sources()
    mutated = dict(sources)
    mutated["_g2_engine.py"] = (mutated["_g2_engine.py"].rstrip("\n")
                                + "\n_call = lambda node, method, *args: None\n")
    found, unresolved, _sites, _exemptions, _open_sinks = _scan_dispatched_engine_sources(mutated)
    assert unresolved, "a module-level _call rebind in _g2_engine.py must fail closed package-wide"
    shadowed_paths = {site["path"] for site in unresolved
                      if site.get("classification") == "shadowed_dispatch_helper"}
    assert "_g2_engine.py" in shadowed_paths
    assert {"_g3_common.py", "_g3_results.py", "_g3_w16.py"} & shadowed_paths
    assert not any(location.endswith(":180") and location.startswith("_g2_engine.py:")
                   for locations in found.values() for location in locations)


def test_dispatched_engine_method_scanner_retains_metadata_call_for_assertion_gate():
    sources = {
        "_g2_public_api.py": "_call(self.worker, 'describe_public', receiver)",
        "synthetic.py": "_call(receiver, 'describe_public', value)",
    }
    methods = _dispatched_engine_methods_from_sources(sources)
    assert methods == {
        "describe_public": {"_g2_public_api.py:1", "synthetic.py:1"},
    }


def test_dispatched_engine_method_scanner_retains_snapshot_method_inventory():
    source = '_probe_snapshot(node, ("getType", "r39_snapshot_probe"))'
    methods = _dispatched_engine_methods_from_sources({"synthetic.py": source})
    assert methods == {
        "getType": {"synthetic.py:1"},
        "r39_snapshot_probe": {"synthetic.py:1"},
    }


class TestWorkerAllowlist:
    def test_every_dispatched_engine_method_is_allowlisted(self):
        methods = _allowlist_block("METHODS")
        model_util = _allowlist_block("MODEL_UTIL")
        dispatched = _dispatched_engine_methods()
        assert set(SPECIAL_CASED_WORKER_METHODS) == {"index"}
        assert not (set(SPECIAL_CASED_WORKER_METHODS) & (methods | model_util))
        worker_source = WORKER_SOURCE.read_text(encoding="utf-8")
        assert "runFromTo" not in methods
        w16_source = (Path(java_worker.__file__).resolve().parent / "_g3_w16.py").read_text(encoding="utf-8")
        w16_tree = ast.parse(w16_source)
        solver = next(node for node in w16_tree.body
                      if isinstance(node, ast.FunctionDef) and node.name == "solver_run")
        local_only_guard = next((node for node in solver.body if isinstance(node, ast.If)
                                 and ast.unparse(node.test) == "method == 'runFromTo'"), None)
        assert local_only_guard is not None
        assert any(isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "_java_worker"
                   and any(alias.name == "RemoteJava" for alias in node.names)
                   for node in ast.walk(local_only_guard))
        assert any(isinstance(node, ast.If) and ast.unparse(node.test) == "isinstance(node, RemoteJava)"
                   and any(isinstance(child, ast.Raise) and isinstance(child.exc, ast.Call)
                           and ast.unparse(child.exc.func) == "PreWriteRefusal"
                           for child in ast.walk(node))
                   for node in ast.walk(local_only_guard))
        assert local_only_guard.end_lineno < 3497
        assert not any(isinstance(node, ast.Name) and node.id in {"method", "node"}
                       and isinstance(node.ctx, (ast.Store, ast.Del))
                       and local_only_guard.end_lineno < node.lineno < 3497
                       for node in ast.walk(solver))
        assert 'if ("index".equals(method)) return readModelEntityListIndex(target, args);' in worker_source
        assert 'ModelEntityList.class.getMethod("index", String.class)' in worker_source
        assert "if (!modelEntityListIndexCapability(target, method, args))" in worker_source
        for name, expected_sites in KNOWN_NON_ENGINE_CALL_SITES.items():
            assert dispatched.get(name, set()) == expected_sites, (
                f"non-engine call classification for {name!r} must stay bound to its exact sites"
            )
        for name, expected_sites in KNOWN_UNIMPLEMENTED_WORKER_PROBES.items():
            assert dispatched.get(name, set()) == expected_sites, (
                f"unimplemented probe {name!r} gained or lost a literal call site"
            )
            assert name not in methods, f"{name!r} must remain absent from Java METHODS"
            probe_file, line_text = next(iter(expected_sites)).rsplit(":", 1)
            source_lines = (Path(java_worker.__file__).resolve().parent / probe_file).read_text(
                encoding="utf-8"
            ).splitlines()
            probe_line = int(line_text) - 1
            assert source_lines[probe_line].strip() == (
                'pre_members = [str(item) for item in _call(_call(container, "get", leaf.tag), "members")]'
            )
            assert source_lines[probe_line + 1].strip() == "except Exception:"
            assert source_lines[probe_line + 2].strip() == "pre_members = None"
        assertion_gate_sites = {
            name: set(sites) for name, sites in KNOWN_NON_ENGINE_CALL_SITES.items()
        }
        assertion_gate_sites.update(KNOWN_NON_API_PROBE_SITES)
        assertion_gate_sites.update(WITHHELD_PENDING_TABLE_REPAIR_SITES)
        assertion_gate_sites.update(KNOWN_UNIMPLEMENTED_WORKER_PROBES)
        assertion_gate_sites.update(EXACT_LOCAL_ACCESSOR_PROBE_SITES)
        assertion_gate_sites.update(EXACT_LOCAL_ONLY_OPERATION_SITES)
        missing = {}
        for name, locations in dispatched.items():
            if name in methods | model_util or name in SPECIAL_CASED_WORKER_METHODS:
                continue
            unclassified = locations - assertion_gate_sites.get(name, set())
            if unclassified:
                missing[name] = sorted(unclassified)[:3]
        assert not missing, (
            "these engine methods are dispatched by package code but lack an allow-list entry or exact Worker gate: "
            f"{missing}"
        )
        # Exception lists stay closed and evidence-backed: a new unlisted
        # dispatch has to be resolved by the allow-list, never by adding it here.
        assert set(KNOWN_NON_API_PROBES) == set(KNOWN_NON_API_PROBE_SITES)
        assert {name: set(sites) for name, sites in KNOWN_NON_API_PROBE_SITES.items()} == {
            name: dispatched.get(name, set()) for name in KNOWN_NON_API_PROBES
        }, "known non-API probe sites changed"
        assert set(WITHHELD_PENDING_TABLE_REPAIR) == set(WITHHELD_PENDING_TABLE_REPAIR_SITES)
        assert {name: set(sites) for name, sites in WITHHELD_PENDING_TABLE_REPAIR_SITES.items()} == {
            name: dispatched.get(name, set()) for name in WITHHELD_PENDING_TABLE_REPAIR
        }, "withheld Worker probe sites changed"
        assert set(SPECIAL_CASED_WORKER_METHODS) <= set(dispatched)
        assert set(KNOWN_NON_ENGINE_CALL_SITES) <= set(dispatched)
        assert set(KNOWN_UNIMPLEMENTED_WORKER_PROBES) <= set(dispatched)

    def test_progress_log_uses_a_private_typed_command_and_documented_modelutil_methods(self):
        source = WORKER_SOURCE.read_text(encoding="utf-8")
        assert '"progress_log".equals(type)' in source
        assert 'else if ("progress_log".equals(type)) result = progressLog(request);' in source
        assert "private Object progressLog(Map<String, Object> request)" in source
        assert "ModelUtil.showProgress((String) null);" in source
        assert "ModelUtil.showProgress(false);" in source
        assert "ModelUtil.showProgress(path.toString());" in source
        assert "progressLogActive" in source
        assert "doc 7768/chunk 23171" in source
        assert "a5e4c080407a6735a5dd78e95b9fb089d92c0f518477ffdcc4f62b3348085c4eb" in source
        assert "doc 4086/chunk 16699" in source


def test_remote_progress_sink_command_is_redacted_and_not_a_model_mutation(tmp_path):
    from comsol_mcp._domain_outcome import witness_scope

    class RecordingWorker:
        def __init__(self):
            self.calls = []

        def submit(self, kind, payload, **_kwargs):
            self.calls.append((kind, dict(payload)))
            return {"ok": True, "result": {"active": payload.get("path") is not None,
                                               "disabled": payload.get("path") is None}}

    fake = RecordingWorker()
    client = RemoteClient(fake)
    path = tmp_path / "private-progress.log"
    with witness_scope() as witness:
        assert client.set_progress_log(str(path))["active"] is True
        assert client.set_progress_log(None)["disabled"] is True
    assert [kind for kind, _ in fake.calls] == ["progress_log", "progress_log"]
    assert fake.calls[0][1] == {"path": str(path)}
    assert fake.calls[1][1] == {"path": None}
    assert witness.mutation_issued is False
    assert all(row["is_mutation"] is False for row in witness.dispatches)
    redacted = java_worker._redact({"type": "progress_log", "path": str(path)})
    assert redacted == {"type": "progress_log", "path": "<private-progress-file>"}

def test_table_column_header_setter_is_javap_verified_and_allowlisted():
    """The typed table header mutation reaches the reviewed COMSOL API."""
    methods = _allowlist_block("METHODS")
    assert "setColumnHeaders" in methods
    assert TABLE_API_JAVAP.is_file()
    assert "public abstract void setColumnHeaders(java.lang.String[]);" in TABLE_API_JAVAP.read_text(encoding="utf-8")
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    assert "TableBaseFeature.setColumnHeaders(String[])" in source


def test_the_c06_merge_entries_are_present_with_their_api_evidence():
    methods = _allowlist_block("METHODS")
    assert {"stat", "isGeometry"} <= methods
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    # The version boundary of the merge: the javap evidence and the jar hash
    # of the API the entries were verified against stay next to the entries.
    assert "MeshSequence.stat() -> com.comsol.model.MeshStatistics" in source
    assert "9bdc47a9e320be57" in source
    assert "MeshSequence.isGeometry() -> boolean" in source


def test_w14_selection_init_is_javap_verified_and_allowlisted():
    """The W14 selection initializer reaches the reviewed COMSOL API."""
    methods = _allowlist_block("METHODS")
    assert "init" in methods
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    assert "GeomObjectSelection.init(int)" in source
    assert "9bdc47a9e320be5721956336f44f5afa4cb06a20cfa887bc7d32d1a837483a67" in source
    assert '"init".equals(method)' in source
    assert "target instanceof GeomObjectSelection" in source
    assert "long dimension = ((Number) value).longValue()" in source
    assert "dimension != 2L && dimension != 3L" in source
    assert "requireSelectionDimension(args.get(0))" in source


def test_the_withheld_selection_accessors_stay_coupled_to_the_w14_table():
    """``objects``/``object`` are now allow-listed and removed from W14 unavailable.

    They exist on GeomObjectSelection (javap) and were added to the Java
    allow-list so ``resolve_selection_entities`` can call them on live
    selections.  The W14 WORKER_UNAVAILABLE_METHODS table was updated in
    tandem (R-15 closure).
    """
    from comsol_mcp import _g3_w14 as w14

    methods = _allowlist_block("METHODS")
    assert {"objects", "object"} <= methods
    assert not ({"objects", "object"} & set(w14.WORKER_UNAVAILABLE_METHODS))


def test_model_util_stays_minimal_and_has_no_dangerous_global():
    model_util = _allowlist_block("MODEL_UTIL")
    assert model_util == {
        "create", "load", "loadCopy", "model", "remove", "tags", "uniquetag", "modelsUsedByOtherClients",
        "getComsolVersion", "hasProduct",
    }
    assert not (model_util & DANGEROUS_GLOBAL_METHODS)


def test_the_node_allowlist_only_carries_the_reviewed_container_scoped_names():
    methods = _allowlist_block("METHODS")
    assert methods & DANGEROUS_GLOBAL_METHODS == set(REVIEWED_CONTAINER_SCOPED)


def test_java_handle_release_command_enforces_generation_bounds_roots_and_active_requests(tmp_path):
    """Exercise the production Java release dispatcher without starting COMSOL or a Worker process."""
    javac = JDK11 / "bin" / JAVAC_NAME
    java = JDK11 / "bin" / ("java.exe" if sys.platform == "win32" else "java")
    api_dir = COMSOL_ROOT / "apiplugins"
    jars = sorted(api_dir.glob("*.jar")) if api_dir.is_dir() else []
    if not javac.is_file() or not java.is_file() or not jars:
        pytest.skip("NOT_RUN: Corretto and COMSOL API jars unavailable for the isolated Worker release harness")

    harness_source = r'''
import com.comsol.model.Model;
import java.lang.reflect.*;
import java.net.ServerSocket;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;
import comsol_mcp.worker_java.PersistentComsolWorker;

public final class WorkerHandleReleaseHarness {
  static Field field(Class<?> owner, String name) throws Exception {
    Field value = owner.getDeclaredField(name);
    value.setAccessible(true);
    return value;
  }
  @SuppressWarnings("unchecked")
  static Map<String, Object> mapField(Object target, String name) throws Exception {
    return (Map<String, Object>) field(PersistentComsolWorker.class, name).get(target);
  }
  static String handleId() { return "h-" + UUID.randomUUID(); }
  static Map<String, Object> request(long generation, Object handles) {
    Map<String, Object> value = new LinkedHashMap<>();
    value.put("type", "g2_release_handles");
    value.put("request_id", "release-" + UUID.randomUUID());
    value.put("generation", generation);
    value.put("handles", handles);
    return value;
  }
  @SuppressWarnings("unchecked")
  static Map<String, Object> dispatch(Object worker, Map<String, Object> request) throws Exception {
    Method method = PersistentComsolWorker.class.getDeclaredMethod("dispatch", Map.class);
    method.setAccessible(true);
    return (Map<String, Object>) method.invoke(worker, request);
  }
  @SuppressWarnings("unchecked")
  static Map<String, Object> intern(Object worker, Object value) throws Exception {
    Method method = PersistentComsolWorker.class.getDeclaredMethod("handle", Object.class);
    method.setAccessible(true);
    return (Map<String, Object>) method.invoke(worker, value);
  }
  static Object invokeNoArgs(Object worker, String name) throws Exception {
    Method method = PersistentComsolWorker.class.getDeclaredMethod(name);
    method.setAccessible(true);
    return method.invoke(worker);
  }
  static void check(boolean condition, String message) {
    if (!condition) throw new AssertionError(message);
  }
  static int released(Map<String, Object> reply) {
    Object result = reply.get("result");
    check(result instanceof Map, "successful release has no result map: " + reply);
    return ((Number) ((Map<?, ?>) result).get("released_count")).intValue();
  }
  static String failureCode(Map<String, Object> reply) {
    Object failure = reply.get("failure");
    if (failure instanceof Map) return String.valueOf(((Map<?, ?>) failure).get("code"));
    return String.valueOf(reply.get("code"));
  }
  static void refused(Map<String, Object> reply, String label) {
    check("FAILED".equals(reply.get("status")) || Boolean.FALSE.equals(reply.get("ok")),
        label + " was accepted: " + reply);
    String code = failureCode(reply);
    check(code != null && !code.isEmpty() && !"null".equals(code),
        label + " had no deterministic failure code: " + reply);
  }
  static Object modelProxy() {
    return Proxy.newProxyInstance(Model.class.getClassLoader(), new Class<?>[] { Model.class },
        (proxy, method, args) -> {
          if (method.getName().equals("toString")) return "synthetic-root-model";
          if (method.getName().equals("hashCode")) return System.identityHashCode(proxy);
          if (method.getName().equals("equals")) return proxy == args[0];
          Class<?> type = method.getReturnType();
          if (type == boolean.class) return false;
          if (type == byte.class) return (byte) 0;
          if (type == short.class) return (short) 0;
          if (type == int.class) return 0;
          if (type == long.class) return 0L;
          if (type == float.class) return 0.0f;
          if (type == double.class) return 0.0d;
          if (type == char.class) return '\0';
          return null;
        });
  }
  static Object blockingModelProxy(CountDownLatch entered, CountDownLatch proceed) {
    return Proxy.newProxyInstance(Model.class.getClassLoader(), new Class<?>[] { Model.class },
        (proxy, method, args) -> {
          if (method.getName().equals("toString")) return "synthetic-root-model";
          if (method.getName().equals("hashCode")) return System.identityHashCode(proxy);
          if (method.getName().equals("equals")) return proxy == args[0];
          if (method.getName().equals("label")) {
            entered.countDown();
            if (!proceed.await(10, TimeUnit.SECONDS))
              throw new IllegalStateException("test did not release the running engine request");
            return "synthetic-root-model";
          }
          Class<?> type = method.getReturnType();
          if (type == boolean.class) return false;
          if (type == byte.class) return (byte) 0;
          if (type == short.class) return (short) 0;
          if (type == int.class) return 0;
          if (type == long.class) return 0L;
          if (type == float.class) return 0.0f;
          if (type == double.class) return 0.0d;
          if (type == char.class) return (char) 0;
          return null;
        });
  }
  static void assertHandlesUnchanged(Map<String, Object> handles, Map<String, Object> before) {
    check(handles.keySet().equals(before.keySet()), "busy release changed the handle IDs");
    for (String id : before.keySet())
      check(handles.get(id) == before.get(id), "busy release replaced handle " + id);
  }
  static void close(Object worker) throws Exception {
    ((ServerSocket) field(PersistentComsolWorker.class, "server").get(worker)).close();
    ((ExecutorService) field(PersistentComsolWorker.class, "engine").get(worker)).shutdownNow();
    ((ExecutorService) field(PersistentComsolWorker.class, "sockets").get(worker)).shutdownNow();
  }
  public static void main(String[] args) throws Exception {
    Constructor<PersistentComsolWorker> constructor = PersistentComsolWorker.class
        .getDeclaredConstructor(String.class, int.class, long.class, Path.class);
    constructor.setAccessible(true);
    PersistentComsolWorker worker = constructor.newInstance("x".repeat(32), 0, 17L, Paths.get(args[0]));
    CountDownLatch engineEntered = new CountDownLatch(1), releaseEngine = new CountDownLatch(1);
    ExecutorService submissions = Executors.newFixedThreadPool(2);
    try {
      field(PersistentComsolWorker.class, "connected").setBoolean(worker, true);
      Map<String, Object> handles = mapField(worker, "handles");
      Map<String, Object> requests = mapField(worker, "requests");
      String rootAlias = handleId(), child = handleId();
      Object rootModel = blockingModelProxy(engineEntered, releaseEngine);
      Set<String> rootIds = new HashSet<>();
      for (int i = 0; i < 5; i++)
        rootIds.add(String.valueOf(intern(worker, rootModel).get("$worker_handle")));
      check(rootIds.size() == 1, "repeated Model object produced different root handles: " + rootIds);
      String root = rootIds.iterator().next();
      check(handles.size() == 1 && handles.get(root) == rootModel,
          "repeated Model object did not retain exactly one root handle");

      CountDownLatch internStart = new CountDownLatch(1);
      ExecutorService interners = Executors.newFixedThreadPool(8);
      try {
        List<Future<Map<String, Object>>> concurrentInterns = new ArrayList<>();
        for (int i = 0; i < 16; i++) {
          concurrentInterns.add(interners.submit(() -> {
            if (!internStart.await(5, TimeUnit.SECONDS))
              throw new IllegalStateException("concurrent interning start was not released");
            return intern(worker, rootModel);
          }));
        }
        internStart.countDown();
        for (Future<Map<String, Object>> future : concurrentInterns)
          check(root.equals(future.get(5, TimeUnit.SECONDS).get("$worker_handle")),
              "concurrent calls produced a duplicate Model root handle");
      } finally {
        interners.shutdownNow();
        check(interners.awaitTermination(5, TimeUnit.SECONDS), "Model interning executor did not terminate");
      }
      check(handles.size() == 1 && handles.get(root) == rootModel,
          "concurrent calls created duplicate Model root handles");

      Object distinctModel = modelProxy();
      String distinctRoot = String.valueOf(intern(worker, distinctModel).get("$worker_handle"));
      check(!root.equals(distinctRoot), "distinct Model objects shared one root handle");
      check(handles.get(root) == rootModel && handles.get(distinctRoot) == distinctModel,
          "interned Model handles do not point to their original objects");

      // Model aliases are borrowed IDs that point at the same root object.
      handles.put(rootAlias, rootModel);
      handles.put(child, new Object());

      Map<String, Object> first = dispatch(worker, request(17L, Arrays.asList(child)));
      check("SUCCEEDED".equals(first.get("status")), "valid release failed: " + first);
      check(released(first) == 1, "release count did not include the child handle: " + first);
      check(((Map<?, ?>) first.get("result")).keySet().equals(
          new HashSet<>(Arrays.asList("generation", "released_count"))),
          "Java release receipt shape changed: " + first);
      check(!handles.containsKey(child), "child handle remained after release");
      Map<String, Object> protectedRoot = dispatch(worker, request(17L, Arrays.asList(root, rootAlias)));
      refused(protectedRoot, "active Model root release");
      check("PROTECTED_MODEL_HANDLE".equals(failureCode(protectedRoot)),
          "Model root refusal had the wrong code: " + protectedRoot);
      check(handles.containsKey(root) && handles.containsKey(rootAlias), "active Model root or alias was released");

      // The alias guard must stand on its own: the rejected batch contains
      // only the alias ID, not the Model root ID that is already denied by
      // the direct-instance check above.
      Map<String, Object> aliasOnly = dispatch(worker,
          request(17L, Collections.singletonList(rootAlias)));
      refused(aliasOnly, "Model alias-only release");
      check("PROTECTED_MODEL_HANDLE".equals(failureCode(aliasOnly)),
          "Model alias-only refusal had the wrong code: " + aliasOnly);
      check(handles.containsKey(root) && handles.containsKey(rootAlias),
          "alias-only refusal changed the Model root handle table");

      Map<String, Object> repeated = dispatch(worker, request(17L, Arrays.asList(child)));
      check("SUCCEEDED".equals(repeated.get("status")) && released(repeated) == 0,
          "release was not idempotent: " + repeated);
      check(handles.containsKey(root) && handles.containsKey(rootAlias), "idempotent retry removed the Model root");

      String stale = handleId();
      handles.put(stale, new Object());
      Map<String, Object> wrongGeneration = dispatch(worker, request(18L, Arrays.asList(stale)));
      refused(wrongGeneration, "stale-generation release");
      check("STALE_WORKER_HANDLE".equals(failureCode(wrongGeneration)),
          "generation mismatch did not produce STALE_WORKER_HANDLE: " + wrongGeneration);
      check(handles.containsKey(stale), "stale-generation refusal changed the handle map");

      String malformedSentinel = handleId();
      handles.put(malformedSentinel, new Object());
      Map<String, Object> malformed = dispatch(worker,
          request(17L, Arrays.asList(malformedSentinel, Integer.valueOf(7))));
      refused(malformed, "malformed handle list");
      check(handles.containsKey(malformedSentinel), "malformed list partially released a handle");
      Map<String, Object> malformedId = dispatch(worker,
          request(17L, Arrays.asList(malformedSentinel, "h-not-a-uuid")));
      refused(malformedId, "non-UUID worker handle");
      check(handles.containsKey(malformedSentinel), "invalid UUID list partially released a handle");

      String overlongSentinel = handleId();
      handles.put(overlongSentinel, new Object());
      List<String> overlong = new ArrayList<>();
      overlong.add(overlongSentinel);
      for (int i = 1; i < 513; i++) overlong.add(handleId());
      Map<String, Object> oversized = dispatch(worker, request(17L, overlong));
      refused(oversized, "overlong handle list");
      check(handles.containsKey(overlongSentinel), "overlong list partially released a handle");

      String activeSentinel = handleId();
      handles.put(activeSentinel, new Object());
      Map<String, Object> engineRequest = new LinkedHashMap<>();
      engineRequest.put("type", "call");
      engineRequest.put("request_id", "genuinely-running-engine-request");
      engineRequest.put("generation", 17L);
      engineRequest.put("handle", root);
      engineRequest.put("method", "label");
      engineRequest.put("args", Collections.emptyList());
      Future<Map<String, Object>> running = submissions.submit(() -> dispatch(worker, engineRequest));
      check(engineEntered.await(5, TimeUnit.SECONDS), "engine request never entered the blocking Model proxy");
      Object runningState = requests.get("genuinely-running-engine-request");
      check(runningState != null && "RUNNING".equals(field(runningState.getClass(), "status").get(runningState)),
          "engine request was not genuinely RUNNING before the release submission");
      Map<String, Object> handlesBeforeBusyRelease = new HashMap<>(handles);
      long releaseStarted = System.nanoTime();
      Future<Map<String, Object>> releaseAttempt = submissions.submit(
          () -> dispatch(worker, request(17L, Arrays.asList(activeSentinel))));
      Map<String, Object> active = releaseAttempt.get(2, TimeUnit.SECONDS);
      check(System.nanoTime() - releaseStarted < TimeUnit.SECONDS.toNanos(2),
          "release did not refuse promptly while the engine request was running");
      refused(active, "release during another active request");
      check("ENGINE_BUSY".equals(failureCode(active)), "active request refusal was not ENGINE_BUSY: " + active);
      check(!running.isDone(), "blocking engine request finished before the busy refusal was observed");
      assertHandlesUnchanged(handles, handlesBeforeBusyRelease);
      releaseEngine.countDown();
      Map<String, Object> engineReply = running.get(5, TimeUnit.SECONDS);
      check("SUCCEEDED".equals(engineReply.get("status")), "blocked engine request did not finish cleanly: " + engineReply);

      // Exercise the real disconnected teardown path without calling ModelUtil
      // or claiming that a live COMSOL disconnect was tested.
      field(PersistentComsolWorker.class, "connected").setBoolean(worker, false);
      long generationBeforeDisconnect = ((java.util.concurrent.atomic.AtomicLong)
          field(PersistentComsolWorker.class, "generation").get(worker)).get();
      Map<?, ?> disconnected = (Map<?, ?>) invokeNoArgs(worker, "disconnect");
      check(((Number) disconnected.get("generation")).longValue() == generationBeforeDisconnect + 1,
          "disconnected teardown did not advance the handle generation");
      check(handles.isEmpty() && mapField(worker, "modelRootHandles").isEmpty(),
          "disconnected teardown did not clear root and borrowed handle indexes");
    } finally {
      releaseEngine.countDown();
      submissions.shutdownNow();
      try {
        check(submissions.awaitTermination(5, TimeUnit.SECONDS), "test submission executor did not terminate");
      } finally {
        close(worker);
      }
    }
    System.out.println("JAVA_HANDLE_RELEASE_CONTRACT_PASS");
  }
}
'''
    harness = tmp_path / "WorkerHandleReleaseHarness.java"
    harness.write_text(harness_source.strip() + "\n", encoding="utf-8")
    classes = tmp_path / "worker-handle-release-classes"
    classes.mkdir()
    classpath = os.pathsep.join(str(path) for path in jars)
    compile_result = subprocess.run(
        [str(javac), "--release", "11", "-encoding", "UTF-8", "-classpath", classpath,
         "-d", str(classes), str(WORKER_SOURCE), str(harness)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**os.environ, "TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)},
    )
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr

    execution = subprocess.run(
        [str(java), f"-Djava.io.tmpdir={tmp_path}", "-cp", str(classes) + os.pathsep + classpath,
         "WorkerHandleReleaseHarness", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)},
    )
    assert execution.returncode == 0, execution.stdout + execution.stderr
    assert execution.stdout.strip() == "JAVA_HANDLE_RELEASE_CONTRACT_PASS"


def _lease_test_worker(tmp_path):
    worker = PersistentJavaWorker(
        JavaWorkerPaths(COMSOL_ROOT, JDK11, project_root=tmp_path),
        state_dir=tmp_path / "handle-lease-worker",
    )
    worker._generation = 17
    return worker


def _install_handle_lease_transport(
    worker, monkeypatch, release_frames, *, lease_probe_state=None, release_receipt="count_only",
):
    release_lock = threading.Lock()

    def request(body, **_kwargs):
        kind = body["type"]
        method = body.get("method")
        include_result = True
        if kind == "call" and method == "makeHandle":
            handle, java_type = body["args"]
            result = {"$worker_handle": handle, "generation": worker.generation, "java_type": java_type}
        elif kind == "call" and method == "getType":
            result = "borrowed-read"
        elif kind == "call" and method == "leaseProbe":
            result = None
            include_result = False
        elif kind == "g2_release_handles":
            with release_lock:
                release_frames.append(dict(body))
            count = len(body["handles"])
            if release_receipt == "overcount":
                count += 1
            elif release_receipt == "undercount":
                count -= 1
            result = {"generation": worker.generation, "released_count": count}
        else:
            raise AssertionError(f"unexpected synthetic Worker command: {body}")

        status = "SUCCEEDED"
        if kind == "call" and method == "leaseProbe":
            status = "RUNNING" if lease_probe_state == "active" else "SUCCEEDED"
        reply = {"ok": True, "request_id": body["request_id"], "type": kind, "status": status}
        if include_result:
            reply["result"] = result
        if kind == "g2_release_handles":
            reply.update(queued_at_ms="1", started_at_ms="2", completed_at_ms="3")
        worker._known_requests[str(body["request_id"])] = dict(reply)
        return reply

    monkeypatch.setattr(worker, "_request", request)


def _lease_test_make_handle(worker, handle, java_type="com.comsol.model.NodeGroup"):
    reply = worker.submit("call", {"method": "makeHandle", "args": [handle, java_type]})
    return java_worker._decode_reply(reply, worker)


def test_uninitialized_worker_gets_one_shared_lock_across_threads():
    worker = object.__new__(PersistentJavaWorker)
    with ThreadPoolExecutor(max_workers=8) as executor:
        locks = list(executor.map(lambda _index: java_worker._worker_lock(worker), range(64)))
    assert all(lock is locks[0] for lock in locks)
    assert worker._lock is locks[0]


def test_handle_request_entry_is_cleared_when_submit_observer_fails_before_dispatch(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    request_id = "lease-predispatch-observer-failure"

    def fail_observer(_event):
        raise RuntimeError("observer failed before dispatch")

    worker._on_request_event = fail_observer
    monkeypatch.setattr(worker, "_request", lambda *_args, **_kwargs: pytest.fail("request was dispatched"))
    with pytest.raises(RuntimeError, match="observer failed before dispatch"):
        worker.submit("call", {"handle": f"h-{uuid.uuid4()}", "method": "getType", "args": []},
                      request_id=request_id)

    assert request_id not in worker._active_handle_requests
    assert worker._active_handle_submitters == 0


def test_source_binding_callback_failure_clears_active_entry_and_preserves_unknown(monkeypatch):
    writes = []
    events = []
    source = b"public class NewTask {}\n"
    digest = hashlib.sha256(source).hexdigest()

    class ScriptedStream:
        def __init__(self):
            self.replies = [b'{"ok":true,"type":"authenticated","generation":1}\n']

        def write(self, value):
            row = json.loads(value.decode("utf-8"))
            writes.append(row)
            if row.get("type") == "source_binding_capabilities":
                self.replies.append(json.dumps({
                    "ok": True, "type": "source_binding_capabilities", "status": "SUCCEEDED",
                    "request_id": row["request_id"], "result": {
                        "source_binding_protocol": 2,
                        "worker_build_id": java_worker._SOURCE_BINDING_WORKER_BUILD_ID,
                        "instance_id": "worker-predispatch-test",
                    },
                }).encode() + b"\n")
            return len(value)

        def flush(self):
            return None

        def readline(self):
            return self.replies.pop(0)

    stream = ScriptedStream()

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _value): return None
        def makefile(self, *_args): return stream

    monkeypatch.setattr(java_worker.socket, "create_connection", lambda *_args, **_kwargs: Connection())
    worker = object.__new__(PersistentJavaWorker)
    worker._port = 51324
    worker._token = "test-token"
    worker._startup_unknown = None
    worker._process_factory = None
    worker._original_process_factory = None
    worker._coupled_admission_owner = None
    worker._known_requests = {}
    worker._operation_context = threading.local()

    def fail_before_dispatch(event):
        events.append(event)
        if event["phase"] == "submitted":
            raise RuntimeError("observer failed before code request")

    worker._on_request_event = fail_before_dispatch
    request_id = "source-binding-predispatch-failure"
    with pytest.raises(JavaWorkerError) as raised:
        worker.submit("code_execute", {
            "tag": "mcp1", "source_name": "NewTask.java",
            "source_snapshot_b64": base64.b64encode(source).decode("ascii"),
            "entrypoint": "NewTask", "arguments": {}, "expected_source_sha256": digest,
        }, request_id=request_id)

    assert raised.value.reply["status"] == "UNKNOWN"
    assert raised.value.reply["transport_stage"] == "before_dispatch_callback"
    assert worker._known_requests[request_id]["status"] == "UNKNOWN"
    assert request_id not in worker._active_handle_requests
    assert [row.get("type") for row in writes] == [None, "source_binding_capabilities"]
    assert [event["phase"] for event in events] == ["submitted", "unresponsive"]


def test_handle_lease_tracks_fresh_nonroot_handles_and_folds_nested_scopes(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    release_frames = []
    _install_handle_lease_transport(worker, monkeypatch, release_frames)
    borrowed_id, root_id = f"h-{uuid.uuid4()}", f"h-{uuid.uuid4()}"
    borrowed = java_worker.RemoteJava(worker, borrowed_id, worker.generation, "com.comsol.model.NodeGroup")
    root = _lease_test_make_handle(worker, root_id, "com.comsol.model.Model")
    outer_id, inner_id = f"h-{uuid.uuid4()}", f"h-{uuid.uuid4()}"

    with java_worker.handle_lease(worker):
        assert borrowed._handle == borrowed_id
        assert isinstance(root, java_worker.RemoteJava) and root._handle == root_id
        assert borrowed.getType() == "borrowed-read"
        _lease_test_make_handle(worker, outer_id)
        _lease_test_make_handle(worker, f"h-{uuid.uuid4()}", "com.comsol.model.Model")
        with java_worker.handle_lease(worker):
            _lease_test_make_handle(worker, inner_id)
        assert release_frames == []

    assert len(release_frames) == 1
    payload = release_frames[0]
    assert payload["type"] == "g2_release_handles"
    assert payload["generation"] == worker.generation
    assert payload["handles"] == sorted([outer_id, inner_id])
    assert borrowed_id not in payload["handles"] and root_id not in payload["handles"]


@pytest.mark.parametrize("release_receipt", ["undercount", "overcount"])
def test_handle_lease_quarantines_invalid_release_receipt_without_retry(tmp_path, monkeypatch, release_receipt):
    worker = _lease_test_worker(tmp_path)
    release_frames = []
    _install_handle_lease_transport(worker, monkeypatch, release_frames, release_receipt=release_receipt)
    handle = f"h-{uuid.uuid4()}"

    with pytest.raises(JavaWorkerError, match="exact generation-fenced handle release"):
        with java_worker.handle_lease(worker):
            _lease_test_make_handle(worker, handle)

    assert len(release_frames) == 1
    assert release_frames[0]["type"] == "g2_release_handles"
    assert release_frames[0]["handles"] == [handle]
    assert worker._leased_handle_owners[handle].quarantined is True


@pytest.mark.parametrize("outcome", ["timeout", "unknown"])
def test_handle_lease_quarantines_release_rpc_timeout_or_unknown_without_retry(
    tmp_path, monkeypatch, outcome,
):
    worker = _lease_test_worker(tmp_path)
    release_frames = []
    _install_handle_lease_transport(worker, monkeypatch, release_frames)
    transport = worker._request
    handle = f"h-{uuid.uuid4()}"

    def uncertain_release(body, **kwargs):
        if body.get("type") != "g2_release_handles":
            return transport(body, **kwargs)
        release_frames.append(dict(body))
        request_id = body["request_id"]
        if outcome == "timeout":
            diagnostic = {
                "ok": False, "request_id": request_id, "type": "g2_release_handles",
                "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
            }
            worker._known_requests[request_id] = dict(diagnostic)
            raise java_worker.JavaWorkerTimeout("synthetic cleanup RPC timeout", reply=diagnostic)
        reply = {
            "ok": False, "request_id": request_id, "type": "g2_release_handles",
            "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
        }
        worker._known_requests[request_id] = dict(reply)
        return reply

    monkeypatch.setattr(worker, "_request", uncertain_release)
    with pytest.raises(JavaWorkerError) as raised:
        with java_worker.handle_lease(worker):
            _lease_test_make_handle(worker, handle)

    assert len(release_frames) == 1
    assert release_frames[0]["type"] == "g2_release_handles"
    assert release_frames[0]["handles"] == [handle]
    assert worker._leased_handle_owners[handle].quarantined is True
    assert handle in worker._leased_handle_owners[handle].handles
    assert raised.value.reply["status"] == "UNKNOWN"
    assert raised.value.reply["safe_retry"] is False


def test_handle_lease_does_not_release_remote_replay_for_caller_supplied_request_id(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    request_id = "caller-supplied-id-may-already-exist-remotely"
    handle = f"h-{uuid.uuid4()}"
    # Seed the fake Worker cache as if this ID was used before this Python
    # process started. Local absence from _known_requests cannot prove the
    # returned handle was created by this lease; the correlated receipt may
    # simply be an idempotent replay of the remote request.
    remote_cache = {
        request_id: {
            "ok": True, "request_id": request_id, "type": "call", "status": "SUCCEEDED",
            "result": {"$worker_handle": handle, "generation": worker.generation,
                       "java_type": "com.comsol.model.NodeGroup"},
        },
    }
    frames = []
    release_frames = []

    def cached_transport(body, **_kwargs):
        frames.append(dict(body))
        kind = body["type"]
        if kind == "call":
            # Returning the preexisting cache row models a Worker replay; this
            # request ID is novel only to the local Python bookkeeping.
            reply = dict(remote_cache[body["request_id"]])
        elif kind == "g2_release_handles":
            release_frames.append(dict(body))
            reply = {
                "ok": True, "request_id": body["request_id"], "type": kind,
                "status": "SUCCEEDED", "result": {
                    "generation": worker.generation,
                    "released_count": len(body["handles"]),
                },
            }
        else:
            raise AssertionError(f"unexpected synthetic Worker command: {body}")
        worker._known_requests[str(body["request_id"])] = dict(reply)
        return reply

    monkeypatch.setattr(worker, "_request", cached_transport)
    assert request_id not in worker._known_requests
    with java_worker.handle_lease(worker):
        for _ in range(2):
            reply = worker.submit(
                "call", {"method": "makeHandle", "args": [handle, "com.comsol.model.NodeGroup"]},
                request_id=request_id,
            )
            decoded = java_worker._decode_reply(reply, worker)
            assert isinstance(decoded, java_worker.RemoteJava)
            assert decoded._handle == handle

    assert [frame["type"] for frame in frames] == ["call", "call"]
    assert release_frames == []
    assert handle not in worker._leased_handle_owners


def test_handle_lease_keeps_concurrent_thread_leases_separate(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    release_frames = []
    ready = threading.Barrier(2)

    _install_handle_lease_transport(worker, monkeypatch, release_frames)
    handles = {f"h-{uuid.uuid4()}", f"h-{uuid.uuid4()}"}

    def allocate(handle):
        with java_worker.handle_lease(worker):
            _lease_test_make_handle(worker, handle)
            ready.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(allocate, handles))

    assert len(release_frames) == 2
    assert {frame["type"] for frame in release_frames} == {"g2_release_handles"}
    released_sets = {tuple(frame["handles"]) for frame in release_frames}
    assert released_sets == {(handle,) for handle in handles}


@pytest.mark.parametrize("reply_state", ["active", "unresolved"])
def test_handle_lease_quarantines_handles_after_active_or_unresolved_reply(
    tmp_path, monkeypatch, reply_state,
):
    worker = _lease_test_worker(tmp_path)
    release_frames = []
    handle = f"h-{uuid.uuid4()}"
    _install_handle_lease_transport(worker, monkeypatch, release_frames,
                                    lease_probe_state=reply_state)
    with java_worker.handle_lease(worker):
        _lease_test_make_handle(worker, handle)
        reply = worker.submit("call", {"method": "leaseProbe", "args": []}, queue_timeout_s=0)
        if reply_state == "active":
            assert reply["status"] == "RUNNING"
        else:
            with pytest.raises(JavaWorkerError):
                java_worker._decode_reply(reply, worker)

    assert release_frames == []


def test_production_json_integer_parser_and_overload_dispatch(tmp_path):
    """Compile and exercise the production Worker parser and dispatcher without COMSOL."""
    javac = shutil.which("javac")
    java = shutil.which("java")
    if javac is None or java is None:
        pytest.skip("NOT_RUN: Java compiler/runtime unavailable for production Worker parser regression")
    api_dir = COMSOL_ROOT / "apiplugins"
    jars = sorted(api_dir.glob("*.jar")) if api_dir.is_dir() else []
    if not jars:
        pytest.skip("NOT_RUN: COMSOL Java API classpath unavailable for production Worker parser regression")

    repo = Path(__file__).resolve().parents[1]
    harness = repo / "tests" / "java" / "PersistentComsolWorkerJsonNumberHarness.java"
    classes = tmp_path / "production-worker-json-classes"
    classes.mkdir()
    classpath = os.pathsep.join(str(path) for path in jars)
    compile_result = subprocess.run(
        [javac, "-encoding", "UTF-8", "-classpath", classpath, "-d", str(classes),
         str(WORKER_SOURCE), str(harness)],
        cwd=repo, capture_output=True, text=True, timeout=120,
    )
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr

    execution = subprocess.run(
        [java, "-cp", str(classes) + os.pathsep + classpath,
         "comsol_mcp.worker_java.PersistentComsolWorkerJsonNumberHarness"],
        cwd=repo, capture_output=True, text=True, timeout=30,
    )
    assert execution.returncode == 0, execution.stdout + execution.stderr
    assert execution.stdout.strip() == "PARSER_NUM_INTEGER_PRESERVATION_PASS"


# Fix14.7A focused regression additions for tests/test_java_worker.py.
# These snippets reuse the module imports, WORKER_SOURCE, JDK11, COMSOL_ROOT,
# _lease_test_worker, and existing Java Worker helpers defined in that file.
# Append this text to the owned test module after the existing helper definitions.


def test_java_conditional_entity_removal_dispatcher_contract(tmp_path):
    """Compile and dispatch the production Java path with COMSOL API proxies only."""
    javac = JDK11 / "bin" / JAVAC_NAME
    java = JDK11 / "bin" / ("java.exe" if sys.platform == "win32" else "java")
    api_dir = COMSOL_ROOT / "apiplugins"
    jars = sorted(api_dir.glob("*.jar")) if api_dir.is_dir() else []
    if not javac.is_file() or not java.is_file() or not jars:
        pytest.skip("NOT_RUN: Corretto 11 and COMSOL API jars unavailable for conditional-removal harness")
    assert len(jars) == 35, f"expected the 35 installed COMSOL API jars, found {len(jars)}"
    version = subprocess.run([str(java), "-version"], capture_output=True, text=True,
                             timeout=10, check=False)
    version_text = (version.stdout + version.stderr).lower()
    assert version.returncode == 0 and 'openjdk version "11.' in version_text and "corretto" in version_text, version_text

    harness_source = r'''
import com.comsol.model.Model;
import com.comsol.model.ModelEntity;
import com.comsol.model.ModelEntityList;
import comsol_mcp.worker_java.PersistentComsolWorker;
import java.lang.reflect.*;
import java.net.ServerSocket;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;

public final class ConditionalRemovalHarness {
  static final long GENERATION = 17L;

  static void check(boolean condition, String message) {
    if (!condition) throw new AssertionError(message);
  }
  static Field field(Class<?> owner, String name) throws Exception {
    Field value = owner.getDeclaredField(name);
    value.setAccessible(true);
    return value;
  }
  @SuppressWarnings("unchecked")
  static Map<String,Object> mapField(Object target, String name) throws Exception {
    return (Map<String,Object>) field(PersistentComsolWorker.class, name).get(target);
  }
  @SuppressWarnings("unchecked")
  static Map<String,Object> dispatch(Object worker, Map<String,Object> body) throws Exception {
    Method method = PersistentComsolWorker.class.getDeclaredMethod("dispatch", Map.class);
    method.setAccessible(true);
    return (Map<String,Object>) method.invoke(worker, body);
  }
  static String handleId() { return "h-" + UUID.randomUUID(); }
  static Object entityProxy(String label) {
    return Proxy.newProxyInstance(ModelEntity.class.getClassLoader(), new Class<?>[] { ModelEntity.class },
        (proxy, method, args) -> {
          if (method.getName().equals("toString")) return label;
          if (method.getName().equals("hashCode")) return System.identityHashCode(proxy);
          if (method.getName().equals("equals")) return proxy == args[0];
          Class<?> type = method.getReturnType();
          if (type == boolean.class) return false;
          if (type == int.class) return 0;
          if (type == long.class) return 0L;
          if (type == double.class) return 0.0d;
          return null;
        });
  }
  static final class CollectionHandler implements InvocationHandler {
    final Map<String,Object> entries = new LinkedHashMap<>();
    int gets, removes, tagReads;
    String failure = "";
    String[] tagsOverride;
    Object admissionLock;
    boolean readbackOverride, readbackLockHeld;
    Object readbackValue;
    public Object invoke(Object proxy, Method method, Object[] args) {
      String name = method.getName();
      if (name.equals("toString")) return "fake-ModelEntityList";
      if (name.equals("hashCode")) return System.identityHashCode(proxy);
      if (name.equals("equals")) return proxy == args[0];
      if (name.equals("get") && args != null && args.length == 1) {
        gets++;
        if (removes > 0) {
          readbackLockHeld = admissionLock != null && Thread.holdsLock(admissionLock);
          if (failure.equals("readback_get_throws"))
            throw new IllegalStateException("synthetic post-remove get failure");
          if (readbackOverride) return readbackValue;
        }
        return entries.get((String) args[0]);
      }
      if (name.equals("remove") && args != null && args.length == 1) {
        removes++;
        entries.remove((String) args[0]);
        if (failure.equals("remove_throws"))
          throw new IllegalStateException("synthetic remove failure after mutation");
        return null;
      }
      if (name.equals("tags") && (args == null || args.length == 0)) {
        tagReads++;
        if (failure.equals("tags_throws")) throw new IllegalStateException("synthetic tags failure");
        if (tagsOverride != null) return tagsOverride;
        return entries.keySet().toArray(new String[0]);
      }
      Class<?> type = method.getReturnType();
      if (type == boolean.class) return false;
      if (type == int.class) return 0;
      if (type == long.class) return 0L;
      if (type == double.class) return 0.0d;
      return null;
    }
  }
  static final class Fixture {
    final String collectionId = handleId();
    final String expectedId = handleId();
    final Object expected = entityProxy("expected");
    final CollectionHandler list = new CollectionHandler();
    final ModelEntityList<?> collection = (ModelEntityList<?>) Proxy.newProxyInstance(
        ModelEntityList.class.getClassLoader(), new Class<?>[] { ModelEntityList.class }, list);
  }
  static Fixture fixture(Object worker) throws Exception {
    Fixture f = new Fixture();
    f.list.admissionLock = field(PersistentComsolWorker.class, "requestAdmissionLock").get(worker);
    Map<String,Object> handles = mapField(worker, "handles");
    handles.put(f.collectionId, f.collection);
    handles.put(f.expectedId, f.expected);
    return f;
  }
  static Map<String,Object> removeRequest(Fixture f, long generation) {
    Map<String,Object> body = new LinkedHashMap<>();
    body.put("type", "g2_remove_if_same_entity");
    body.put("request_id", "conditional-remove-" + UUID.randomUUID());
    body.put("generation", generation);
    body.put("collection_handle", f.collectionId);
    body.put("tag", "target");
    body.put("expected_handle", f.expectedId);
    return body;
  }
  static Map<?,?> result(Map<String,Object> reply) {
    Object value = reply.get("result");
    check("SUCCEEDED".equals(reply.get("status")) && value instanceof Map,
        "expected successful structured receipt: " + reply);
    return (Map<?,?>) value;
  }
  static void assertReceipt(Map<String,Object> reply, boolean removed, boolean tagAbsent,
                            long generation, boolean replaced) {
    Map<?,?> value = result(reply);
    check(value.keySet().equals(new HashSet<>(Arrays.asList(
        "removed", "tag_absent_after_remove", "replaced", "generation",
        "exclusion_scope", "cross_client_cas"))),
        "receipt keys changed: " + value);
    check(Boolean.valueOf(removed).equals(value.get("removed")), "wrong removed value: " + value);
    check(Boolean.valueOf(tagAbsent).equals(value.get("tag_absent_after_remove")), "wrong tag_absent_after_remove value: " + value);
    check("worker_request_admission_lock".equals(value.get("exclusion_scope")), "wrong exclusion scope: " + value);
    check(Boolean.FALSE.equals(value.get("cross_client_cas")), "wrong cross-client CAS claim: " + value);
    check(value.get("generation") instanceof Number
        && ((Number)value.get("generation")).longValue() == generation, "wrong receipt generation: " + value);
    check(Boolean.valueOf(replaced).equals(value.get("replaced")), "wrong replaced value: " + value);
  }
  static Map<?,?> failure(Map<String,Object> reply, String code) {
    check("FAILED".equals(reply.get("status")), "request was not refused: " + reply);
    Object value = reply.get("failure");
    check(value instanceof Map, "refusal omitted failure object: " + reply);
    Map<?,?> failure = (Map<?,?>) value;
    check(code.equals(failure.get("code")), "wrong refusal code: " + reply);
    return failure;
  }
  static void assertNotRemoved(Map<?,?> failure) {
    check(Boolean.FALSE.equals(failure.get("removed")), "refusal claimed removed: " + failure);
    check(Boolean.FALSE.equals(failure.get("tag_absent_after_remove")), "refusal claimed tag absence: " + failure);
    check(Boolean.FALSE.equals(failure.get("replaced")), "refusal claimed replacement: " + failure);
  }
  static void assertUnknown(Map<String,Object> reply, String label, boolean replaced) {
    Map<?,?> f = failure(reply, "EXECUTION_STATE_UNKNOWN");
    check(Boolean.FALSE.equals(f.get("removed")), label + " claimed removal: " + f);
    check(Boolean.FALSE.equals(f.get("tag_absent_after_remove")), label + " claimed tag absence: " + f);
    check(Boolean.valueOf(replaced).equals(f.get("replaced")), label + " had wrong replacement state: " + f);
    check(Boolean.TRUE.equals(f.get("execution_state_unknown")), label + " did not report UNKNOWN: " + f);
    check(Boolean.FALSE.equals(f.get("safe_retry")), label + " did not disable retry: " + f);
  }
  static String addUnknownRequest(Object worker) throws Exception {
    String id = "synthetic-unresolved-" + UUID.randomUUID();
    Class<?> type = Class.forName("comsol_mcp.worker_java.PersistentComsolWorker$RequestState");
    Constructor<?> constructor = type.getDeclaredConstructor(String.class, String.class, String.class);
    constructor.setAccessible(true);
    Object state = constructor.newInstance(id, "call", "synthetic-hash");
    Method fail = type.getDeclaredMethod("fail", Map.class);
    fail.setAccessible(true);
    fail.invoke(state, Collections.singletonMap("execution_state_unknown", Boolean.TRUE));
    mapField(worker, "requests").put(id, state);
    return id;
  }
  static Object blockingModelProxy(CountDownLatch entered, CountDownLatch proceed) {
    return Proxy.newProxyInstance(Model.class.getClassLoader(), new Class<?>[] { Model.class },
        (proxy, method, args) -> {
          if (method.getName().equals("toString")) return "blocking-model";
          if (method.getName().equals("hashCode")) return System.identityHashCode(proxy);
          if (method.getName().equals("equals")) return proxy == args[0];
          if (method.getName().equals("label")) {
            entered.countDown();
            if (!proceed.await(10, TimeUnit.SECONDS)) throw new IllegalStateException("test latch expired");
            return "blocking-model";
          }
          Class<?> type = method.getReturnType();
          if (type == boolean.class) return false;
          if (type == int.class) return 0;
          if (type == long.class) return 0L;
          if (type == double.class) return 0.0d;
          return null;
        });
  }
  static void closeWorker(Object worker) throws Exception {
    ServerSocket server = (ServerSocket) field(PersistentComsolWorker.class, "server").get(worker);
    ExecutorService engine = (ExecutorService) field(PersistentComsolWorker.class, "engine").get(worker);
    ExecutorService sockets = (ExecutorService) field(PersistentComsolWorker.class, "sockets").get(worker);
    Path codeRoot = (Path) field(PersistentComsolWorker.class, "codeRoot").get(worker);
    server.close();
    engine.shutdownNow();
    sockets.shutdownNow();
    boolean engineStopped = engine.awaitTermination(5, TimeUnit.SECONDS);
    boolean socketsStopped = sockets.awaitTermination(5, TimeUnit.SECONDS);
    check(engineStopped, "engine executor did not terminate");
    check(socketsStopped, "socket executor did not terminate");
    check(server.isClosed(), "Worker server socket remained open");
    try (java.util.stream.Stream<Path> paths = Files.walk(codeRoot)) {
      paths.sorted(Comparator.reverseOrder()).forEach(path -> {
        try { Files.deleteIfExists(path); }
        catch (Exception exc) { throw new RuntimeException(exc); }
      });
    }
    check(!Files.exists(codeRoot), "Worker-owned temporary code directory remained");
  }
  public static void main(String[] args) throws Exception {
    Constructor<PersistentComsolWorker> constructor = PersistentComsolWorker.class
        .getDeclaredConstructor(String.class, int.class, long.class, Path.class);
    constructor.setAccessible(true);
    PersistentComsolWorker worker = constructor.newInstance(
        "x".repeat(32), 0, GENERATION, Paths.get(args[0]));
    CountDownLatch entered = new CountDownLatch(1), proceed = new CountDownLatch(1);
    ExecutorService submitter = Executors.newSingleThreadExecutor();
    try {
      field(PersistentComsolWorker.class, "connected").setBoolean(worker, true);

      Fixture matched = fixture(worker);
      matched.list.entries.put("target", matched.expected);
      Map<String,Object> matchedReply = dispatch(worker, removeRequest(matched, GENERATION));
      assertReceipt(matchedReply, true, true, GENERATION, false);
      check(!matched.list.entries.containsKey("target") && matched.list.removes == 1
              && matched.list.tagReads == 1 && matched.list.gets == 2 && matched.list.readbackLockHeld,
          "matched object was not removed and verified");

      Fixture replaced = fixture(worker);
      Object replacement = entityProxy("replacement");
      replaced.list.entries.put("target", replacement);
      assertReceipt(dispatch(worker, removeRequest(replaced, GENERATION)), false, false, GENERATION, true);
      check(replaced.list.entries.get("target") == replacement && replaced.list.removes == 0 && replaced.list.tagReads == 0,
          "replacement was mutated or not preserved");

      Fixture absent = fixture(worker);
      assertReceipt(dispatch(worker, removeRequest(absent, GENERATION)), false, false, GENERATION, false);
      check(absent.list.entries.isEmpty() && absent.list.gets == 1 && absent.list.removes == 0,
          "absent tag did not remain absent without removal");

      Fixture stale = fixture(worker);
      stale.list.entries.put("target", stale.expected);
      Map<?,?> staleFailure = failure(dispatch(worker, removeRequest(stale, GENERATION + 1)), "STALE_WORKER_HANDLE");
      assertNotRemoved(staleFailure);
      check(Boolean.FALSE.equals(staleFailure.get("execution_state_unknown")), "stale generation was not a pre-dispatch refusal");
      check(stale.list.gets == 0 && stale.list.removes == 0 && stale.list.tagReads == 0,
          "stale generation called the collection");

      Fixture badHandles = fixture(worker);
      badHandles.list.entries.put("target", badHandles.expected);
      Map<String,Object> malformed = removeRequest(badHandles, GENERATION);
      malformed.put("expected_handle", Integer.valueOf(7));
      failure(dispatch(worker, malformed), "INVALID_REQUEST");
      check(badHandles.list.gets == 0 && badHandles.list.removes == 0,
          "malformed handle was not refused before collection access");
      Map<String,Object> missingCollection = removeRequest(badHandles, GENERATION);
      missingCollection.put("collection_handle", handleId());
      failure(dispatch(worker, missingCollection), "UNKNOWN_WORKER_HANDLE");
      check(badHandles.list.gets == 0 && badHandles.list.removes == 0,
          "unknown collection handle mutated or queried the registered collection");
      Map<String,Object> missingExpected = removeRequest(badHandles, GENERATION);
      missingExpected.put("expected_handle", handleId());
      failure(dispatch(worker, missingExpected), "UNKNOWN_WORKER_HANDLE");
      check(badHandles.list.gets == 0 && badHandles.list.removes == 0,
          "unknown expected-entity handle reached the collection");

      Fixture unresolved = fixture(worker);
      unresolved.list.entries.put("target", unresolved.expected);
      String unknownId = addUnknownRequest(worker);
      Map<String,Object> unknownRequest = removeRequest(unresolved, GENERATION);
      Map<?,?> unknownFailure = failure(dispatch(worker, unknownRequest), "EXECUTION_STATE_UNKNOWN");
      assertNotRemoved(unknownFailure);
      check(unresolved.list.gets == 0 && unresolved.list.removes == 0 && unresolved.list.tagReads == 0,
          "unresolved Worker operation reached the collection");
      mapField(worker, "requests").remove(unknownId);
      mapField(worker, "requests").remove(unknownRequest.get("request_id"));

      Fixture active = fixture(worker);
      active.list.entries.put("target", active.expected);
      String modelId = handleId();
      mapField(worker, "handles").put(modelId, blockingModelProxy(entered, proceed));
      Map<String,Object> activeCall = new LinkedHashMap<>();
      activeCall.put("type", "call");
      activeCall.put("request_id", "active-call-" + UUID.randomUUID());
      activeCall.put("generation", GENERATION);
      activeCall.put("handle", modelId);
      activeCall.put("method", "label");
      activeCall.put("args", Collections.emptyList());
      Future<Map<String,Object>> running = submitter.submit(() -> dispatch(worker, activeCall));
      check(entered.await(5, TimeUnit.SECONDS), "control request never entered the blocking model proxy");
      Object runningState = mapField(worker, "requests").get(activeCall.get("request_id"));
      check("RUNNING".equals(field(runningState.getClass(), "status").get(runningState)),
          "control request was not active before conditional removal");
      Map<?,?> busyFailure = failure(dispatch(worker, removeRequest(active, GENERATION)), "ENGINE_BUSY");
      assertNotRemoved(busyFailure);
      check(active.list.gets == 0 && active.list.removes == 0 && active.list.tagReads == 0,
          "active Worker operation did not block collection access");
      proceed.countDown();
      check("SUCCEEDED".equals(running.get(5, TimeUnit.SECONDS).get("status")),
          "blocking control request did not finish cleanly");

      for (String mode : Arrays.asList("remove_throws", "tags_throws", "invalid_tags", "over_bound_tags",
          "readback_get_throws", "tags_absent_get_nonnull", "tags_present_get_null")) {
        Fixture failed = fixture(worker);
        failed.list.entries.put("target", failed.expected);
        failed.list.failure = mode;
        if (mode.equals("invalid_tags")) failed.list.tagsOverride = new String[] { "" };
        if (mode.equals("tags_absent_get_nonnull")) {
          failed.list.readbackOverride = true;
          failed.list.readbackValue = entityProxy("readback replacement");
        }
        if (mode.equals("tags_present_get_null")) {
          failed.list.tagsOverride = new String[] { "target" };
          failed.list.readbackOverride = true;
        }
        if (mode.equals("over_bound_tags")) {
          failed.list.tagsOverride = new String[65537];
          Arrays.fill(failed.list.tagsOverride, "other");
        }
        Map<String,Object> failedRequest = removeRequest(failed, GENERATION);
        Map<String,Object> reply = dispatch(worker, failedRequest);
        assertUnknown(reply, mode, mode.equals("tags_absent_get_nonnull"));
        check(failed.list.removes == 1, mode + " did not exercise the removal attempt");
        check(failed.list.entries.isEmpty(), mode + " fixture did not preserve its post-attempt state");
        if (!mode.equals("remove_throws"))
          check(failed.list.tagReads == 1, mode + " did not exercise tag verification");
        if (mode.equals("readback_get_throws") || mode.startsWith("tags_absent_")
            || mode.startsWith("tags_present_"))
          check(failed.list.gets == 2 && failed.list.readbackLockHeld,
              mode + " did not perform a locked post-remove get readback");
        // Each failure is a separate synthetic scenario; retain the real UNKNOWN
        // guard in production, but clear this fixture's state before the next.
        mapField(worker, "requests").remove(failedRequest.get("request_id"));
      }
    } finally {
      proceed.countDown();
      submitter.shutdownNow();
      try {
        check(submitter.awaitTermination(5, TimeUnit.SECONDS), "submission executor did not terminate");
      } finally {
        closeWorker(worker);
      }
    }
    System.out.println("JAVA_CONDITIONAL_ENTITY_REMOVAL_PASS");
  }
}
'''
    classes = tmp_path / "conditional-removal-classes"
    classes.mkdir()
    harness = tmp_path / "ConditionalRemovalHarness.java"
    harness.write_text(harness_source.strip() + "\n", encoding="utf-8")
    classpath = os.pathsep.join(str(path) for path in jars)
    compile_result = subprocess.run(
        [str(javac), "--release", "11", "-encoding", "UTF-8", "-classpath", classpath,
         "-d", str(classes), str(WORKER_SOURCE), str(harness)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr
    execution = subprocess.run(
        [str(java), "-cp", str(classes) + os.pathsep + classpath,
         "ConditionalRemovalHarness", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert execution.returncode == 0, execution.stdout + execution.stderr
    assert execution.stdout.strip() == "JAVA_CONDITIONAL_ENTITY_REMOVAL_PASS"


def _conditional_remove_receipt(generation, *, removed=False,
                                tag_absent_after_remove=False, replaced=False):
    return {
        "removed": removed,
        "tag_absent_after_remove": tag_absent_after_remove,
        "replaced": replaced,
        "generation": generation,
        "exclusion_scope": "worker_request_admission_lock",
        "cross_client_cas": False,
    }


@pytest.mark.parametrize(("name", "receipt"), [
    ("matched", _conditional_remove_receipt(17, removed=True, tag_absent_after_remove=True)),
    ("replaced", _conditional_remove_receipt(17, replaced=True)),
    ("absent", _conditional_remove_receipt(17)),
])
def test_remove_if_same_entity_wrapper_payload_timeouts_and_structured_receipts(
    tmp_path, monkeypatch, name, receipt,
):
    worker = _lease_test_worker(tmp_path)
    collection_id, expected_id = f"h-{uuid.uuid4()}", f"h-{uuid.uuid4()}"
    collection = java_worker.RemoteJava(worker, collection_id, worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, expected_id, worker.generation, "com.comsol.model.ModelEntity")
    request_id, rpc_timeout_s = f"conditional-{name}-request", 2.75
    observed = []

    def fake_submit(kind, payload, **kwargs):
        observed.append((kind, dict(payload), dict(kwargs)))
        return {
            "ok": True, "request_id": request_id, "type": kind, "status": "SUCCEEDED",
            "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3",
            "result": dict(receipt),
        }

    monkeypatch.setattr(worker, "submit", fake_submit)
    result = worker.remove_if_same_entity(
        collection, "target", expected, request_id=request_id, rpc_timeout_s=rpc_timeout_s,
    )
    assert result == receipt
    assert observed == [(
        "g2_remove_if_same_entity",
        {"collection_handle": collection_id, "tag": "target",
         "expected_handle": expected_id, "generation": worker.generation},
        {"request_id": request_id, "rpc_timeout_s": rpc_timeout_s},
    )]


@pytest.mark.parametrize(("bad_side", "bad_kind"), [
    ("collection", "cross_worker"), ("expected", "cross_worker"),
    ("collection", "stale_generation"), ("expected", "stale_generation"),
])
def test_remove_if_same_entity_rejects_cross_worker_and_stale_handles_before_submit(
    tmp_path, monkeypatch, bad_side, bad_kind,
):
    worker = _lease_test_worker(tmp_path)
    foreign_worker = _lease_test_worker(tmp_path / "foreign")
    collection = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntity")
    bad_worker = foreign_worker if bad_kind == "cross_worker" else worker
    bad_generation = worker.generation - 1 if bad_kind == "stale_generation" else worker.generation
    if bad_side == "collection":
        collection = java_worker.RemoteJava(bad_worker, collection._handle, bad_generation, collection.java_type)
    else:
        expected = java_worker.RemoteJava(bad_worker, expected._handle, bad_generation, expected.java_type)
    submitted = []
    monkeypatch.setattr(worker, "submit", lambda *args, **kwargs: submitted.append((args, kwargs)))

    with pytest.raises(JavaWorkerError):
        worker.remove_if_same_entity(collection, "target", expected, request_id="must-not-submit")
    assert submitted == []


@pytest.mark.parametrize("damage", [
    "unknown_reply", "inconsistent_receipt", "claimed_absent_without_remove", "missing_key", "extra_key",
    "wrong_type", "wrong_scope", "cross_client_cas", "submit_timeout",
])
@pytest.mark.parametrize("contextual", [False, True], ids=["no-context", "separate-contexts"])
def test_remove_if_same_entity_unknown_fences_later_calls(
    tmp_path, monkeypatch, damage, contextual,
):
    worker = _lease_test_worker(tmp_path)
    collection = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntity")
    request_id = f"conditional-{damage}"
    submitted = []
    from comsol_mcp._domain_outcome import current_witness

    assert getattr(worker._operation_context, "value", None) is None
    assert current_witness() is None

    def fake_submit(kind, payload, **kwargs):
        submitted.append((kind, dict(payload), dict(kwargs)))
        if len(submitted) > 1:
            return {
                "ok": True, "request_id": kwargs.get("request_id"), "type": kind,
                "status": "SUCCEEDED", "queued_at_ms": "4", "started_at_ms": "5",
                "completed_at_ms": "6",
                "result": _conditional_remove_receipt(worker.generation),
            }
        if damage == "submit_timeout":
            raise java_worker.JavaWorkerTimeout(
                "synthetic conditional-removal timeout",
                reply={"status": "UNKNOWN", "execution_state_unknown": True,
                       "safe_retry": False, "request_id": request_id},
            )
        if damage == "unknown_reply":
            return {"ok": False, "request_id": request_id, "type": kind,
                    "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False}
        malformed_receipt = _conditional_remove_receipt(
            worker.generation, removed=True, tag_absent_after_remove=True,
        )
        if damage == "inconsistent_receipt":
            malformed_receipt.update(removed=True, tag_absent_after_remove=False)
        elif damage == "claimed_absent_without_remove":
            malformed_receipt.update(removed=False, tag_absent_after_remove=True, replaced=False)
        elif damage == "missing_key":
            malformed_receipt.pop("cross_client_cas")
        elif damage == "extra_key":
            malformed_receipt["unexpected"] = False
        elif damage == "wrong_type":
            malformed_receipt["generation"] = True
        elif damage == "wrong_scope":
            malformed_receipt["exclusion_scope"] = "worker_only"
        elif damage == "cross_client_cas":
            malformed_receipt["cross_client_cas"] = True
        return {
            "ok": True, "request_id": request_id, "type": kind, "status": "SUCCEEDED",
            "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3",
            "result": malformed_receipt,
        }

    monkeypatch.setattr(worker, "submit", fake_submit)
    first_context = worker.operation_context(f"{request_id}-first") if contextual else nullcontext()
    with first_context, pytest.raises(JavaWorkerError) as raised:
        worker.remove_if_same_entity(collection, "target", expected, request_id=request_id, rpc_timeout_s=1)
    assert raised.value.reply.get("status") == "UNKNOWN"
    assert raised.value.reply.get("execution_state_unknown") is True
    assert raised.value.reply.get("safe_retry") is False
    assert len(submitted) == 1

    second_context = worker.operation_context(f"{request_id}-second") if contextual else nullcontext()
    with second_context, pytest.raises(JavaWorkerError) as blocked:
        worker.remove_if_same_entity(
            collection, "target", expected,
            request_id=f"{request_id}-valid-retry", rpc_timeout_s=1,
        )
    assert blocked.value.reply.get("status") == "UNKNOWN"
    assert blocked.value.reply.get("execution_state_unknown") is True
    assert blocked.value.reply.get("safe_retry") is False
    assert len(submitted) == 1


def test_remove_if_same_entity_predispatch_refusal_does_not_latch(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    collection = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntity")
    submitted = []

    def fake_submit(kind, payload, **kwargs):
        request_id = kwargs.get("request_id")
        submitted.append(request_id)
        if len(submitted) == 1:
            return {
                "ok": False, "request_id": request_id, "type": kind, "status": "FAILED",
                "source_operation_dispatched": False, "execution_state_unknown": False,
                "safe_retry": True,
                "failure": {"code": "CONDITIONAL_REMOVE_REFUSED",
                            "source_operation_dispatched": False,
                            "execution_state_unknown": False, "safe_retry": True},
            }
        return {
            "ok": True, "request_id": request_id, "type": kind, "status": "SUCCEEDED",
            "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3",
            "result": _conditional_remove_receipt(worker.generation),
        }

    monkeypatch.setattr(worker, "submit", fake_submit)
    with pytest.raises(JavaWorkerError) as refused:
        worker.remove_if_same_entity(collection, "target", expected, request_id="conditional-refusal")
    assert refused.value.execution_state_unknown is False
    assert refused.value.reply["source_operation_dispatched"] is False

    result = worker.remove_if_same_entity(
        collection, "target", expected, request_id="conditional-after-refusal",
    )
    assert result == _conditional_remove_receipt(worker.generation)
    assert submitted == ["conditional-refusal", "conditional-after-refusal"]


def test_handle_lease_quarantines_after_prior_conditional_remove_unknown(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    collection = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntity")
    request_id = "conditional-unknown-before-lease"

    def malformed_remove(kind, _payload, **_kwargs):
        return {
            "ok": True, "request_id": request_id, "type": kind, "status": "SUCCEEDED",
            "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3",
            "result": _conditional_remove_receipt(
                worker.generation, removed=True,
            ),
        }

    with monkeypatch.context() as removal_patch:
        removal_patch.setattr(worker, "submit", malformed_remove)
        with pytest.raises(JavaWorkerError) as raised:
            worker.remove_if_same_entity(collection, "target", expected, request_id=request_id)
    assert raised.value.reply.get("execution_state_unknown") is True

    release_frames = []
    _install_handle_lease_transport(worker, monkeypatch, release_frames)
    handle = f"h-{uuid.uuid4()}"
    with java_worker.handle_lease(worker):
        _lease_test_make_handle(worker, handle)

    assert release_frames == []
    owner = worker._leased_handle_owners[handle]
    assert owner.quarantined is True
    assert "unresolved_worker_state" in owner.quarantine_reasons


def test_concurrent_conditional_removals_serialize_through_unknown_classification(tmp_path, monkeypatch):
    worker = _lease_test_worker(tmp_path)
    collection = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntityList")
    expected = java_worker.RemoteJava(worker, f"h-{uuid.uuid4()}", worker.generation, "com.comsol.model.ModelEntity")
    first_request = "conditional-concurrent-first"
    second_request = "conditional-concurrent-second"
    first_submitted = threading.Event()
    allow_first_result = threading.Event()
    second_gate_attempted = threading.Event()
    submitted = []
    outcomes = {}

    class ObservedReentrantGate:
        def __init__(self):
            self._lock = threading.RLock()

        def __enter__(self):
            if threading.current_thread().name == "conditional-remove-second":
                second_gate_attempted.set()
            self._lock.acquire()
            return self

        def __exit__(self, *_args):
            self._lock.release()

    worker.__dict__["_conditional_remove_gate"] = ObservedReentrantGate()

    def fake_submit(kind, _payload, **kwargs):
        request_id = kwargs.get("request_id")
        submitted.append(request_id)
        if request_id == first_request:
            first_submitted.set()
            if not allow_first_result.wait(5):
                raise AssertionError("first conditional-removal reply was not released")
            result = _conditional_remove_receipt(
                worker.generation, removed=True,
            )
        else:
            result = _conditional_remove_receipt(worker.generation)
        return {
            "ok": True, "request_id": request_id, "type": kind, "status": "SUCCEEDED",
            "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3",
            "result": result,
        }

    monkeypatch.setattr(worker, "submit", fake_submit)

    def remove(request_id):
        try:
            outcomes[request_id] = worker.remove_if_same_entity(
                collection, "target", expected, request_id=request_id,
            )
        except BaseException as exc:
            outcomes[request_id] = exc

    first = threading.Thread(target=remove, args=(first_request,), name="conditional-remove-first")
    second = threading.Thread(target=remove, args=(second_request,), name="conditional-remove-second")
    first.start()
    assert first_submitted.wait(5)
    second.start()
    second_waiting_on_gate = second_gate_attempted.wait(5)
    allow_first_result.set()
    first.join(5)
    second.join(5)

    assert second_waiting_on_gate
    assert not first.is_alive() and not second.is_alive()
    assert submitted == [first_request]
    assert isinstance(outcomes[first_request], JavaWorkerError)
    assert outcomes[first_request].reply.get("execution_state_unknown") is True
    assert isinstance(outcomes[second_request], JavaWorkerError)
    assert outcomes[second_request].reply.get("execution_state_unknown") is True


def test_request_worker_handles_quarantines_both_conditional_removal_owners(tmp_path):
    """The canonical private command fields must both participate in cross-lease quarantine."""
    worker = _lease_test_worker(tmp_path)
    collection_id, expected_id = f"h-{uuid.uuid4()}", f"h-{uuid.uuid4()}"
    collection_owner = java_worker._HandleLeaseState(worker, worker.generation, 101, object())
    expected_owner = java_worker._HandleLeaseState(worker, worker.generation, 202, object())
    worker.__dict__["_leased_handle_owners"] = {
        collection_id: collection_owner,
        expected_id: expected_owner,
    }
    body = {
        "type": "g2_remove_if_same_entity",
        "collection_handle": collection_id,
        "tag": "target",
        "expected_handle": expected_id,
        "generation": worker.generation,
    }

    expected_handles = {collection_id, expected_id}
    assert java_worker._request_worker_handles(body) == expected_handles
    java_worker._begin_handle_lease_request(worker, "conditional-cross-lease", body)
    try:
        active = worker.__dict__["_active_handle_requests"]["conditional-cross-lease"]
        assert active["handles"] == expected_handles
        for owner in (collection_owner, expected_owner):
            assert owner.quarantined is True
            assert "handle_owned_by_other_lease" in owner.quarantine_reasons
    finally:
        java_worker._complete_handle_lease_request(worker, "conditional-cross-lease")


# ---------------------------------------------------------------------------
# R44-1 (2026-12-05): pre-invocation Worker gate refusals are determinate
# ---------------------------------------------------------------------------

R44_GATE_PROBE_HARNESS = r'''
package comsol_mcp.worker_java;

import com.comsol.model.ModelEntity;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;
import sun.misc.Unsafe;

/**
 * R44-1: exercises the production execute() dispatcher and its pre-invocation
 * gates against the real compiled Worker, with no live COMSOL server.
 *
 * The proxy handler is the negative control: a refused name must never reach
 * it, and a SecurityException it raises from inside Method.invoke(...) must
 * keep the conservative UNKNOWN boundary even though its message reads
 * METHOD_REJECTED.
 */
public final class R44GateRefusalHarness {
  private static void check(boolean value, String message) {
    if (!value) throw new AssertionError(message);
  }

  private static Object allocateWithoutConstructor() throws Exception {
    Field field = Unsafe.class.getDeclaredField("theUnsafe");
    field.setAccessible(true);
    return ((Unsafe) field.get(null)).allocateInstance(PersistentComsolWorker.class);
  }

  private static void setField(Object target, String name, Object value) throws Exception {
    Field field = PersistentComsolWorker.class.getDeclaredField(name);
    field.setAccessible(true);
    field.set(target, value);
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> dispatch(Object worker, Map<String, Object> request) throws Exception {
    Class<?> stateClass = Class.forName("comsol_mcp.worker_java.PersistentComsolWorker$RequestState");
    Constructor<?> ctor = stateClass.getDeclaredConstructor(String.class, String.class, String.class);
    ctor.setAccessible(true);
    Object state = ctor.newInstance("r44-request", String.valueOf(request.get("type")), "r44-hash");
    Method execute = PersistentComsolWorker.class.getDeclaredMethod("execute", stateClass, Map.class);
    execute.setAccessible(true);
    execute.invoke(worker, state, request);
    Method snapshot = stateClass.getDeclaredMethod("snapshot");
    snapshot.setAccessible(true);
    return (Map<String, Object>) snapshot.invoke(state);
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> failureOf(Map<String, Object> reply) {
    Object failure = reply.get("failure");
    check(failure instanceof Map, "reply carries no failure mapping: " + reply);
    return (Map<String, Object>) failure;
  }

  private static Map<String, Object> callRequest(String method, List<Object> args) {
    Map<String, Object> request = new HashMap<>();
    request.put("type", "call");
    request.put("generation", Long.valueOf(7));
    request.put("handle", "h1");
    request.put("method", method);
    request.put("args", args);
    return request;
  }

  public static void main(String[] args) throws Exception {
    final List<String> invoked = new ArrayList<>();
    Object entity = Proxy.newProxyInstance(ModelEntity.class.getClassLoader(),
        new Class<?>[] {ModelEntity.class}, (proxy, method, values) -> {
          String name = method.getName();
          invoked.add(name + "/" + (values == null ? 0 : values.length));
          if ("label".equals(name)) throw new SecurityException("METHOD_REJECTED");
          return null;
        });

    Object worker = allocateWithoutConstructor();
    setField(worker, "generation", new AtomicLong(7));
    setField(worker, "connected", Boolean.TRUE);
    Map<String, Object> handles = new ConcurrentHashMap<>();
    handles.put("h1", entity);
    setField(worker, "handles", handles);

    // 1. Pre-invocation gate: 'status' is not in METHODS.
    Map<String, Object> preReply = dispatch(worker, callRequest("status", new ArrayList<Object>()));
    Map<String, Object> preFailure = failureOf(preReply);
    check("FAILED".equals(preReply.get("status")), "pre-invocation reply status");
    check("METHOD_REJECTED".equals(preFailure.get("code")), "pre-invocation code");
    check(Boolean.FALSE.equals(preFailure.get("execution_state_unknown")),
        "pre-invocation refusal must be determinate");
    check(Boolean.FALSE.equals(preFailure.get("post_dispatch")), "pre-invocation post_dispatch");
    check(Boolean.FALSE.equals(preFailure.get("safe_retry")), "pre-invocation safe_retry");
    check(Boolean.TRUE.equals(preFailure.get("allowlist_rejected")), "pre-invocation allowlist_rejected");
    check(Boolean.TRUE.equals(preFailure.get("pre_invocation_refusal")), "pre-invocation marker");
    check(String.valueOf(preFailure.get("message")).startsWith("SecurityException: METHOD_REJECTED"),
        "pre-invocation message shape: " + preFailure.get("message"));
    check(invoked.isEmpty(), "pre-invocation gate reached reflection: " + invoked);

    // 2. Post-invocation SecurityException whose message says METHOD_REJECTED.
    Map<String, Object> postReply = dispatch(worker, callRequest("label", new ArrayList<Object>()));
    Map<String, Object> postFailure = failureOf(postReply);
    check("ENGINE_CALL_FAILED".equals(postFailure.get("code")),
        "post-invocation code: " + postFailure.get("code"));
    check(Boolean.TRUE.equals(postFailure.get("execution_state_unknown")),
        "a post-invocation SecurityException must keep the UNKNOWN boundary");
    check(postFailure.get("allowlist_rejected") == null,
        "a post-invocation throwable must not be marked as an allow-list refusal");
    check(invoked.contains("label/0"), "post-invocation did not reach reflection: " + invoked);

    // 3. The modelutil allow-list gate is pre-invocation too.
    Map<String, Object> modelUtilRequest = new HashMap<>();
    modelUtilRequest.put("type", "modelutil");
    modelUtilRequest.put("method", "status");
    modelUtilRequest.put("args", new ArrayList<Object>());
    Map<String, Object> muFailure = failureOf(dispatch(worker, modelUtilRequest));
    check("MODEL_UTIL_METHOD_REJECTED".equals(muFailure.get("code")), "modelutil refusal code");
    check(Boolean.FALSE.equals(muFailure.get("execution_state_unknown")), "modelutil determinate");
    check(Boolean.FALSE.equals(muFailure.get("post_dispatch")), "modelutil post_dispatch");
    check(Boolean.FALSE.equals(muFailure.get("safe_retry")), "modelutil safe_retry");
    check(Boolean.TRUE.equals(muFailure.get("allowlist_rejected")), "modelutil allowlist_rejected");

    // 4. Receiver/arity gates stay pre-invocation and never reach reflection.
    int baseline = invoked.size();
    Map<String, Object> arityFailure = failureOf(
        dispatch(worker, callRequest("identifier", java.util.Arrays.<Object>asList("x"))));
    check("METHOD_REJECTED".equals(arityFailure.get("code")), "arity gate code");
    check(Boolean.FALSE.equals(arityFailure.get("execution_state_unknown")), "arity gate determinate");
    check(invoked.size() == baseline, "arity gate reached reflection: " + invoked);

    System.out.println("R44_GATE_REFUSAL_HARNESS_PASS");
  }
}
'''


def test_r44_1_pre_invocation_gate_refusals_are_determinate_and_post_invocation_stays_unknown(tmp_path):
    """Compile and dispatch the production Java path with COMSOL API proxies only."""
    javac = JDK11 / "bin" / JAVAC_NAME
    java = JDK11 / "bin" / ("java.exe" if sys.platform == "win32" else "java")
    api_dir = COMSOL_ROOT / "apiplugins"
    jars = sorted(api_dir.glob("*.jar")) if api_dir.is_dir() else []
    if not javac.is_file() or not java.is_file() or not jars:
        pytest.skip("NOT_RUN: Corretto 11 and COMSOL API jars unavailable for the R44-1 gate harness")
    assert len(jars) == 35, f"expected the 35 installed COMSOL API jars, found {len(jars)}"

    classes = tmp_path / "r44-gate-refusal-classes"
    classes.mkdir()
    harness = tmp_path / "R44GateRefusalHarness.java"
    harness.write_text(R44_GATE_PROBE_HARNESS.strip() + "\n", encoding="utf-8")
    classpath = os.pathsep.join(str(path) for path in jars)
    compile_result = subprocess.run(
        [str(javac), "--release", "11", "-encoding", "UTF-8", "-classpath", classpath,
         "-d", str(classes), str(WORKER_SOURCE), str(harness)],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
    )
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr

    execution = subprocess.run(
        [str(java), "-cp", str(classes) + os.pathsep + classpath,
         "comsol_mcp.worker_java.R44GateRefusalHarness"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert execution.returncode == 0, execution.stdout + execution.stderr
    assert execution.stdout.strip() == "R44_GATE_REFUSAL_HARNESS_PASS"


def test_r44_1_methods_allowlist_stays_closed_and_exactly_252_names():
    """R44-1 must not widen the allow-list to make the refusals disappear."""
    methods = _allowlist_block("METHODS")
    assert len(methods) == 252, f"METHODS distinct name count changed: {len(methods)}"
    for name in ("status", "message", "isBuilt", "errors", "warnings"):
        assert name not in methods, f"{name!r} must remain absent from Java METHODS"
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    assert "private static final class WorkerGateRejection extends SecurityException" in source
    assert 'throw new WorkerGateRejection("METHOD_REJECTED")' in source
    assert 'throw new WorkerGateRejection("MODEL_UTIL_METHOD_REJECTED")' in source
    assert "throw new SecurityException(" not in source


def test_worker_release_and_compilation_cache_identity(tmp_path):
    root = tmp_path / "COMSOLv2027" / "Multiphysics_copy1"
    sibling = root.with_name("Multiphysics")
    jdk = tmp_path / "jdk"
    other_jdk = tmp_path / "other-jdk"
    for home in (jdk, other_jdk):
        home.mkdir()
        (home / "release").write_text('JAVA_VERSION="21.0.13.1"')
    for install in (root, sibling):
        install.mkdir(parents=True)
        (install / "readme.txt").write_text("COMSOL 2027.0.0.305 README\n", encoding="utf-8-sig")

    def fingerprint(install=root, home=jdk):
        return JavaWorkerPaths(install, home).compilation_cache_fingerprint(b"source", "manifest", "jar")

    key, receipt = fingerprint()
    assert receipt["comsol_info"]["version_text"] == "2027.0.0.305"
    assert fingerprint(sibling)[0] != key
    assert fingerprint(home=other_jdk)[0] != key
    (root / "readme.txt").write_text("COMSOL 2027.0.0.310 README")
    assert fingerprint()[0] != key
    (root / "version.txt").write_text("existing version")
    assert JavaWorkerPaths(root, jdk).comsol_version_info() == {"version_text": "existing version"}
    assert not java_worker._d2_observed_version_matches("2027.0.0.305")
    assert java_worker._d2_observed_version_matches("6.4.0.293")


def test_worker_release_preserves_legacy_path_fallback():
    paths = JavaWorkerPaths(Path("COMSOL64/Multiphysics"), Path("jdk"))
    assert paths.comsol_version_info()["version_text"] == "6.4"
