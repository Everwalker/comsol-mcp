"""Software-only W15 pipe-auth protocol and native-ABI checks.

Nothing here runs on Windows: every kernel32/advapi32 callable is a real
ctypes function pointed at a Python fake with the documented Win64 signature,
so what is pinned is the exact arguments, error-capture ordering, and
cancellation state machine the production api object uses.  This is not
native Windows evidence.  Native named-pipe creation, the AppContainer DACL,
and GetNamedPipeClientProcessId stay UNVERIFIED.

The protocol half pins the shared W15 fresh-challenge encoding: the exact
canonical HMAC bytes, the golden proofs the Java Worker reproduces, and the
rejection of malformed, reflected, replayed, or token-carrying challenges.
The Java Worker's authCanonicalBase() and hostProofAccepted() mirror these
rules; the live JDK 11 roundtrip lives in tests/test_java_worker_w15_ipc.py.
"""
from contextlib import ExitStack
import ctypes as C
import json
import threading
import time

import pytest

from comsol_mcp import _worker_ipc as ipc
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_fixed_listeners import factory_for


@pytest.fixture(autouse=True)
def _prepared_launch_stack():
    from tests._prepared_launch_software_fixture import enter_test
    with ExitStack() as stack:
        enter_test(stack)
        yield


def _plan():
    factory = factory_for()
    return ipc.derive_worker_ipc_plan(factory.profile, factory.session_id,
                                      platform_name="nt",
                                      requested_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)


# ---------------------------------------------------------------------------
# Shared-protocol golden vectors.  The Java Worker must produce byte-identical
# canonical strings and proofs for these inputs; the live JVM roundtrip is in
# test_java_worker_w15_ipc.py, and these literals pin the encoding so an
# accidental drift on either side fails here first.

GOLDEN_TOKEN = "w15-golden-parity-token-0123456789"
GOLDEN = dict(generation=7, instance_id="6f1e2a3b-4c5d-4e6f-8a7b-0c1d2e3f4a5b",
              worker_pid=4242, nonce_hex="ab" * 32)


def test_challenge_canonical_bytes_are_the_pinned_sequence():
    assert ipc.auth_challenge_canonical_bytes(**GOLDEN) == (
        b"comsol-mcp-w15-pipe-auth/v1\nworker-challenge\nv=1\ngeneration=7\n"
        b"instance_id=6f1e2a3b-4c5d-4e6f-8a7b-0c1d2e3f4a5b\nworker_pid=4242\n"
        b"nonce=" + (b"ab" * 32) + b"\n")


def test_host_proof_canonical_bytes_are_the_pinned_sequence():
    assert ipc.auth_host_proof_canonical_bytes(**GOLDEN) == (
        b"comsol-mcp-w15-pipe-auth/v1\nhost-proof\nv=1\ngeneration=7\n"
        b"instance_id=" + b"6f1e2a3b-4c5d-4e6f-8a7b-0c1d2e3f4a5b" + b"\nworker_pid=4242\n"
        b"nonce=" + (b"ab" * 32) + b"\n")


def test_the_two_domain_tags_separate_the_proofs():
    worker = ipc.compute_worker_auth_proof(GOLDEN_TOKEN, **GOLDEN)
    host = ipc.compute_host_auth_proof(GOLDEN_TOKEN, **GOLDEN)
    assert worker == "29bade0ec4fbd31699c29b4c5d94785eb7e4cbf3b55bd0ba791f6d5d67d01ff4"
    assert host == "78cfb6693c313db2358d07134c76f1bbf614cc52304714b7f855024550fe6aa9"
    assert worker != host


def test_host_proof_line_matches_the_pinned_vector():
    assert ipc.build_host_auth_proof_line(GOLDEN_TOKEN, **GOLDEN) == (
        b'{"type":"host_auth_proof","v":1,"generation":7,'
        b'"instance_id":"6f1e2a3b-4c5d-4e6f-8a7b-0c1d2e3f4a5b","worker_pid":4242,'
        b'"nonce":"' + (b"ab" * 32) + b'",'
        b'"host_proof":"78cfb6693c313db2358d07134c76f1bbf614cc52304714b7f855024550fe6aa9"}\n')


