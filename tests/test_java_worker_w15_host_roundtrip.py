"""Production Python pipe authentication against the REAL compiled Java Worker.

The W15 file (tests/test_java_worker_w15_ipc.py) proves the reverse-dial
handshake at the byte level: its host side calls the pure helpers in
comsol_mcp._worker_ipc directly.  This file narrows in on the production
entry point instead: comsol_mcp._java_worker.PersistentJavaWorker.
_authenticate_worker_channel, and its _request pipe path, run unchanged over
the same W15 PTY channel carrying the live challenge of the freshly compiled
Java pipe-mode Worker.

Historical state (disclosed, not excused): before the host integration, the
java_worker owner's _authenticate_worker_channel still expected the retired
one-message worker_hello while the compiled Worker already opened every pipe
session with a fresh worker_auth_challenge.  The two live-admission tests
below failed on that tree with JavaWorkerError(reason=pipe_hello_rejected)
from the production method; that RED was the pre-integration result, is
preserved here as evidence, and must never be reinterpreted as a PASS.  On
the integrated tree the channel runs on verify_worker_auth_challenge and
build_host_auth_proof_line, so those tests are the live-Worker acceptance
gate; the byte equality against build_host_auth_proof_line is required
because the Java hostProofAccepted check is exact-field.  The refusal tests
passed before integration (through the retired hello check) and keep passing
through the HMAC gate.

What is real: the javac-built PersistentComsolWorker child, its own
instance_id/generation/PID inside the challenge and replies, live PTY
frames, the unchanged production host methods, and correlated request/reply.

What is stand-in (Windows native observations; NO Windows acceptance claim):
a pts carries no peer-PID observation, so the channel adapter supplies the
retained child's real PID as client_pid (Windows production reads
GetNamedPipeClientProcessId); transport.open stands in for Windows pipe
admission by waiting for the Worker's own dial; the WorkerIpcPlan is valid
but synthetic and its pipe name is never created on this host; and
_fixed_owner_birth reads a T037 HANDLE witness that a PTY-born child does
not have, so it is the ONLY mocked production call - it replays the birth
epoch the real child published in its own ready record - while
_listener_identity is set from the retained real child PID plus that
published birth, exactly the pair the Windows birth binding stores.  The
authentication method itself runs unmodified: no fake bypasses production.

Safety: offline only - Java source_binding_capabilities needs no COMSOL
connection; the Worker lock root stays inside the per-test basetemp; no
COMSOL Server port is contacted; only children started here are signalled.
"""
from __future__ import annotations

import json
import time

import pytest

from comsol_mcp import _java_worker as worker_module
from comsol_mcp import _worker_ipc as ipc
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_java_worker import COMSOL_ROOT, JDK11, _worker_build_environment_available
from tests.test_java_worker_w15_ipc import (  # noqa: F401  (imported so pytest registers the live-Worker fixtures)
    QUIET_WINDOW_S,
    TOKEN,
    compiled_worker,
    worker,
)

pytestmark = pytest.mark.skipif(
    not _worker_build_environment_available(),
    reason="COMSOL 6.4/JDK 11 local Worker build environment unavailable")

# Refusals the integrated channel raises: verify_worker_auth_challenge answers
# ExecutionContractError for a bad challenge, and the peer/birth gates latch an
# UNKNOWN JavaWorkerError.  Both are refusals.
REFUSALS = (worker_module.JavaWorkerError, ExecutionContractError)


def synthetic_pipe_plan():
    """A valid WorkerIpcPlan whose pipe name is never created on macOS.

    _open_worker_channel only requires that a named-pipe plan is retained;
    the transport object below is the PTY adapter, not a Windows pipe.
    """
    session_id = "w15-host-roundtrip"
    profile_sha256 = "0" * 64
    pipe_label = "hr" + "7" * 42
    return ipc.WorkerIpcPlan(
        ipc.WORKER_TRANSPORT_NAMED_PIPE, profile_sha256, session_id,
        pipe_name=ipc.worker_pipe_name(session_id, profile_sha256, pipe_label),
        appcontainer_sid="S-1-15-2-3624260599-3026527268-2980130681-1995199721-1614609001-160940019-3143413262",
        pipe_label=pipe_label)


