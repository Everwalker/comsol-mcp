import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from uuid import uuid4

import pytest

from comsol_mcp import _unified_native as native

ID = uuid4().hex
READY = dict(success=True, status="READY", instance_id=ID, code_identity=native.LOADED_CODE_IDENTITY)
OK = {"content": [{"type": "text", "text": "Model.mph"}]}
SESSION = "native_session"
JAVA = "native_java_shell"
START = {"action": "start"}
STOP = dict(action="stop", instance_id=ID, discard=True)
STATUS = dict(action="status", instance_id=ID)
CODE = dict(instance_id=ID, code="model.study().run()")


@pytest.fixture
def bridge(monkeypatch):
    run = Mock()
    run.return_value.stdout = json.dumps(READY)
    factory = Mock()
    backend = factory.return_value
    backend.call.return_value = OK
    monkeypatch.setattr(native.subprocess, "run", run)
    monkeypatch.setattr(native, "StdioBackend", factory)
    gateway = native.Native({k: ["ssh", k] for k in ("start", "status", "stop", "stdio")}, {})
    return gateway, run, factory, backend


def test_tools_and_forwarding(bridge):
    gateway, run, factory, backend = bridge
    mapping = {"java-shell": {"code": "1+1"}, "get-model-java-history": {},
               "get-agent-instructions": {}, "get-solver-log": {"lines": 10},
               "cancel-command": {}, "stop-command": {}}
    names = {SESSION} | {"native_" + k.replace("-", "_") for k in mapping}
    assert names == native.NAMES == {t.name for t in native.tools()}
    assert gateway.call(JAVA, CODE).isError
    assert gateway.call(SESSION, STATUS).isError
    run.assert_not_called()
    assert gateway.call(SESSION, START).structuredContent == READY
    assert run.call_args.kwargs["timeout"] == 180
    assert run.call_args.kwargs["input"] == "{}\n"
    factory.assert_called_once_with(["ssh", "stdio", ID], {})
    assert [c.args for c in backend.call.call_args_list] == [
        ("get-agent-instructions", {}), ("java-shell", {"code": "model.label()"})]
    assert gateway.call(SESSION, STATUS).structuredContent == READY
    assert run.call_args.kwargs["input"] == "{}\n"
    backend.call.return_value = dict(OK, isError=True, structuredContent={"x": 1})
    for official, params in mapping.items():
        name = "native_" + official.replace("-", "_")
        result = gateway.call(name, dict(params, instance_id=ID))
        backend.call.assert_called_with(official, params)
        assert result.isError and result.structuredContent == {"x": 1}
        assert result.content[0].text == "Model.mph"
    gateway.close()
    backend.close.assert_called_once()
    assert run.call_count == 2


@pytest.mark.parametrize("bad", ["A" * 32, ID[:-1], ID + "\n", None, "z" * 32])
def test_bad_start(bridge, bad):
    gateway, run, factory, _ = bridge
    run.return_value.stdout = json.dumps(dict(READY, instance_id=bad))
    assert gateway.call(SESSION, START).isError
    factory.assert_not_called()


def test_stop(bridge):
    gateway, run, _, backend = bridge
    gateway.call(SESSION, START)
    for bad in (STATUS, dict(STOP, discard=1), dict(STOP, instance_id=uuid4().hex)):
        assert gateway.call(SESSION, dict(bad, action="stop")).isError
    assert gateway.call(JAVA, dict(CODE, instance_id=uuid4().hex)).isError
    assert gateway.call(JAVA, dict(CODE, target="other")).isError
    assert run.call_count == 1 and backend.call.call_count == 2
    backend.close.assert_not_called()

    def stop(argv, **kwargs):
        backend.close.assert_called_once()
        assert argv == ["ssh", "stop"] and kwargs["timeout"] == 75
        assert json.loads(kwargs["input"]) == dict(instance_id=ID, discard=True)
        return Mock(stdout=json.dumps(dict(READY, status="STOPPED")))

    run.side_effect = stop
    assert not gateway.call(SESSION, STOP).isError
    assert gateway.call(JAVA, CODE).isError


def test_probe_deadline(bridge, monkeypatch):
    gateway, _, _, backend = bridge
    clock = Mock()
    clock.monotonic.return_value = 0
    clock.sleep.side_effect = lambda seconds: setattr(clock.monotonic, "return_value",
                                                       clock.monotonic() + seconds)
    monkeypatch.setattr(native, "time", clock)
    backend.call.side_effect = lambda name, *a, **kw: OK if name != "java-shell" else {
        "content": [{"type": "text", "text": "Exception: client required"}]}
    assert gateway.call(SESSION, START).isError
    assert clock.monotonic() == 75
    backend.close.assert_called_once()
    assert gateway.call(JAVA, CODE).isError


def test_disconnect_and_replacement(bridge):
    gateway, run, factory, backend = bridge
    gateway.call(SESSION, START)
    backend.call.side_effect = ConnectionError()
    assert gateway.call(JAVA, CODE).isError
    assert gateway.call(JAVA, CODE).isError
    assert backend.call.call_count == 3
    run.return_value.stdout = json.dumps(dict(READY, instance_id=uuid4().hex))
    assert gateway.call(SESSION, STATUS).isError
    assert gateway.call(SESSION, STOP).isError
    assert run.call_count == 2 and factory.call_count == 1


def test_concurrent_controls(bridge):
    gateway, _, _, backend = bridge
    gateway.call(SESSION, START)
    entered, release = threading.Event(), threading.Event()

    def invoke(name, params):
        if name == "java-shell":
            entered.set()
            assert release.wait(3)
        return OK

    backend.call.side_effect = invoke
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(gateway.call, JAVA, CODE)
        try:
            assert entered.wait(2)
            for name in ("native_cancel_command", "native_stop_command", "native_get_solver_log"):
                args = {"lines": 5} if name.endswith("log") else {}
                assert not gateway.call(name, dict(args, instance_id=ID)).isError
            assert gateway.call(SESSION, STOP).isError
        finally:
            release.set()
        assert not future.result().isError
