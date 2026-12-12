import asyncio
import errno
import json
from urllib.error import HTTPError, URLError

import pytest

from comsol_mcp import _control_client as client


@pytest.mark.parametrize("route", ["project.create", "operation_call", "registry_call"])
def test_project_idempotency_fallback_preserves_explicit_conflicts(monkeypatch, route):
    monkeypatch.setattr(client, "ensure_control", lambda: {})
    monkeypatch.setattr(client, "_request", lambda endpoint, body, timeout: body)
    args = {"idempotency_key": "from-body"}
    payload = args if route == "project.create" else {"operation_id": "project.create", "arguments": args}
    assert client.dispatch(route, payload, {})["execution"]["idempotency_key"] == "from-body"
    conflict = client.dispatch(route, payload, {"idempotency_key": "outer"})
    assert conflict["execution"]["idempotency_key"] == "outer"
    assert args["idempotency_key"] == "from-body"


@pytest.mark.parametrize("route,wait,rpc,effective", [
    ("job_wait", 60, None, 60), ("job.wait", 60, 5, 5), ("operation_call", 90, 0, 0),
    ("registry_call", 600, None, 300), ("job_wait", None, 10, 10),
])
def test_wait_fits_transport_without_replaying(monkeypatch, route, wait, rpc, effective):
    monkeypatch.setattr(client, "ensure_control", lambda: {})
    calls = []
    def request(endpoint, body, timeout):
        calls.append((body, timeout))
        return {"success": True, "data": {"wait_expired": True, "job_id": "original"}}
    monkeypatch.setattr(client, "_request", request)
    args = {"job_id": "original", "timeout_s": wait}
    payload = {"operation_id": "job.wait", "arguments": args} if route.endswith("_call") else args
    execution = {"project_id": "p"}
    if rpc is not None:
        execution["rpc_timeout_s"] = rpc
    result = client.dispatch(route, payload, execution)
    assert result["data"] == {"wait_expired": True, "job_id": "original"}
    (body, timeout), = calls
    sent = body["arguments"]
    assert sent.get("arguments", sent)["timeout_s"] == effective
    assert timeout >= effective + 5
    assert args["timeout_s"] == wait


def _healthy():
    return {"success": True, "data": {"code_identity": client.LOADED_CODE_IDENTITY,
                                      "control_pid": 1234, "control_start_epoch_ms": 202}}


@pytest.fixture
def private_log_preflight(monkeypatch):
    """These transport/flag tests already stub home and endpoint admission.

    Model the new log admission too; full real helper wiring is tested in
    test_control_privacy with its explicit synthetic Windows ACL backend.
    """
    from comsol_mcp import _control_privacy
    def admitted(home, launch):
        with (home / 'control.log').open('ab') as stream:
            return launch(stream)
    monkeypatch.setattr(_control_privacy, 'with_log', admitted)


def _write_endpoint(home):
    endpoint = {
        "pid": 1234,
        "port": 4321,
        "process_start_epoch_ms": 202,
        "token": "private-token-must-not-leak",
    }
    (home / "control.json").write_text(json.dumps(endpoint), encoding="utf-8")
    return endpoint


def _assert_not_submitted(result, request_id="r", idempotency_key="k"):
    assert result["success"] is False
    assert result["error"]["code"] == "CONTROL_REQUEST_NOT_SUBMITTED"
    assert result["error"]["safe_retry"] is False
    assert result["execution"] == {
        "request_id": request_id,
        "idempotency_key": idempotency_key,
    }
    assert result["data"] == {
        "status": "NOT_SUBMITTED",
        "operation_dispatched": False,
        "execution_state_unknown": False,
        "dispatch_stage": "pre_dispatch",
        "control_startup_outcome": "UNRESOLVED",
    }