def test_canonical_roundtrip_and_proof_mismatch_rejections():
    line = ipc.build_host_auth_proof_line(GOLDEN_TOKEN, **GOLDEN)
    ipc.verify_host_auth_proof_line(line, token=GOLDEN_TOKEN, **GOLDEN)
    other = dict(GOLDEN, nonce_hex="cd" * 32)
    with pytest.raises(ExecutionContractError):
        ipc.verify_host_auth_proof_line(ipc.build_host_auth_proof_line(GOLDEN_TOKEN, **other),
                                        token=GOLDEN_TOKEN, **GOLDEN)
    foreign = "a" * 40
    with pytest.raises(ExecutionContractError):
        ipc.verify_host_auth_proof_line(ipc.build_host_auth_proof_line(foreign, **GOLDEN),
                                        token=GOLDEN_TOKEN, **GOLDEN)


AUTH_TOKEN = "w15-unit-parity-token-0123456789abcdef"
IID = "6f1e2a3b-4c5d-4e6f-8a7b-0c1d2e3f4a5b"
PID = 4242
NONCE = "ab" * 32


def _challenge_message(token=AUTH_TOKEN, *, generation=7, instance_id=IID, worker_pid=PID,
                       nonce=NONCE):
    return {"type": ipc.WORKER_AUTH_CHALLENGE_TYPE, "v": 1, "generation": generation,
            "instance_id": instance_id, "worker_pid": worker_pid, "nonce": nonce,
            "proof": ipc.compute_worker_auth_proof(token, generation=generation,
                instance_id=instance_id, worker_pid=worker_pid, nonce_hex=nonce)}


def _line(message):
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("ascii")


def _verify(line, token=AUTH_TOKEN):
    return ipc.verify_worker_auth_challenge(line, token=token, expected_instance_id=IID,
                                            expected_worker_pid=PID)


def test_a_genuine_challenge_verifies_and_echoes_its_fields():
    fields = _verify(_line(_challenge_message()))
    assert fields == {"generation": 7, "instance_id": IID, "worker_pid": PID,
                      "nonce_hex": NONCE}


def test_the_host_reply_carries_no_token_and_verifies_against_the_challenge():
    fields = _verify(_line(_challenge_message()))
    reply = ipc.build_host_auth_proof_line(AUTH_TOKEN, **fields)
    assert AUTH_TOKEN.encode("ascii") not in reply
    ipc.verify_host_auth_proof_line(reply, token=AUTH_TOKEN, generation=fields["generation"],
        instance_id=fields["instance_id"], worker_pid=fields["worker_pid"],
        nonce_hex=fields["nonce_hex"])


@pytest.mark.parametrize("mutate", [
    lambda m: m.update(proof="0" * 64),
    lambda m: m.update(proof="12" * 31 + "1"),
    lambda m: m.update(proof="AB" * 32),
    lambda m: m.update(nonce="12" * 31 + "1"),
    lambda m: m.update(nonce=("12" * 32).upper()),
    lambda m: m.update(nonce="12" * 32 + "12"),
    lambda m: m.update(generation=0),
    lambda m: m.update(generation=-3),
    lambda m: m.update(generation=ipc.AUTH_GENERATION_MAX + 1),
    lambda m: m.update(generation=7.0),
    lambda m: m.update(generation=True),
    lambda m: m.update(worker_pid=PID + 1),
    lambda m: m.update(worker_pid=0),
    lambda m: m.update(worker_pid=str(PID)),
    lambda m: m.update(worker_pid=True),
    lambda m: m.update(instance_id=IID + "x"),
    lambda m: m.update(instance_id="bad id"),
    lambda m: m.update(instance_id=IID[:10] + "\ninstance_id=x"),
    lambda m: m.update(instance_id=IID.replace("-", "_")),
    lambda m: m.update(v=2),
    lambda m: m.update(v=True),
    lambda m: m.update(type=ipc.WORKER_HELLO_TYPE),
    lambda m: m.update(type=ipc.HOST_AUTH_PROOF_TYPE),
    lambda m: m.__setitem__("token", AUTH_TOKEN),
    lambda m: m.pop("proof"),
    lambda m: m.pop("nonce"),
])
def test_malformed_or_wrong_challenges_are_rejected(mutate):
    message = _challenge_message()
    mutate(message)
    with pytest.raises(ExecutionContractError):
        _verify(_line(message))


