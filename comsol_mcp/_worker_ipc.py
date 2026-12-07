"""Worker<->Host IPC plan and the Windows named-pipe Worker dial transport.

Windows 11 26300 never admits a non-AppContainer connection into an
AppContainer listener, so a T037 Worker confined in an AppContainer cannot keep
the historical Host-to-Worker loopback TCP direction.  A host-owned byte-mode
named pipe carrying an explicit AppContainer DACL works with no loopback
exemption and no WFP change, so this module reverses only the IPC dial
direction.  The session network policy keeps the Worker outbound PERMIT to the
Server port and the owned BLOCK filter on the Worker listen port exactly as the
original qualification proof measures them.

Reversing the dial moves the secret-handshake risk: a same-SID process can
own an instance of the pipe name that the Worker dials, so name ownership
alone authenticates neither endpoint.  The transport still creates one
exclusively owned instance of that name before the Worker exists and keeps an
instance of the name open for the whole Worker lifetime, always installing the
replacement instance before releasing the consumed one, so a pre-created
impostor cannot claim the name the host owns, and every admitted peer must
report the retained Worker child PID before the host writes a single byte.
Name ownership and the PID check bind which child answers, however; they
cannot make that responder trustworthy, and the Worker cannot by observation
tell a genuine host instance from a same-SID impostor.  Every session
therefore also runs the mutual fresh-challenge handshake defined in this
module: the Worker opens with a fresh 256-bit nonce plus a domain-separated
HMAC-SHA256 proof of possession of the shared token, the host recomputes and
constant-time-compares that proof before it writes anything, and it answers
with a distinct host HMAC bound to that nonce and identity.  The Worker
verifies the host proof in constant time before dispatching a single request,
so the token itself never crosses the pipe in either direction and neither a
reflected nor a replayed proof authenticates anything.

Nothing here carries authorization, admission or acceptance authority.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ._execution_contract import ExecutionContractError
from ._windows_owned_resources import own, registry_for

WORKER_TRANSPORT_LOOPBACK_TCP = "loopback_tcp"
WORKER_TRANSPORT_NAMED_PIPE = "named_pipe"
WORKER_TRANSPORTS = (WORKER_TRANSPORT_LOOPBACK_TCP, WORKER_TRANSPORT_NAMED_PIPE)
WORKER_PIPE_PREFIX = "\\\\.\\pipe\\"
# Legacy pre-handshake hello tag.  The reverse-dial Worker no longer sends it;
# it is retained only while the lifecycle integration migrates to the
# challenge/proof types below.
WORKER_HELLO_TYPE = "worker_hello"

# The Java Worker bounds one request line at 8 MiB.  The host applies the same
# bound before writing, plus an explicit reply bound, so neither side can make
# the other read an unbounded frame over a pipe.
MAX_PIPE_REQUEST_FRAME_BYTES = 8 * 1024 * 1024
MAX_PIPE_REPLY_FRAME_BYTES = 256 * 1024 * 1024
MAX_PIPE_INSTANCES = 8
PIPE_BUFFER_BYTES = 65536
PIPE_CANCEL_CONFIRM_MS = 2000
# An unconfirmed CancelIoEx leaves kernel references to the OVERLAPPED
# structure and its buffer, so those objects are parked rather than freed.  A
# transport that has parked this many operations stops being usable.
MAX_PARKED_PIPE_OPERATIONS = 4

_APPCONTAINER_SID = re.compile(r"\AS-1-15-2-\d{1,10}(?:-\d{1,10}){0,6}\Z")
_SESSION_ID = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
_PIPE_LABEL = re.compile(r"\A[A-Za-z0-9_-]{32,64}\Z")


class Overlapped(C.Structure):
    """winbase.h OVERLAPPED; Internal/InternalHigh are ULONG_PTR."""

    _fields_ = [("Internal", C.c_size_t), ("InternalHigh", C.c_size_t),
                ("Offset", C.c_ulong), ("OffsetHigh", C.c_ulong),
                ("hEvent", C.c_void_p)]


class SecurityAttributes(C.Structure):
    """winnt.h SECURITY_ATTRIBUTES, the actual CreateNamedPipeW argument type."""

    _fields_ = [("nLength", C.c_ulong), ("lpSecurityDescriptor", C.c_void_p),
                ("bInheritHandle", C.c_int)]


def _fail(message: str) -> None:
    raise ExecutionContractError("WORKER_IPC_UNVERIFIED", message,
                                 safe_retry=False, stage="pre_dispatch")


def _unknown(message: str, *, stage: str) -> ExecutionContractError:
    return ExecutionContractError("EXECUTION_STATE_UNKNOWN", message, safe_retry=False,
                                  stage=stage)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def constant_time_equal(left: Any, right: Any) -> bool:
    if type(left) is not str or type(right) is not str:
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def validate_requested_worker_transport(value: Any) -> str | None:
    """Only an explicit literal transport request is honoured; default is TCP."""
    if value is None:
        return None
    if type(value) is not str or value not in WORKER_TRANSPORTS:
        _fail("worker transport request must be loopback_tcp or named_pipe")
    return value


def worker_pipe_name(session_id: str, profile_sha256: str, pipe_label: str) -> str:
    """The only legal pipe name for one session/profile/label triple."""
    if (type(session_id) is not str or not _SESSION_ID.fullmatch(session_id)
            or type(profile_sha256) is not str or not _HEX64.fullmatch(profile_sha256)
            or type(pipe_label) is not str or not _PIPE_LABEL.fullmatch(pipe_label)):
        _fail("pipe name inputs are malformed")
    name = f"{WORKER_PIPE_PREFIX}comsol-mcp-{session_id}-{profile_sha256[:16]}-{pipe_label}"
    if len(name) > 255:
        _fail("pipe name exceeds the 255 character namespace limit")
    return name


@dataclass(frozen=True)
class WorkerIpcPlan:
    """One session's Worker transport choice, bound to one profile revision."""

    transport: str
    profile_sha256: str
    session_id: str
    pipe_name: str | None = None
    appcontainer_sid: str | None = None
    pipe_label: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.transport not in WORKER_TRANSPORTS:
            _fail("worker transport must be loopback_tcp or named_pipe")
        if (type(self.profile_sha256) is not str or not _HEX64.fullmatch(self.profile_sha256)
                or type(self.session_id) is not str or not _SESSION_ID.fullmatch(self.session_id)):
            _fail("worker IPC plan requires the exact profile digest and session identity")
        if self.transport == WORKER_TRANSPORT_LOOPBACK_TCP:
            if self.pipe_name is not None or self.appcontainer_sid is not None:
                _fail("loopback TCP plan cannot carry pipe or AppContainer bindings")
            return
        if (type(self.appcontainer_sid) is not str
                or not _APPCONTAINER_SID.fullmatch(self.appcontainer_sid)
                or type(self.pipe_label) is not str or not _PIPE_LABEL.fullmatch(self.pipe_label)):
            _fail("named pipe plan requires the exact AppContainer SID and an unguessable label")
        if self.pipe_name != worker_pipe_name(self.session_id, self.profile_sha256, self.pipe_label):
            _fail("named pipe name differs from its session/profile/label binding")

    def public_view(self) -> dict[str, Any]:
        return {"transport": self.transport, "session_id": self.session_id,
                "profile_sha256": self.profile_sha256, "pipe_name": self.pipe_name,
                "appcontainer_sid_sha256": None if self.appcontainer_sid is None
                else _sha256_text(self.appcontainer_sid)}