@pytest.mark.parametrize('locator',['',r'C:\private\locator.json'])
def test_explicit_scm_locator_non_windows_is_attach_only_before_home(monkeypatch,locator):
    from comsol_mcp import _windows_scm_endpoint as scm
    from types import SimpleNamespace
    monkeypatch.setenv(scm.ENV,locator)
    monkeypatch.setattr(scm,'os',SimpleNamespace(name='posix'))
    monkeypatch.setattr(client,'control_home',lambda:pytest.fail('SCM mode touched default home'))
    monkeypatch.setattr(client,'_request',lambda *a:pytest.fail('native source not verified'))
    monkeypatch.setattr(client,'_spawn_control_daemon',lambda *a:pytest.fail('SCM mode spawned daemon'))
    result=client.dispatch('project.inspect',{},dict(request_id='r',idempotency_key='k'))
    assert result['data']['status']=='NOT_SUBMITTED'
    assert result['data']['control_startup_outcome']=='NOT_ATTEMPTED'
    assert result['execution']==dict(request_id='r',idempotency_key='k')


def test_transport_lost_response_never_resubmits_and_retains_identity(monkeypatch):
    calls = []
    monkeypatch.setattr(client, "ensure_control", lambda: {"port": 1234, "token": "secret"})
    def lost(*args):
        calls.append(args)
        raise TimeoutError("secret transport detail")
    monkeypatch.setattr(client, "_request", lost)
    result = client.dispatch("run_study", {}, {"request_id": "r", "idempotency_key": "k", "rpc_timeout_s": 0})
    assert len(calls) == 1
    assert result["data"]["status"] == "UNKNOWN"
    assert result["execution"] == {"request_id": "r", "idempotency_key": "k"}
    assert result["error"]["safe_retry"] is False
    assert "secret" not in str(result)


def test_invalid_wait_budget_rejects_before_service_start(monkeypatch):
    monkeypatch.setattr(client, "ensure_control", lambda: (_ for _ in ()).throw(AssertionError("must not start")))
    for invalid in (-1, True, None, "30", 301):
        assert client.dispatch("run_study", {}, {"rpc_timeout_s": invalid})["error"]["code"] == "INVALID_REQUEST"


def test_live_unresponsive_control_is_not_replaced(monkeypatch, tmp_path):
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: {"pid": 1234})
    monkeypatch.setattr(client, "_request", lambda *args: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(client, "_alive", lambda *args: True)
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("replacement")))
    import pytest
    with pytest.raises(RuntimeError, match="no replacement"):
        client.ensure_control()


def test_control_pid_reuse_is_not_treated_as_the_published_daemon(monkeypatch):
    monkeypatch.setattr(client, "process_identity", lambda pid: {"alive": True, "start_epoch_ms": 202})
    assert client._alive(1234, expected_start_epoch_ms=202) is True
    assert client._alive(1234, expected_start_epoch_ms=201) is False


def test_live_control_with_failed_health_probe_is_not_replaced(monkeypatch, tmp_path):
    # Deterministic success:false from the health probe must share the same
    # liveness gate as a transport exception: a still-live published pid/birth
    # blocks any replacement spawn.
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202})
    monkeypatch.setattr(client, "_request", lambda *args: {"success": False})
    monkeypatch.setattr(client, "_alive", lambda *args: True)
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("replacement")))
    with pytest.raises(RuntimeError, match="no replacement"):
        client.ensure_control()


def test_dead_endpoint_with_failed_health_probe_keeps_spawn_route(monkeypatch, tmp_path):
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    endpoint = {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202}
    monkeypatch.setattr(client, "_read_endpoint", lambda home: endpoint)
    probes = []
    def fake_request(target, payload, timeout):
        probes.append(payload["operation"])
        return {"success": False} if len(probes) == 1 else _healthy()
    monkeypatch.setattr(client, "_request", fake_request)
    monkeypatch.setattr(client, "_alive", lambda *args: False)
    spawns = []
    monkeypatch.setattr(client.subprocess, "Popen", lambda command, **kwargs: spawns.append(command))
    assert client.ensure_control() is endpoint
    assert len(spawns) == 1


def test_healthy_existing_auto_control_is_attached_without_spawn(monkeypatch, tmp_path):
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    endpoint = {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202}
    monkeypatch.setattr(client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(client, "_request", lambda *args: _healthy())
    monkeypatch.setattr(client, "_alive", lambda *args: pytest.fail("healthy attachment must not consult liveness"))
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("healthy daemon must be attached"))
    assert client.ensure_control() is endpoint


