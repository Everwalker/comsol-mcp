"""Live Java Worker reverse-dial roundtrip over real duplex byte channels.

macOS has no Windows named pipes, so the Worker's dial-out transport is exercised
against pseudoterminal pairs reached through one stable dial path.  The host holds
each master end and the Worker dials that path through the production FileChannel
session code.  A pts carries two independent one-direction queues, which is what one
duplex pipe instance is; a single POSIX FIFO cannot model it, because it puts both
endpoints on one shared read queue and either side can consume the other's (or its
own) frames.

The host owns the dial path and offers exactly one instance at a time: offer()
installs a live instance behind the path, withdraw() leaves the path resolving to
nothing so a further dial fails, and retire() closes the current instance and offers
the next one.  That is the same discipline the Windows host keeps over its pipe
instances, and it also keeps each Worker session on its own pair.

One instance is connectable exactly once, as a byte-mode pipe instance is.  The
harness reads each instance on its own thread, so the moment the Worker's first
frame appears the channel stops offering that instance and points the dial path at a
still-free one; otherwise the Worker's paced re-dial loop would open the same emulated
instance again and occupy more of its session bound than the host ever handed out.

What this proves live: the ready record names the channel instead of a TCP endpoint,
the pipe-mode ready record carries no token, the Worker opens every session
with a fresh 256-bit challenge whose HMAC the host re-derives from the shared
canonical encoding (proving Java/Python parity on real JDK 11), no request is
dispatched before the Host proof bound to that exact nonce verifies, a
wrong, reflected or replayed proof closes the session without any dispatch,
every dial carries a fresh nonce, no plaintext token crosses the channel,
replies carry their own request identity, losing the channel never terminates
the Worker, the request table survives an instance change, and a request that
keeps the serial engine busy does not stop a second session from answering
health, while parked sessions hold the bound so a fifth offered instance is
never dialed.

Windows named-pipe creation, the AppContainer DACL, GetNamedPipeClientProcessId and
peer-PID admission are NOT exercised here and stay UNVERIFIED.  Only the children
this file spawns are terminated, and each Worker gets its own lock root.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import subprocess
import sys
import threading
import time
import tty
from pathlib import Path

import pytest

from comsol_mcp._java_worker import JavaWorkerPaths
from comsol_mcp import _worker_ipc as ipc
from tests.test_java_worker import COMSOL_ROOT, JDK11, _worker_build_environment_available

pytestmark = pytest.mark.skipif(
    not _worker_build_environment_available(),
    reason="COMSOL 6.4/JDK 11 local Worker build environment unavailable")

SOURCE = (Path(__file__).resolve().parents[1] / "comsol_mcp" / "worker_java"
          / "PersistentComsolWorker.java")
TOKEN = "w15-live-roundtrip-secret-0123456789"
# The Worker re-dials at most once per WORKER_PIPE_DIAL_RETRY_MS, so this window is
# what makes "the Worker sent nothing else" a real assertion.
QUIET_WINDOW_S = 2.0
# A deterministic compile that keeps the serial engine thread busy for a measurable
# time; it needs no COMSOL connection, so the block is the Worker's own work.
SLOW_SOURCE_NAME = "W15SlowCompile.java"
# Read the bound out of the live Worker source so this check cannot drift away
# from the constant it is meant to enforce.
MAX_PIPE_SESSIONS = int(re.search(r"MAX_PIPE_SESSIONS = ([0-9]+);",
                                  SOURCE.read_text(encoding="utf-8")).group(1))


def slow_compile_source(methods: int = 1200) -> bytes:
    rows = ["public class " + SLOW_SOURCE_NAME[:-5] + " {"]
    for index in range(methods):
        rows.append("  public static int probe" + str(index) + "() { int total = 0; for (int i = 0; i < 64; i++)"
                    " { total += i * " + str(index) + "; } return total; }")
    rows.append("}")
    return "\n".join(rows).encode("utf-8")


@pytest.fixture(scope="module")
def compiled_worker(tmp_path_factory):
    paths = JavaWorkerPaths(COMSOL_ROOT, JDK11)
    classpath = paths.classpath()[0]
    out = tmp_path_factory.mktemp("w15-java-classes")
    build = subprocess.run([str(JDK11 / "bin" / "javac"), "-cp", classpath, "-encoding", "UTF-8",
                            "-d", str(out), str(SOURCE)], text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, check=False, timeout=300)
    assert build.returncode == 0, build.stderr[-2000:]
    return out, classpath


class Session:
    """Host end of one duplex instance; the Worker dials it as one pipe instance."""

    # Every wait on this channel is bounded: a frame is written only while the pts
    # accepts it, and each close is non-blocking, so neither a stalled Worker nor an
    # unread frame can wedge the case that is checking it.
    WRITE_DEADLINE_S = 20.0
    POLL_S = 0.05

    def __init__(self, index, channel=None):
        self.index = index
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        # A blocking tty write drains on close, so an unread frame would park the
        # closing thread in the kernel. Non-blocking descriptors make both the write
        # and the close return, and the select below supplies the only waiting.
        for descriptor in (self.master, self.slave):
            flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            fcntl.fcntl(descriptor, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self._buffer = b""
        self.closed = False
        self.channel = channel
        # A byte-mode pipe instance answers exactly one connect. The first frame the
        # Worker writes on this instance is the evidence that it consumed it, so the
        # channel stops offering it after that read. Without that, this emulated
        # instance could be opened repeatedly, which the real transport forbids.
        self.consumed = False
        self._eof = False
        self._stopping = False
        self._lock = threading.Lock()
        self._arrived = threading.Condition(self._lock)
        # Reading on a dedicated thread is what makes consumption observable as soon
        # as the Worker connects, instead of only when the case asks for a frame.
        self._reader = threading.Thread(target=self._pump, name=f"w15-session-{index}",
                                        daemon=True)
        self._reader.start()

    def _pump(self):
        # The descriptors are non-blocking, so this waits in select and never in a
        # kernel read: _stopping can end the thread while the owning case closes.
        while not self._stopping:
            try:
                ready, _, _ = select.select([self.master], [], [], self.POLL_S)
                if not ready:
                    continue
                chunk = os.read(self.master, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                chunk = b""
            with self._arrived:
                if not chunk:
                    self._eof = True
                    self._arrived.notify_all()
                    return
                self._buffer += chunk
                if not self.consumed:
                    self.consumed = True
                    first = True
                else:
                    first = False
                self._arrived.notify_all()
            if first and self.channel is not None:
                self.channel.instance_consumed(self)

    def write(self, payload):
        if self.closed:
            raise AssertionError("session is closed")
        frame = (json.dumps(payload) + "\n").encode("utf-8")
        self._write_frame(frame)

    def write_raw(self, frame):
        """Write one already-encoded, newline-terminated frame verbatim."""
        if self.closed:
            raise AssertionError("session is closed")
        self._write_frame(frame)

    def _write_frame(self, frame):
        written = 0
        deadline = time.monotonic() + self.WRITE_DEADLINE_S
        while written < len(frame):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"worker session {self.index} took no more input "
                                   f"inside {self.WRITE_DEADLINE_S} s")
            try:
                # A pts buffer is small, so a large frame needs repeated writes; the
                # Worker's reader has to keep up, and the deadline says so.  Select is
                # not consulted for writability here, because a pseudoterminal master
                # is never reported writable by select on this platform.
                written += os.write(self.master, frame[written:])
            except (BlockingIOError, InterruptedError):
                time.sleep(min(0.02, remaining))
            except OSError as error:
                raise EOFError(f"worker session ended while writing: {error}") from error

    def _next_line(self, timeout_s):
        """One complete worker line, or None if the window closed first."""
        deadline = time.monotonic() + timeout_s
        with self._arrived:
            while True:
                if b"\n" in self._buffer:
                    line, _, self._buffer = self._buffer.partition(b"\n")
                    return line
                if self._eof:
                    raise EOFError("worker session ended")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._arrived.wait(remaining)

    def read(self, timeout_s=30.0):
        if self.closed:
            raise AssertionError("session is closed")
        line = self._next_line(timeout_s)
        if line is None:
            raise TimeoutError("no worker frame inside the bounded wait")
        return json.loads(line.decode("utf-8"))

    def read_raw(self, timeout_s=30.0):
        """One complete worker line as raw bytes including its newline, the
        same framing the production pipe channel's readline returns."""
        if self.closed:
            raise AssertionError("session is closed")
        line = self._next_line(timeout_s)
        if line is None:
            raise TimeoutError("no worker frame inside the bounded wait")
        return line + b"\n"

    def silence(self, window_s=QUIET_WINDOW_S):
        """Assert the Worker sends nothing at all on this session for a window."""
        try:
            arrived = self.read(timeout_s=window_s)
        except (TimeoutError, EOFError):
            return
        raise AssertionError(f"worker session {self.index} spoke while expected silent: {arrived}")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._stopping = True
        # The reader has to stop first: it holds the master in a read, and the
        # descriptors must not disappear underneath it.
        self._reader.join(timeout=2.0)
        for descriptor in (self.slave, self.master):
            try:
                os.close(descriptor)
            except OSError:
                pass


