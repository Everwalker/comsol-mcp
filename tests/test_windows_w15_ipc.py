"""Software-only W15 reverse-dial IPC checks; never native Windows evidence.

Every handle below is a positive integer stand-in.  Nothing here proves that a
real AppContainer Worker, a real kernel32 pipe or a real DACL behaved correctly;
it pins the transport decisions the host makes around them.
"""
from contextlib import ExitStack
import ctypes as C
import json
import threading
import time
from types import SimpleNamespace as NS

import pytest

from comsol_mcp import _java_worker as worker_module, _worker_ipc as ipc
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_t037_launch_inputs import worker_transport_arguments
from tests.test_windows_fixed_listeners import factory_for


@pytest.fixture(autouse=True)
def _prepared_launch_stack():
    from tests._prepared_launch_software_fixture import enter_test
    with ExitStack() as stack:
        enter_test(stack)
        yield


def _pipe_plan(platform_name="nt", session=None):
    factory = factory_for()
    plan = ipc.derive_worker_ipc_plan(factory.profile, session or factory.session_id,
                                      platform_name=platform_name,
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    return factory, plan


@pytest.fixture(autouse=True)
def _close_sqlite_connections_created_in_test(monkeypatch):
    """Close sqlite connections any code opens during the test, after it ends.

    The shared W15 loopback environment helper builds durable OperationStore
    journals and leaves the connections to the garbage collector.  Under
    -W error, the gc-time ResourceWarning is then charged to whichever
    unrelated test happens to trigger the collection.  Closing at teardown
    keeps journal inspection inside the test body untouched while making
    the warning deterministic and absent.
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
    """Handle fakes that record the exact create/connect/close ordering."""

    def __init__(self, *, client_pid=4242, occupied_name=False, fail_after_first_create=False,
                 replies=None, close_returns=1, connect_hook=None):
        self.client_pid_value = client_pid
        self.occupied_name = occupied_name
        self.fail_after_first_create = fail_after_first_create
        self.close_returns = close_returns
        self.connect_hook = connect_hook
        self.replies = list(replies or [])
        self.writes = []
        self.events = []
        self.live = 0
        self.live_after_close = 99
        self.creates = 0
        self.parked = []
        self.poisoned = False
        self._next = 0x1000

    def _event(self, kind, *rest):
        self.events.append((kind,) + rest)

    def create(self, name, sddl, *, first_instance):
        if self.occupied_name and first_instance:
            raise ExecutionContractError("WORKER_IPC_UNVERIFIED",
                                         "another process already owns the worker pipe name")
        if self.fail_after_first_create and self.creates >= 1:
            raise ExecutionContractError("WORKER_IPC_UNVERIFIED", "CreateNamedPipeW failed: WinError 5")
        self.creates += 1
        self._next += 1
        self._event("create", self._next, first_instance)
        self.live += 1
        return self._next

    def connect(self, handle, deadline_ms):
        self._event("connect", handle, deadline_ms)
        if self.connect_hook is not None:
            self.connect_hook(handle)

    def client_pid(self, handle):
        self._event("pid", handle)
        return self.client_pid_value

    def read(self, handle, size, deadline_ms):
        self._event("read", handle)
        return self.replies.pop(0) if self.replies else b""

    def write(self, handle, payload, deadline_ms):
        self._event("write", handle, payload)
        self.writes.append(payload)

    def close(self, handle):
        self._event("close", handle)
        self.live -= 1
        self.live_after_close = min(self.live_after_close, self.live)
        return self.close_returns


def _armed_server(api=None, *, client_pid=4242, **api_kwargs):
    factory, plan = _pipe_plan()
    api = FakePipeApi(client_pid=client_pid, **api_kwargs) if api is None else api
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    server.arm()
    return factory, plan, api, server


def test_plan_keeps_loopback_tcp_without_an_explicit_request():
    factory = factory_for()
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="nt")
    assert plan.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP
    assert plan.pipe_name is None and plan.appcontainer_sid is None
    assert plan.profile_sha256 == factory.profile.sha256
    assert worker_transport_arguments(("127.0.0.1", 32002), plan, factory) == ("--port", "32002")
    assert worker_transport_arguments(("127.0.0.1", 32002), None, factory) == ("--port", "32002")


@pytest.mark.parametrize("requested", ["Named_Pipe", "named-pipe", 1, NS()])
def test_only_an_exact_literal_transport_request_is_accepted(requested):
    with pytest.raises(ExecutionContractError):
        ipc.validate_requested_worker_transport(requested)
    with pytest.raises(ExecutionContractError):
        ipc.derive_worker_ipc_plan(factory_for().profile, "session", platform_name="nt",
                                   requested_transport=requested)


def test_named_pipe_request_is_refused_off_windows_and_without_an_appcontainer_sid():
    factory = factory_for()
    with pytest.raises(ExecutionContractError) as caught:
        ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="darwin",
                                   requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    assert "only selectable on Windows" in str(caught.value)
    stripped = NS(appcontainer_sid=None, host_resource_profile=factory.profile.host_resource_profile,
                  sha256=factory.profile.sha256, source_sha256=factory.profile.source_sha256)
    with pytest.raises(ExecutionContractError):
        ipc.derive_worker_ipc_plan(stripped, factory.session_id, platform_name="nt",
                                   requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)


def test_pipe_plan_and_argv_are_bound_to_the_active_profile_and_session():
    from comsol_mcp import _windows_t037 as t037
    factory, plan = _pipe_plan()
    assert plan.transport == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert ipc.WORKER_PIPE_PREFIX == PIPE_ROOT
    assert plan.pipe_name == (PIPE_ROOT + "comsol-mcp-" + plan.session_id + "-"
                              + plan.profile_sha256[:16] + "-" + plan.pipe_label)
    assert plan.appcontainer_sid == factory.profile.appcontainer_sid
    assert plan.profile_sha256 == factory.profile.sha256
    assert plan.session_id == factory.session_id
    assert len(plan.pipe_label) >= 32
    assert worker_transport_arguments(("127.0.0.1", 32002), plan, factory) == ("--pipe", plan.pipe_name)
    with pytest.raises(ExecutionContractError):
        worker_transport_arguments(("127.0.0.1", 32002), {"pipe_name": plan.pipe_name}, factory)
    second = t037.T037SessionProcessFactory(factory.profile, factory.session_id + "-other")
    with pytest.raises(ExecutionContractError):
        worker_transport_arguments(("127.0.0.1", 32002), plan, second)
    assert second.session_id != plan.session_id


def test_pipe_dacl_names_only_system_administrators_and_the_appcontainer():
    factory = factory_for()
    sddl = ipc.worker_pipe_dacl_sddl(factory.profile.appcontainer_sid)
    assert sddl == ("D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{0})"
                    .format(factory.profile.appcontainer_sid))
    with pytest.raises(ExecutionContractError):
        ipc.worker_pipe_dacl_sddl(factory.profile.appcontainer_sid.replace("S-1-15-2", "S-1-5-21"))


PIPE_ROOT = chr(92) * 2 + "." + chr(92) + "pipe" + chr(92)


def test_pipe_name_is_claimed_exclusively_before_any_admit():
    factory, plan = _pipe_plan()
    api = FakePipeApi()
    unarmed = ipc.WindowsNamedPipeServer(plan, api=api)
    with pytest.raises(ExecutionContractError):
        unarmed.open(timeout_s=1.0, expected_client_pid=4242)
    assert api.events == [] and unarmed.instances_open() == 0
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    server.arm()
    server.arm()
    assert [event for event in api.events if event[0] == "create"] == [("create", 0x1001, True)]
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    assert channel.client_pid == 4242
    assert api.events[1] == ("connect", 0x1001, 1000)
    assert api.events[2] == ("pid", 0x1001)


def test_pre_created_impostor_server_blocks_the_pre_birth_claim():
    factory, plan = _pipe_plan()
    api = FakePipeApi(occupied_name=True)
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    with pytest.raises(ExecutionContractError) as caught:
        server.arm()
    assert "already owns the worker pipe name" in str(caught.value)
    assert server.instances_open() == 0 and not server.armed
    server.close()
    assert server.unresolved() == ()


def test_peer_pid_mismatch_is_refused_before_any_write():
    factory, plan, api, server = _armed_server(client_pid=4242)
    with pytest.raises(ExecutionContractError) as caught:
        server.open(timeout_s=1.0, expected_client_pid=9999)
    assert "peer PID differs" in str(caught.value)
    assert not [event for event in api.events if event[0] == "write"]
    assert server.instances_open() == 1 and server.armed
    assert api.live_after_close >= 1
    with pytest.raises(ExecutionContractError):
        server.open(timeout_s=1.0, expected_client_pid=0)
    assert not [event for event in api.events if event[0] == "write"]


def test_name_ownership_is_continuous_across_successive_admits():
    factory, plan, api, server = _armed_server()
    first = server.open(timeout_s=1.0, expected_client_pid=4242)
    second = server.open(timeout_s=1.0, expected_client_pid=4242)
    first.close()
    second.close()
    kinds = [event[0] for event in api.events]
    closes = [index for index, kind in enumerate(kinds) if kind == "close"]
    creates = [index for index, kind in enumerate(kinds) if kind == "create"]
    assert len(creates) == 3 and len(closes) == 2
    assert creates[1] < closes[0] and creates[2] < closes[1]
    assert api.live_after_close >= 1 and api.live == 1
    assert server.instances_open() == 1


def test_failed_rotation_keeps_the_name_and_refuses_further_exchange():
    factory, plan, api, server = _armed_server(fail_after_first_create=True)
    with pytest.raises(ExecutionContractError) as caught:
        server.open(timeout_s=1.0, expected_client_pid=4242)
    assert "CreateNamedPipeW failed" in str(caught.value)
    assert not [event for event in api.events if event[0] == "close"]
    assert api.live == 1 and server.instances_open() == 1
    assert server.unusable()
    with pytest.raises(ExecutionContractError):
        server.open(timeout_s=1.0, expected_client_pid=4242)


def test_concurrent_admits_never_share_one_pipe_instance():
    """Two RPC callers (health + status) may not ConnectNamedPipe the same instance.

    The registry is real: every instance these calls create is owned, and the
    second caller must wait for the rotated replacement rather than reuse the
    instance the first caller is already holding.
    """
    factory, plan = _pipe_plan()
    inside = threading.Event()
    release = threading.Event()

    def gate(handle):
        inside.set()
        assert release.wait(timeout=10.0), "the in-flight admission never completed"

    api = FakePipeApi(connect_hook=gate)
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    server.arm()
    channels, errors = [], []

    def admit():
        try:
            channels.append(server.open(timeout_s=10.0, expected_client_pid=4242))
        except BaseException as error:  # reported, never swallowed
            errors.append(error)

    first = threading.Thread(target=admit)
    first.start()
    assert inside.wait(timeout=5.0), "the first admit never reached ConnectNamedPipe"
    second = threading.Thread(target=admit)
    second.start()
    time.sleep(0.05)
    # Still inside the first admission: nothing else has touched a pipe instance.
    assert [event for event in api.events if event[0] in ("connect", "pid", "close")] == [
        ("connect", 0x1001, 10000)]
    assert not server.unusable()
    release.set()
    for thread in (first, second):
        thread.join(timeout=15.0)
        assert not thread.is_alive(), "an admission did not finish"
    assert errors == [] and len(channels) == 2
    admitted = [channel.client_pid for channel in channels]
    assert admitted == [4242, 4242]
    connects = [event[1] for event in api.events if event[0] == "connect"]
    assert len(connects) == 2 and len(set(connects)) == 2, connects
    creates = [event[1] for event in api.events if event[0] == "create"]
    assert len(creates) == 3 and len(set(creates)) == 3, creates
    # Both channels coexist until their owners retire them.
    assert server.instances_open() == 3 and api.live == 3
    for channel in channels:
        channel.close()
    assert server.instances_open() == 1 and api.live == 1
    # The one remaining owned resource is the fresh listening instance itself.
    assert len(server.unresolved()) == 1
    server.close()
    assert server.instances_open() == 0 and server.unresolved() == ()
    factory, plan, api, server = _armed_server(fail_after_first_create=True)
    with pytest.raises(ExecutionContractError) as caught:
        server.open(timeout_s=1.0, expected_client_pid=4242)
    assert "CreateNamedPipeW failed" in str(caught.value)
    assert not [event for event in api.events if event[0] == "close"]
    assert api.live == 1 and server.instances_open() == 1
    assert server.unusable()
    with pytest.raises(ExecutionContractError):
        server.open(timeout_s=1.0, expected_client_pid=4242)


def test_frame_and_deadline_bounds_refuse_before_touching_the_peer(monkeypatch):
    monkeypatch.setattr(ipc, "MAX_PIPE_REQUEST_FRAME_BYTES", 8)
    factory, plan, api, server = _armed_server()
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    with pytest.raises(ExecutionContractError):
        channel.write(b"0123456789")
    assert not [event for event in api.events if event[0] == "write"]
    channel.set_deadline(time.monotonic() + 5.0)
    channel.write(b"01234567")
    with pytest.raises(ExecutionContractError):
        channel.write(b"9")
    assert len(api.writes) == 1
    channel.set_deadline(time.monotonic() - 1.0)
    with pytest.raises(TimeoutError):
        channel.readline()
    assert not [event for event in api.events if event[0] == "read"]
    channel.close()


def test_close_releases_every_instance_this_server_created():
    factory, plan, api, server = _armed_server()
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    channel.close()
    server.close()
    server.close()
    assert api.live == 0 and server.instances_open() == 0
    assert server.unresolved() == ()


def test_open_registers_every_live_instance_with_the_ownership_registry():
    factory, plan, api, server = _armed_server()
    assert [entry.label for entry in server.unresolved()] == ["worker_pipe_instance"]
    channel = server.open(timeout_s=1.0, expected_client_pid=4242)
    assert len(server.unresolved()) == 2 and server.instances_open() == 2
    channel.close()
    assert [entry.label for entry in server.unresolved()] == ["worker_pipe_instance"]
    server.close()
    assert server.unresolved() == () and api.live == 0


def test_unconfirmed_instance_release_is_surfaced_not_swallowed():
    factory, plan, api, server = _armed_server(close_returns=0)
    with pytest.raises(ExecutionContractError) as caught:
        server.close()
    assert caught.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    assert api.live == 0


class WinSecurityAttributes(C.Structure):
    """Independent winnt.h layout: DWORD nLength, PSID lp, BOOL bInheritHandle."""

    _fields_ = [("nLength", C.c_ulong), ("lpSecurityDescriptor", C.c_void_p),
                ("bInheritHandle", C.c_int)]


class WinOverlapped(C.Structure):
    """Independent winbase.h OVERLAPPED layout."""

    _fields_ = [("Internal", C.c_size_t), ("InternalHigh", C.c_size_t),
                ("Offset", C.c_ulong), ("OffsetHigh", C.c_ulong), ("hEvent", C.c_void_p)]


class AbiDll:
    """Real ctypes callables with the documented Win64 signature.

    Every pointer parameter is declared as c_void_p so the callback receives the
    transferred address and can decode it through the independent structure
    layout above; a raw pointer where a structure pointer belongs is therefore
    visible rather than silently accepted.
    """

    def __init__(self, specs):
        self._exports = {}
        self._functions = {}
        for name, (restype, argtypes, impl) in specs.items():
            function = C.CFUNCTYPE(restype, *argtypes)(impl)
            self._exports[name] = function
            self._functions[name] = function

    def __getattr__(self, name):
        try:
            return object.__getattribute__(self, "_exports")[name]
        except KeyError:
            raise AssertionError("unexpected native call: " + name)

    def declared(self, name):
        return self._functions[name].argtypes


def _abi_api(script=None):
    """Build the production api object over fakes that mirror the Win64 ABI."""

    state = {"handles": 0x2000, "events": [], "closed": [], "calls": [], "descriptor": 0x5000,
             "pending": [], "last_error": 0, "script": dict(script or {})}

    def record(name, *args):
        state["calls"].append((name,) + args)

    def convert(sddl, revision, descriptor, size):
        record("ConvertStringSecurityDescriptor", sddl, revision)
        C.cast(descriptor, C.POINTER(C.c_void_p))[0] = state["descriptor"]
        if size:
            C.cast(size, C.POINTER(C.c_ulong))[0] = 40
        return 1

    def create(name, open_mode, pipe_mode, maximum, out_buffer, in_buffer, timeout, attributes):
        record("CreateNamedPipeW", name, open_mode, pipe_mode, maximum, out_buffer, in_buffer,
               timeout, attributes)
        # Decode through the independent layout while the caller's structure is
        # still alive, so a raw descriptor where SA belongs is visible here.
        decoded = C.cast(attributes, C.POINTER(WinSecurityAttributes)).contents
        state["security_attributes"] = {
            "pointer": attributes, "nLength": decoded.nLength,
            "lpSecurityDescriptor": decoded.lpSecurityDescriptor,
            "bInheritHandle": decoded.bInheritHandle,
            "open_mode": open_mode, "pipe_mode": pipe_mode, "maximum": maximum,
            "out_buffer": out_buffer, "in_buffer": in_buffer, "timeout": timeout, "name": name}
        state["last_error"] = state["script"].get("create_error", 0)
        if state["script"].get("create_returns_invalid"):
            return (1 << (8 * C.sizeof(C.c_void_p))) - 1
        state["handles"] += 1
        return state["handles"]

    def event(attributes, manual, initial, title):
        record("CreateEventW", manual, initial)
        state["handles"] += 1
        state["events"].append(state["handles"])
        return state["handles"]

    def close_handle(handle):
        record("CloseHandle", handle)
        state["closed"].append(handle)
        return 1

    def connect(handle, overlapped):
        record("ConnectNamedPipe", handle, overlapped)
        decoded = C.cast(overlapped, C.POINTER(WinOverlapped)).contents
        state["connect_overlapped"] = {"hEvent": decoded.hEvent, "offset": decoded.Offset,
                                       "internal": decoded.Internal}
        state["pending"].append(overlapped)
        if state["script"].get("connect_immediate"):
            return 1
        state["last_error"] = ipc.WindowsPipeNativeApi.ERROR_IO_PENDING
        return 0

    def wait(handle, milliseconds):
        record("WaitForSingleObject", handle, milliseconds)
        sequence = state["script"].get("waits", [0])
        index = len([call for call in state["calls"] if call[0] == "WaitForSingleObject"]) - 1
        return sequence[index] if index < len(sequence) else 0

    def cancel(handle, overlapped):
        record("CancelIoEx", handle, overlapped)
        if not state["script"].get("cancel_returns", 1):
            state["last_error"] = state["script"].get("cancel_error",
                                                      ipc.WindowsPipeNativeApi.ERROR_ACCESS_DENIED)
        return state["script"].get("cancel_returns", 1)

    def result(handle, overlapped, transferred, blocking):
        record("GetOverlappedResult", handle, overlapped, blocking)
        C.cast(transferred, C.POINTER(C.c_ulong))[0] = 0
        return state["script"].get("result_returns", 1)

    def last_error():
        return state["last_error"]

    kernel = AbiDll({
        "CreateNamedPipeW": (C.c_void_p, [C.c_wchar_p, C.c_ulong, C.c_ulong, C.c_ulong,
            C.c_ulong, C.c_ulong, C.c_ulong, C.c_void_p], create),
        "ConnectNamedPipe": (C.c_int, [C.c_void_p, C.c_void_p], connect),
        "GetNamedPipeClientProcessId": (C.c_int, [C.c_void_p, C.c_void_p],
            lambda handle, target: (record("GetNamedPipeClientProcessId", handle),
                                    C.cast(target, C.POINTER(C.c_ulong)).__setitem__(0, 4242),
                                    1)[-1]),
        "ReadFile": (C.c_int, [C.c_void_p, C.c_void_p, C.c_ulong, C.c_void_p, C.c_void_p],
            lambda *args: (record("ReadFile", *args), 0)[-1]),
        "WriteFile": (C.c_int, [C.c_void_p, C.c_void_p, C.c_ulong, C.c_void_p, C.c_void_p],
            lambda *args: (record("WriteFile", *args), 0)[-1]),
        "GetOverlappedResult": (C.c_int, [C.c_void_p, C.c_void_p, C.c_void_p, C.c_int], result),
        "CancelIoEx": (C.c_int, [C.c_void_p, C.c_void_p], cancel),
        "CreateEventW": (C.c_void_p, [C.c_void_p, C.c_int, C.c_int, C.c_wchar_p], event),
        "CloseHandle": (C.c_int, [C.c_void_p], close_handle),
        "WaitForSingleObject": (C.c_ulong, [C.c_void_p, C.c_ulong], wait),
        "GetLastError": (C.c_ulong, [], last_error),
        "LocalFree": (C.c_void_p, [C.c_void_p], lambda value: (record("LocalFree", value),
                                                               value)[-1]),
    })
    advapi = AbiDll({
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
            C.c_int, [C.c_wchar_p, C.c_ulong, C.c_void_p, C.c_void_p], convert),
    })
    api = ipc.WindowsPipeNativeApi(kernel=kernel, advapi=advapi)
    return api, kernel, advapi, state


def test_create_named_pipe_receives_security_attributes_not_a_raw_descriptor():
    api, kernel, advapi, state = _abi_api()
    factory = factory_for()
    handle = api.create("x", ipc.worker_pipe_dacl_sddl(factory.profile.appcontainer_sid),
                        first_instance=True)
    built = state["security_attributes"]
    assert built["pointer"] and built["pointer"] != state["descriptor"]
    assert built["nLength"] == C.sizeof(WinSecurityAttributes)
    assert built["lpSecurityDescriptor"] == state["descriptor"]
    assert built["bInheritHandle"] == 0
    # FILE_FLAG_FIRST_PIPE_INSTANCE is a dwOpenMode flag and never a dwPipeMode flag.
    assert built["open_mode"] == (api.PIPE_ACCESS_DUPLEX | api.FILE_FLAG_OVERLAPPED
                                  | api.FILE_FLAG_FIRST_PIPE_INSTANCE)
    assert built["pipe_mode"] == (api.PIPE_TYPE_BYTE | api.PIPE_READMODE_BYTE
                                  | api.PIPE_WAIT | api.PIPE_REJECT_REMOTE_CLIENTS)
    assert not built["pipe_mode"] & api.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert built["maximum"] == ipc.MAX_PIPE_INSTANCES
    assert built["out_buffer"] == built["in_buffer"] == ipc.PIPE_BUFFER_BYTES
    assert api.kernel.declared("CreateNamedPipeW")[-1] == C.POINTER(ipc.SecurityAttributes)
    second = api.create("x", ipc.worker_pipe_dacl_sddl(factory.profile.appcontainer_sid),
                        first_instance=False)
    assert state["security_attributes"]["open_mode"] == (api.PIPE_ACCESS_DUPLEX
                                                         | api.FILE_FLAG_OVERLAPPED)
    assert not state["security_attributes"]["pipe_mode"] & api.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert second != handle


def test_invalid_handle_value_is_never_treated_as_an_instance():
    api, kernel, advapi, state = _abi_api({"create_returns_invalid": True, "create_error": 5})
    with pytest.raises(ExecutionContractError) as caught:
        api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    assert "already owns the worker pipe name" in str(caught.value)


def test_pending_connect_waits_for_cancellation_before_releasing_its_objects():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT, spec.WAIT_OBJECT_0]})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    with pytest.raises(TimeoutError):
        api.connect(handle, 5)
    names = [call[0] for call in state["calls"]]
    assert names == ["ConvertStringSecurityDescriptor", "CreateNamedPipeW", "LocalFree",
                     "CreateEventW", "ConnectNamedPipe", "WaitForSingleObject", "CancelIoEx",
                     "WaitForSingleObject", "GetOverlappedResult", "CloseHandle"]
    assert state["connect_overlapped"]["hEvent"] == state["events"][0]
    assert [call[3] for call in state["calls"] if call[0] == "GetOverlappedResult"] == [1]
    assert [call[1] for call in state["calls"] if call[0] == "CloseHandle"] == state["events"]
    assert api.kernel.declared("ConnectNamedPipe")[1] == C.POINTER(ipc.Overlapped)
    assert not api.poisoned and api.parked == []


def test_unconfirmed_cancellation_parks_the_objects_instead_of_freeing_them():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT], "cancel_returns": 0,
                                           "cancel_error": spec.ERROR_ACCESS_DENIED})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    with pytest.raises(ExecutionContractError) as caught:
        api.connect(handle, 5)
    assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    assert api.poisoned and len(api.parked) == 1
    assert state["closed"] == []
    pending = api.parked[0]
    assert pending.overlapped is not None and pending.event == state["events"][0]


class FakeChannel:
    """Stand-in for one admitted pipe session; records every host write."""

    def __init__(self, lines, *, client_pid=4242, fail_on_read=None):
        self.lines = list(lines)
        self.client_pid = client_pid
        self.writes = []
        self.closed = False
        self.close_calls = 0
        self.deadline = None
        self.fail_on_read = fail_on_read

    def set_deadline(self, deadline_monotonic):
        self.deadline = deadline_monotonic

    def readline(self):
        if self.fail_on_read is not None:
            raise self.fail_on_read
        return self.lines.pop(0) if self.lines else b""

    def write(self, payload):
        self.writes.append(payload)
        return len(payload)

    def flush(self):
        return None

    def close(self):
        self.closed = True
        self.close_calls += 1

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class RecordingTransport:
    def __init__(self, channels):
        self.channels = list(channels)
        self.open_calls = []
        self.closed = 0

    def open(self, *, timeout_s, expected_client_pid):
        self.open_calls.append((timeout_s, expected_client_pid))
        return self.channels.pop(0)

    def close(self):
        self.closed += 1


# The pipe handshake HMAC-keys the shared token, so the fake handles carry a
# printable 32-512 character token just like production's own
# secrets.token_urlsafe(32); a deterministic nonce keeps the unit channels
# readable.  PIPE_FAKE_BIRTH_MS is the epoch-millisecond birth the mocked
# T037 HANDLE re-observation replays for the synthetic 4242 child.
TEST_TOKEN = "w15-fake-pipe-auth-secret-0123456789ABCDEF"
TEST_NONCE = "ab" * 32
PIPE_FAKE_BIRTH_MS = 1_764_000_000_000


def _pipe_worker(tmp_path, plan, transport):
    worker = worker_module.PersistentJavaWorker(
        worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                      project_root=tmp_path),
        state_dir=tmp_path / "state", worker_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    worker._token = TEST_TOKEN
    worker._generation = 4
    worker._worker_instance_id = "w15-instance"
    worker._process = NS(pid=4242)
    worker._ipc_plan = plan
    worker._pipe_transport = transport
    # The Windows birth binding is observed, never inferred: the only mocked
    # part is the T037 HANDLE birth re-observation itself (a synthetic 4242
    # child has no HANDLE witness on this host), replayed as the same epoch
    # the _listener_identity stores.  Production keeps performing both the
    # observation and the comparison against the retained PID and start.
    worker._fixed_owner_birth = lambda: PIPE_FAKE_BIRTH_MS
    worker._listener_identity = (4242, "fake-original-handle", PIPE_FAKE_BIRTH_MS,
                                 ipc.WORKER_TRANSPORT_NAMED_PIPE)
    return worker


def _challenge(worker, *, pid=4242, instance=None, token=None, generation=4,
               nonce=None, extra=None, type_name=None):
    """One genuine worker_auth_challenge line for the fake handle above.

    The proof is the fresh-nonce HMAC keyed by ``token`` (defaulting to the
    worker's own token), so a mutation of the key, a bound field, the type, or
    the member set produces exactly the class of bad challenge the host must
    refuse through verify_worker_auth_challenge without writing a byte.
    """
    proof_token = token or worker._token
    instance = instance or worker._worker_instance_id
    nonce = nonce or TEST_NONCE
    payload = {"type": type_name or ipc.WORKER_AUTH_CHALLENGE_TYPE,
               "v": ipc.AUTH_PROTOCOL_VERSION, "generation": generation,
               "instance_id": instance, "worker_pid": pid, "nonce": nonce,
               "proof": ipc.compute_worker_auth_proof(
                   proof_token, generation=generation, instance_id=instance,
                   worker_pid=pid, nonce_hex=nonce)}
    if extra:
        payload.update(extra)
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode()


def test_worker_transport_request_is_validated_at_construction(tmp_path):
    for bad in ("Named_Pipe", "pipe", 1, NS()):
        with pytest.raises(ExecutionContractError):
            worker_module.PersistentJavaWorker(
                worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                              project_root=tmp_path),
                state_dir=tmp_path / "state", worker_transport=bad)


@pytest.mark.parametrize("mutation", [
    {"token": "w15-fake-pipe-forgery-secret-0123456789ABCDEFGH"},
    {"pid": 4243},
    {"instance": "other-instance"},
    {"type_name": "pretend_hello"},
    {"extra": {"request_id": "smuggled"}},
    {"extra": {"v": 2}},
    {"extra": {"nonce": "not-fresh-hex"}},
])
def test_host_writes_nothing_until_the_worker_proves_the_retained_identity(tmp_path, mutation):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    channel = FakeChannel([_challenge(worker, **mutation)])
    with pytest.raises(ExecutionContractError):
        worker._authenticate_worker_channel(channel)
    assert channel.writes == []


def test_host_refuses_a_peer_that_is_not_the_retained_child(tmp_path):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    line = _challenge(worker)
    channel = FakeChannel([line], client_pid=99999)
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker._authenticate_worker_channel(channel)
    assert caught.value.reply["reason"] == "pipe_peer_identity_unverified"
    assert channel.writes == []
    # The peer gate runs before any channel read: a challenge from the wrong
    # peer is never even parsed.
    assert channel.lines == [line]


def test_host_refuses_when_the_retained_birth_cannot_be_reconfirmed(tmp_path):
    """A re-observed HANDLE birth that differs from the retained start refuses."""
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    worker._fixed_owner_birth = lambda: PIPE_FAKE_BIRTH_MS + 1000
    line = _challenge(worker)
    channel = FakeChannel([line])
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker._authenticate_worker_channel(channel)
    assert caught.value.reply["reason"] == "pipe_peer_identity_unverified"
    assert caught.value.reply["execution_state_unknown"] is True
    assert channel.writes == []
    assert channel.lines == [line]


def test_valid_challenge_writes_only_the_host_proof(tmp_path):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    channel = FakeChannel([_challenge(worker, generation=7)])
    worker._authenticate_worker_channel(channel)
    assert len(channel.writes) == 1
    proof_line = channel.writes[0]
    # The Java Worker's hostProofAccepted check is exact-field, so the written
    # bytes must equal the shared helper's line and pass its Python mirror.
    assert proof_line == ipc.build_host_auth_proof_line(
        TEST_TOKEN, generation=7, instance_id="w15-instance",
        worker_pid=4242, nonce_hex=TEST_NONCE)
    ipc.verify_host_auth_proof_line(proof_line, token=TEST_TOKEN, generation=7,
                                    instance_id="w15-instance", worker_pid=4242,
                                    nonce_hex=TEST_NONCE)
    assert json.loads(proof_line)["type"] == ipc.HOST_AUTH_PROOF_TYPE
    assert TEST_TOKEN.encode("ascii") not in proof_line
    assert worker._generation == 7


def test_host_refuses_when_the_retained_birth_changes_during_authentication(tmp_path):
    """Drift between the two birth observations invalidates the proof before write.

    The challenge itself verifies — genuine token, instance and PID — but the
    post-challenge _fixed_owner_birth() re-observation reports a different
    HANDLE birth than the pre-challenge one.  Production must latch UNKNOWN
    and write no host proof, so the Worker never receives an answer bound to
    an identity the host can no longer reconfirm.
    """
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    births = iter((PIPE_FAKE_BIRTH_MS, PIPE_FAKE_BIRTH_MS + 1000))
    worker._fixed_owner_birth = lambda: next(births)
    channel = FakeChannel([_challenge(worker)])
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker._authenticate_worker_channel(channel)
    assert caught.value.reply["reason"] == "pipe_peer_identity_unverified"
    assert caught.value.reply["execution_state_unknown"] is True
    assert caught.value.reply["transport_stage"] == "peer_identity"
    assert channel.writes == []


def test_open_worker_channel_requires_the_retained_child_pid(tmp_path):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([FakeChannel([])])
    worker = _pipe_worker(tmp_path, plan, transport)
    worker._process = None
    with pytest.raises(worker_module.JavaWorkerError):
        worker._open_worker_channel(1.0)
    assert transport.open_calls == []


def test_request_frame_is_written_only_after_the_verified_challenge(tmp_path):
    factory, plan = _pipe_plan()
    channel = FakeChannel([])
    transport = RecordingTransport([channel])
    worker = _pipe_worker(tmp_path, plan, transport)
    channel.lines = [_challenge(worker),
                     json.dumps({"ok": True, "request_id": "w15-1", "status": "SUCCEEDED",
                                 "result": {"ok": True}}).encode() + b"\n"]
    reply = worker._request({"type": "codec_selftest", "request_id": "w15-1"}, timeout_s=2.0)
    assert reply["status"] == "SUCCEEDED"
    assert transport.open_calls == [(2.0, 4242)]
    assert channel.deadline is not None and channel.deadline > 0
    assert len(channel.writes) == 2
    assert json.loads(channel.writes[0])["type"] == ipc.HOST_AUTH_PROOF_TYPE
    assert TEST_TOKEN.encode("ascii") not in channel.writes[0]
    written = json.loads(channel.writes[1])
    assert written["request_id"] == "w15-1" and written["type"] == "codec_selftest"
    assert channel.closed


def test_transport_refusal_after_the_request_frame_stays_unknown(tmp_path):
    factory, plan = _pipe_plan()
    refusal = ExecutionContractError("WORKER_IPC_UNVERIFIED", "named pipe transport state is uncertain")
    channel = FakeChannel([b""], fail_on_read=refusal)
    later = FakeChannel([])
    transport = RecordingTransport([channel, later])
    worker = _pipe_worker(tmp_path, plan, transport)

    def authenticate(candidate):
        candidate.writes.append(ipc.build_host_auth_proof_line(
            worker._token, generation=4, instance_id=worker._worker_instance_id,
            worker_pid=4242, nonce_hex=TEST_NONCE))
    worker._authenticate_worker_channel = authenticate
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker._request({"type": "codec_selftest", "request_id": "w15-2"}, timeout_s=2.0)
    assert caught.value.reply["reason"] == "transport_refusal"
    assert caught.value.reply["execution_state_unknown"] is True
    assert len(channel.writes) == 2 and len(transport.open_calls) == 1
    remembered = worker._known_requests["w15-2"]
    assert remembered["status"] == "UNKNOWN" and remembered["execution_state_unknown"] is True
    assert remembered["request_id"] == "w15-2"
    with pytest.raises(worker_module.JavaWorkerError) as second:
        worker._request({"type": "codec_selftest", "request_id": "w15-3"}, timeout_s=2.0)
    assert second.value.reply["execution_state_unknown"] is True
    assert not [frame for frame in later.writes if b"w15-2" in frame]


class PreBirthPipe:
    """Stands in for WindowsNamedPipeServer while the real launch chain runs."""

    def __init__(self, plan, *, trace, client_pid=456, fail_claim=False, worker=None):
        self.plan = plan
        self.trace = trace
        self.client_pid = client_pid
        self.fail_claim = fail_claim
        self.worker = worker
        self.armed = False
        self.closed = 0
        if fail_claim:
            raise ExecutionContractError("WORKER_IPC_UNVERIFIED",
                                         "another process already owns the worker pipe name")

    def arm(self):
        self.trace.append(("arm", len(self.trace_calls())))
        self.armed = True

    def trace_calls(self):
        return []

    def open(self, *, timeout_s, expected_client_pid):
        self.trace.append(("open", expected_client_pid, self.armed))
        if self.worker is None:
            return FakeChannel([], client_pid=expected_client_pid)
        return FakeChannel([_challenge(self.worker, pid=self.client_pid, generation=1,
                                       instance="software-instance")],
                           client_pid=expected_client_pid)

    def close(self):
        self.closed += 1


def _pipe_ready_patch(monkeypatch, factory, worker, plan):
    """Rewrite the software child's ready record into the reverse-dial shape."""
    api = factory._api
    original = api.a.CreateProcessAsUserW

    def create_with_pipe_ready(*args):
        value = original(*args)
        endpoint = worker.state_dir / "worker_endpoint.json"
        if endpoint.exists():
            ready = json.loads(endpoint.read_text(encoding="utf-8"))
            ready.pop("host", None)
            ready.pop("port", None)
            # A reverse-dial ready record never carries the auth token: token
            # possession lives only in the fresh HMAC handshake on the pipe,
            # and the host refuses a pipe-shaped record that still embeds it.
            ready.pop("token", None)
            # The Worker's own derived plan carries the unguessable pipe label,
            # so the child's record has to name that instance.
            ready.update(transport=ipc.WORKER_TRANSPORT_NAMED_PIPE,
                         pipe=worker._ipc_plan.pipe_name)
            endpoint.write_text(json.dumps(ready))
        api._software_sdk["producer_finished"] = False
        return value

    monkeypatch.setattr(api.a, "CreateProcessAsUserW", create_with_pipe_ready)


def test_pipe_startup_claims_the_name_before_the_worker_is_born(monkeypatch, tmp_path):
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch, tmp_path)
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="nt",
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    trace = []

    class TracedPipe(PreBirthPipe):
        def trace_calls(self):
            return commands

    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: TracedPipe(built, trace=trace, worker=worker))
    worker._worker_transport_requested = ipc.WORKER_TRANSPORT_NAMED_PIPE
    _pipe_ready_patch(monkeypatch, factory, worker, plan)
    seen = []
    monkeypatch.setattr(worker, "health",
                        lambda **kwargs: (seen.append(getattr(worker, "_pipe_transport", None) is not None),
                                          {"status": "HEALTHY"})[1])

    assert worker.start()["status"] == "HEALTHY"
    assert seen == [True]
    command = list(commands[0])
    assert command[command.index("--pipe") + 1] == worker._ipc_plan.pipe_name
    assert "--port" not in command
    with pytest.raises(worker_module.JavaWorkerError) as refused:
        worker.endpoint
    assert "no loopback TCP endpoint" in str(refused.value)
    assert trace[0] == ("arm", 0) and trace[1] == ("open", 456, True)
    assert worker._port is None and worker._ipc_plan.transport == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert worker._ipc_plan.profile_sha256 == factory.profile.sha256
    assert worker._listener_identity[3] == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert worker._worker_instance_id == "software-instance"
    assert worker._launch_argv == tuple(command)
    published = json.loads((worker.state_dir / "worker_endpoint.json").read_text(encoding="utf-8"))
    assert published["transport"] == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert published["pipe"] == worker._ipc_plan.pipe_name and published["state"] == "STARTED"
    assert "host" not in published and "port" not in published
    assert "token" not in published
    assert worker._token not in (worker.state_dir / "worker_endpoint.json").read_text(encoding="utf-8")
    assert not processes[0].mutation_calls