def derive_worker_ipc_plan(profile: Any, session_id: str, *, platform_name: str | None = None,
                           pipe_label: str | None = None,
                           requested_transport: str | None = None,
                           native_host: str | None = None) -> WorkerIpcPlan:
    """Derive the transport from the typed profile; a dictionary is never authority.

    ``platform_name`` names the platform the Worker process is launched on, which
    a software-only test may declare while running somewhere else.  The transport
    decision is instead bound to ``native_host``: the operating system that would
    actually own the pipe endpoint, i.e. the host running this code.  Only that
    host can create the named pipe, and only there does the AppContainer listener
    reject a host-initiated loopback dial, so an AppContainer-confined profile on a
    native Windows host selects the reversed dial automatically.  Nothing has to
    remember to ask, and the original Host-to-Worker TCP direction stays intact
    for every profile that is not confined this way.

    An explicit request still wins: ``loopback_tcp`` keeps the historical
    direction, and an explicit ``named_pipe`` request is still refused unless the
    typed profile names one exact AppContainer SID on the launch platform.
    """
    import os
    from ._windows_t037_network import derive_session_network_intent
    intent = derive_session_network_intent(profile)
    selected = platform_name if platform_name is not None else os.name
    native = native_host if native_host is not None else os.name
    requested = validate_requested_worker_transport(requested_transport)
    sid = getattr(profile, "appcontainer_sid", None)
    confined_on_windows = native in ("nt", "windows", "win32") and sid is not None
    if confined_on_windows:
        if type(sid) is not str or not _APPCONTAINER_SID.fullmatch(sid):
            _fail("Windows isolation profile must name one exact AppContainer SID")
        if requested == WORKER_TRANSPORT_LOOPBACK_TCP:
            # Asking for the historical direction is not a way back to it: on this
            # host the AppContainer listener never admits the host's dial, so a
            # caller that names loopback_tcp would reproduce the measured wall.
            _fail("an AppContainer-confined Worker on a Windows host cannot use the"
                  " host-to-Worker loopback dial")
    if requested == WORKER_TRANSPORT_LOOPBACK_TCP or (requested is None and not confined_on_windows):
        return WorkerIpcPlan(WORKER_TRANSPORT_LOOPBACK_TCP, intent.profile_sha256, session_id)
    if type(sid) is not str or not _APPCONTAINER_SID.fullmatch(sid):
        _fail("Windows isolation profile must name one exact AppContainer SID")
    if selected not in ("nt", "windows", "win32"):
        _fail("the named pipe transport is only selectable on Windows"
              if requested == WORKER_TRANSPORT_NAMED_PIPE
              else "the named pipe transport needs a Windows Worker launch")
    label = secrets.token_urlsafe(24) if pipe_label is None else pipe_label
    return WorkerIpcPlan(WORKER_TRANSPORT_NAMED_PIPE, intent.profile_sha256, session_id,
                         pipe_name=worker_pipe_name(session_id, intent.profile_sha256, label),
                         appcontainer_sid=sid, pipe_label=label)


def worker_pipe_dacl_sddl(appcontainer_sid: str) -> str:
    """Closed pipe DACL: SYSTEM, Administrators and exactly this AppContainer.

    GA remains the AppContainer grant because the Worker opens each instance
    READ+WRITE through a FileChannel and a narrower grant has no native proof
    on the target matrix.  The consequence — a same-SID process may dial an
    owned instance or own an additional instance of the name — is answered by
    the mutual fresh-challenge handshake below rather than by this
    descriptor: an impostor without the sealed token can neither answer the
    Worker's challenge nor survive the Worker's verification, and the host's
    first-instance claim plus peer-PID admission bind genuine instances to
    the retained child.
    """
    if type(appcontainer_sid) is not str or not _APPCONTAINER_SID.fullmatch(appcontainer_sid):
        _fail("pipe DACL requires the exact AppContainer SID")
    return f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{appcontainer_sid})"


# ---------------------------------------------------------------------------
# Mutual fresh-challenge authentication for one reverse-dial session.
#
# Wire format is one JSON object per line with exactly these members:
#
#   Worker -> Host: {"type":"worker_auth_challenge","v":1,"generation":G,
#                    "instance_id":I,"worker_pid":P,"nonce":N,"proof":X}
#   Host -> Worker: {"type":"host_auth_proof","v":1,"generation":G,
#                    "instance_id":I,"worker_pid":P,"nonce":N,"host_proof":X}
#
# N is 32 fresh random bytes (256 bits) as 64 lowercase hex characters, new
# for every connection.  X is lowercase hex HMAC-SHA256 keyed with the shared
# token, over these exact ASCII bytes; the kind line is the domain separator
# that keeps the two proofs from substituting for each other:
#
#   b"comsol-mcp-w15-pipe-auth/v1\n" + kind + b"\n"
#   b"v=1\ngeneration=" + str(G) + b"\ninstance_id=" + I + b"\n"
#   b"worker_pid=" + str(P) + b"\nnonce=" + N + b"\n"
#
# kind is b"worker-challenge" for the Worker proof and b"host-proof" for the
# Host proof.  Because the Host proof is bound to the fresh challenge nonce,
# a reflected Worker proof, a replayed Host proof from an earlier session,
# and any forgery without the token all fail the recomputed constant-time
# comparison on the receiving side.  The bounds and encoding below are
# mirrored exactly by the Java Worker's AUTH_* constants and
# authCanonicalBase().