def test_a_reflected_host_proof_never_passes_as_the_worker_proof():
    message = _challenge_message()
    message["proof"] = ipc.compute_host_auth_proof(AUTH_TOKEN, generation=7, instance_id=IID,
                                                   worker_pid=PID, nonce_hex=NONCE)
    with pytest.raises(ExecutionContractError):
        _verify(_line(message))


def test_a_proof_from_another_token_is_rejected():
    with pytest.raises(ExecutionContractError):
        _verify(_line(_challenge_message("b" * 40)))


def test_a_reflected_worker_proof_fails_as_host_proof():
    message = _challenge_message()
    worker_proof = message["proof"]
    reply = {"type": ipc.HOST_AUTH_PROOF_TYPE, "v": 1, "generation": 7, "instance_id": IID,
             "worker_pid": PID, "nonce": NONCE, "host_proof": worker_proof}
    with pytest.raises(ExecutionContractError):
        ipc.verify_host_auth_proof_line(_line(reply), token=AUTH_TOKEN, generation=7,
                                        instance_id=IID, worker_pid=PID, nonce_hex=NONCE)


@pytest.mark.parametrize("line", [
    b"",
    b"x" * (ipc.AUTH_MAX_HANDSHAKE_LINE_BYTES + 1) + b"\n",
    b"\xff\xfe\n",
    b'{"a":1}\n{"b":2}\n',
    b"{not json}\n",
    b"[1,2]\n",
    b'{"type":"x"}',
    "not bytes",
])
def test_malformed_lines_are_rejected_without_verification(line):
    with pytest.raises(ExecutionContractError):
        _verify(line)


@pytest.mark.parametrize("token", ["short", "x" * 31, "x" * 513, "with space" + "x" * 30,
                                   None, 7])
def test_malformed_tokens_are_refused(token):
    with pytest.raises(ExecutionContractError):
        _verify(_line(_challenge_message()), token=token)


def test_a_replayed_host_proof_fails_on_the_fresh_challenge():
    fields = _verify(_line(_challenge_message()))
    replay = ipc.build_host_auth_proof_line(AUTH_TOKEN, **fields)
    fresh = _verify(_line(_challenge_message(nonce="ff" * 32)))
    assert fresh["nonce_hex"] != fields["nonce_hex"]
    with pytest.raises(ExecutionContractError):
        ipc.verify_host_auth_proof_line(replay, token=AUTH_TOKEN,
            generation=fresh["generation"], instance_id=fresh["instance_id"],
            worker_pid=fresh["worker_pid"], nonce_hex=fresh["nonce_hex"])


# ---------------------------------------------------------------------------
# Native api call-capture tests.  Real ctypes callables with the documented
# Win64 signatures stand in for kernel32/advapi32, recording every argument
# and every GetLastError read, and poisoning the error slot from LocalFree
# and CloseHandle so a late read is visible instead of silently wrong.

class WinSecurityAttributes(C.Structure):
    _fields_ = [("nLength", C.c_ulong), ("lpSecurityDescriptor", C.c_void_p),
                ("bInheritHandle", C.c_int)]


class WinOverlapped(C.Structure):
    _fields_ = [("Internal", C.c_size_t), ("InternalHigh", C.c_size_t),
                ("Offset", C.c_ulong), ("OffsetHigh", C.c_ulong), ("hEvent", C.c_void_p)]


class AbiDll:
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


LOCALFREE_POISON_ERROR = 405
CLOSE_HANDLE_POISON_ERROR = 87