def test_tcp_shaped_ready_record_is_refused_for_a_pipe_plan_and_keeps_the_child(monkeypatch, tmp_path):
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch, tmp_path)
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="nt",
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    trace = []
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: PreBirthPipe(built, trace=trace))
    worker._worker_transport_requested = ipc.WORKER_TRANSPORT_NAMED_PIPE

    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert worker._process is processes[0] and worker._port is None
    assert trace == [("arm", 0), ("open", 456, True)] or trace == [("arm", 0)]
    assert len(commands) == 1 and not processes[0].mutation_calls


def test_a_pipe_ready_record_carrying_the_auth_token_is_refused(monkeypatch, tmp_path):
    """The token never crosses the pipe: a ready record embedding it is refused.

    The same software birth as the accepted pipe startup, but the ready record
    keeps the retired token field instead of proving possession through the
    fresh HMAC handshake.  The host must reject that format outright, latch
    UNKNOWN, and keep the original child retained.
    """
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch, tmp_path)
    trace = []
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: PreBirthPipe(built, trace=trace))
    worker._worker_transport_requested = ipc.WORKER_TRANSPORT_NAMED_PIPE
    api = factory._api
    original = api.a.CreateProcessAsUserW

    def create_with_token_bearing_ready(*args):
        value = original(*args)
        endpoint = worker.state_dir / "worker_endpoint.json"
        if endpoint.exists():
            ready = json.loads(endpoint.read_text(encoding="utf-8"))
            ready.pop("host", None)
            ready.pop("port", None)
            # Deliberately NOT popped: the record is otherwise exactly the
            # accepted pipe shape, plus the token the handshake retired.
            ready.update(transport=ipc.WORKER_TRANSPORT_NAMED_PIPE,
                         pipe=worker._ipc_plan.pipe_name)
            endpoint.write_text(json.dumps(ready))
        api._software_sdk["producer_finished"] = False
        return value

    monkeypatch.setattr(api.a, "CreateProcessAsUserW", create_with_token_bearing_ready)
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert worker._process is processes[0] and worker._port is None
    assert trace == [("arm", 0), ("open", 456, True)] or trace == [("arm", 0)]
    assert len(commands) == 1 and not processes[0].mutation_calls