class DuplexChannel:
    """One stable dial path whose single free instance the host owns."""

    def __init__(self, directory):
        self.dial_path = str(directory / "worker-channel")
        self.sessions: list[Session] = []
        self.closed = False
        self.installed = None
        # Instance bookkeeping is read by each session reader thread the moment the
        # Worker connects and written by the owning case, so it is serialized here.
        self._gate = threading.Lock()
        self.offer()

    def _retarget(self, target):
        temporary = self.dial_path + ".next"
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        os.symlink(target, temporary)
        # One rename: the dial path is never absent, so the Worker can never dial a
        # name that the host does not own.
        os.replace(temporary, self.dial_path)

    def offer(self) -> Session:
        """Install one live instance behind the dial path."""
        with self._gate:
            session = Session(len(self.sessions) + 1, channel=self)
            self.sessions.append(session)
            self._retarget(session.path)
            self.installed = session
        return session

    def instance_consumed(self, session: Session) -> None:
        """The Worker connected to this instance, so it is no longer free."""
        with self._gate:
            if session is not self.installed:
                return
            for candidate in reversed(self.sessions):
                if not candidate.consumed:
                    self._retarget(candidate.path)
                    self.installed = candidate
                    return
            self._retarget(self.dial_path + ".no-instance")
            self.installed = None

    def withdraw(self) -> None:
        """Leave no free instance: a further dial resolves to nothing."""
        with self._gate:
            self._retarget(self.dial_path + ".no-instance")
            self.installed = None

    def retire(self) -> Session:
        """Close the newest instance and offer the next one under the same path."""
        with self._gate:
            newest = self.sessions.pop()
            if newest is self.installed:
                self.installed = None
        newest.close()
        return self.offer()

    @property
    def current(self) -> Session:
        return self.sessions[-1]

    def write(self, payload):
        self.current.write(payload)

    def read(self, timeout_s=30.0):
        return self.current.read(timeout_s)

    def silence(self, window_s=QUIET_WINDOW_S):
        self.current.silence(window_s)

    def close(self):
        if self.closed:
            return
        self.closed = True
        for session in self.sessions:
            session.close()