def _abi_api(script=None):
    spec = ipc.WindowsPipeNativeApi
    state = {"handles": 0x2000, "events": [], "closed": [], "calls": [], "descriptor": 0x5000,
             "last_error": 0, "transferred": 0, "script": dict(script or {})}

    def record(name, *args):
        state["calls"].append((name,) + args)

    def last_error():
        record("GetLastError")
        return state["last_error"]

    def convert(sddl, revision, descriptor, size):
        record("ConvertStringSecurityDescriptor", sddl, revision)
        C.cast(descriptor, C.POINTER(C.c_void_p))[0] = state["descriptor"]
        if size:
            C.cast(size, C.POINTER(C.c_ulong))[0] = 40
        return 1

    def create(name, open_mode, pipe_mode, maximum, out_buffer, in_buffer, timeout, attributes):
        record("CreateNamedPipeW", name, open_mode, pipe_mode, maximum, out_buffer, in_buffer,
               timeout, attributes)
        decoded = C.cast(attributes, C.POINTER(WinSecurityAttributes)).contents
        state["create"] = {"open_mode": open_mode, "pipe_mode": pipe_mode, "name": name,
                           "nLength": decoded.nLength,
                           "lpSecurityDescriptor": decoded.lpSecurityDescriptor,
                           "bInheritHandle": decoded.bInheritHandle}
        if state["script"].get("create_fails"):
            state["last_error"] = state["script"].get("create_error", spec.ERROR_ACCESS_DENIED)
            return (1 << (8 * C.sizeof(C.c_void_p))) - 1
        state["handles"] += 1
        return state["handles"]

    def local_free(value):
        record("LocalFree", value)
        state["last_error"] = LOCALFREE_POISON_ERROR
        return value

    def event(attributes, manual, initial, title):
        record("CreateEventW", manual, initial)
        state["handles"] += 1
        state["events"].append(state["handles"])
        return state["handles"]

    def close_handle(handle):
        record("CloseHandle", handle)
        state["closed"].append(handle)
        state["last_error"] = CLOSE_HANDLE_POISON_ERROR
        return 1

    def connect(handle, overlapped):
        record("ConnectNamedPipe", handle, overlapped)
        state["last_error"] = spec.ERROR_IO_PENDING
        return 0

    def read(handle, buffer, size, transferred, overlapped):
        record("ReadFile", handle, size)
        state["read_event"] = C.cast(overlapped, C.POINTER(WinOverlapped)).contents.hEvent
        state["last_error"] = spec.ERROR_IO_PENDING
        return 0

    def result(handle, overlapped, transferred, blocking):
        record("GetOverlappedResult", handle, blocking)
        C.cast(transferred, C.POINTER(C.c_ulong))[0] = state["transferred"]
        state["last_error"] = state["script"].get("result_error", 0)
        return state["script"].get("result_returns", 1)

    def cancel(handle, overlapped):
        record("CancelIoEx", handle)
        if not state["script"].get("cancel_returns", 1):
            state["last_error"] = state["script"].get("cancel_error", spec.ERROR_ACCESS_DENIED)
            return 0
        return 1

    def wait(handle, milliseconds):
        record("WaitForSingleObject", handle, milliseconds)
        sequence = state["script"].get("waits", [spec.WAIT_OBJECT_0])
        index = len([call for call in state["calls"] if call[0] == "WaitForSingleObject"]) - 1
        return sequence[index] if index < len(sequence) else spec.WAIT_OBJECT_0

    kernel = AbiDll({
        "CreateNamedPipeW": (C.c_void_p, [C.c_wchar_p, C.c_ulong, C.c_ulong, C.c_ulong,
            C.c_ulong, C.c_ulong, C.c_ulong, C.c_void_p], create),
        "ConnectNamedPipe": (C.c_int, [C.c_void_p, C.c_void_p], connect),
        "GetNamedPipeClientProcessId": (C.c_int, [C.c_void_p, C.c_void_p],
            lambda handle, target: (record("GetNamedPipeClientProcessId", handle),
                                    C.cast(target, C.POINTER(C.c_ulong)).__setitem__(0, PID),
                                    1)[-1]),
        "ReadFile": (C.c_int, [C.c_void_p, C.c_void_p, C.c_ulong, C.c_void_p, C.c_void_p], read),
        "WriteFile": (C.c_int, [C.c_void_p, C.c_void_p, C.c_ulong, C.c_void_p, C.c_void_p],
            lambda *args: (record("WriteFile", *args), 0)[-1]),
        "GetOverlappedResult": (C.c_int, [C.c_void_p, C.c_void_p, C.c_void_p, C.c_int], result),
        "CancelIoEx": (C.c_int, [C.c_void_p, C.c_void_p], cancel),
        "CreateEventW": (C.c_void_p, [C.c_void_p, C.c_int, C.c_int, C.c_wchar_p], event),
        "CloseHandle": (C.c_int, [C.c_void_p], close_handle),
        "WaitForSingleObject": (C.c_ulong, [C.c_void_p, C.c_ulong], wait),
        "GetLastError": (C.c_ulong, [], last_error),
        "LocalFree": (C.c_void_p, [C.c_void_p], local_free),
    })
    advapi = AbiDll({
        "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
            C.c_int, [C.c_wchar_p, C.c_ulong, C.c_void_p, C.c_void_p], convert),
    })
    api = ipc.WindowsPipeNativeApi(kernel=kernel, advapi=advapi)
    return api, kernel, advapi, state