class PtyChannel:
    """One W15 PTY session viewed as the production host pipe channel.

    Production reads exactly client_pid, readline, write and flush from a
    pipe channel (plus set_deadline and the context manager used by
    _open_worker_channel and _request).  client_pid is where Windows
    observes the retained child through GetNamedPipeClientProcessId; a pts
    has no such observation, so the harness hands over the retained child's
    real PID here and nothing else is substituted.  Reads and writes record
    their raw bytes so the tests can show exactly which frames the real
    production methods put on the real channel.
    """

    def __init__(self, session, retained_child_pid):
        self._session = session
        self.client_pid = retained_child_pid
        self.deadline = None
        self.reads: list[bytes] = []
        self.writes: list[bytes] = []
        self.closed = False

    def set_deadline(self, deadline_monotonic):
        self.deadline = deadline_monotonic

    def readline(self):
        if self.deadline is None:
            line = self._session.read_raw()
        else:
            line = self._session.read_raw(
                timeout_s=max(0.05, self.deadline - time.monotonic()))
        self.reads.append(line)
        return line

    def write(self, payload):
        self.writes.append(bytes(payload))
        self._session.write_raw(payload)
        return len(payload)

    def flush(self):
        return None

    def close(self):
        if not self.closed:
            self.closed = True
            self._session.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class PtyHostTransport:
    """macOS stand-in for Windows pipe admission at the one production call.

    Production _open_worker_channel calls transport.open(timeout_s=...,
    expected_client_pid=...) with its own retained child PID; open hands
    back the channel view of whichever W15 instance the live Worker has
    dialled, offering the next instance first if none is waiting.  The
    Worker performs the dial itself.
    """

    def __init__(self, pipe_worker):
        self.pw = pipe_worker
        self.open_calls: list[tuple[float, int]] = []

    def open(self, *, timeout_s, expected_client_pid):
        self.open_calls.append((timeout_s, expected_client_pid))
        session = self.pw.channel.current
        if session.closed:
            session = self.pw.channel.offer()
        deadline = time.monotonic() + timeout_s
        while not session.consumed:
            if self.pw.process.poll() is not None:
                raise AssertionError("worker exited before dialing: " + self.pw.stderr())
            if time.monotonic() >= deadline:
                raise TimeoutError("worker dialed no offered instance inside the bound")
            time.sleep(0.05)
        return PtyChannel(session, expected_client_pid)


class RecordingChannel:
    """A channel that replays recorded lines and records every host write.

    Only the transport view is replayed here: the bytes it replays are the
    live Worker's own challenge line with one field tampered, and the
    tampered line must never reach the live Worker, so no PTY session may
    carry it.  client_pid is the real retained child PID, so a refusal can
    only come from the challenge itself.
    """

    def __init__(self, lines, *, client_pid):
        self.lines = list(lines)
        self.client_pid = client_pid
        self.writes: list[bytes] = []
        self.closed = False
        self.deadline = None

    def set_deadline(self, deadline_monotonic):
        self.deadline = deadline_monotonic

    def readline(self):
        return self.lines.pop(0) if self.lines else b""

    def write(self, payload):
        self.writes.append(bytes(payload))
        return len(payload)

    def flush(self):
        return None

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


def host_handle(pipe_worker, tmp_path, *, transport=None):
    """Production PersistentJavaWorker host handle bound to the live child.

    _fixed_owner_birth reads the Windows T037 launch owner's HANDLE witness,
    which has no equivalent for a child born through this PTY harness, so it
    is the only production call mocked: it replays the exact birth epoch the
    real child published in its own ready record.  _listener_identity is
    built from the retained real child PID and that published birth, the
    same pair the Windows birth binding stores at ready validation.  Peer
    gating, challenge verification, birth re-observation, proof writing and
    request framing all run unmodified.
    """
    ready = pipe_worker.ready()
    handle = worker_module.PersistentJavaWorker(
        worker_module.JavaWorkerPaths(COMSOL_ROOT, JDK11),
        state_dir=tmp_path / "host-state",
        worker_transport=ipc.WORKER_TRANSPORT_NAMED_PIPE)
    # The Windows W15 file builds the same hand-bound handle; here every
    # bound value comes from the real child and its real ready record.
    handle._token = TOKEN
    handle._generation = ready["generation"]
    handle._next_generation = ready["generation"] + 1
    handle._worker_instance_id = ready["instance_id"]
    handle._process = pipe_worker.process
    handle._ipc_plan = synthetic_pipe_plan()
    handle._pipe_transport = transport if transport is not None else PtyHostTransport(pipe_worker)
    handle._fixed_owner_birth = lambda: ready["process_start_epoch_ms"]
    handle._listener_identity = (pipe_worker.process.pid, "pty-retained-child",
                                 ready["process_start_epoch_ms"],
                                 ipc.WORKER_TRANSPORT_NAMED_PIPE)
    return handle