class PipeWorker:
    """One Java Worker child dialing one channel, owned by this test."""

    def __init__(self, compiled, directory, *, generation=3):
        classes, classpath = compiled
        self.directory = directory
        self.endpoint_file = directory / "worker_endpoint.json"
        self.stderr_log = directory / "worker.stderr.log"
        self.lock_root = directory / "locks"
        self.lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.channel = DuplexChannel(directory)
        environment = dict(os.environ)
        environment["COMSOL_MCP_WORKER_TOKEN"] = TOKEN
        self.generation = generation
        with self.stderr_log.open("w", encoding="utf-8") as log:
            # Emulating a Windows named pipe with a POSIX pty in a session leader
            # causes close(master) to send SIGHUP when the JVM opens the slave path
            # without O_NOCTTY; ignore SIGHUP here so channel retirement behaves
            # like closing a real duplex pipe instance.
            self.process = subprocess.Popen(
                [sys.executable, "-c",
                 "import os, signal, sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); os.execv(sys.argv[1], sys.argv[1:])",
                 str(JDK11 / "bin" / "java"), "-cp",
                 str(classes) + os.pathsep + classpath,
                 "comsol_mcp.worker_java.PersistentComsolWorker", "--pipe", self.channel.dial_path,
                 "--endpoint-file", str(self.endpoint_file), "--server-lock-root",
                 str(self.lock_root), "--generation", str(generation)],
                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=log, start_new_session=True)

    def ready(self, timeout_s=60.0):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.endpoint_file.is_file():
                try:
                    record = json.loads(self.endpoint_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    record = {}
                if record.get("type") == "ready":
                    return record
            if self.process.poll() is not None:
                raise AssertionError("worker exited during startup: " + self.stderr())
            time.sleep(0.05)
        raise AssertionError("worker published no ready record: " + self.stderr())

    def stderr(self):
        try:
            return self.stderr_log.read_text(errors="replace")[-2000:]
        except OSError:
            return "<no log>"

    def stop(self):
        # Retire the transport before the child: a Worker blocked in a session read
        # is not a Worker that can be asked to stop.
        self.channel.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)