WORKER_AUTH_CHALLENGE_TYPE = "worker_auth_challenge"
HOST_AUTH_PROOF_TYPE = "host_auth_proof"
AUTH_PROTOCOL_VERSION = 1
AUTH_NONCE_BYTES = 32
AUTH_NONCE_HEX_CHARS = AUTH_NONCE_BYTES * 2
AUTH_MAX_HANDSHAKE_LINE_BYTES = 4096
AUTH_GENERATION_MIN = 1
AUTH_GENERATION_MAX = 9_007_199_254_740_991
AUTH_WORKER_PID_MIN = 1
AUTH_WORKER_PID_MAX = 4_294_967_295
_AUTH_CANONICAL_DOMAIN = "comsol-mcp-w15-pipe-auth/v1"
_AUTH_KIND_WORKER_CHALLENGE = "worker-challenge"
_AUTH_KIND_HOST_PROOF = "host-proof"
_AUTH_INSTANCE_ID = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_AUTH_TOKEN = re.compile(r"\A[\x21-\x7e]{32,512}\Z")


def _auth_hex64(value: Any, what: str) -> str:
    if type(value) is not str or not _HEX64.fullmatch(value):
        _fail(f"worker pipe authentication {what} is not 64 lowercase hex characters")
    return value


def _auth_bounded_integer(value: Any, *, low: int, high: int, what: str) -> int:
    if type(value) is not int or not low <= value <= high:
        _fail(f"worker pipe authentication {what} is outside its bound")
    return value


def _auth_instance_id(value: Any) -> str:
    if type(value) is not str or not _AUTH_INSTANCE_ID.fullmatch(value):
        _fail("worker pipe authentication instance_id is outside its charset or length bound")
    return value


def _auth_token(key: Any) -> bytes:
    if type(key) is not str or not _AUTH_TOKEN.fullmatch(key):
        _fail("worker pipe authentication token is not 32-512 printable ASCII characters")
    return key.encode("ascii")


def auth_challenge_canonical_bytes(*, generation: Any, instance_id: Any,
                                   worker_pid: Any, nonce_hex: Any) -> bytes:
    """Exact HMAC input for the Worker's proof of token possession."""
    generation = _auth_bounded_integer(generation, low=AUTH_GENERATION_MIN,
                                       high=AUTH_GENERATION_MAX, what="generation")
    worker_pid = _auth_bounded_integer(worker_pid, low=AUTH_WORKER_PID_MIN,
                                       high=AUTH_WORKER_PID_MAX, what="worker_pid")
    instance_id = _auth_instance_id(instance_id)
    nonce_hex = _auth_hex64(nonce_hex, "nonce")
    return (_AUTH_CANONICAL_DOMAIN + "\n" + _AUTH_KIND_WORKER_CHALLENGE + "\n"
            + f"v={AUTH_PROTOCOL_VERSION}\ngeneration={generation}\n"
            + f"instance_id={instance_id}\nworker_pid={worker_pid}\nnonce={nonce_hex}\n"
            ).encode("ascii")


def auth_host_proof_canonical_bytes(*, generation: Any, instance_id: Any,
                                    worker_pid: Any, nonce_hex: Any) -> bytes:
    """Exact HMAC input for the Host's proof bound to one fresh challenge."""
    generation = _auth_bounded_integer(generation, low=AUTH_GENERATION_MIN,
                                       high=AUTH_GENERATION_MAX, what="generation")
    worker_pid = _auth_bounded_integer(worker_pid, low=AUTH_WORKER_PID_MIN,
                                       high=AUTH_WORKER_PID_MAX, what="worker_pid")
    instance_id = _auth_instance_id(instance_id)
    nonce_hex = _auth_hex64(nonce_hex, "nonce")
    return (_AUTH_CANONICAL_DOMAIN + "\n" + _AUTH_KIND_HOST_PROOF + "\n"
            + f"v={AUTH_PROTOCOL_VERSION}\ngeneration={generation}\n"
            + f"instance_id={instance_id}\nworker_pid={worker_pid}\nnonce={nonce_hex}\n"
            ).encode("ascii")


def compute_worker_auth_proof(token: Any, *, generation: Any, instance_id: Any,
                              worker_pid: Any, nonce_hex: Any) -> str:
    key = _auth_token(token)
    digest = hmac.new(key, auth_challenge_canonical_bytes(generation=generation,
        instance_id=instance_id, worker_pid=worker_pid, nonce_hex=nonce_hex), hashlib.sha256)
    return digest.hexdigest()


def compute_host_auth_proof(token: Any, *, generation: Any, instance_id: Any,
                            worker_pid: Any, nonce_hex: Any) -> str:
    key = _auth_token(token)
    digest = hmac.new(key, auth_host_proof_canonical_bytes(generation=generation,
        instance_id=instance_id, worker_pid=worker_pid, nonce_hex=nonce_hex), hashlib.sha256)
    return digest.hexdigest()


def _auth_message_bytes(message: dict, what: str) -> bytes:
    line = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
    if len(line) > AUTH_MAX_HANDSHAKE_LINE_BYTES:
        _fail(f"worker pipe authentication {what} exceeded the handshake line bound")
    return line


def build_host_auth_proof_line(token: Any, *, generation: Any, instance_id: Any,
                               worker_pid: Any, nonce_hex: Any) -> bytes:
    """The Host's complete reply line, newline-terminated, for one channel write.

    Call this only with the fields returned by verify_worker_auth_challenge.
    The host must have retained the original Worker child PID and proven its
    birth against it before writing the returned bytes.
    """
    proof = compute_host_auth_proof(token, generation=generation, instance_id=instance_id,
                                    worker_pid=worker_pid, nonce_hex=nonce_hex)
    return _auth_message_bytes({
        "type": HOST_AUTH_PROOF_TYPE, "v": AUTH_PROTOCOL_VERSION, "generation": generation,
        "instance_id": instance_id, "worker_pid": worker_pid, "nonce": nonce_hex,
        "host_proof": proof}, "host proof")


