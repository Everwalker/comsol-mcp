"""W15 named-pipe retirement fail-closed checks; software-only, never native evidence.

Every handle below is a positive integer stand-in driven by a fake pipe SDK.
Nothing here proves that a real kernel32 CloseHandle or a real pipe instance
behaved this way; it pins the host's retirement decisions around them: an
unconfirmed release stays sticky and never repeats, a live channel is never
closed from the transport, no re-arm happens above an unresolved original
owner, and an explicit named_pipe request without a T037 session profile is
refused before any child or listener exists.
"""
from contextlib import ExitStack
import time

import pytest

from comsol_mcp import _java_worker as worker_module, _worker_ipc as ipc
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_fixed_listeners import factory_for


@pytest.fixture(autouse=True)
def _prepared_launch_stack():
    from tests._prepared_launch_software_fixture import enter_test
    with ExitStack() as stack:
        enter_test(stack)
        yield


@pytest.fixture(autouse=True)
def _close_sqlite_connections_created_in_test(monkeypatch):
    """Close sqlite connections any code opens during the test, after it ends.

    The shared prepared-launch software environment builds durable journals;
    closing them at teardown keeps the gc-time ResourceWarning from being
    charged to another test under -W error.
    """
    import sqlite3
    created = []
    original_connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        created.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    yield
    for connection in created:
        try:
            connection.close()
        except Exception:
            pass


class FakePipeApi:
    """Handle fakes that record every native call, including failed closes."""

    def __init__(self, *, client_pid=4242, close_returns=1):
        self.client_pid_value = client_pid
        self.close_returns = close_returns
        self.events = []
        self.live = 0
        self.parked = []
        self.poisoned = False
        self._next = 0x1000

    def create(self, name, sddl, *, first_instance):
        self._next += 1
        self.events.append(("create", self._next, first_instance))
        self.live += 1
        return self._next

    def connect(self, handle, deadline_ms):
        self.events.append(("connect", handle, deadline_ms))

    def client_pid(self, handle):
        self.events.append(("pid", handle))
        return self.client_pid_value

    def read(self, handle, size, deadline_ms):
        self.events.append(("read", handle))
        return b""

    def write(self, handle, payload, deadline_ms):
        self.events.append(("write", handle, payload))

    def close(self, handle):
        self.events.append(("close", handle))
        self.live -= 1
        return self.close_returns


def _pipe_plan():
    factory = factory_for()
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                      platform_name="nt",
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    return factory, plan


def _armed_server(**api_kwargs):
    factory, plan = _pipe_plan()
    api = FakePipeApi(**api_kwargs)
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    server.arm()
    return factory, plan, api, server


def test_failed_transport_close_is_sticky_and_never_repeats_the_native_close():
    factory, plan, api, server = _armed_server(close_returns=0)
    with pytest.raises(ExecutionContractError) as first:
        server.close()
    assert first.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    for _attempt in range(2):
        with pytest.raises(ExecutionContractError) as later:
            server.close()
        assert later.value is first.value
    # Only the one unconfirmed attempt was ever made; no later close repeats a
    # CloseHandle whose result was never confirmed.
    assert [event for event in api.events if event[0] == "close"] == [("close", 0x1001)]
    # The failed instance stays owned by this transport, which therefore can
    # never be treated as retired or re-armed.
    assert server.unresolved() != ()
    with pytest.raises(ExecutionContractError):
        server.arm()
    with pytest.raises(ExecutionContractError):
        server.open(timeout_s=1.0, expected_client_pid=4242)


def test_channel_close_failure_stays_sticky_and_blocks_transport_close():
    factory, plan, api, server = _armed_server()
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    admitted = [event[1] for event in api.events if event[0] == "create"][0]
    api.close_returns = 0
    with pytest.raises(ExecutionContractError) as first:
        channel.close()
    assert first.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    with pytest.raises(ExecutionContractError) as second:
        channel.close()
    assert second.value is first.value
    assert [event for event in api.events if event[0] == "close"] == [("close", admitted)]
    # An uncertain channel closure never becomes a known-completed closure, so
    # the transport close keeps being refused with nothing further released.
    with pytest.raises(ExecutionContractError) as refused:
        server.close()
    assert "still open at transport close" in str(refused.value)
    assert [event for event in api.events if event[0] == "close"] == [("close", admitted)]
    assert server.unresolved() != ()