def test_first_instance_claim_is_requested_in_open_mode_only():
    api, kernel, advapi, state = _abi_api()
    first = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    built = state["create"]
    assert built["open_mode"] == (api.PIPE_ACCESS_DUPLEX | api.FILE_FLAG_OVERLAPPED
                                  | api.FILE_FLAG_FIRST_PIPE_INSTANCE)
    assert built["pipe_mode"] == (api.PIPE_TYPE_BYTE | api.PIPE_READMODE_BYTE | api.PIPE_WAIT
                                  | api.PIPE_REJECT_REMOTE_CLIENTS)
    assert not built["pipe_mode"] & api.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert built["nLength"] == C.sizeof(WinSecurityAttributes)
    assert built["lpSecurityDescriptor"] == state["descriptor"]
    assert built["bInheritHandle"] == 0
    second = api.create("x", "D:(A;;GA;;;SY)", first_instance=False)
    assert second != first
    assert state["create"]["open_mode"] == (api.PIPE_ACCESS_DUPLEX | api.FILE_FLAG_OVERLAPPED)
    assert not state["create"]["open_mode"] & api.FILE_FLAG_FIRST_PIPE_INSTANCE
    assert not state["create"]["pipe_mode"] & api.FILE_FLAG_FIRST_PIPE_INSTANCE


def test_failed_create_reads_last_error_before_localfree_poisons_it():
    api, kernel, advapi, state = _abi_api({"create_fails": True,
        "create_error": ipc.WindowsPipeNativeApi.ERROR_ACCESS_DENIED})
    with pytest.raises(ExecutionContractError) as caught:
        api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    assert "already owns the worker pipe name" in str(caught.value)
    names = [call[0] for call in state["calls"]]
    assert names.index("GetLastError") < names.index("LocalFree")
    assert names.count("GetLastError") == 1



def test_confirmed_cancellation_of_aborted_read_is_a_timeout_not_poisoning():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT, spec.WAIT_OBJECT_0],
                                           "result_returns": 0,
                                           "result_error": spec.ERROR_OPERATION_ABORTED})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    with pytest.raises(TimeoutError):
        api.read(handle, 64, 5)
    assert not api.poisoned and api.parked == []
    names = [call[0] for call in state["calls"]]
    assert names == ["ConvertStringSecurityDescriptor", "CreateNamedPipeW", "LocalFree",
                     "CreateEventW", "ReadFile", "GetLastError", "WaitForSingleObject", "CancelIoEx",
                     "WaitForSingleObject", "GetOverlappedResult", "GetLastError", "CloseHandle"]
    assert state["closed"] == state["events"]
    assert state["read_event"] == state["events"][0]


def test_cancellation_race_that_completed_normally_stays_a_bounded_timeout():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT, spec.WAIT_OBJECT_0],
                                           "result_returns": 1})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    with pytest.raises(TimeoutError):
        api.read(handle, 64, 5)
    assert not api.poisoned and api.parked == []
    assert state["closed"] == state["events"]


def test_cancel_reporting_no_pending_operation_returns_the_completed_read():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT], "cancel_returns": 0,
                                           "cancel_error": spec.ERROR_NOT_FOUND,
                                           "result_returns": 1})
    state["transferred"] = 4
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    assert api.read(handle, 64, 5) == b"\x00" * 4
    assert not api.poisoned and api.parked == []


def test_unconfirmed_cancellation_parks_and_retains_every_kernel_object():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT, spec.WAIT_TIMEOUT]})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    with pytest.raises(ExecutionContractError) as caught:
        api.read(handle, 64, 5)
    assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    assert api.poisoned and len(api.parked) == 1
    pending = api.parked[0]
    assert pending.overlapped is not None and pending.buffer is not None
    assert pending.event == state["events"][0]
    assert state["closed"] == []