@pytest.fixture
def worker(compiled_worker, tmp_path):
    instance = PipeWorker(compiled_worker, tmp_path)
    yield instance
    instance.stop()


def take_challenge(worker, session, *, instance_id=None):
    """Read the raw challenge line and verify it as the production host would."""
    raw = session.read_raw()
    instance = worker.ready()["instance_id"] if instance_id is None else instance_id
    return ipc.verify_worker_auth_challenge(
        raw, token=TOKEN, expected_instance_id=instance,
        expected_worker_pid=worker.process.pid)


def host_proof_frame(fields, *, host_proof):
    return {"type": ipc.HOST_AUTH_PROOF_TYPE, "v": ipc.AUTH_PROTOCOL_VERSION,
            "generation": fields["generation"], "instance_id": fields["instance_id"],
            "worker_pid": fields["worker_pid"], "nonce": fields["nonce_hex"],
            "host_proof": host_proof}


def admit(worker, session):
    """Verify the Worker's fresh challenge, withdraw the free instance, then
    answer with the Host proof bound to that exact nonce."""
    fields = take_challenge(worker, session)
    worker.channel.withdraw()
    session.write_raw(ipc.build_host_auth_proof_line(TOKEN, **fields))
    return fields


def test_ready_record_names_the_channel_and_carries_no_tcp_endpoint(worker):
    record = worker.ready()
    assert record["transport"] == ipc.WORKER_TRANSPORT_NAMED_PIPE
    assert record["pipe"] == worker.channel.dial_path
    assert "host" not in record and "port" not in record
    assert record["pid"] == worker.process.pid
    assert record["generation"] == worker.generation
    # Pipe mode must never leave the sealed token in Worker-owned state that a
    # same-SID process can read; possession is proven per session instead.
    assert "token" not in record
    assert TOKEN not in worker.endpoint_file.read_text(encoding="utf-8")
    assert isinstance(record["instance_id"], str) and record["instance_id"]
    assert isinstance(record["process_start_epoch_ms"], int)