@pytest.mark.parametrize("identity", [None, "sha256:" + "0" * 64], ids=["missing", "mismatch"])
def test_auto_control_refuses_unproven_code_identity_without_replacement(monkeypatch, tmp_path, identity):
    endpoint = {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202}
    health = {"success": True, "data": {"control_pid": 1234, "control_start_epoch_ms": 202}}
    if identity is not None:
        assert identity != client.LOADED_CODE_IDENTITY
        health["data"]["code_identity"] = identity
    calls = []
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(client, "_request", lambda _endpoint, payload, _timeout: calls.append(payload["operation"]) or health)
    monkeypatch.setattr(client, "_alive", lambda *args: pytest.fail("identity mismatch must not proceed to replacement"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: pytest.fail("identity mismatch must not spawn"))
    with pytest.raises(client.ControlCodeIdentityError):
        client.ensure_control()
    assert calls == ["session_health"]


def test_spawn_control_uses_lexical_virtualenv_interpreter(monkeypatch, tmp_path):
    base = tmp_path / "base-python"
    base.touch()
    executable = tmp_path / "venv" / "python"
    executable.parent.mkdir()
    executable.symlink_to(base)
    calls = []
    monkeypatch.setattr(client.sys, "executable", str(executable))
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    monkeypatch.setattr(client.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs)))

    client._spawn_control_daemon(tmp_path, object())

    assert calls[0][0][0] == str(executable)
    assert calls[0][0][0] != str(executable.resolve())


def test_healthy_existing_windows_control_is_attached_without_spawn(monkeypatch, tmp_path):
    endpoint = {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202}
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: True)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(client, "_request", lambda *args: _healthy())
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("healthy daemon must be attached")))
    assert client.ensure_control() is endpoint


def test_windows_spawn_requests_breakaway_detached_process_group(monkeypatch, tmp_path, private_log_preflight):
    endpoint = {"pid": 1234, "port": 4321, "token": "secret", "process_start_epoch_ms": 202}
    popen_calls = []

    class Child:
        pass

    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: True)
    reads = iter([None, endpoint])
    monkeypatch.setattr(client, "_read_endpoint", lambda home: next(reads))
    monkeypatch.setattr(client, "_request", lambda *args: _healthy())
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: popen_calls.append((args, kwargs)) or Child())
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    assert client.ensure_control() is endpoint
    assert len(popen_calls) == 1
    args, kwargs = popen_calls[0]
    assert args[0][1:] == ["-m", "comsol_mcp._control_daemon", "--home", str(tmp_path)]
    expected_flags = (
        client._WINDOWS_CREATE_BREAKAWAY_FROM_JOB
        | client._WINDOWS_DETACHED_PROCESS
        | client._WINDOWS_CREATE_NEW_PROCESS_GROUP
    )
    assert kwargs["creationflags"] == expected_flags
    assert "start_new_session" not in kwargs


def test_windows_breakaway_winerror_5_fails_closed_without_transport_fallback(monkeypatch, tmp_path, private_log_preflight):
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: True)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: None)
    calls = []

    def denied(*args, **kwargs):
        calls.append((args, kwargs))
        error = PermissionError("breakaway denied")
        error.winerror = 5
        raise error

    monkeypatch.setattr(client.subprocess, "Popen", denied)
    import pytest

    with pytest.raises(client.ControlStartupError, match="outside the MCP SDK Job"):
        client.ensure_control()
    assert len(calls) == 1
    expected_flags = (
        client._WINDOWS_CREATE_BREAKAWAY_FROM_JOB
        | client._WINDOWS_DETACHED_PROCESS
        | client._WINDOWS_CREATE_NEW_PROCESS_GROUP
    )
    assert calls[0][1]["creationflags"] == expected_flags
    assert "start_new_session" not in calls[0][1]