def test_a_pre_owned_pipe_name_refuses_the_worker_birth(monkeypatch, tmp_path):
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch, tmp_path)
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: PreBirthPipe(built, trace=[], fail_claim=True))
    worker._worker_transport_requested = ipc.WORKER_TRANSPORT_NAMED_PIPE
    with pytest.raises(ExecutionContractError):
        worker.start()
    assert commands == [] and processes == [] and worker._pipe_transport is None


def test_the_transport_is_derived_from_the_profile_on_a_native_windows_host(monkeypatch):
    """No caller has to opt in: the confined profile decides on a Windows host.

    The paths below are the exact production shape used by both the managed
    Worker and the qualification runtime: launch platform 'nt', host platform
    undeclared.  os.name is patched only around pure derivation, which is what
    JavaWorkerPaths.native_host reads when no host is declared; a real Windows
    pipe stays NOT_RUN evidence.
    """
    import os as os_module
    import pathlib
    factory = factory_for()
    paths = worker_module.JavaWorkerPaths(pathlib.Path("/tmp/w15-comsol"),
                                          pathlib.Path("/tmp/w15-jdk"),
                                          project_root=pathlib.Path("/tmp/w15"),
                                          platform_name="nt")
    assert paths.host_platform is None and paths.native_host == os_module.name
    monkeypatch.setattr(os_module, "name", "posix")
    posix = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                       platform_name=paths.platform_name,
                                       native_host=paths.native_host)
    monkeypatch.setattr(os_module, "name", "nt")
    derived = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                         platform_name=paths.platform_name,
                                         native_host=paths.native_host)
    assert posix.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP and posix.pipe_name is None
    assert derived.transport == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert derived.appcontainer_sid == factory.profile.appcontainer_sid
    assert derived.profile_sha256 == factory.profile.sha256
    assert worker_transport_arguments(("127.0.0.1", 32002), derived, factory) == (
        "--pipe", derived.pipe_name)