def test_production_host_admits_the_live_java_challenge(worker, tmp_path):
    """The integrated production host admits the live Java challenge.

    This test failed RED with pipe_hello_rejected before the host
    integration; that history is recorded in the module docstring.  The
    production method now runs unchanged against the live challenge the
    compiled Worker put on the PTY, and a correct host writes nothing but
    the Host proof built from the verify_worker_auth_challenge fields.
    """
    ready = worker.ready()
    handle = host_handle(worker, tmp_path)
    channel = PtyChannel(worker.channel.current, worker.process.pid)

    handle._authenticate_worker_channel(channel)

    # The host consumed exactly the Worker's challenge line and wrote the
    # proof line and nothing else: the Java hostProofAccepted check is
    # exact-field, so byte equality against the shared helper is mandatory.
    assert len(channel.reads) == 1
    fields = ipc.verify_worker_auth_challenge(
        channel.reads[0], token=TOKEN, expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    assert fields["generation"] == worker.generation
    assert channel.writes == [ipc.build_host_auth_proof_line(TOKEN, **fields)]
    assert TOKEN.encode("ascii") not in channel.writes[0]

    # The Java side accepted that proof: a request on the same live session
    # is answered, correlated, and names the Worker's real instance.
    channel.write((json.dumps({"type": "source_binding_capabilities",
                               "request_id": "hr-cap-1"}, separators=(",", ":")) + "\n").encode())
    reply = json.loads(channel.readline())
    assert reply["request_id"] == "hr-cap-1"
    assert reply["type"] == "source_binding_capabilities"
    assert reply["ok"] is True and reply["status"] == "SUCCEEDED"
    assert reply["result"]["instance_id"] == ready["instance_id"]
    assert TOKEN.encode("ascii") not in channel.reads[-1]
    channel._session.silence(QUIET_WINDOW_S)


def test_production_pipe_request_roundtrip_is_answered_and_correlated(worker, tmp_path):
    """Production _request over admit, live challenge auth, and one live RPC.

    The second pre-integration RED (see the module docstring history); on the
    integrated tree it is the end-to-end gate for one request/response over a
    freshly authenticated pipe session.
    """
    ready = worker.ready()
    handle = host_handle(worker, tmp_path)

    reply = handle._request({"type": "source_binding_capabilities",
                             "request_id": "hr-prod-1"}, timeout_s=30.0)

    assert len(handle._pipe_transport.open_calls) == 1
    assert reply["request_id"] == "hr-prod-1"
    assert reply["type"] == "source_binding_capabilities"
    assert reply["ok"] is True and reply["status"] == "SUCCEEDED"
    assert reply["result"]["instance_id"] == ready["instance_id"]


def test_the_production_host_writes_nothing_for_a_tampered_worker_challenge(worker, tmp_path):
    """The host verifies the live challenge before it writes a single byte.

    The replayed line is the live Worker's own challenge with one field
    tampered; production must refuse it and write nothing, so the live
    Worker - which dispatches nothing until a Host proof accepts its own
    fresh nonce - receives no proof and dispatches no request.  Before the
    integration this refused through the retired hello check; the integrated
    tree refuses through verify_worker_auth_challenge.  Both refusals are
    checked with the same assertions, so the test stayed green across the
    integration.
    """
    worker.ready()
    raw = worker.channel.current.read_raw()
    challenge = json.loads(raw)
    flipped = list(challenge["proof"])
    flipped[0] = "0" if flipped[0] != "0" else "1"
    challenge["proof"] = "".join(flipped)
    tampered = (json.dumps(challenge, separators=(",", ":")) + "\n").encode()

    channel = RecordingChannel([tampered], client_pid=worker.process.pid)
    handle = host_handle(worker, tmp_path)
    with pytest.raises(REFUSALS):
        handle._authenticate_worker_channel(channel)
    assert channel.writes == []


def test_the_production_host_refuses_a_challenge_from_a_forged_worker_pid(worker, tmp_path):
    """A genuine HMAC over someone else's identity is not this Worker's proof.

    The identity fields bind the possession proof to one PID, instance and
    generation; the live challenge carries the child's real values, so
    moving its worker_pid alone keeps the JSON otherwise perfect and still
    describes a peer the host never retained.
    """
    worker.ready()
    challenge = json.loads(worker.channel.current.read_raw())
    challenge["worker_pid"] = worker.process.pid + 1
    forged = (json.dumps(challenge, separators=(",", ":")) + "\n").encode()

    channel = RecordingChannel([forged], client_pid=worker.process.pid)
    handle = host_handle(worker, tmp_path)
    with pytest.raises(REFUSALS):
        handle._authenticate_worker_channel(channel)
    assert channel.writes == []


def test_the_production_host_refuses_when_the_birth_reobservation_drifts(worker, tmp_path):
    """A HANDLE-birth re-observation that changes mid-authentication writes nothing.

    The replayed challenge is the live Worker's genuine, untampered line, so
    the HMAC gate passes; only the second _fixed_owner_birth() observation
    reports a different birth than the first (the mocked re-observation of
    the retained child's HANDLE birth drifts).  Production must latch
    UNKNOWN and withhold the Host proof, and the live Worker - which
    dispatches nothing until its own fresh nonce is answered - stays silent.
    """
    ready = worker.ready()
    live_challenge = worker.channel.current.read_raw()
    channel = RecordingChannel([live_challenge], client_pid=worker.process.pid)
    handle = host_handle(worker, tmp_path)
    births = iter((ready["process_start_epoch_ms"],
                   ready["process_start_epoch_ms"] + 1000))
    handle._fixed_owner_birth = lambda: next(births)
    with pytest.raises(worker_module.JavaWorkerError) as caught:
        handle._authenticate_worker_channel(channel)
    assert caught.value.reply["reason"] == "pipe_peer_identity_unverified"
    assert caught.value.reply["execution_state_unknown"] is True
    assert caught.value.reply["transport_stage"] == "peer_identity"
    assert channel.writes == []
    worker.channel.current.silence(QUIET_WINDOW_S)


def test_production_pipe_request_refuses_to_dispatch_when_the_challenge_is_refused(worker, tmp_path):
    """No request frame reaches the channel when authentication refuses.

    The challenge replayed to production is the live Worker's own line with
    its possession proof tampered.  Production _request must stop inside
    the authentication step: its exit stack closes the channel, and the
    only recorded write remains empty, so the request identity "hr-never"
    was neither acked nor dispatched.
    """
    worker.ready()
    raw = worker.channel.current.read_raw()
    challenge = json.loads(raw)
    flipped = list(challenge["proof"])
    flipped[10] = "0" if flipped[10] != "0" else "1"
    challenge["proof"] = "".join(flipped)
    tampered = (json.dumps(challenge, separators=(",", ":")) + "\n").encode()

    channel = RecordingChannel([tampered], client_pid=worker.process.pid)
    handle = host_handle(worker, tmp_path, transport=_OneShot(channel))
    with pytest.raises(REFUSALS):
        handle._request({"type": "source_binding_capabilities", "request_id": "hr-never"},
                        timeout_s=10.0)
    assert channel.writes == []
    assert channel.closed


class _OneShot:
    """Transport that hands production the one prepared RecordingChannel."""

    def __init__(self, channel):
        self.channel = channel
        self.open_calls: list[tuple[float, int]] = []

    def open(self, *, timeout_s, expected_client_pid):
        self.open_calls.append((timeout_s, expected_client_pid))
        return self.channel