def test_dispatch_preserves_windows_prerequisite_as_not_submitted(monkeypatch, tmp_path, private_log_preflight):
    calls = []

    def denied(*args, **kwargs):
        calls.append((args, kwargs))
        error = PermissionError("breakaway denied")
        error.winerror = 5
        raise error

    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: True)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: None)
    monkeypatch.setattr(client.subprocess, "Popen", denied)
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("no health or operation request expected"))
    result = client.dispatch("server_connect", {}, {"request_id": "r", "idempotency_key": "k"})
    _assert_not_submitted(result)
    assert result["error"]["type"] == "ControlStartupError"
    assert "outside the MCP SDK Job" in result["error"]["message"]
    assert "python -m comsol_mcp._control_daemon --home" in result["error"]["action"]
    assert len(calls) == 1


def test_startup_timeout_is_not_submitted_without_claiming_no_control_effect(monkeypatch, tmp_path, private_log_preflight):
    spawn_calls = []
    popen_calls = []
    clock = iter((0.0, 16.0))
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: True)
    monkeypatch.setattr(client, "_read_endpoint", lambda _home: None)
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("no endpoint or operation RPC"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: spawn_calls.append(args) or object())
    monkeypatch.setattr(client.subprocess, "Popen", lambda *args, **kwargs: popen_calls.append((args, kwargs)) or pytest.fail("direct Popen forbidden"))
    monkeypatch.setattr(client.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(client.time, "sleep", lambda *_: pytest.fail("startup deadline should elapse immediately"))

    result = client.dispatch("session_start", {}, {"request_id": "r", "idempotency_key": "k"})

    _assert_not_submitted(result)
    assert result["error"]["type"] == "ControlStartupError"
    assert "did not become ready" in result["error"]["message"]
    assert "outside the MCP SDK Job" in result["error"]["action"]
    assert len(spawn_calls) == 1
    assert popen_calls == []


@pytest.mark.parametrize(
    "health_error",
    [
        pytest.param(URLError(PermissionError(errno.EPERM, "Operation not permitted")), id="sandbox-eperm"),
        pytest.param(TimeoutError("health timeout detail"), id="health-timeout"),
    ],
)
def test_health_preflight_failure_is_not_submitted_and_does_not_spawn(
    monkeypatch, tmp_path, health_error
):
    endpoint = _write_endpoint(tmp_path)
    request_operations = []
    alive_checks = []
    spawn_calls = []
    popen_calls = []

    def request(_endpoint, payload, _timeout):
        request_operations.append(payload["operation"])
        if payload["operation"] != "session_health":
            pytest.fail("the requested operation RPC must not be entered")
        raise health_error

    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "_alive",
        lambda pid, birth: alive_checks.append((pid, birth)) or True,
    )
    monkeypatch.setattr(
        client,
        "_spawn_control_daemon",
        lambda *args: spawn_calls.append(args) or pytest.fail("no replacement daemon"),
    )
    monkeypatch.setattr(
        client.subprocess,
        "Popen",
        lambda *args, **kwargs: popen_calls.append((args, kwargs)) or pytest.fail("Popen forbidden"),
    )

    result = client.dispatch(
        "model_load",
        {"artifact_id": "must-not-dispatch"},
        {"request_id": "r", "idempotency_key": "k", "rpc_timeout_s": 0},
    )

    _assert_not_submitted(result)
    assert request_operations == ["session_health"]
    assert alive_checks == [(endpoint["pid"], endpoint["process_start_epoch_ms"])]
    assert spawn_calls == []
    assert popen_calls == []
    assert result["error"]["type"] == "RuntimeError"
    assert result["error"]["message"] == "Control preflight failed; the requested operation was not submitted."
    assert "Operation not permitted" not in str(result)
    assert "health timeout detail" not in str(result)
    assert "private-token-must-not-leak" not in str(result)


def test_control_home_preflight_failure_is_not_submitted_and_redacts_detail(monkeypatch):
    monkeypatch.setattr(
        client,
        "control_home",
        lambda: (_ for _ in ()).throw(PermissionError("secret token detail")),
    )
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("no RPC expected"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: pytest.fail("no spawn expected"))

    result = client.dispatch("model_inspect", {}, {"request_id": "r", "idempotency_key": "k"})

    _assert_not_submitted(result)
    assert result["error"]["type"] == "PermissionError"
    assert result["error"]["message"] == "Control preflight failed; the requested operation was not submitted."
    assert "secret token detail" not in str(result)