def test_a_confined_worker_on_a_windows_host_cannot_be_forced_back_to_loopback(monkeypatch):
    """Naming the old direction is not permission to reopen the measured wall."""
    import os as os_module
    import pathlib
    factory = factory_for()
    paths = worker_module.JavaWorkerPaths(pathlib.Path("/tmp/w15-comsol"),
                                          pathlib.Path("/tmp/w15-jdk"),
                                          project_root=pathlib.Path("/tmp/w15"),
                                          platform_name="nt")
    monkeypatch.setattr(os_module, "name", "nt")
    with pytest.raises(ExecutionContractError) as refused:
        ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                   platform_name=paths.platform_name,
                                   native_host=paths.native_host,
                                   requested_transport=ipc.WORKER_TRANSPORT_LOOPBACK_TCP)
    assert "cannot use the host-to-Worker loopback dial" in str(refused.value)
    with pytest.raises(ExecutionContractError):
        worker_transport_arguments(("127.0.0.1", 32002), NS(port=32002), factory)
    # The same literal request off a Windows host keeps the legacy direction.
    monkeypatch.setattr(os_module, "name", "posix")
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                      platform_name=paths.platform_name,
                                      native_host=paths.native_host,
                                      requested_transport=ipc.WORKER_TRANSPORT_LOOPBACK_TCP)
    assert plan.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP and plan.pipe_name is None
    assert worker_transport_arguments(("127.0.0.1", 32002), plan, factory) == ("--port", "32002")