def _parse_auth_line(line: Any, what: str) -> dict:
    if type(line) is not bytes:
        _fail(f"worker pipe authentication {what} must be bytes")
    if not line.endswith(b"\n") or len(line) > AUTH_MAX_HANDSHAKE_LINE_BYTES:
        _fail(f"worker pipe authentication {what} is not a bounded single line")
    try:
        text = line[:-1].decode("ascii")
    except UnicodeDecodeError:
        _fail(f"worker pipe authentication {what} is not ASCII")
    if "\n" in text or "\r" in text:
        _fail(f"worker pipe authentication {what} spans more than one line")
    try:
        message = json.loads(text)
    except ValueError:
        _fail(f"worker pipe authentication {what} is not valid JSON")
    if not isinstance(message, dict):
        _fail(f"worker pipe authentication {what} is not a JSON object")
    return message


def verify_worker_auth_challenge(line: Any, *, token: Any, expected_instance_id: Any,
                                 expected_worker_pid: Any) -> dict[str, Any]:
    """Validate one Worker challenge and its proof of token possession.

    Raises ExecutionContractError on anything unexpected; the host must not
    write a single byte to the channel before this returns.  Returns the
    exact fields to echo in build_host_auth_proof_line after the retained
    child PID and birth have been re-observed.
    """
    key = _auth_token(token)
    expected_instance_id = _auth_instance_id(expected_instance_id)
    expected_worker_pid = _auth_bounded_integer(expected_worker_pid, low=AUTH_WORKER_PID_MIN,
                                                high=AUTH_WORKER_PID_MAX, what="worker_pid")
    message = _parse_auth_line(line, "worker challenge")
    if (set(message) != {"type", "v", "generation", "instance_id", "worker_pid",
                         "nonce", "proof"}
            or message["type"] != WORKER_AUTH_CHALLENGE_TYPE):
        _fail("worker pipe authentication challenge carries unexpected members or type")
    if type(message["v"]) is not int or message["v"] != AUTH_PROTOCOL_VERSION:
        _fail("worker pipe authentication challenge protocol version differs")
    generation = _auth_bounded_integer(message["generation"], low=AUTH_GENERATION_MIN,
                                       high=AUTH_GENERATION_MAX, what="generation")
    instance_id = _auth_instance_id(message["instance_id"])
    worker_pid = _auth_bounded_integer(message["worker_pid"], low=AUTH_WORKER_PID_MIN,
                                       high=AUTH_WORKER_PID_MAX, what="worker_pid")
    nonce_hex = _auth_hex64(message["nonce"], "nonce")
    given_proof = _auth_hex64(message["proof"], "proof")
    if instance_id != expected_instance_id or worker_pid != expected_worker_pid:
        _fail("worker pipe authentication challenge identity differs from the retained child")
    expected_proof = hmac.new(key, auth_challenge_canonical_bytes(generation=generation,
        instance_id=instance_id, worker_pid=worker_pid, nonce_hex=nonce_hex),
        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_proof, given_proof):
        _fail("worker pipe authentication challenge proof is not this Worker's possession proof")
    return {"generation": generation, "instance_id": instance_id,
            "worker_pid": worker_pid, "nonce_hex": nonce_hex}


def verify_host_auth_proof_line(line: Any, *, token: Any, generation: Any, instance_id: Any,
                                worker_pid: Any, nonce_hex: Any) -> None:
    """Constant-time mirror of the Java Worker's host-proof check.

    Raises ExecutionContractError unless the line is exactly the Host proof
    for the given fresh challenge.  The Worker dispatches nothing unless this
    passes; tests and the Java parity contract pin this behavior.
    """
    key = _auth_token(token)
    generation = _auth_bounded_integer(generation, low=AUTH_GENERATION_MIN,
                                       high=AUTH_GENERATION_MAX, what="generation")
    instance_id = _auth_instance_id(instance_id)
    worker_pid = _auth_bounded_integer(worker_pid, low=AUTH_WORKER_PID_MIN,
                                       high=AUTH_WORKER_PID_MAX, what="worker_pid")
    nonce_hex = _auth_hex64(nonce_hex, "nonce")
    message = _parse_auth_line(line, "host proof")
    if (set(message) != {"type", "v", "generation", "instance_id", "worker_pid",
                         "nonce", "host_proof"}
            or message["type"] != HOST_AUTH_PROOF_TYPE):
        _fail("worker pipe authentication host proof carries unexpected members or type")
    if (type(message["v"]) is not int or message["v"] != AUTH_PROTOCOL_VERSION
            or type(message["generation"]) is not int or message["generation"] != generation
            or type(message["worker_pid"]) is not int or message["worker_pid"] != worker_pid
            or message["instance_id"] != instance_id or message["nonce"] != nonce_hex):
        _fail("worker pipe authentication host proof does not bind this fresh challenge")
    given_proof = _auth_hex64(message["host_proof"], "host proof")
    expected_proof = hmac.new(key, auth_host_proof_canonical_bytes(generation=generation,
        instance_id=instance_id, worker_pid=worker_pid, nonce_hex=nonce_hex),
        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_proof, given_proof):
        _fail("worker pipe authentication host proof is not the Host's possession proof")


class _PendingOperation:
    """One submitted overlapped request and every object the kernel may touch."""

    __slots__ = ("handle", "event", "overlapped", "buffer", "transferred", "event_closed")

    def __init__(self, handle: Any, event: Any, overlapped: Any, buffer: Any) -> None:
        self.handle = handle
        self.event = event
        self.overlapped = overlapped
        self.buffer = buffer
        self.transferred = C.c_ulong(0)
        self.event_closed = False