def test_malformed_control_endpoint_is_not_submitted(monkeypatch, tmp_path):
    (tmp_path / "control.json").write_text("{malformed", encoding="utf-8")
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("no RPC expected"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: pytest.fail("no spawn expected"))

    result = client.dispatch("model_inspect", {}, {"request_id": "r", "idempotency_key": "k"})

    _assert_not_submitted(result)
    assert result["error"]["type"] == "JSONDecodeError"
    assert result["error"]["message"] == "Control preflight failed; the requested operation was not submitted."


@pytest.mark.parametrize(
    "failure_factory,expected_type",
    [
        pytest.param(lambda: HTTPError("http://127.0.0.1:4321/rpc", 503, "private HTTP detail", None, None), "HTTPError", id="http-error"),
        pytest.param(lambda: json.JSONDecodeError("private parse detail", "secret", 0), "JSONDecodeError", id="malformed-response"),
        pytest.param(lambda: RuntimeError("private runtime detail"), "RuntimeError", id="runtime-error"),
    ],
)
def test_operation_rpc_failures_after_successful_health_remain_unknown_once(
    monkeypatch, tmp_path, failure_factory, expected_type
):
    _write_endpoint(tmp_path)
    request_operations = []

    def request(_endpoint, payload, _timeout):
        operation = payload["operation"]
        request_operations.append(operation)
        if operation == "session_health":
            return _healthy()
        raise failure_factory()

    monkeypatch.setattr(client, "control_home", lambda: tmp_path)
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: pytest.fail("healthy daemon must not spawn"))

    result = client.dispatch(
        "run_study",
        {},
        {"request_id": "r", "idempotency_key": "k", "rpc_timeout_s": 0},
    )

    assert request_operations == ["session_health", "run_study"]
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["type"] == expected_type
    assert result["data"]["status"] == "UNKNOWN"
    assert result["execution"] == {"request_id": "r", "idempotency_key": "k"}
    assert result["error"]["safe_retry"] is False
    assert "private" not in str(result)
    assert "secret" not in str(result)


def test_public_mcp_adapter_preserves_pre_dispatch_envelope(monkeypatch, tmp_path):
    from comsol_mcp import _mcp_gateway
    from comsol_mcp._g2_tools import operation_call

    endpoint = _write_endpoint(tmp_path)
    request_operations = []
    monkeypatch.setattr(client, "control_home", lambda: tmp_path)

    def request(_endpoint, payload, _timeout):
        request_operations.append(payload["operation"])
        if payload["operation"] != "session_health":
            pytest.fail("public adapter dispatched after failed health")
        raise URLError(PermissionError(errno.EPERM, "Operation not permitted"))

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "_alive",
        lambda pid, birth: pid == endpoint["pid"] and birth == endpoint["process_start_epoch_ms"],
    )
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: pytest.fail("no replacement daemon"))
    monkeypatch.setattr(_mcp_gateway, "current_tool_profile", lambda: "full")
    monkeypatch.setattr(_mcp_gateway, "is_tool_published", lambda *args, **kwargs: True)

    class CaptureMCP:
        def __init__(self):
            self.tools = {}

        def add_tool(self, function, **options):
            self.tools[options.get("name") or function.__name__] = function

    mcp = CaptureMCP()
    _mcp_gateway.GatewayRegistry(mcp, dispatcher=client.dispatch).add_tool(operation_call)
    result = asyncio.run(
        mcp.tools["operation_call"](
            operation_id="model.load",
            arguments={"artifact_id": "must-not-dispatch"},
            execution={"request_id": "r", "idempotency_key": "k"},
        )
    )

    assert request_operations == ["session_health"]
    assert result.isError is True
    assert result.structuredContent["error"]["code"] == "CONTROL_REQUEST_NOT_SUBMITTED"
    assert result.structuredContent["execution"] == {"request_id": "r", "idempotency_key": "k"}
    assert result.structuredContent["data"]["status"] == "NOT_SUBMITTED"
    assert result.structuredContent["data"]["operation_dispatched"] is False
    assert result.structuredContent["data"]["execution_state_unknown"] is False
    assert result.structuredContent["data"]["dispatch_stage"] == "pre_dispatch"