def test_server_close_refuses_before_disturbing_a_live_channel():
    factory, plan, api, server = _armed_server()
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    with pytest.raises(ExecutionContractError) as refused:
        server.close()
    assert "still open at transport close" in str(refused.value)
    # The refusal happened before anything was released: the armed keeper and
    # the handed-out instance are both still open, and the channel is intact.
    assert not [event for event in api.events if event[0] == "close"]
    assert server.armed and server.instances_open() == 2 and api.live == 2
    channel.set_deadline(time.monotonic() + 5.0)
    assert channel.write(b"ping") == 4
    assert [event for event in api.events if event[0] == "write"]
    # Safe close is possible only after the channel confirmed its own closure.
    channel.close()
    server.close()
    assert api.live == 0 and server.instances_open() == 0
    assert server.unresolved() == ()
    server.close()


def test_start_never_replaces_a_transport_holding_an_unresolved_release(monkeypatch, tmp_path):
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch, tmp_path)
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="nt",
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)

    def refuse_replacement(built_plan, *, api=None):
        raise AssertionError("start re-armed a replacement pipe transport")
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer", refuse_replacement)

    # A previous birth child is gone while the host-side transport still owns
    # the pipe name, and that transport's CloseHandle now returns FALSE.
    sdk = FakePipeApi(close_returns=0)
    transport = ipc.WindowsNamedPipeServer(plan, api=sdk)
    transport.arm()
    worker._ipc_plan = plan
    worker._birth_ipc_plan = plan
    worker._pipe_transport = transport
    assert worker._process is None

    with pytest.raises(ExecutionContractError) as first:
        worker.start()
    assert first.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    assert worker._pipe_transport is transport
    with pytest.raises(ExecutionContractError) as second:
        worker.start()
    assert second.value is first.value
    assert worker._pipe_transport is transport
    # One pre-birth claim and one unconfirmed close: no replacement was ever
    # constructed, armed, or closed over the retained owner.
    assert [event for event in sdk.events if event[0] in ("create", "close")] == [
        ("create", 0x1001, True), ("close", 0x1001)]
    assert transport.unresolved() != ()


def test_explicit_named_pipe_without_a_t037_intent_refuses_before_any_birth(tmp_path, monkeypatch):
    births = []

    def record_birth(*args, **kwargs):
        births.append((args, kwargs))
        raise AssertionError("a Worker child was born despite the refusal")

    def refuse_pipe(built_plan, *, api=None):
        raise AssertionError("a pipe listener was created despite the refusal")
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer", refuse_pipe)

    worker = worker_module.PersistentJavaWorker(
        worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                      project_root=tmp_path),
        state_dir=tmp_path / "state", process_factory=record_birth,
        worker_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    with pytest.raises(worker_module.JavaWorkerError) as refused:
        worker.start()
    assert "named_pipe" in str(refused.value)
    assert "cannot be honoured" in str(refused.value)
    assert births == []
    assert worker._process is None and worker._pipe_transport is None
    assert worker._ipc_plan is None


def test_default_transport_without_a_t037_intent_keeps_the_legacy_tcp_path(tmp_path, monkeypatch):
    births = []

    def record_birth(*args, **kwargs):
        births.append((args, kwargs))
        raise AssertionError("a Worker child was born before validation")

    def refuse_pipe(built_plan, *, api=None):
        raise AssertionError("a legacy start built a pipe transport")
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer", refuse_pipe)

    worker = worker_module.PersistentJavaWorker(
        worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                      project_root=tmp_path),
        state_dir=tmp_path / "state", process_factory=record_birth)
    assert worker._worker_transport_requested is None
    with pytest.raises(worker_module.JavaWorkerError) as failure:
        worker.start()
    # The default request passes the transport-refusal point untouched and
    # reaches the legacy validation path (the fake COMSOL root has no client
    # classpath manifest), with no child and no pipe transport created.
    assert "cannot be honoured" not in str(failure.value)
    assert "classpath manifest" in str(failure.value)
    assert births == []
    assert worker._ipc_plan is None and worker._pipe_transport is None