class WorkerPipeChannel:
    """One admitted pipe instance with bounded framing and one deadline."""

    def __init__(self, server: "WindowsNamedPipeServer", handle: Any, client_pid: Any) -> None:
        if type(client_pid) is not int or client_pid <= 0:
            _fail("admitted pipe instance reported no client PID")
        self._server = server
        self._handle = handle
        self.client_pid = client_pid
        self._deadline = 0.0
        self._read_buffer = bytearray()
        self._written = 0
        self._closed = False
        # Once a release comes back unconfirmed this channel keeps that exact
        # error: every later close re-raises it instead of returning silently,
        # and the native close whose result was never confirmed is not repeated.
        self._close_error: BaseException | None = None

    def __enter__(self) -> "WorkerPipeChannel":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        self.close()
        return False

    def set_deadline(self, deadline_monotonic: float) -> None:
        if type(deadline_monotonic) not in (int, float) or deadline_monotonic <= 0:
            _fail("pipe channel deadline must be a positive monotonic time")
        self._deadline = float(deadline_monotonic)

    def _remaining_ms(self) -> int:
        if self._deadline <= 0:
            _fail("pipe channel used before its deadline was set")
        remaining = (self._deadline - time.monotonic()) * 1000
        if remaining <= 0:
            raise TimeoutError("pipe channel deadline exhausted")
        return int(remaining)

    def write(self, payload: bytes) -> int:
        if self._closed:
            _fail("pipe channel is closed")
        if type(payload) is not bytes:
            _fail("pipe channel writes require bytes")
        if self._written + len(payload) > MAX_PIPE_REQUEST_FRAME_BYTES:
            _fail("worker request frame exceeds the bounded pipe limit")
        self._server.api.write(self._handle, payload, self._remaining_ms())
        self._written += len(payload)
        return len(payload)

    def flush(self) -> None:
        return None

    def readline(self) -> bytes:
        """Return one newline-terminated frame, or b"" once the peer closed."""
        if self._closed:
            _fail("pipe channel is closed")
        while True:
            newline = self._read_buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._read_buffer[:newline + 1])
                del self._read_buffer[:newline + 1]
                return line
            if len(self._read_buffer) >= MAX_PIPE_REPLY_FRAME_BYTES:
                _fail("worker reply frame exceeds the bounded pipe limit")
            part = self._server.api.read(self._handle, PIPE_BUFFER_BYTES, self._remaining_ms())
            if type(part) is not bytes:
                _fail("pipe read returned non-bytes")
            if not part:
                if not self._read_buffer:
                    return b""
                buffered = bytes(self._read_buffer)
                self._read_buffer.clear()
                return buffered
            self._read_buffer += part

    def close(self) -> None:
        if self._close_error is not None:
            raise self._close_error
        if self._closed:
            return
        self._closed = True
        try:
            self._server.release(self._handle)
        except BaseException as error:
            self._close_error = error
            raise