def test_worker_speaks_first_and_a_pre_handshake_request_is_never_dispatched(worker):
    ready = worker.ready()
    channel = worker.channel
    first = channel.current
    fields = take_challenge(worker, first, instance_id=ready["instance_id"])
    assert fields["generation"] == worker.generation
    assert fields["instance_id"] == ready["instance_id"]
    assert fields["worker_pid"] == worker.process.pid
    channel.withdraw()
    first.write({"type": "source_binding_capabilities", "request_id": "w15-before-ack"})
    # The Worker treats that frame as its Host-proof gate, rejects it and dials
    # again on the next offered instance; nothing carrying the request identity
    # is ever answered.
    second = channel.offer()
    again = second.read_raw()
    again_fields = ipc.verify_worker_auth_challenge(again, token=TOKEN,
        expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    assert again_fields["nonce_hex"] != fields["nonce_hex"]
    assert b"request_id" not in again
    channel.withdraw()
    first.silence()
    second.silence()


def test_a_withdrawn_channel_is_not_occupied_by_a_second_session(worker):
    worker.ready()
    channel = worker.channel
    session = channel.current
    assert session.read()["type"] == ipc.WORKER_AUTH_CHALLENGE_TYPE
    channel.withdraw()
    # No free instance exists, so the Worker holds exactly this one session open.
    session.silence()
    assert worker.process.poll() is None
    assert len(channel.sessions) == 1


def test_request_after_the_host_proof_is_answered_and_correlated(worker):
    ready = worker.ready()
    session = worker.channel.current
    admit(worker, session)
    session.write({"type": "source_binding_capabilities", "request_id": "w15-cap"})
    capability = session.read()
    assert capability["request_id"] == "w15-cap"
    assert capability["type"] == "source_binding_capabilities"
    assert capability["ok"] is True
    assert capability["result"]["instance_id"] == ready["instance_id"]
    session.write({"type": "codec_selftest", "request_id": "w15-codec"})
    selftest = session.read()
    assert selftest["ok"] is True and isinstance(selftest["result"], dict)
    session.silence()


def test_a_refused_host_proof_closes_the_session_and_the_worker_redials(worker):
    ready = worker.ready()
    channel = worker.channel
    session = channel.current
    fields = take_challenge(worker, session, instance_id=ready["instance_id"])
    channel.withdraw()
    session.write(host_proof_frame(fields, host_proof="0" * 64))
    session.write({"type": "codec_selftest", "request_id": "w15-after-refusal"})
    replacement = channel.offer()
    raw = replacement.read_raw()
    redial = ipc.verify_worker_auth_challenge(raw, token=TOKEN,
        expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    assert redial["nonce_hex"] != fields["nonce_hex"]
    assert b"w15-after-refusal" not in raw
    channel.withdraw()
    replacement.write_raw(ipc.build_host_auth_proof_line(TOKEN, **redial))
    replacement.write({"type": "codec_selftest", "request_id": "w15-after-refusal"})
    reply = replacement.read()
    assert reply["ok"] is True and "result" in reply


def test_no_plaintext_token_crosses_the_channel_or_the_ready_record(worker):
    ready = worker.ready()
    session = worker.channel.current
    raw = session.read_raw()
    assert TOKEN.encode("ascii") not in raw
    assert b'"token"' not in raw
    fields = ipc.verify_worker_auth_challenge(raw, token=TOKEN,
        expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    worker.channel.withdraw()
    proof_line = ipc.build_host_auth_proof_line(TOKEN, **fields)
    assert TOKEN.encode("ascii") not in proof_line
    session.write_raw(proof_line)
    session.write({"type": "codec_selftest", "request_id": "w15-no-token"})
    reply = session.read_raw()
    assert TOKEN.encode("ascii") not in reply
    assert TOKEN not in worker.endpoint_file.read_text(encoding="utf-8")


def test_a_reflected_challenge_proof_is_refused_and_nothing_is_dispatched(worker):
    ready = worker.ready()
    channel = worker.channel
    session = channel.current
    raw = session.read_raw()
    challenge = json.loads(raw)
    fields = ipc.verify_worker_auth_challenge(raw, token=TOKEN,
        expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    # The two proofs use different domain tags, so the Worker's own proof can
    # never be a valid Host proof even though it is a genuine token HMAC.
    assert challenge["proof"] != ipc.compute_host_auth_proof(TOKEN, **fields)
    channel.withdraw()
    session.write(host_proof_frame(fields, host_proof=challenge["proof"]))
    session.write({"type": "codec_selftest", "request_id": "w15-reflect"})
    replacement = channel.offer()
    again_raw = replacement.read_raw()
    again = ipc.verify_worker_auth_challenge(again_raw, token=TOKEN,
        expected_instance_id=ready["instance_id"],
        expected_worker_pid=worker.process.pid)
    assert again["nonce_hex"] != fields["nonce_hex"]
    assert b"w15-reflect" not in again_raw
    replacement.silence()


def test_a_replayed_host_proof_from_another_session_is_refused(worker):
    ready = worker.ready()
    channel = worker.channel
    first_fields = admit(worker, channel.current)
    replay_line = ipc.build_host_auth_proof_line(TOKEN, **first_fields)
    replacement = channel.retire()
    second_fields = take_challenge(worker, replacement, instance_id=ready["instance_id"])
    assert second_fields["nonce_hex"] != first_fields["nonce_hex"]
    channel.withdraw()
    # The Host proof from the first session is a genuine token HMAC, but it is
    # bound to that session's nonce; replayed onto this fresh challenge it
    # closes the session and no request can follow it.
    replacement.write_raw(replay_line)
    replacement.silence()
    third = channel.offer()
    third_fields = take_challenge(worker, third, instance_id=ready["instance_id"])
    assert third_fields["nonce_hex"] not in {first_fields["nonce_hex"], second_fields["nonce_hex"]}
    channel.withdraw()
    third.write_raw(ipc.build_host_auth_proof_line(TOKEN, **third_fields))
    third.write({"type": "codec_selftest", "request_id": "w15-after-replay"})
    reply = third.read()
    assert reply["ok"] is True and "result" in reply


def test_a_type_confused_host_proof_is_refused(worker):
    ready = worker.ready()
    channel = worker.channel
    session = channel.current
    fields = take_challenge(worker, session, instance_id=ready["instance_id"])
    channel.withdraw()
    # Same valid HMAC, but generation is transmitted as a JSON float; the
    # shared strict typing rejects it and the Worker redials a fresh challenge.
    frame = host_proof_frame(fields, host_proof=ipc.compute_host_auth_proof(TOKEN, **fields))
    frame["generation"] = float(fields["generation"])
    session.write(frame)
    replacement = channel.offer()
    again = take_challenge(worker, replacement, instance_id=ready["instance_id"])
    assert again["nonce_hex"] != fields["nonce_hex"]
    replacement.silence()


def test_every_dial_presents_a_fresh_verified_nonce(worker):
    ready = worker.ready()
    channel = worker.channel
    seen = set()
    for _ in range(3):
        fields = admit(worker, channel.current)
        assert len(fields["nonce_hex"]) == ipc.AUTH_NONCE_HEX_CHARS
        assert fields["nonce_hex"] not in seen
        seen.add(fields["nonce_hex"])
        channel.retire()
    assert len(seen) == 3


def test_request_identity_survives_an_instance_change_without_replay(worker):
    ready = worker.ready()
    channel = worker.channel
    admit(worker, channel.current)
    channel.current.write({"type": "lock_selftest", "port": 65001, "request_id": "w15-idem",
                           "queue_timeout_ms": 0})
    first = channel.current.read()
    assert first["request_id"] == "w15-idem" and first["type"] == "lock_selftest"
    # The host retires this instance and owns the next one; the Worker is unchanged.
    replacement = channel.retire()
    redialed = take_challenge(worker, replacement, instance_id=ready["instance_id"])
    channel.withdraw()
    replacement.write_raw(ipc.build_host_auth_proof_line(TOKEN, **redialed))
    replacement.write({"type": "lock_selftest", "port": 65002, "request_id": "w15-idem",
                       "queue_timeout_ms": 0})
    conflict = replacement.read()
    assert conflict["ok"] is False
    assert conflict["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    replacement.silence()


def test_a_busy_engine_request_does_not_block_health_on_a_second_session(worker):
    ready = worker.ready()
    channel = worker.channel
    first = channel.current
    admit(worker, first)
    first.write({"type": "health"})
    build = first.read()
    assert build["status"] == "HEALTHY"
    snapshot = slow_compile_source()
    request_started = time.monotonic()
    first.write({"type": "code_compile", "request_id": "w15-slow",
                 "expected_worker_build_id": build["worker_build_id"],
                 "expected_worker_instance_id": ready["instance_id"],
                 "expected_source_sha256": hashlib.sha256(snapshot).hexdigest(),
                 "source_name": SLOW_SOURCE_NAME,
                 "source_snapshot_b64": base64.b64encode(snapshot).decode("ascii"),
                 "entrypoint": SLOW_SOURCE_NAME[:-5]})
    # A second offered instance lets the Worker dial a second session while the
    # first request still holds the serial engine thread.
    second = channel.offer()
    second_fields = take_challenge(worker, second, instance_id=ready["instance_id"])
    channel.withdraw()
    second.write_raw(ipc.build_host_auth_proof_line(TOKEN, **second_fields))
    started = time.monotonic()
    second.write({"type": "health"})
    health = second.read(timeout_s=10.0)
    health_elapsed = time.monotonic() - started
    assert health["ok"] is True and health["status"] == "HEALTHY"
    assert health["instance_id"] == ready["instance_id"]
    assert health_elapsed < 1.0, health_elapsed
    reply = first.read(timeout_s=90.0)
    compile_elapsed = time.monotonic() - request_started
    assert reply["ok"] is True and reply["status"] == "SUCCEEDED", reply
    assert compile_elapsed > health_elapsed, (compile_elapsed, health_elapsed)
    assert len(channel.sessions) == 2


def test_the_worker_holds_at_most_the_bound_of_parked_sessions(worker):
    """Sessions that do no work still occupy a slot, and the bound is not exceeded.

    Every instance offered here is left without its Host proof, so each Worker
    session parks in its Host-proof verification read instead of doing engine
    work.  The slot is
    reserved before the channel is dialed, so a submitted session task that has
    not started yet is already counted; a fifth offered instance therefore stays
    undialed until one parked session actually ends.
    """
    ready = worker.ready()
    channel = worker.channel
    parked = [channel.current]
    assert parked[0].read()["instance_id"] == ready["instance_id"]
    for _ in range(MAX_PIPE_SESSIONS - 1):
        session = channel.offer()
        assert session.read(timeout_s=10.0)["type"] == ipc.WORKER_AUTH_CHALLENGE_TYPE
        parked.append(session)
    overflow = channel.offer()
    overflow.silence()
    assert worker.process.poll() is None
    # Nothing is dispatched on a parked session, and no fifth one is admitted.
    assert len(parked) == MAX_PIPE_SESSIONS
    parked[0].close()
    # The released slot is what lets the waiting instance be dialed next.
    assert overflow.read(timeout_s=10.0)["instance_id"] == ready["instance_id"]


def test_an_unowned_channel_never_terminates_the_worker(worker):
    ready = worker.ready()
    channel = worker.channel
    session = channel.current
    admit(worker, session)
    session.write({"type": "codec_selftest", "request_id": "w15-unowned"})
    assert session.read()["ok"] is True
    channel.close()
    # Losing every instance is not a reason to stop serving or to change identity:
    # the Worker keeps dialing the same path until its owner retires it.
    deadline = time.monotonic() + QUIET_WINDOW_S
    while time.monotonic() < deadline:
        assert worker.process.poll() is None, worker.stderr()
        time.sleep(0.1)
    assert worker.ready()["instance_id"] == ready["instance_id"]