@pytest.mark.parametrize("mode", ["attach-only", "auto"])
@pytest.mark.parametrize("changes", [
    {"pid": 0, "process_start_epoch_ms": 0}, {"pid": -1}, {"pid": 2**32},
    {"process_start_epoch_ms": 0}, {"process_start_epoch_ms": -1},
    {"process_start_epoch_ms": 2**53}, {"port": 0}, {"port": 65536},
    {"port": True}, {"token": ""}, {"token": None}, {"extra": "unexpected"},
])
def test_local_endpoint_file_rejects_invalid_shape_without_replacement(monkeypatch, tmp_path, mode, changes):
    endpoint = _write_endpoint(tmp_path)
    endpoint.update(changes)
    (tmp_path / "control.json").write_text(json.dumps(endpoint), encoding="utf-8")
    monkeypatch.delenv("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG", raising=False)
    monkeypatch.setenv("COMSOL_SERVER_MCP_CONTROL_MODE", mode)
    monkeypatch.setattr(client, "control_home", lambda **_kwargs: tmp_path)
    monkeypatch.setattr(client, "_is_windows", lambda: False)
    calls = []
    monkeypatch.setattr(client, "_request", lambda *args: calls.append("request"))
    monkeypatch.setattr(client, "_alive", lambda *args: calls.append("alive"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: calls.append("spawn"))

    result = client.dispatch("registry_list", {}, {"request_id": "r", "idempotency_key": "k"})
    assert result["error"]["code"] == "CONTROL_REQUEST_NOT_SUBMITTED"
    assert result["data"]["operation_dispatched"] is False
    assert result["error"]["safe_retry"] is False
    assert calls == []
    assert not (tmp_path / "control.log").exists()


@pytest.mark.parametrize("mode", ["attach-only", "auto"])
@pytest.mark.parametrize("pid,birth", [
    (0, 0), (0, 202), (-1, 202), (2**32, 202), (True, 202),
    (1234, 0), (1234, -1), (1234, 2**53), (1234, True),
])
def test_matching_invalid_endpoint_and_health_owner_is_never_accepted(monkeypatch, tmp_path, mode, pid, birth):
    # Bypass file admission to independently exercise the authenticated health gate.
    endpoint = {"pid": pid, "process_start_epoch_ms": birth, "port": 4321, "token": "test"}
    health = {"success": True, "data": {"code_identity": client.LOADED_CODE_IDENTITY,
                                        "control_pid": pid, "control_start_epoch_ms": birth}}
    monkeypatch.delenv("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG", raising=False)
    monkeypatch.setenv("COMSOL_SERVER_MCP_CONTROL_MODE", mode)
    monkeypatch.setattr(client, "control_home", lambda **_kwargs: tmp_path)
    monkeypatch.setattr(client, "_read_endpoint", lambda _home: endpoint)
    calls = []
    monkeypatch.setattr(client, "_request", lambda _endpoint, payload, _timeout: calls.append(payload["operation"]) or health)
    monkeypatch.setattr(client, "_alive", lambda *args: calls.append("alive"))
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: calls.append("spawn"))

    result = client.dispatch("registry_list", {}, {"request_id": "r", "idempotency_key": "k"})
    assert result["error"]["type"] == "ControlCodeIdentityError"
    assert result["data"]["operation_dispatched"] is False
    assert calls == ["session_health"]
    assert not (tmp_path / "control.log").exists()
    if mode == "attach-only":
        assert result["data"]["control_startup_outcome"] == "NOT_ATTEMPTED"


@pytest.mark.parametrize("pid,birth", [(1, 1), (2**32 - 1, 2**53 - 1)])
def test_owner_contract_accepts_bounded_positive_endpoints_and_health(tmp_path, pid, birth):
    endpoint = {"pid": pid, "process_start_epoch_ms": birth, "port": 65535, "token": "test"}
    (tmp_path / "control.json").write_text(json.dumps(endpoint), encoding="utf-8")
    assert client._read_endpoint(tmp_path) == endpoint
    health = {"data": {"code_identity": client.LOADED_CODE_IDENTITY,
                       "control_pid": pid, "control_start_epoch_ms": birth}}
    client._require_matching_code(health, endpoint)