class WindowsNamedPipeServer:
    """Host-owned byte-mode pipe that keeps one pipe name owned at all times.

    One instance is created exclusively before the Worker exists, so a
    pre-created impostor server for that name is refused before any child is
    born.  The consumed instance is always replaced by a fresh listening
    instance while the old one is still open, so there is never a gap in which
    the name is free and a rogue could answer the Worker's dial.

    One admission is in flight at a time: the selected instance is reserved
    before ConnectNamedPipe runs and the replacement is installed before that
    reservation clears, so two callers can never connect the same instance.
    Already admitted channels stay usable, and closing waits for an in-flight
    admission instead of retiring an instance under a live channel.  A close is
    refused outright while any admitted channel is still open: the instance a
    channel owns is released only by that channel, and a safe transport close
    becomes possible once every channel has confirmed its own closure.
    """

    def __init__(self, plan: WorkerIpcPlan, *, api: Any = None) -> None:
        if type(plan) is not WorkerIpcPlan or plan.transport != WORKER_TRANSPORT_NAMED_PIPE:
            _fail("named pipe server requires an exact named_pipe plan")
        self.plan = plan
        self.api = WindowsPipeNativeApi() if api is None else api
        self.sddl = worker_pipe_dacl_sddl(plan.appcontainer_sid or "")
        self._lock = threading.Lock()
        # Serializes whole admissions; never held across a channel's I/O.
        self._admission = threading.Lock()
        self._closed = False
        # The scope is taken before any instance is acquired, so close() releases
        # every instance this server created, including the armed keeper.
        self._scope = registry_for(self).scope()
        self._keeper: Any = None
        # The instance held by the single admission that is in flight.
        self._reserved: Any = None
        # Instances this server holds itself: the armed keeper, the reserved one,
        # and any consumed instance a failed rotation refused to release.  Handles
        # handed to an admitted channel are not listed: that channel owns them.
        self._held: list[Any] = []
        self._live = 0
        self._unusable = False
        # A release that never came back confirmed latches here.  Every later
        # close re-raises this exact error, never repeats the unconfirmed
        # native close, and the unresolved registry entries keep the owner, so
        # no caller can treat this transport as retired and re-arm a new one.
        self._close_error: BaseException | None = None

    @property
    def armed(self) -> bool:
        return self._keeper is not None

    def instances_open(self) -> int:
        return self._live

    def unusable(self) -> bool:
        # A parked-but-unconfirmed cancellation poisons the api immediately:
        # the kernel may still hold its OVERLAPPED, event and buffer, so no
        # further instance may be created or admitted on top of that state.
        return (self._unusable or getattr(self.api, "poisoned", False)
                or len(getattr(self.api, "parked", ())) > MAX_PARKED_PIPE_OPERATIONS)

    def _create(self, *, first_instance: bool) -> Any:
        # Called with the lock held: the name is never released, so only the
        # pre-birth instance may claim exclusivity.
        if self.unusable():
            _fail("named pipe transport state is uncertain")
        handle = self.api.create(self.plan.pipe_name, self.sddl, first_instance=first_instance)
        if handle is None:
            _fail("CreateNamedPipeW returned no instance")
        own(self, handle, self.api.close, mode="BOOL", label="worker_pipe_instance")
        self._live += 1
        self._held.append(handle)
        if self._live > MAX_PIPE_INSTANCES:
            _fail("named pipe instance count exceeded its bound")
        return handle

    def _release(self, handle: Any) -> None:
        # Called with the lock held.
        registry_for(self).release(self, handle)
        self._live -= 1
        self._held = [item for item in self._held if item != handle]

    def _stop_holding(self, handle: Any) -> None:
        # An admitted channel now owns this instance, not this server.
        self._held = [item for item in self._held if item != handle]

    def arm(self) -> None:
        """Claim the pipe name before any Worker process that could dial it exists."""
        with self._lock:
            if self._closed:
                _fail("named pipe server is closed")
            if self._keeper is not None:
                return
            self._keeper = self._create(first_instance=True)

    def _rotate(self, consumed: Any, *, release_consumed: bool) -> None:
        """Install a fresh listening instance before the consumed one goes away."""
        # Only the admission holder rotates, and it must not already hold _lock:
        # _create and _release below take it.
        with self._lock:
            if self._closed:
                if release_consumed:
                    self._release(consumed)
                self._reserved = None
                return
            try:
                replacement = self._create(first_instance=False)
            except BaseException:
                # The consumed instance stays open so the name stays owned, but
                # no further exchange is trusted.
                self._keeper = None
                self._reserved = None
                self._unusable = True
                raise
            self._keeper = replacement
            self._reserved = None
            if release_consumed:
                self._release(consumed)
            else:
                self._stop_holding(consumed)

    def _reserve_instance(self, deadline: float) -> Any:
        """Hand the owned listening instance to exactly one admission attempt."""
        # Only the admission holder calls this.  The name stays owned while the
        # reservation is outstanding, but no second admit may share the instance.
        while True:
            with self._lock:
                if self._closed:
                    _fail("named pipe server is closed")
                if self.unusable():
                    _fail("named pipe transport state is uncertain")
                if self._reserved is not None:
                    _fail("named pipe admission reservation invariant broken")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # A caller whose deadline already ran out (for example one
                    # that queued behind a longer admission) must not start an
                    # exchange it can no longer supervise, even with a free
                    # instance in hand.
                    raise TimeoutError("named pipe admit deadline expired before dispatch")
                listener = self._keeper
                if listener is not None:
                    self._keeper = None
                    self._reserved = listener
                    return listener
                if self._live == 0:
                    # Never armed: there is no owned name to wait for at all.
                    _fail("named pipe name ownership is not held")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("no owned named pipe instance before the admit deadline")
            time.sleep(min(0.002, remaining))

    def open(self, *, timeout_s: float, expected_client_pid: Any) -> WorkerPipeChannel:
        """Admit one peer on the owned instance and prove its PID before writing."""
        if type(timeout_s) not in (int, float) or timeout_s <= 0:
            _fail("pipe admit requires a positive timeout")
        deadline = time.monotonic() + float(timeout_s)
        # The admission lock wait is itself deadline bounded: a short-timeout
        # health admit refused here cannot be made to wait behind another
        # caller's long admission, and refusal never touches the instance an
        # in-flight admission is supervising.
        if not self._admission.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("named pipe admission queue exceeded its deadline")
        try:
            listener = self._reserve_instance(deadline)
            remaining_ms = min(int(timeout_s * 1000),
                               max(1, int(round((deadline - time.monotonic()) * 1000))))
            try:
                self.api.connect(listener, remaining_ms)
            except TimeoutError:
                self._rotate(listener, release_consumed=True)
                raise
            try:
                client_pid = self.api.client_pid(listener)
            except BaseException:
                self._rotate(listener, release_consumed=True)
                raise
            if type(expected_client_pid) is not int or client_pid != expected_client_pid:
                self._rotate(listener, release_consumed=True)
                _fail("pipe peer PID differs from the retained Worker child")
            channel = WorkerPipeChannel(self, listener, client_pid)
            # A failed replacement keeps the admitted instance held by the registry:
            # releasing it would leave the Worker alive against an unowned name.
            self._rotate(listener, release_consumed=False)
            return channel
        finally:
            self._admission.release()

    def release(self, handle: Any) -> None:
        with self._lock:
            self._release(handle)

    def unresolved(self) -> tuple[Any, ...]:
        return registry_for(self).unresolved()

    def close(self) -> None:
        # Wait for an in-flight admission: retiring instances under a live channel
        # would close a handle that a caller still holds.
        with self._admission, self._lock:
            if self._close_error is not None:
                raise self._close_error
            # Instances handed to admitted channels are owned by those channels,
            # yet they stay in this scope's registry, so a scope drain would
            # close a handle a caller is still using.  Refuse the whole close
            # while any channel is outstanding, before releasing anything.
            if self._live > len(self._held):
                _fail("named pipe channels are still open at transport close")
            if self._closed:
                return
            self._closed = True
            self._keeper = None
            self._reserved = None
            # Release every instance this server still holds itself.  The scope
            # drain is thread-bound, and a rotated instance is created on whichever
            # thread admitted it, so releasing by exact handle is what guarantees
            # that no owned instance outlives the transport.
            errors = []
            for handle in tuple(self._held):
                try:
                    self._release(handle)
                except BaseException as error:
                    errors.append(("worker_pipe_instance", error))
            errors.extend(registry_for(self).drain(self._scope))
            if errors:
                self._close_error = errors[0][1]
                raise self._close_error
            if self._live:
                # Bookkeeping says an instance survived a fully confirmed
                # release sweep; that ownership cannot be handed over, so the
                # transport stays failed closed rather than silently retired.
                self._close_error = _unknown(
                    "named pipe instances remain open after transport close",
                    stage="worker_pipe")
                raise self._close_error