def test_a_windows_host_never_builds_a_pipe_name_for_a_foreign_launch():
    """A native Windows host with a non-Windows launch target fails closed."""
    factory = factory_for()
    with pytest.raises(ExecutionContractError) as caught:
        ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                   platform_name="darwin", native_host="nt")
    assert "needs a Windows Worker launch" in str(caught.value)


def test_a_managed_windows_worker_routes_to_the_pipe_without_any_opt_in(monkeypatch, tmp_path):
    """The normal managed creation path takes the reversed dial on its own."""
    import dataclasses
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch,
                                                                                   tmp_path)
    assert worker._worker_transport_requested is None
    assert worker.paths.host_platform is None
    worker.paths = dataclasses.replace(worker.paths, host_platform="nt")
    trace = []
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: PreBirthPipe(built, trace=trace, worker=worker))
    _pipe_ready_patch(monkeypatch, factory, worker, None)
    seen = []

    def healthy(**kwargs):
        # The software child answers no RPC, and the shared fixture hook reads
        # worker.endpoint, which a reverse-dial Worker must never expose.
        seen.append((worker._pipe_transport is not None, getattr(worker, "_port", None)))
        return {"status": "HEALTHY"}

    monkeypatch.setattr(worker, "health", healthy)

    assert worker.start()["status"] == "HEALTHY"
    assert seen == [(True, None)]
    assert worker._ipc_plan is not None
    assert worker._ipc_plan.transport == ipc.WORKER_TRANSPORT_NAMED_PIPE
    command = list(commands[0])
    assert command[command.index("--pipe") + 1] == worker._ipc_plan.pipe_name
    assert "--port" not in command
    assert trace == [("arm", 0), ("open", 456, True)]
    assert worker._port is None
    assert worker._listener_identity[3] == ipc.WORKER_TRANSPORT_NAMED_PIPE
    published = json.loads((worker.state_dir / "worker_endpoint.json").read_text(encoding="utf-8"))
    assert published["transport"] == ipc.WORKER_TRANSPORT_NAMED_PIPE and "port" not in published
    assert "token" not in published
    assert worker._token not in (worker.state_dir / "worker_endpoint.json").read_text(encoding="utf-8")


def test_the_same_worker_off_a_windows_host_keeps_the_tcp_launch(monkeypatch, tmp_path):
    """A host that is not Windows keeps the historical direction and argv."""
    from tests._prepared_launch_software_fixture import worker_start as prepared_start
    factory, worker, processes, commands, compiled, health, reads = prepared_start(monkeypatch,
                                                                                   tmp_path)
    assert worker.paths.native_host != "nt"
    plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                      platform_name=worker.paths.platform_name,
                                      native_host=worker.paths.native_host)
    assert plan.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP
    assert worker.start()["status"] == "HEALTHY"
    command = list(commands[0])
    assert "--port" in command and "--pipe" not in command
    assert (worker._ipc_plan is None
            or worker._ipc_plan.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP)


@pytest.fixture(autouse=True)
def _host_can_hold_an_exemption(monkeypatch):
    """Make the Windows-only applicability predicate true for this suite.

    Every loopback case here models a Windows host, so the re-observation has to run;
    one case restores the real predicate to check the boundary itself.
    """
    from comsol_mcp import _windows_t037_qualification_run as qualification
    monkeypatch.setattr(qualification, "loopback_state_is_observable", lambda: True)


def _live_c_bound_to(daemon, profile):
    """A live C whose only loopback input is the real durable journal."""
    from comsol_mcp import _windows_t037_qualification_run as qualification
    live = qualification.OriginalLiveC.__new__(qualification.OriginalLiveC)
    live.profile = profile
    live.loopback_observation = None
    live.operation = NS(enrollment=NS(daemon=daemon))
    return live