def test_completion_error_is_read_before_the_event_closes():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT], "cancel_returns": 0,
                                           "cancel_error": spec.ERROR_NOT_FOUND,
                                           "result_returns": 0,
                                           "result_error": spec.ERROR_BROKEN_PIPE})
    handle = api.create("x", "D:(A;;GA;;;SY)", first_instance=True)
    assert api.read(handle, 64, 5) == b""
    names = [call[0] for call in state["calls"]]
    gor = names.index("GetOverlappedResult")
    assert gor < names.index("GetLastError", gor) < names.index("CloseHandle", gor)
    assert not api.poisoned and api.parked == []


def test_one_unconfirmed_cancellation_closes_the_whole_pipe_transport():
    spec = ipc.WindowsPipeNativeApi
    api, kernel, advapi, state = _abi_api({"waits": [spec.WAIT_TIMEOUT, spec.WAIT_TIMEOUT]})
    server = ipc.WindowsNamedPipeServer(_plan(), api=api)
    server.arm()
    with pytest.raises(ExecutionContractError) as first:
        server.open(timeout_s=1.0, expected_client_pid=PID)
    assert first.value.code == "EXECUTION_STATE_UNKNOWN"
    assert api.poisoned and len(api.parked) == 1
    pending = api.parked[0]
    assert pending.overlapped is not None and pending.event == state["events"][0]
    assert state["closed"] == []
    creates_before = len([call for call in state["calls"] if call[0] == "CreateNamedPipeW"])
    for _ in range(2):
        with pytest.raises(ExecutionContractError) as later:
            server.open(timeout_s=1.0, expected_client_pid=PID)
        assert later.value.code == "WORKER_IPC_UNVERIFIED"
        assert "uncertain" in str(later.value)
        with pytest.raises(ExecutionContractError):
            server.arm()
    assert len([call for call in state["calls"] if call[0] == "CreateNamedPipeW"]) == creates_before
    assert api.poisoned and len(api.parked) == 1
    assert state["closed"] == []


class QueuedPipeApi:
    """Transport fake that holds one admission open until released."""

    def __init__(self):
        self.parked = []
        self.poisoned = False
        self.connect_started = threading.Event()
        self.release = threading.Event()
        self.creates = 0
        self.closed = []

    def create(self, name, sddl, *, first_instance):
        self.creates += 1
        return 0x100 + self.creates

    def connect(self, handle, deadline_ms):
        self.connect_started.set()
        self.release.wait(20)

    def client_pid(self, handle):
        return PID

    def read(self, handle, size, deadline_ms):
        return b""

    def write(self, handle, payload, deadline_ms):
        return None

    def close(self, handle):
        self.closed.append(handle)
        return 1


def test_short_admission_timeout_never_waits_on_a_held_admission():
    api = QueuedPipeApi()
    server = ipc.WindowsNamedPipeServer(_plan(), api=api)
    server.arm()
    result = {}

    def held_admission():
        try:
            result["channel"] = server.open(timeout_s=10.0, expected_client_pid=PID)
        except BaseException as error:
            result["error"] = error

    holder = threading.Thread(target=held_admission, name="w15-held-admission")
    holder.start()
    assert api.connect_started.wait(5.0), "the long admission never started"
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        server.open(timeout_s=0.2, expected_client_pid=PID)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    # The refused short admit never touched the instance a live admission is
    # supervising.
    assert api.closed == []
    api.release.set()
    holder.join(10.0)
    assert "error" not in result and result["channel"].client_pid == PID
    assert api.closed == []
    result["channel"].close()
    server.close()


def test_expired_admit_deadline_refuses_even_with_a_free_keeper():
    api = QueuedPipeApi()
    server = ipc.WindowsNamedPipeServer(_plan(), api=api)
    server.arm()
    with pytest.raises(TimeoutError):
        server._reserve_instance(time.monotonic() - 1)
    assert server.armed
    with pytest.raises(TimeoutError):
        server.open(timeout_s=1e-9, expected_client_pid=PID)
    assert server.armed
    server.close()