class WindowsPipeNativeApi:
    """kernel32/advapi32 pipe primitives with bounded, lifetime-safe I/O.

    Every submitted overlapped request keeps its OVERLAPPED structure, its
    event handle and its buffer referenced until either the completion is read
    or a cancellation is confirmed.  An unconfirmed cancellation parks those
    objects for the life of the process and poisons this api object instead of
    risking a use-after-free.
    """

    PIPE_ACCESS_DUPLEX = 0x00000003
    FILE_FLAG_OVERLAPPED = 0x40000000
    PIPE_TYPE_BYTE = 0x00000000
    PIPE_READMODE_BYTE = 0x00000000
    PIPE_WAIT = 0x00000000
    PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
    FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
    SECURITY_DESCRIPTOR_REVISION = 1
    ERROR_IO_PENDING = 997
    ERROR_OPERATION_ABORTED = 995
    ERROR_PIPE_CONNECTED = 534
    ERROR_ACCESS_DENIED = 5
    ERROR_ALREADY_EXISTS = 183
    ERROR_BROKEN_PIPE = 109
    ERROR_NO_DATA = 232
    ERROR_NOT_FOUND = 1168
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 258
    WAIT_FAILED = 0xFFFFFFFF

    def __init__(self, *, kernel: Any = None, advapi: Any = None) -> None:
        self.C = C
        # c_void_p restypes never yield Python -1, so compare with the pointer
        # width value that INVALID_HANDLE_VALUE actually carries.
        self.invalid_handle_value = (1 << (8 * C.sizeof(C.c_void_p))) - 1
        if kernel is None and advapi is None:
            if not hasattr(C, "WinDLL"):
                _fail("the named pipe transport is only available on Windows")
            kernel = C.WinDLL("kernel32", use_last_error=True)
            advapi = C.WinDLL("advapi32", use_last_error=True)
        if kernel is None or advapi is None:
            _fail("the named pipe transport needs both kernel32 and advapi32")
        self.kernel = kernel
        self.advapi = advapi
        self.parked: list[Any] = []
        self.poisoned = False
        self._bind()

    def _bind(self) -> None:
        kernel = self.kernel
        kernel.CreateNamedPipeW.argtypes = [C.c_wchar_p, C.c_ulong, C.c_ulong, C.c_ulong,
            C.c_ulong, C.c_ulong, C.c_ulong, C.POINTER(SecurityAttributes)]
        kernel.CreateNamedPipeW.restype = C.c_void_p
        kernel.ConnectNamedPipe.argtypes = [C.c_void_p, C.POINTER(Overlapped)]
        kernel.ConnectNamedPipe.restype = C.c_int
        kernel.GetNamedPipeClientProcessId.argtypes = [C.c_void_p, C.POINTER(C.c_ulong)]
        kernel.GetNamedPipeClientProcessId.restype = C.c_int
        kernel.ReadFile.argtypes = [C.c_void_p, C.c_void_p, C.c_ulong, C.POINTER(C.c_ulong),
            C.POINTER(Overlapped)]
        kernel.ReadFile.restype = C.c_int
        kernel.WriteFile.argtypes = [C.c_void_p, C.c_void_p, C.c_ulong, C.POINTER(C.c_ulong),
            C.POINTER(Overlapped)]
        kernel.WriteFile.restype = C.c_int
        kernel.GetOverlappedResult.argtypes = [C.c_void_p, C.POINTER(Overlapped),
            C.POINTER(C.c_ulong), C.c_int]
        kernel.GetOverlappedResult.restype = C.c_int
        kernel.CancelIoEx.argtypes = [C.c_void_p, C.POINTER(Overlapped)]
        kernel.CancelIoEx.restype = C.c_int
        kernel.CreateEventW.argtypes = [C.c_void_p, C.c_int, C.c_int, C.c_wchar_p]
        kernel.CreateEventW.restype = C.c_void_p
        kernel.CloseHandle.argtypes = [C.c_void_p]
        kernel.CloseHandle.restype = C.c_int
        kernel.WaitForSingleObject.argtypes = [C.c_void_p, C.c_ulong]
        kernel.WaitForSingleObject.restype = C.c_ulong
        kernel.GetLastError.restype = C.c_ulong
        kernel.LocalFree.argtypes = [C.c_void_p]
        kernel.LocalFree.restype = C.c_void_p
        self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            C.c_wchar_p, C.c_ulong, C.POINTER(C.c_void_p), C.POINTER(C.c_ulong)]
        self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = C.c_int

    def _last_error(self) -> int:
        # With use_last_error=True ctypes keeps the failing call's error in
        # thread-local storage, which no intervening ctypes call can clobber.
        # That accessor is Windows-only, so a bound GetLastError is the fall back.
        getter = getattr(C, "get_last_error", None)
        if getter is not None:
            try:
                return int(getter())
            except (RuntimeError, NotImplementedError):
                pass
        return int(self.kernel.GetLastError())

    def _failed_handle(self, handle: Any) -> bool:
        return handle is None or handle == 0 or handle == self.invalid_handle_value

    def create(self, pipe_name: str, sddl: str, *, first_instance: bool) -> Any:
        descriptor = C.c_void_p()
        size = C.c_ulong(0)
        if not self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, self.SECURITY_DESCRIPTOR_REVISION, C.byref(descriptor), C.byref(size)):
            error = self._last_error()
            if first_instance and error in (self.ERROR_ACCESS_DENIED, self.ERROR_ALREADY_EXISTS):
                _fail("another process already owns the worker pipe name")
            _fail(f"pipe security descriptor build failed: WinError {error}")
        attributes = SecurityAttributes()
        attributes.nLength = C.sizeof(SecurityAttributes)
        attributes.lpSecurityDescriptor = descriptor.value
        attributes.bInheritHandle = 0
        # FILE_FLAG_FIRST_PIPE_INSTANCE belongs to dwOpenMode, the second
        # CreateNamedPipeW argument; ORing it into dwPipeMode would leave the
        # exclusive claim silently unrequested while still polluting the pipe
        # mode.  dwPipeMode carries only the byte/wait/reject-remote settings.
        open_mode = self.PIPE_ACCESS_DUPLEX | self.FILE_FLAG_OVERLAPPED
        pipe_mode = (self.PIPE_TYPE_BYTE | self.PIPE_READMODE_BYTE | self.PIPE_WAIT
                     | self.PIPE_REJECT_REMOTE_CLIENTS)
        if first_instance:
            open_mode |= self.FILE_FLAG_FIRST_PIPE_INSTANCE
        try:
            handle = self.kernel.CreateNamedPipeW(pipe_name,
                open_mode, pipe_mode, MAX_PIPE_INSTANCES,
                PIPE_BUFFER_BYTES, PIPE_BUFFER_BYTES, 0, C.byref(attributes))
            # GetLastError must be read before LocalFree: LocalFree can
            # otherwise replace the failed CreateNamedPipeW error code, and
            # the first-instance refusal would be misclassified.
            error = self._last_error() if self._failed_handle(handle) else 0
        finally:
            self.kernel.LocalFree(descriptor)
        if self._failed_handle(handle):
            if first_instance and error in (self.ERROR_ACCESS_DENIED, self.ERROR_ALREADY_EXISTS):
                _fail("another process already owns the worker pipe name")
            _fail(f"CreateNamedPipeW failed: WinError {error}")
        return handle

    def _new_pending(self, handle: Any, buffer: Any) -> _PendingOperation:
        event = self.kernel.CreateEventW(None, 1, 0, None)
        if self._failed_handle(event):
            _fail(f"CreateEventW failed: WinError {self._last_error()}")
        overlapped = Overlapped()
        overlapped.hEvent = event
        return _PendingOperation(handle, event, overlapped, buffer)

    def _close_event(self, pending: _PendingOperation) -> None:
        if pending.event_closed:
            return
        pending.event_closed = True
        self.kernel.CloseHandle(pending.event)

    def _finish(self, pending: _PendingOperation, operation: str) -> tuple:
        """Read one confirmed completion as (ok, winerror, transferred).

        GetLastError is captured immediately after GetOverlappedResult and
        before CloseHandle, because CloseHandle can otherwise clobber the
        very error code the caller has to classify.  The completion is
        confirmed here, so the event and buffer references go together.
        """
        transferred = C.c_ulong(0)
        ok = self.kernel.GetOverlappedResult(pending.handle, C.byref(pending.overlapped),
                                             C.byref(transferred), 1)
        error = self._last_error()
        count = int(transferred.value)
        self._close_event(pending)
        pending.buffer = None
        return bool(ok), error, count

    def _complete(self, pending: _PendingOperation, operation: str) -> int:
        ok, error, count = self._finish(pending, operation)
        if not ok:
            if error in (self.ERROR_BROKEN_PIPE, self.ERROR_NO_DATA):
                return 0
            _fail(f"{operation} completion failed: WinError {error}")
        return count

    def _park(self, pending: _PendingOperation, operation: str) -> None:
        """Keep every kernel-referenced object alive and stop trusting the pipe."""
        self.parked.append(pending)
        self.poisoned = True
        raise _unknown(f"{operation} cancellation is unconfirmed; pipe objects retained",
                       stage="worker_pipe")

    def _cancel(self, pending: _PendingOperation, operation: str) -> int:
        """Cancel one pending request and prove the kernel released its objects."""
        if not self.kernel.CancelIoEx(pending.handle, C.byref(pending.overlapped)):
            if self._last_error() != self.ERROR_NOT_FOUND:
                self._park(pending, operation)
            # CancelIoEx found no matching pending request: the operation had
            # already completed, so a real completion (not an abort) is the
            # honest evidence and its transfer count is returned.
            return self._complete(pending, operation)
        waited = self.kernel.WaitForSingleObject(pending.event, PIPE_CANCEL_CONFIRM_MS)
        if waited != self.WAIT_OBJECT_0:
            # Unconfirmed: the kernel may still reference the OVERLAPPED
            # structure, its event and the I/O buffer, so nothing is released.
            self._park(pending, operation)
        # Confirmed cancellation: the kernel finished the request.  A canceled
        # overlapped operation normally completes GetOverlappedResult FALSE
        # with ERROR_OPERATION_ABORTED; the operation may instead have
        # completed before the cancel landed.  Either way the completion is
        # read with its error captured before the event closes, the bounded
        # deadline ran out regardless, and this stays a TimeoutError rather
        # than poisoning the transport.
        ok, error, count = self._finish(pending, operation)
        if not ok and error not in (self.ERROR_OPERATION_ABORTED, self.ERROR_BROKEN_PIPE,
                                    self.ERROR_NO_DATA):
            _fail(f"{operation} cancellation completion failed: WinError {error}")
        raise TimeoutError(operation + " exceeded its bounded pipe deadline")

    def _await(self, pending: _PendingOperation, deadline_ms: int, operation: str) -> int:
        waited = self.kernel.WaitForSingleObject(pending.event, max(0, int(deadline_ms)))
        if waited == self.WAIT_OBJECT_0:
            return self._complete(pending, operation)
        if waited == self.WAIT_TIMEOUT:
            return self._cancel(pending, operation)
        self._park(pending, operation)
        return 0

    def connect(self, handle: Any, deadline_ms: int) -> None:
        pending = self._new_pending(handle, None)
        if self.kernel.ConnectNamedPipe(handle, C.byref(pending.overlapped)):
            self._close_event(pending)
            return
        error = self._last_error()
        if error == self.ERROR_PIPE_CONNECTED:
            self._close_event(pending)
            return
        if error != self.ERROR_IO_PENDING:
            self._close_event(pending)
            _fail(f"ConnectNamedPipe failed: WinError {error}")
        self._await(pending, deadline_ms, "ConnectNamedPipe")

    def client_pid(self, handle: Any) -> int:
        value = C.c_ulong(0)
        if not self.kernel.GetNamedPipeClientProcessId(handle, C.byref(value)):
            _fail(f"GetNamedPipeClientProcessId failed: WinError {self._last_error()}")
        return int(value.value)

    def write(self, handle: Any, payload: bytes, deadline_ms: int) -> None:
        if not payload:
            return
        buffer = C.create_string_buffer(payload, len(payload))
        pending = self._new_pending(handle, buffer)
        if self.kernel.WriteFile(handle, buffer, len(payload), C.byref(pending.transferred),
                                 C.byref(pending.overlapped)):
            written = int(pending.transferred.value)
            self._close_event(pending)
            pending.buffer = None
        else:
            error = self._last_error()
            if error != self.ERROR_IO_PENDING:
                self._close_event(pending)
                pending.buffer = None
                _fail(f"WriteFile failed: WinError {error}")
            written = self._await(pending, deadline_ms, "WriteFile")
        if written != len(payload):
            _fail("pipe write was incomplete")

    def read(self, handle: Any, size: int, deadline_ms: int) -> bytes:
        buffer = C.create_string_buffer(int(size))
        pending = self._new_pending(handle, buffer)
        if self.kernel.ReadFile(handle, buffer, int(size), C.byref(pending.transferred),
                                C.byref(pending.overlapped)):
            count = int(pending.transferred.value)
            self._close_event(pending)
            pending.buffer = None
        else:
            error = self._last_error()
            if error in (self.ERROR_BROKEN_PIPE, self.ERROR_NO_DATA):
                self._close_event(pending)
                pending.buffer = None
                return b""
            if error != self.ERROR_IO_PENDING:
                self._close_event(pending)
                pending.buffer = None
                _fail(f"ReadFile failed: WinError {error}")
            count = self._await(pending, deadline_ms, "ReadFile")
        return buffer.raw[:count] if count > 0 else b""

    def close(self, handle: Any) -> int:
        return int(self.kernel.CloseHandle(handle))