def test_live_c_binds_the_real_loopback_apply_and_refuses_any_drift(tmp_path, monkeypatch):
    """The check reads the durable leaf the sequence produced, not a caller hint.

    The exemption list itself is the only emulated part: a software reader stands
    in for firewallapi, exactly as the exemption owner's own offline cases do.
    The plan, admission, journal rows, receipt and postimage all come from the real
    apply sequence.
    """
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import (BASELINE, environment, loopback_plan,
                                                 with_restore_provider, restore_grant,
                                                 tamper_apply_leaf)

    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)
    approved = loopback.config_sha(BASELINE + [target])
    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: NS(read=lambda: host._loopback_get(),
                                   write=lambda entries: host._loopback_set(entries)))

    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()
    assert live.loopback_observation["state"] == "MATCHED"
    assert live.loopback_observation["config_sha256"] == approved
    assert live.loopback_observation["entry_count"] == len(BASELINE) + 1
    durable = store.db.execute("SELECT admission_id,job_id FROM host_control_admissions "
                               "WHERE phase='APPLY' AND state='APPLIED'").fetchone()
    assert live.loopback_observation["admission_id"] == durable["admission_id"]

    # The entry present but the list no longer equal to the approved postimage.
    host.externally_set([dict(item) for item in BASELINE])
    with pytest.raises(ExecutionContractError) as drifted:
        live._check_owned_loopback()
    assert "drifted from the approved postimage" in str(drifted.value)
    host.externally_set(BASELINE + [target])

    # A later successful restore is the real withdrawal, and it is refused.
    restored_env = with_restore_provider(env, tmp_path, "restore-provider",
                                         restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(restored_env, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    with pytest.raises(ExecutionContractError) as withdrawn:
        live._check_owned_loopback()
    assert "no active durable loopback exemption apply" in str(withdrawn.value)
    restored_env[6].close()

    # A profile the sequence never applied for gets no exemption proof.
    other = environment(tmp_path / "other", monkeypatch)
    unmatched = _live_c_bound_to(other[9], other[10])
    with pytest.raises(ExecutionContractError) as unbound:
        unmatched._check_owned_loopback()
    assert "no durable loopback exemption leaf" in str(unbound.value)

    # A journal row that no longer matches its own profile target is unverifiable,
    # so it is refused on its own store rather than after an unrelated restore.
    tamper_root = tmp_path / "tampered"
    tamper_root.mkdir()
    tamper_env = environment(tamper_root, monkeypatch)
    assert "error" not in dispatch(tamper_env)
    tamper_apply_leaf(tamper_env[5], lambda document: document["loopback_target"].update(attributes=1))
    with pytest.raises(ExecutionContractError) as tampered:
        _live_c_bound_to(tamper_env[9], tamper_env[10])._check_owned_loopback()
    # The exemption module's own journal validator rejects the tampered leaf.
    assert "loopback dependency digest differs" in str(tampered.value)


def _loopback_env_with_applies(tmp_path, monkeypatch, refs):
    """The real software sequence with one durable grant per requested apply ref."""
    from tests.test_windows_host_change import _grant, _write_provider
    from tests.test_windows_w15_loopback import environment
    env = list(environment(tmp_path, monkeypatch))
    profile, plan = env[0], env[1]
    provider = _write_provider(tmp_path / "two-apply-provider", profile,
                               [_grant(profile, "host.change.apply", ref, plan.sha256, phase="APPLY")
                                for ref in refs])
    env[6] = provider
    env[7].authorization_verifier = provider
    env[8].provider = provider
    return tuple(env)


def test_live_c_follows_a_real_apply_restore_reapply_cycle(tmp_path, monkeypatch):
    """An authorized cycle keeps qualifying; the open lineage apply is the binding."""
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import (BASELINE, restore_grant,
                                                with_restore_provider)

    env = _loopback_env_with_applies(tmp_path, monkeypatch, ["apply-once", "apply-again"])
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    first = dispatch(env)
    assert "error" not in first, repr(first.get("error"))
    restored_env = with_restore_provider(env, tmp_path, "cycle-restore",
                                         restore_grant(profile, plan, first["result"], BASELINE))
    restored = dispatch(restored_env, "RESTORE", first["result"], "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    authority.authorization_verifier = provider
    executor.provider = provider
    again = dispatch(env, "APPLY", None, "apply-again")
    assert "error" not in again, repr(again.get("error"))

    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: NS(read=lambda: host._loopback_get(),
                                   write=lambda entries: host._loopback_set(entries)))
    target = loopback.target_entry(profile.windows_isolation)
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()
    second = store.db.execute(
        "SELECT admission_id FROM host_control_admissions WHERE phase='APPLY' AND state='APPLIED' "
        "ORDER BY rowid DESC LIMIT 1").fetchone()
    assert live.loopback_observation["admission_id"] == second["admission_id"]
    assert live.loopback_observation["config_sha256"] == loopback.config_sha(BASELINE + [target])
    assert live.loopback_observation["entry_count"] == len(BASELINE) + 1

    # Two applies that are both open is ambiguous, not a choice of the newest one.
    overlap_root = tmp_path / "overlap"
    overlap_root.mkdir()
    overlap = _loopback_env_with_applies(overlap_root, monkeypatch, ["apply-once", "apply-again"])
    assert "error" not in dispatch(overlap)
    assert "error" not in dispatch(overlap, "APPLY", None, "apply-again")
    with pytest.raises(ExecutionContractError) as ambiguous:
        _live_c_bound_to(overlap[9], overlap[10])._check_owned_loopback()
    assert "both active for this profile" in str(ambiguous.value)


def test_live_c_refuses_a_loopback_admission_whose_effect_stayed_unverified(tmp_path, monkeypatch):
    """An UNKNOWN setter is not reconciled by an earlier verified apply.

    The apply/restore/re-apply history is valid up to the point where a later
    admission ends UNKNOWN with its write attempted: the durable journal cannot say
    what the live list is now, so live C refuses instead of reading the older row.
    """
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import BASELINE, restore_grant, with_restore_provider

    env = _loopback_env_with_applies(tmp_path, monkeypatch, ["apply-once", "apply-again"])
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    first = dispatch(env)
    assert "error" not in first, repr(first.get("error"))
    restored_env = with_restore_provider(env, tmp_path, "unknown-restore",
                                         restore_grant(profile, plan, first["result"], BASELINE))
    restored = dispatch(restored_env, "RESTORE", first["result"], "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    authority.authorization_verifier = provider
    executor.provider = provider

    def applied_then_raise(entries):
        host.set_calls.append([dict(item) for item in entries])
        host.state = [dict(item) for item in entries]
        raise OSError("Set completed in the OS then the binding raised")

    host._loopback_set = applied_then_raise
    previous_sets = len(host.set_calls)
    unknown = dispatch(env, "APPLY", None, "apply-again")
    assert "error" in unknown and unknown["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert unknown["error"].safe_retry is False
    assert unknown["error"].details["cause_code"] == "OSError"
    assert len(host.set_calls) == previous_sets + 1
    assert store.db.execute("SELECT status FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()[0] == "UNKNOWN"

    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: NS(read=lambda: host._loopback_get(),
                                   write=lambda entries: host._loopback_set(entries)))
    with pytest.raises(ExecutionContractError) as unresolved:
        _live_c_bound_to(daemon, wrapper)._check_owned_loopback()
    assert "is unresolved" in str(unresolved.value)


def test_the_qualification_runtime_paths_route_on_the_host_that_owns_the_endpoint(tmp_path):
    """OriginalQualificationRun picks its Worker transport without naming one.

    runtime_inputs is the qualification producer: it returns the JavaWorkerPaths
    that run_vendor hands to PersistentJavaWorker with no transport argument.  The
    launch platform is fixed to 'nt' there, so the decision has to come from the
    host that owns the endpoint, which is what this checks in both directions.
    """
    import pathlib
    from comsol_mcp import _windows_t037_qualification_run as qualification
    factory = factory_for()
    profile = factory.profile
    runtime = NS(runtime_id="w15-runtime", installation_root=tmp_path,
                 preferences_dir=tmp_path, session_state_root=tmp_path,
                 java_executable=pathlib.Path("/jdk/bin/java"))
    run = qualification.OriginalQualificationRun.__new__(
        qualification.OriginalQualificationRun)
    run.operation = NS(recipe=NS(runtime_id="w15-runtime"), enrollment=NS(
        profile=NS(workspace_root=str(tmp_path),
                   host_resource_profile=profile.host_resource_profile),
        daemon=NS(_resolve_session_runtime=lambda *args: runtime)))

    _, paths = run.runtime_inputs(factory)
    assert paths.platform_name == "nt" and paths.host_platform is None
    assert paths.native_host != "nt"  # this check runs on a non-Windows host
    off_host = ipc.derive_worker_ipc_plan(profile, factory.session_id,
                                          platform_name=paths.platform_name,
                                          native_host=paths.native_host)
    on_host = ipc.derive_worker_ipc_plan(profile, factory.session_id,
                                         platform_name=paths.platform_name,
                                         native_host="nt")
    assert off_host.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP
    assert on_host.transport == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert worker_transport_arguments(("127.0.0.1", 32002), on_host, factory) == (
        "--pipe", on_host.pipe_name)
    # run_vendor must keep handing that path to the Worker with no override: it
    # constructs PersistentJavaWorker without a transport argument.
    import inspect
    assert "worker_transport" not in inspect.getsource(
        qualification.OriginalQualificationRun.run_vendor)


def test_a_superseded_unresolved_loopback_apply_still_blocks_live_c(tmp_path, monkeypatch):
    """A later verified apply does not prove the earlier setter stopped.

    The stalled apply really wrote the list and then lost its binding, so its
    admission stays UNKNOWN in the durable journal. A fresh authorized apply
    afterwards verifies the exact list again, and the live list is exactly that
    newest apply's approved postimage, so nothing here is a drift or a missing
    apply: the refusal is only the unresolved admission. Reconciling it needs an
    explicit terminal record for that admission, which this journal never claims.
    """
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import (BASELINE, restore_grant,
                                                 with_restore_provider)

    env = _loopback_env_with_applies(tmp_path, monkeypatch,
                                     ["apply-once", "apply-again", "apply-third"])
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    first = dispatch(env)
    assert "error" not in first, repr(first.get("error"))
    restored_env = with_restore_provider(env, tmp_path, "superseded-restore",
                                         restore_grant(profile, plan, first["result"], BASELINE))
    restored = dispatch(restored_env, "RESTORE", first["result"], "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    authority.authorization_verifier = provider
    executor.provider = provider

    def applied_then_raise(entries):
        host.set_calls.append([dict(item) for item in entries])
        host.state = [dict(item) for item in entries]
        raise OSError("Set completed in the OS then the binding raised")

    host._loopback_set = applied_then_raise
    previous_sets = len(host.set_calls)
    unknown = dispatch(env, "APPLY", None, "apply-again")
    assert "error" in unknown and unknown["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert unknown["error"].safe_retry is False
    assert unknown["error"].details["cause_code"] == "OSError"
    assert len(host.set_calls) == previous_sets + 1
    assert store.db.execute("SELECT status FROM jobs ORDER BY rowid DESC LIMIT 1"
                            ).fetchone()[0] == "UNKNOWN"

    # A fresh authorized apply whose own readback verifies the exact list.
    host._loopback_set = lambda entries: (host.set_calls.append([dict(item) for item in entries]),
                                          setattr(host, "state", [dict(item) for item in entries]))
    recovery = dispatch(env, "APPLY", None, "apply-third")
    assert "error" not in recovery, repr(recovery.get("error"))

    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: NS(read=lambda: host._loopback_get(),
                                   write=lambda entries: host._loopback_set(entries)))
    target = loopback.target_entry(profile.windows_isolation)
    newest = json.loads(store.db.execute(
        "SELECT o.result FROM operations o JOIN host_control_admissions a"
        " ON a.operation_id=o.operation_id WHERE o.status='SUCCEEDED' AND a.phase='APPLY'"
        " ORDER BY a.rowid DESC LIMIT 1").fetchone()[0])
    # The newest apply did verify the exact list, and the live list still equals its
    # approved postimage, so this refusal cannot be drift or a closed lineage.
    assert newest["loopback_postimage_state"] == "EXACT_LIST_VERIFIED"
    assert host._loopback_get() == BASELINE + [target]
    with pytest.raises(ExecutionContractError) as unresolved:
        _live_c_bound_to(daemon, wrapper)._check_owned_loopback()
    assert "is unresolved" in str(unresolved.value)
    assert "no active durable" not in str(unresolved.value)
    assert "drifted" not in str(unresolved.value)


def test_a_running_loopback_admission_poisons_live_c_until_it_resolves(tmp_path, monkeypatch):
    """The live check refuses while a setter is still in flight, then recovers.

    The write gate is a real stall inside the effect boundary, so the durable
    operation really is RUNNING with its mutation intent recorded. A verified
    earlier apply is not enough here: the in-flight setter can still change the
    machine-wide list after this read, so the only sound answer is to refuse.
    """
    import threading
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import (BASELINE, restore_grant,
                                                 with_restore_provider)

    env = _loopback_env_with_applies(tmp_path, monkeypatch, ["apply-once", "apply-again"])
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    first = dispatch(env)
    assert "error" not in first, repr(first.get("error"))
    restored_env = with_restore_provider(env, tmp_path, "running-restore",
                                         restore_grant(profile, plan, first["result"], BASELINE))
    restored = dispatch(restored_env, "RESTORE", first["result"], "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    authority.authorization_verifier = provider
    executor.provider = provider

    inside = threading.Event()
    release = threading.Event()

    def gated_set(entries):
        host.set_calls.append([dict(item) for item in entries])
        host.state = [dict(item) for item in entries]
        inside.set()
        assert release.wait(timeout=20.0), "the stalled setter was never released"

    host._loopback_set = gated_set
    runner = threading.Thread(target=lambda: holder.update(
        dispatch(env, "APPLY", None, "apply-again")), daemon=True)
    holder = {}
    runner.start()
    assert inside.wait(timeout=20.0), "the apply never reached the write boundary"
    try:
        running = store.db.execute(
            "SELECT o.status,a.state FROM host_control_admissions a "
            "JOIN operations o ON o.operation_id=a.operation_id ORDER BY a.rowid DESC LIMIT 1"
        ).fetchone()
        assert running["status"] == "RUNNING"
        monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                            lambda: NS(read=lambda: host._loopback_get(),
                                       write=lambda entries: host._loopback_set(entries)))
        target = loopback.target_entry(profile.windows_isolation)
        assert host._loopback_get() == BASELINE + [target]  # the list already looks right
        with pytest.raises(ExecutionContractError) as in_flight:
            _live_c_bound_to(daemon, wrapper)._check_owned_loopback()
        assert "is unresolved" in str(in_flight.value)
    finally:
        release.set()
        runner.join(timeout=30.0)
    assert not runner.is_alive()
    assert "error" not in holder, repr(holder.get("error"))

    # The same admission resolved successfully, so the lineage is understood again.
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()
    assert live.loopback_observation["state"] == "MATCHED"
def test_live_c_refuses_a_restore_whose_source_binding_names_another_apply(tmp_path, monkeypatch):
    """The restore-to-apply pairing is read from the journal, never from row order.

    Every admission here is terminal and the live list ends exactly at the newest
    apply's verified postimage, so drift and ambiguity are both absent. The second
    apply is a read-back-only effect, because the trusted SID was already exempted by
    someone else, so it carries a different receipt identity from the first apply and
    its restore is authorized against that identity. Retargeting that restore's stored
    source_receipt_sha256 at the first apply's receipt is exactly what pairing by row
    order would accept, and it is refused.
    """
    from comsol_mcp import _windows_loopback_exemption as loopback
    from tests.test_windows_service_sid_controller import dispatch
    from tests.test_windows_w15_loopback import (BASELINE, restore_grant,
                                                 with_restore_provider)

    env = _loopback_env_with_applies(tmp_path, monkeypatch,
                                     ["apply-once", "apply-again", "apply-third"])
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    target = loopback.target_entry(profile.windows_isolation)
    # The second apply journals a baseline that already holds the target. The shared
    # fixture's own "the baseline is always BASELINE" invariant is not under test here.
    host.store = None
    first = dispatch(env)
    assert "error" not in first, repr(first.get("error"))
    receipt_one = first["result"]
    first_restore = with_restore_provider(env, tmp_path, "first-restore",
                                          restore_grant(profile, plan, receipt_one, BASELINE))
    assert "error" not in dispatch(first_restore, "RESTORE", receipt_one, "restore-once")
    authority.authorization_verifier = provider
    executor.provider = provider

    host.externally_set([dict(item) for item in BASELINE] + [dict(target)])
    second = dispatch(env, "APPLY", None, "apply-again")
    assert "error" not in second, repr(second.get("error"))
    receipt_two = second["result"]
    assert receipt_two.receipt_sha256 != receipt_one.receipt_sha256
    second_restore = with_restore_provider(env, tmp_path, "second-restore",
                                           restore_grant(profile, plan, receipt_two,
                                                         BASELINE + [target],
                                                         ref="restore-second", no_op=True))
    restored_second = dispatch(second_restore, "RESTORE", receipt_two, "restore-second")
    assert "error" not in restored_second, repr(restored_second.get("error"))
    authority.authorization_verifier = provider
    executor.provider = provider
    third = dispatch(env, "APPLY", None, "apply-third")
    assert "error" not in third, repr(third.get("error"))

    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: NS(read=lambda: host._loopback_get(),
                                   write=lambda entries: host._loopback_set(entries)))
    live_list = BASELINE + [target]
    assert host._loopback_get() == live_list
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()  # the journal exactly as produced is admissible
    assert live.loopback_observation["state"] == "MATCHED"
    assert live.loopback_observation["config_sha256"] == loopback.config_sha(live_list)

    original = store.db.execute("SELECT rowid,source_plan_sha256,source_receipt_sha256"
                                " FROM host_control_admissions WHERE phase='RESTORE'"
                                " ORDER BY rowid").fetchall()
    assert len(original) == 2
    # Mutation A: point that restore at the other apply's receipt. Nothing else in
    # the journal, the receipts or the live list changes.
    with store.lock:
        store.db.execute("UPDATE host_control_admissions SET source_receipt_sha256=?"
                         " WHERE phase='RESTORE'"
                         " AND rowid=(SELECT MAX(rowid) FROM host_control_admissions"
                         " WHERE phase='RESTORE')", (receipt_one.receipt_sha256,))
        store.db.commit()
    with pytest.raises(ExecutionContractError) as mismatched:
        _live_c_bound_to(daemon, wrapper)._check_owned_loopback()
    assert "does not bind the apply that is active" in str(mismatched.value)
    assert "drifted" not in str(mismatched.value)

    # Mutation B: the plan half of the binding is verified as well. One restore keeps
    # its own receipt but names a foreign apply plan.
    rows = original
    with store.lock:
        store.db.execute("UPDATE host_control_admissions SET source_receipt_sha256=?,"
                         " source_plan_sha256=? WHERE rowid=?",
                         (receipt_two.receipt_sha256, "ab" * 32, rows[0]["rowid"]))
        store.db.commit()
    with pytest.raises(ExecutionContractError) as replanned:
        _live_c_bound_to(daemon, wrapper)._check_owned_loopback()
    assert "does not bind the apply that is active" in str(replanned.value)

    # With both bindings repaired the same lineage is admissible again, so the two
    # refusals above came from the binding and from nothing else.
    with store.lock:
        store.db.execute("UPDATE host_control_admissions SET source_plan_sha256=?,"
                         " source_receipt_sha256=? WHERE rowid=?",
                         (rows[0]["source_plan_sha256"], rows[0]["source_receipt_sha256"],
                          rows[0]["rowid"]))
        store.db.execute("UPDATE host_control_admissions SET source_receipt_sha256=? WHERE rowid=?",
                         (rows[1]["source_receipt_sha256"], rows[1]["rowid"]))
        store.db.commit()
    repaired = _live_c_bound_to(daemon, wrapper)
    repaired._check_owned_loopback()
    assert repaired.loopback_observation["state"] == "MATCHED"


def test_live_c_claims_no_loopback_proof_where_no_exemption_can_exist(tmp_path, monkeypatch):
    """The applicability boundary is a stated absence of proof, never a pass.

    On a host that cannot hold an AppContainer exemption the check must not read a
    journal or invent a match; on a host that can, the very same live C refuses
    because the durable leaf it needs is missing. That difference is the boundary.
    """
    import os as host_os
    from comsol_mcp import _windows_t037_qualification_run as qualification
    from tests.test_windows_w15_loopback import environment

    monkeypatch.setattr(qualification, "loopback_state_is_observable",
                        lambda: host_os.name == "nt")
    if qualification.loopback_state_is_observable():
        pytest.skip("this host is Windows, where the exemption proof is mandatory")
    env = environment(tmp_path, monkeypatch)
    profile = env[10]
    unbound = qualification.OriginalLiveC.__new__(qualification.OriginalLiveC)
    unbound.profile = profile
    unbound.loopback_observation = None
    # No store at all: a live C that tried to bind a leaf would fail here, so the
    # recorded state proves the check short-circuited instead of reasoning about it.
    unbound.operation = NS(enrollment=NS(daemon=NS(store=None)))
    unbound._check_owned_loopback()
    assert unbound.loopback_observation == {"state": "NOT_APPLICABLE_NON_WINDOWS_HOST",
                                           "host_os": host_os.name}

    # The same live C on a host that can hold the exemption is refused outright.
    monkeypatch.setattr(qualification, "loopback_state_is_observable", lambda: True)
    with pytest.raises(ExecutionContractError) as required:
        unbound._check_owned_loopback()
    assert "requires the original operation store" in str(required.value)


def _retained_start_worker(tmp_path, monkeypatch, *, transport="pipe"):
    """A Worker whose child was already born with its transport; start() runs again.

    The retained child, birth plan, and host transport are seeded directly and the
    fixed-listener intent is stood in, so these cases pin the repeat-start
    lifecycle decisions without re-running the prepared-launch birth itself.
    """
    factory, plan = _pipe_plan()
    paths = worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                          project_root=tmp_path, platform_name="nt")
    if transport == "pipe":
        worker = worker_module.PersistentJavaWorker(paths, state_dir=tmp_path / "state",
                                                    worker_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    else:
        worker = worker_module.PersistentJavaWorker(paths, state_dir=tmp_path / "state")
    worker._process_factory = worker._original_process_factory = NS(
        profile=factory.profile, session_id=factory.session_id)
    worker._token = TEST_TOKEN
    worker._generation = 4
    worker._worker_instance_id = "w15-instance"
    worker._process = NS(pid=4242, poll=lambda: None)
    if transport == "pipe":
        worker._ipc_plan = plan
        worker._birth_ipc_plan = plan
        worker._pipe_transport = PreBirthPipe(plan, trace=[])
    else:
        plan = ipc.derive_worker_ipc_plan(factory.profile, factory.session_id, platform_name="nt")
        worker._ipc_plan = plan
        worker._birth_ipc_plan = plan
        worker._port = 32002
    calls = []
    monkeypatch.setattr(worker, "health",
                        lambda **kwargs: (calls.append(1), {"status": "HEALTHY"})[1])
    from comsol_mcp import _session_server
    monkeypatch.setattr(_session_server, "_t037_network_intent",
                        lambda factory: NS(worker_listen_port=32002))
    monkeypatch.setattr(worker_module, "WindowsNamedPipeServer",
                        lambda built: pytest.fail("repeat start must not arm a new pipe"))
    return worker, plan, calls


def test_repeat_start_of_a_live_pipe_worker_returns_health_not_unknown(monkeypatch, tmp_path):
    """The W15 defect: a live reverse-dial Worker keeps _port None and stayed UNKNOWN."""
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    transport_before = worker._pipe_transport
    assert worker._port is None
    assert worker.start()["status"] == "HEALTHY"
    assert calls == [1]
    assert worker._ipc_plan is plan
    assert worker._pipe_transport is transport_before
    assert transport_before.plan is plan
    assert worker._generation == 4


def test_repeat_start_with_a_lost_pipe_transport_stays_unknown(monkeypatch, tmp_path):
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    worker._pipe_transport = None
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert worker._startup_unknown is caught.value
    assert worker._ipc_plan is plan and calls == []
    with pytest.raises(worker_module.JavaWorkerError):
        worker.start()
    assert calls == []


def test_repeat_start_refuses_a_replaced_plan_without_rederiving(monkeypatch, tmp_path):
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    forged = ipc.derive_worker_ipc_plan(worker._process_factory.profile,
                                        worker._process_factory.session_id,
                                        platform_name="nt",
                                        requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    assert forged.pipe_name != plan.pipe_name
    worker._ipc_plan = forged
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    # The validator refuses the tampering; it never papers over it by re-deriving.
    assert worker._ipc_plan is forged and calls == []


def test_repeat_start_refuses_a_pipe_pair_that_contradicts_the_birth(monkeypatch, tmp_path):
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    forged = ipc.derive_worker_ipc_plan(worker._process_factory.profile,
                                        worker._process_factory.session_id,
                                        platform_name="nt",
                                        requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    # Even a self-consistent plan/transport pair that no birth claimed is refused.
    worker._ipc_plan = forged
    worker._pipe_transport = PreBirthPipe(forged, trace=[])
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert worker._startup_unknown is caught.value
    assert worker._ipc_plan is forged and calls == []


def test_repeat_start_keeps_tcp_health_and_refuses_a_lost_port(monkeypatch, tmp_path):
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch, transport="tcp")
    assert plan.transport == ipc.WORKER_TRANSPORT_LOOPBACK_TCP
    assert worker.start()["status"] == "HEALTHY"
    assert worker._ipc_plan is plan and calls == [1]
    worker._port = None
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert calls == [1]


def test_repeat_start_refuses_a_transport_that_does_not_own_the_retained_plan(monkeypatch, tmp_path):
    """The plan witness is not enough: the transport must hold that very plan."""
    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    forged = ipc.derive_worker_ipc_plan(worker._process_factory.profile,
                                        worker._process_factory.session_id,
                                        platform_name="nt",
                                        requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    # The retained plan and its birth witness still agree; only the transport was
    # swapped onto a different name, which is exactly an ownership split.
    worker._pipe_transport = PreBirthPipe(forged, trace=[])
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker.start()
    assert caught.value.execution_state_unknown
    assert worker._startup_unknown is caught.value
    assert worker._ipc_plan is plan and calls == []


def test_a_dead_pipe_child_must_release_its_transport_before_any_rebirth(monkeypatch, tmp_path):
    """Re-arming over an unresolved release would only collide with ourselves."""
    class UncertainPipe(PreBirthPipe):
        def close(self):
            raise ExecutionContractError("NATIVE_RESOURCE_RELEASE_UNKNOWN",
                                         "named pipe instance release is unconfirmed")

    worker, plan, calls = _retained_start_worker(tmp_path, monkeypatch)
    stuck = UncertainPipe(plan, trace=[])
    worker._pipe_transport = stuck
    worker._process = NS(pid=4242, poll=lambda: 1)  # the birth child is gone
    with pytest.raises(ExecutionContractError) as refused:
        worker.start()
    assert refused.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    # The unresolved transport stays inspectable, and no second claim is attempted
    # (the repeat-start fixture fails on any WindowsNamedPipeServer construction).
    assert stuck.closed == 0 and worker._pipe_transport is stuck
    assert calls == []
    with pytest.raises(ExecutionContractError) as again:
        worker.start()
    assert again.value.code == "NATIVE_RESOURCE_RELEASE_UNKNOWN"
    assert worker._pipe_transport is stuck and calls == []


class FakeStream:
    """Buffered makefile-view stand-in recording every write, flush, and close."""

    def __init__(self, lines, *, trace=None, fail_on_read=None):
        self.lines = list(lines)
        self.trace = trace
        self.fail_on_read = fail_on_read
        self.writes = []
        self.flush_calls = 0
        self.close_calls = 0

    def write(self, payload):
        self.writes.append(payload)
        return len(payload)

    def flush(self):
        self.flush_calls += 1

    def readline(self):
        if not self.lines and self.fail_on_read is not None:
            raise self.fail_on_read
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        self.close_calls += 1
        if self.trace is not None:
            self.trace.append("stream")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class FakeTcpChannel:
    """Loopback socket stand-in whose makefile view must close with it."""

    def __init__(self, stream, *, trace=None):
        self.stream = stream
        self.trace = trace
        self.close_calls = 0
        self.makefile_modes = []

    def settimeout(self, value):
        return None

    def makefile(self, mode, *args, **kwargs):
        self.makefile_modes.append(mode)
        return self.stream

    def close(self):
        self.close_calls += 1
        if self.trace is not None:
            self.trace.append("channel")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


def _tcp_request_worker(tmp_path, monkeypatch, channel):
    worker = worker_module.PersistentJavaWorker(
        worker_module.JavaWorkerPaths(tmp_path / "comsol", tmp_path / "jdk",
                                      project_root=tmp_path),
        state_dir=tmp_path / "state")
    worker._token = TEST_TOKEN
    worker._generation = 4
    worker._process = NS(pid=4242)
    worker._port = 39001
    monkeypatch.setattr(worker_module.socket, "create_connection", lambda *a, **k: channel)
    return worker


def test_tcp_stream_closes_before_its_socket_on_success_and_on_timeout(tmp_path, monkeypatch):
    auth = (json.dumps({"ok": True, "type": "authenticated", "generation": 4},
                       separators=(",", ":")) + "\n").encode()
    succeeded = (json.dumps({"ok": True, "request_id": "w15-tcp-1", "status": "SUCCEEDED",
                             "result": {"ok": True}}, separators=(",", ":")) + "\n").encode()
    trace = []
    stream = FakeStream([auth, succeeded], trace=trace)
    channel = FakeTcpChannel(stream, trace=trace)
    worker = _tcp_request_worker(tmp_path, monkeypatch, channel)
    outcome = worker._request({"type": "codec_selftest", "request_id": "w15-tcp-1"}, timeout_s=2.0)
    assert outcome["status"] == "SUCCEEDED"
    assert channel.makefile_modes == ["rwb"]
    assert trace == ["stream", "channel"]
    assert stream.close_calls == 1 and channel.close_calls == 1
    assert len(stream.writes) == 2 and stream.flush_calls == 2

    trace = []
    stream = FakeStream([auth], trace=trace, fail_on_read=TimeoutError())
    channel = FakeTcpChannel(stream, trace=trace)
    worker = _tcp_request_worker(tmp_path, monkeypatch, channel)
    with pytest.raises(worker_module.JavaWorkerTimeout) as caught:
        worker._request({"type": "codec_selftest", "request_id": "w15-tcp-2"}, timeout_s=2.0)
    assert trace == ["stream", "channel"]
    assert stream.close_calls == 1 and channel.close_calls == 1
    assert caught.value.reply["status"] == "UNKNOWN"
    assert caught.value.reply["execution_state_unknown"] is True
    assert worker._known_requests["w15-tcp-2"]["reason"] == "rpc_timeout"


def test_a_named_pipe_channel_closes_exactly_once_per_request(tmp_path):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    channel = FakeChannel([_challenge(worker),
                           json.dumps({"ok": True, "request_id": "w15-11", "status": "SUCCEEDED",
                                       "result": {"ok": True}}).encode() + b"\n"])
    transport.channels = [channel]
    reply = worker._request({"type": "codec_selftest", "request_id": "w15-11"}, timeout_s=2.0)
    assert reply["status"] == "SUCCEEDED"
    assert channel.close_calls == 1
    assert transport.open_calls == [(2.0, 4242)]


def test_admission_time_reduces_the_remaining_exchange_deadline(tmp_path, monkeypatch):
    factory, plan = _pipe_plan()
    transport = RecordingTransport([])
    worker = _pipe_worker(tmp_path, plan, transport)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock["now"])
    channel = FakeChannel([])

    def slow_open(*, timeout_s, expected_client_pid):
        transport.open_calls.append((timeout_s, expected_client_pid))
        clock["now"] += 3.0  # the admit itself consumes part of the budget
        return channel

    monkeypatch.setattr(transport, "open", slow_open)
    opened = worker._open_worker_channel(5.0)
    assert opened is channel
    assert channel.deadline == 1005.0
    assert channel.deadline - clock["now"] == 2.0


def test_tcp_stream_closes_before_its_socket_on_an_authentication_refusal(tmp_path, monkeypatch):
    """The UNKNOWN authentication path is an exit path for the lanes too."""
    trace = []
    stream = FakeStream([b'{"ok": false, "type": "nope", "generation": 0}\n'], trace=trace)
    channel = FakeTcpChannel(stream, trace=trace)
    worker = _tcp_request_worker(tmp_path, monkeypatch, channel)
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        worker._request({"type": "codec_selftest", "request_id": "w15-tcp-3"}, timeout_s=2.0)
    assert caught.value.reply["reason"] == "authentication_rejected"
    assert caught.value.execution_state_unknown is True
    assert trace == ["stream", "channel"]
    assert stream.close_calls == 1 and channel.close_calls == 1


def test_exchange_deadline_exhausted_by_a_slow_admit_refuses_before_peer_io(tmp_path):
    """One absolute deadline covers admit plus exchange on the real channel.

    The pipe instance is admitted inside the same budget, so an admit that burns
    the budget leaves the channel refusing to read the peer at all; the request
    becomes UNKNOWN timeout state with the channel closed and the owned name
    intact.
    """
    factory, plan = _pipe_plan()
    api = FakePipeApi(connect_hook=lambda handle: time.sleep(0.06))
    server = ipc.WindowsNamedPipeServer(plan, api=api)
    server.arm()
    worker = _pipe_worker(tmp_path, plan, server)
    with pytest.raises(worker_module.JavaWorkerTimeout) as caught:
        worker._request({"type": "codec_selftest", "request_id": "w15-12"}, timeout_s=0.05)
    assert caught.value.reply["execution_state_unknown"] is True
    assert worker._known_requests["w15-12"]["reason"] == "rpc_timeout"
    assert not [event for event in api.events if event[0] in ("read", "write")]
    # The refused channel released its instance; the keeper still owns the name.
    assert server.instances_open() == 1 and not server.unusable()
    server.close()
    assert server.instances_open() == 0 and server.unresolved() == ()
