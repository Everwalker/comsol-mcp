"""ORIGINAL BOOTSTRAP OWNER side of the W30 service startup admission channel.

This is the missing producer half of the barrier documented in
_windows_bootstrap_service_quiescence (provision / bind_delivery / handoff /
await_report / admit / close_gate / await_drained) and consumed inside each
service by _windows_service_admission.WindowsServiceStartupAdmission.  The
lifecycle owner refuses every start with ADMISSION_CHANNEL_UNBOUND until
Bootstrap.admission_channel carries exactly {"delivery","provenance","attester",
"attester_source"}; this module builds that dict so the owner's gate HANDLEs
(already duplicated INTO the service process by the backend's DuplicateHandle
step inside quiescence.handoff) are delivered to a peer the KERNEL names, over
a pipe this owner created before any StartServiceW.

WHAT THIS SIDE DOES
  1. create_servers() creates ONE named-pipe instance per installed service
     BEFORE any SCM effect.  The name is exactly
     _windows_service_admission.admission_channel_name(service_name), so the
     shipped consumer can find it.  Each pipe is created with
     dwOpenMode exactly PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED |
     FILE_FLAG_FIRST_PIPE_INSTANCE (a pre-existing instance is refused) and
     dwPipeMode exactly PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT |
     PIPE_REJECT_REMOTE_CLIENTS = 0x0000000E; no other dwOpenMode flag is ORed
     in (READ_CONTROL is not a documented dwOpenMode bit).  nMaxInstances=1,
     and the pinned DACL is built internally from one SDDL template: owner SY,
     group BA, protected DACL with exactly (A;;0x1f01ff;;;SY) - FILE_ALL_ACCESS
     - plus (A;;0x12019f;;;<that service's pinned SID>) - the specific
     FILE_GENERIC_READ|FILE_GENERIC_WRITE bits the consumer's
     GENERIC_READ|GENERIC_WRITE open maps to.  Specific masks are pinned on
     purpose: Windows maps GENERIC_* at object creation, so a pinned generic
     mask could never match the kernel's own readback.  The DACL is read back
     with GetSecurityInfo(SE_FILE_OBJECT, OWNER|GROUP|DACL), sized by
     GetSecurityDescriptorLength, decoded from the exact returned bytes, and
     released exactly once with LocalFree; any drift from the pinned shape
     refuses the channel before it is ever handed over, and any ambiguous
     native outcome (partial out-pointer, refused LocalFree, refused close)
     fences the whole channel UNKNOWN with safe_retry=False and retains the
     raw value forever.
     ConnectNamedPipe is deferred into _attest/_deliver and bounded, so nothing
     blocks between provision and StartServiceW: no deadlock is possible for
     either service, and a peer that never connects ends NO_CLIENT, never a hang.
  2. The handoff attester is THIS instance's bound method.  It runs the accept:
     ConnectNamedPipe overlapped.  Immediate TRUE means the connect completed
     synchronously, and ERROR_PIPE_CONNECTED means the client connected BEFORE
     the call - in both cases Windows submitted no OVERLAPPED operation, so
     nothing is retrieved and nothing needs to be.  Only ERROR_IO_PENDING
     submits an operation, and that single operation is settled by ONE
     GetOverlappedResult bounded by WaitForSingleObject, with a bounded
     CancelIoEx targeting exactly that OVERLAPPED when the deadline passes.
     Windows defines no "consumed" second-call probe on GetOverlappedResult
     and none is performed here.  Then GetNamedPipeClientProcessId: the
     kernel, not the sender, names the peer.  The channel OpenProcess
     (PROCESS_QUERY_LIMITED_INFORMATION) on that pid and RETAINS the HANDLE,
     reads the full-100ns creation time on it, and QueryFullProcessImageNameW
     the real image path.  That path, the image's serialized security
     descriptor and the image content hash are each COMPARED EXACTLY against
     per-service factory pins (service_image_pins) that the original
     Bootstrap/companion plan carries: kernel path == pinned path, the
     GetSecurityInfo(SE_FILE_OBJECT) descriptor bytes hash to the pinned
     descriptor digest, content sha256 == pinned content digest.  A SY/BA
     owner check alone would not pin the binary, so the exact digests do.  The
     image handle stays open, share-counted (READ|DELETE) and un-closed until
     channel close, so the exact namespace object remains pinned and a later
     rename/re-open of the same path cannot substitute a different file under
     the proofs.  At every later use the retained HANDLEs re-prove birth, the
     pinned image path and the pinned descriptor digest; drift kills the
     channel.  It returns True only when the kernel-proven peer identity equals
     the (pid, birth) the fence recorded at this owner's own start.
  3. The delivery callable is THIS instance's bound method too.  It refuses
     unless _attest already proved exactly this (pid,birth) on exactly one
     service's pipe, re-proves on the retained HANDLEs the birth, the pinned
     image path and the pinned image descriptor digest (drift kills the
     channel),
     checks the gate bindings against THIS module's own gate_names derivation
     of the pinned plan digest for that service, pins the published handle
     values (four distinct bounded ints), reads the owner's own kernel identity
     (GetCurrentProcessId / GetProcessTimes / QueryFullProcessImageNameW on the
     current-process pseudo handle), writes exactly ONE message-mode frame with
     exactly _windows_service_admission.FRAME_KEYS, then reads and verifies
     exactly one ACK frame.  One request per service, ever: replay, drift,
     partial writes, bad ACKs and close failures all latch UNKNOWN or a
     terminal refusal with safe_retry=False, retain every HANDLE and every
     ambiguous native pointer, fence the channel against further use, and
     nothing in this file retries a native call.  A bounded I/O window cancels
     only THIS operation's OVERLAPPED; an unsettled operation keeps its exact
     buffer, OVERLAPPED, event and pipe retained until process exit instead of
     being freed under a possibly-live kernel operation.

THE bind_delivery SEAM, FLAGGED EXPLICITLY
  _windows_bootstrap_service_quiescence.bind_delivery checks only that
  provenance matches a pattern, that delivery/attester are callable, and that
  attester_source's two STRINGS equal the integration record's barrier-source
  pair.  Any caller can satisfy that with a lambda that returns True and a dict
  it wrote itself.  Nothing inside quiescence authenticates the peer or pins
  the attester's code, so a self-supplied callback pair is not a capability.
  The genuine capability is this concrete instance: its attester/delivery are
  bound methods of exactly THIS object, and their correctness is carried by the
  real GetNamedPipeClientProcessId / OpenProcess / GetProcessTimes /
  QueryFullProcessImageNameW proofs inside it, not by any string.  Main must
  therefore (a) build the channel ONLY through create_owner_admission_channel
  with records from _windows_bootstrap_service_lifecycle._admission_records,
  (b) call create_servers() (done by the factory) before any StartServiceW,
  (c) set Bootstrap.admission_channel to the dict from lifecycle_channel(),
  (d) run verify_owner_channel_binding(bootstrap.admission_channel, channel)
  after assignment - it fails closed on a forged dict, a hand-made lambda, or a
  different instance - and (e) RETAIN the returned instance for the whole
  lifecycle and call close() only after both fences retire.  A test asserting
  only attester_source string equality is NOT evidence of a real channel.

WHAT IS NOT PROVEN HERE (stated rather than hidden)
  * The consumer authenticates THIS side by GetNamedPipeServerProcessId plus
    birth/image checks on the kernel-named server pid; this side authenticates
    the consumer by GetNamedPipeClientProcessId plus birth/image proofs.  The
    consumer's frame identities (plan digest, barrier source digest, consumer
    path) are still what the owner CLAIMED in the frame - the consumer cannot
    independently pin the owner image or the plan - so this is a one-sided
    kernel proof plus the owner's own pre-start _compare()/readback pins, not
    mutual authentication.  That consumer gap belongs to the consumer unit and
    is reported to the coordinating agent, not papered over here.
  * Both services run under the same LocalSystem account, so the DACL's SY
    grant admits any local SYSTEM process to the connect phase; what pins the
    peer is the pinned service-SID ACE, the first-instance local-only pipe
    (PIPE_REJECT_REMOTE_CLIENTS), the kernel pid+birth match against the
    SCM-recorded identity, and the factory image pins enforced on the
    retained HANDLEs.  Named pipes are local-only; no remote client is
    possible.
  * The DACL pins specific bits (FILE_ALL_ACCESS 0x1f01ff for SY and
    FILE_GENERIC_READ|FILE_GENERIC_WRITE 0x12019f for the service SID) rather
    than GENERIC_ALL/generic bits, because Windows maps generic access at
    object creation and the readback shows the mapped specific bits.  The
    exact service-side mask still rests on the documented generic mapping of
    the consumer's GENERIC_READ|GENERIC_WRITE open.  Every native rule used
    here is documentation-derived and NOT_RUN on a real Windows host by this
    work unit.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import ntpath
import os
import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from . import _windows_host_bootstrap as b
from . import _windows_bootstrap_service_lifecycle as lifecycle
from . import _windows_service_admission as consumer
from . import _windows_bootstrap_service_quiescence as fence

CHANNEL_KEYS = frozenset({"delivery", "provenance", "attester", "attester_source"})

# Restated on purpose, then cross-checked against both other sides at
# construction so a drift becomes a construction refusal, not a silent split.
ADMISSION_PROTOCOL = fence.ADMISSION_PROTOCOL
FRAME_LIMIT_BYTES = consumer.FRAME_LIMIT_BYTES
GATE_ROLES = fence.GATE_ROLES
PIPE_NAME_PREFIX = consumer.CHANNEL_PREFIX

# Documented pipe/object-manager values, pinned here exactly once.
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00008000
# winbase.h: PIPE_TYPE_BYTE/PIPE_READMODE_BYTE/PIPE_WAIT are the zero bits,
# PIPE_TYPE_MESSAGE = 0x4 and PIPE_READMODE_MESSAGE = 0x2 are the message-mode
# bits, PIPE_REJECT_REMOTE_CLIENTS = 0x8 keeps the pipe local.  0x1 in this
# parameter is PIPE_NOWAIT, which is NEVER set here: the accept is bounded by
# WaitForSingleObject + CancelIoEx, not by a non-waiting pipe.
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
# CreateNamedPipeW dwPipeMode exactly: message type + message read mode + wait
# + reject-remote = 0x0000000E.
PIPE_CREATE_PIPE_MODE = (PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT
                         | PIPE_REJECT_REMOTE_CLIENTS)
PIPE_OWNER_ACE_MASK = 0x001F01FF       # FILE_ALL_ACCESS (specific bits, never GA)
PIPE_CLIENT_ACE_MASK = 0x0012019F      # FILE_GENERIC_READ | FILE_GENERIC_WRITE specific bits
SE_FILE_OBJECT = 0x00000001            # GetSecurityInfo SE_OBJECT_TYPE for pipes and files
PROCESS_QUERY_LIMITED_INFORMATION = 0x00001000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_DELETE = 0x00000004
FILE_READ_DATA = 0x00000001
FILE_READ_ATTRIBUTES = 0x00000080
READ_CONTROL = 0x00020000
SYNCHRONIZE = 0x00100000
IMAGE_FILE_ACCESS = FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
SECURITY_OWNER_GROUP_DACL = 7          # OWNER|GROUP|DACL, the same read as the tree
SDDL_REVISION_1 = 1
MAX_SD_BYTES = 65_536
IMAGE_HASH_LIMIT_BYTES = 1 << 30
IO_CHUNK_BYTES = 65_536
PIPE_IO_BUFFER_BYTES = 65_536
IMAGE_PIN_KEYS = frozenset({"image_path", "image_sha256", "image_sd_sha256"})
PIN_KEYS = IMAGE_PIN_KEYS | {"role"}
# The two admission roles are stated EXPLICITLY by the factory from the
# original owner records; role is never derived from a frame or from the
# peer's self-description.  SID3 is the primary ControlDaemon service, SID1
# the broker companion, matching the project's SID slots.
ROLE_PRIMARY = "SID3_PRIMARY"
ROLE_COMPANION = "SID1_BROKER_COMPANION"
CHANNEL_ROLES = (ROLE_PRIMARY, ROLE_COMPANION)
# winnt.h token surface, mirroring CtypesBrokerIdentityApi.process_identity:
# TOKEN_QUERY, TOKEN_INFORMATION_CLASS TokenUser=1/TokenGroups=2/
# TokenRestrictedSids=11, and the SE_GROUP_* bits that decide whether a group
# currently authorizes anything.
TOKEN_QUERY = 0x00000008
TOKEN_USER = 1
TOKEN_GROUPS = 2
TOKEN_RESTRICTED_SIDS = 11
# TOKEN_SESSION_ID (TokenSessionId) is pinned for the fixed-ABI record this
# module keeps; the Session-0 gate itself is proven with ProcessIdToSessionId
# against the kernel-named peer pid, the same query the broker identity
# surface uses.
TOKEN_SESSION_ID = 12
SE_GROUP_ENABLED = 0x00000004
SE_GROUP_USE_FOR_DENY_ONLY = 0x00000010
TOKEN_BLOB_LIMIT_BYTES = 1 << 20
SID_ARRAY_LIMIT = 1024
WRITE_RESTRICTED_SID = "S-1-5-33"      # MS-DTYP write-restricted well-known SID
LOCAL_SYSTEM_SID = "S-1-5-18"          # built-in LocalSystem account SID

ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6
ERROR_OPERATION_ABORTED = 995
ERROR_IO_PENDING = 997
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_MORE_DATA = 234
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_BAD_PIPE = 230
ERROR_INSUFFICIENT_BUFFER = 122

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

CONNECT_LIMIT_S = 120.0
IO_LIMIT_S = 30.0
POLL_MS = 50
CANCEL_CONFIRM_MS = 2_000

STATE_SERVER = "SERVER_CREATED"
STATE_PEER_PROVEN = "PEER_PROVEN"
STATE_DELIVERED = "DELIVERED"
STATE_NO_CLIENT = "NO_CLIENT_REFUSED"
STATE_FAILED = "FAILED_UNKNOWN"
STATE_CLOSED = "CLOSED"

FRAME_ACK_KEYS = frozenset({"protocol", "ack", "plan_sha256",
                            "consumer_source_relpath"})
FRAME_ACK_VALUE = "ADMISSION_FRAME_RECEIVED"
_UNKNOWN_CHANNEL_OWNERS: list[Any] = []


class OwnerAdmissionChannelError(Exception):
    """Base for this module: an answer here is never automatically retried."""

    def __init__(self, code: str, message: str = "", *, safe_retry: bool = False):
        super().__init__(code + (": " + message if message else ""))
        self.code = code
        self.message = message
        self.safe_retry = safe_retry


class OwnerAdmissionChannelRefused(OwnerAdmissionChannelError):
    """Refused before any channel effect: nothing was sent, nothing retries."""


class OwnerAdmissionChannelUnknown(OwnerAdmissionChannelError):
    """A native answer was attempted but is ambiguous: latched UNKNOWN."""


# ------------------------------------------------------- pinned native surface

CHANNEL_NATIVE_EXPORTS = (
    ("kernel32", "CreateNamedPipeW", "CreateNamedPipeW"),
    ("kernel32", "ConnectNamedPipe", "ConnectNamedPipe"),
    ("kernel32", "GetNamedPipeClientProcessId", "GetNamedPipeClientProcessId"),
    ("kernel32", "GetOverlappedResult", "GetOverlappedResult"),
    ("kernel32", "CancelIoEx", "CancelIoEx"),
    ("kernel32", "CreateEventW", "CreateEventW"),
    ("kernel32", "WaitForSingleObject", "WaitForSingleObject"),
    ("kernel32", "ReadFile", "ReadFile"),
    ("kernel32", "WriteFile", "WriteFile"),
    ("kernel32", "CreateFileW", "CreateFileW"),
    ("kernel32", "OpenProcess", "OpenProcess"),
    ("kernel32", "GetProcessTimes", "GetProcessTimes"),
    ("kernel32", "QueryFullProcessImageNameW", "QueryFullProcessImageNameW"),
    ("kernel32", "GetCurrentProcessId", "GetCurrentProcessId"),
    ("kernel32", "CloseHandle", "CloseHandle"),
    ("kernel32", "GetLastError", "GetLastError"),
    ("advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW",
     "ConvertStringSecurityDescriptorToSecurityDescriptorW"),
    ("advapi32", "GetSecurityInfo", "GetSecurityInfo"),
    ("advapi32", "GetSecurityDescriptorLength", "GetSecurityDescriptorLength"),
    ("advapi32", "OpenProcessToken", "OpenProcessToken"),
    ("advapi32", "GetTokenInformation", "GetTokenInformation"),
    ("kernel32", "ProcessIdToSessionId", "ProcessIdToSessionId"),
    ("kernel32", "LocalFree", "LocalFree"),
)


class _ChannelOverlapped(ctypes.Structure):
    # winbase.h OVERLAPPED exactly: ULONG_PTR Internal, ULONG_PTR InternalHigh,
    # the Offset/OffsetHigh union, then hEvent.  Pointer-width fields keep the
    # x64 layout and the union sits BEFORE hEvent.
    _fields_ = [("internal", ctypes.c_void_p),
                ("internal_high", ctypes.c_void_p),
                ("offset", ctypes.c_uint32),
                ("offset_high", ctypes.c_uint32),
                ("h_event", ctypes.c_void_p)]


class _ChannelSecurityAttributes(ctypes.Structure):
    _fields_ = [("n_length", ctypes.c_uint32),
                ("lp_security_descriptor", ctypes.c_void_p),
                ("b_inherit_handle", ctypes.c_int32)]


class _ChannelSidAndAttributes(ctypes.Structure):
    # winnt.h SID_AND_ATTRIBUTES, one row of TOKEN_GROUPS/TOKEN_RESTRICTED_SIDS.
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]


W30_ADMISSION_NATIVE_TABLE: dict[str, Any] = {}


def configure_channel_native_signatures(fn: dict[str, Any]) -> None:
    """Declare every prototype this module's calls actually use."""
    C = ctypes
    H, D = C.c_void_p, C.c_uint32
    LPW = C.c_wchar_p
    ft = C.c_uint32 * 2
    # HANDLE CreateNamedPipeW(LPCWSTR, DWORD, DWORD, DWORD, DWORD, DWORD, DWORD,
    #                         LPSECURITY_ATTRIBUTES)
    fn["CreateNamedPipeW"].argtypes = [LPW, D, D, D, D, D, D, C.c_void_p]
    fn["CreateNamedPipeW"].restype = H
    fn["ConnectNamedPipe"].argtypes = [H, H]
    fn["ConnectNamedPipe"].restype = C.c_int32
    # BOOL GetNamedPipeClientProcessId(HANDLE server, LPDWORD)
    fn["GetNamedPipeClientProcessId"].argtypes = [H, C.POINTER(D)]
    fn["GetNamedPipeClientProcessId"].restype = C.c_int32
    fn["GetOverlappedResult"].argtypes = [H, H, C.POINTER(D), C.c_int32]
    fn["GetOverlappedResult"].restype = C.c_int32
    fn["CancelIoEx"].argtypes = [H, H]
    fn["CancelIoEx"].restype = C.c_int32
    fn["CreateEventW"].argtypes = [C.c_void_p, C.c_int32, C.c_int32, C.c_wchar_p]
    fn["CreateEventW"].restype = H
    fn["WaitForSingleObject"].argtypes = [H, D]
    fn["WaitForSingleObject"].restype = D
    fn["ReadFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), H]
    fn["ReadFile"].restype = C.c_int32
    fn["WriteFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), H]
    fn["WriteFile"].restype = C.c_int32
    fn["CreateFileW"].argtypes = [LPW, D, D, C.c_void_p, D, D, H]
    fn["CreateFileW"].restype = H
    fn["OpenProcess"].argtypes = [D, C.c_int32, D]
    fn["OpenProcess"].restype = H
    fn["GetProcessTimes"].argtypes = [H, C.POINTER(ft), C.POINTER(ft),
                                      C.POINTER(ft), C.POINTER(ft)]
    fn["GetProcessTimes"].restype = C.c_int32
    fn["QueryFullProcessImageNameW"].argtypes = [H, D, LPW, C.POINTER(D)]
    fn["QueryFullProcessImageNameW"].restype = C.c_int32
    fn["GetCurrentProcessId"].argtypes, fn["GetCurrentProcessId"].restype = [], D
    fn["CloseHandle"].argtypes = [H]
    fn["CloseHandle"].restype = C.c_int32
    fn["GetLastError"].argtypes, fn["GetLastError"].restype = [], D
    fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"].argtypes = \
        [LPW, D, C.POINTER(H), C.POINTER(D)]
    fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"].restype = C.c_int32
    # DWORD GetSecurityInfo(HANDLE, SE_OBJECT_TYPE, SECURITY_INFORMATION,
    #                       PSID*, PSID*, PACL*, PACL*, PSECURITY_DESCRIPTOR*)
    fn["GetSecurityInfo"].argtypes = [H, D, D, C.POINTER(H), C.POINTER(H), C.POINTER(H),
                                      C.POINTER(H), C.POINTER(H)]
    fn["GetSecurityInfo"].restype = D
    # DWORD GetSecurityDescriptorLength(PSECURITY_DESCRIPTOR)
    fn["GetSecurityDescriptorLength"].argtypes = [C.c_void_p]
    fn["GetSecurityDescriptorLength"].restype = D
    # BOOL OpenProcessToken(HANDLE, DWORD, PHANDLE) / BOOL GetTokenInformation(
    #   HANDLE, TOKEN_INFORMATION_CLASS, LPVOID, DWORD, LPDWORD)
    fn["OpenProcessToken"].argtypes = [H, D, C.POINTER(H)]
    fn["OpenProcessToken"].restype = C.c_int32
    fn["GetTokenInformation"].argtypes = [H, D, C.c_void_p, D, C.POINTER(D)]
    fn["GetTokenInformation"].restype = C.c_int32
    # BOOL ProcessIdToSessionId(DWORD, DWORD*) - the same kernel query
    # CtypesBrokerIdentityApi.process_session_id uses for the Session-0 gate.
    fn["ProcessIdToSessionId"].argtypes = [D, C.POINTER(D)]
    fn["ProcessIdToSessionId"].restype = C.c_int32
    fn["LocalFree"].argtypes = [H]
    fn["LocalFree"].restype = H


def default_channel_native_table() -> dict[str, Any]:
    """The real kernel32/advapi32 surface; only ever constructed on nt."""
    if os.name != "nt":
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_NATIVE_UNAVAILABLE",
            "the owner admission channel needs the real Windows kernel surface; "
            "this host is not nt, so only an injected fake table may be used")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    fn: dict[str, Any] = {}
    for dll_name, export, key in CHANNEL_NATIVE_EXPORTS:
        dll = {"kernel32": kernel32, "advapi32": advapi32}[dll_name]
        fn[key] = getattr(dll, export)
    configure_channel_native_signatures(fn)
    fn["_dlls"] = (kernel32, advapi32)
    return fn


def _is_sha(value: Any) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def pipe_sd_sddl(service_sid: str) -> str:
    """The ONE pinned pipe DACL for one service SID.

    Owner SY, group BA, protected DACL: FILE_ALL_ACCESS (0x1f01ff) for the
    owner account plus exactly FILE_GENERIC_READ|FILE_GENERIC_WRITE (0x12019f)
    for THAT service's pinned SID.  Both masks are specific bits because
    Windows maps GENERIC_* at object creation, so the kernel readback can
    never echo a pinned generic mask.  A named pipe is reachable only over the
    local pipe namespace (PIPE_REJECT_REMOTE_CLIENTS is set at creation), so
    this is a local-only fence; both sides run as LocalSystem, and what pins
    the peer beyond this DACL is the kernel identity, token and image proofs
    in the channel body.
    """
    return ("O:SYG:BAD:P(A;;" + hex(PIPE_OWNER_ACE_MASK) + ";;;" + b.SY + ")(A;;"
            + hex(PIPE_CLIENT_ACE_MASK) + ";;;" + service_sid + ")")


# ---------------------------------------------------------------- the channel

class WindowsBootstrapAdmissionChannel:
    """The owner's authenticated startup channel for BOTH installed services.

    Built only through create_owner_admission_channel(), from the integration
    records that _windows_bootstrap_service_lifecycle._admission_records
    derives from the pinned broker-profile declaration.  Everything the frame
    carries - protocol, barrier flag, consumer source path+digest, plan digest,
    service name and SID, binding tokens - is pinned at construction from those
    records and cross-checked against the pinned consumer module, so no caller
    may steer it.  The per-service state machine is one-way and never retried:

        SERVER_CREATED -> PEER_PROVEN -> DELIVERED
                     \\-> NO_CLIENT_REFUSED (bounded accept found no peer)
        any state      -> FAILED_UNKNOWN (ambiguous answer; handles retained)
        DELIVERED      -> replay refuses with safe_retry=False
    """

    def __init__(self, *, records: Iterable[Mapping[str, Any]], native: dict[str, Any],
                 service_admission_pins: Any = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if not callable(clock) or not callable(sleep):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_CLOCK_UNBOUND", "the clock and sleep hooks must be callable")
        if not isinstance(native, dict):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_NATIVE_TABLE_INVALID", "the native table must be a dict")
        missing = [key for _d, _e, key in CHANNEL_NATIVE_EXPORTS if key not in native]
        if missing:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_NATIVE_TABLE_INCOMPLETE",
                "the native table lacks " + ", ".join(sorted(missing)))
        configure_channel_native_signatures(native)
        self._fn = native
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
        self._closed = False
        self._close_error: OwnerAdmissionChannelUnknown | None = None
        self._close_result: dict[str, Any] | None = None
        self.unknown_close_retained: list[dict[str, Any]] = []
        self._binding: dict[str, Any] | None = None
        # One ambiguous native answer anywhere fences the WHOLE channel:
        # _require_unfenced then refuses every further use, and close() is the
        # only thing that ever touches the retained handles again.
        self._native_fence: dict[str, str] | None = None

        rows = list(records)
        if len(rows) != 2:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_RECORDS_INVALID",
                "the owner channel binds exactly the two installed services")
        prepared = []
        for record in rows:
            if not isinstance(record, Mapping) or set(record) != fence.ADMISSION_INTEGRATION_KEYS:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_RECORD_KEYS",
                    "each record must carry exactly the pinned admission integration keys")
            if (record["protocol"] != ADMISSION_PROTOCOL
                    or record["barrier_flag"] != consumer.BARRIER_FLAG
                    or record["barrier_source_relpath"] != consumer.CONSUMER_SOURCE_RELPATH):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_RECORD_SPLIT",
                    "the record must restate the same protocol, the consumer's pinned barrier "
                    "flag and the consumer's pinned shared source path, or the shipped consumer "
                    "would refuse every frame this channel sends")
            if not _is_sha(record["barrier_source_sha256"]) or not _is_sha(record["plan_sha256"]):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_RECORD_DIGEST",
                    "record digests must be lowercase sha256 hex")
            name, sid = record["service_name"], record["service_sid"]
            if (type(name) is not str or not name or "\\" in name
                    or not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", str(sid))):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_RECORD_IDENTITY",
                    "each record pins an exact service name and an exact S-1-5-80 service SID")
            role = record["service_role"]
            primary_name = record["primary_service_name"]
            request_path = record["bootstrap_request_path"]
            request_sha256 = record["bootstrap_request_sha256"]
            if (role not in {"primary", "companion"}
                    or type(primary_name) is not str or not primary_name or "\\" in primary_name
                    or ((role == "primary") != (name == primary_name))
                    or ((request_path is None) != (request_sha256 is None))
                    or (request_path is not None and
                        (role != "primary" or type(request_path) is not str
                         or not ntpath.isabs(request_path) or not ntpath.dirname(request_path)
                         or ntpath.normpath(request_path) != request_path or "\x00" in request_path
                         or not _is_sha(request_sha256)))):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_REQUEST_PIN",
                    "the pair needs one exact primary identity and only the primary may carry a "
                    "canonical absolute request path plus lowercase SHA-256")
            prepared.append(dict(record))
        names = [r["service_name"] for r in prepared]
        sids = [r["service_sid"] for r in prepared]
        plans = {r["plan_sha256"] for r in prepared}
        if len(set(names)) != 2 or len(set(sids)) != 2 or len(plans) != 1:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_RECORD_SET",
                "the two records must name two distinct services/SIDs over ONE pinned plan digest")
        # The factory (main, from the ORIGINAL owner records) states each
        # service's role and its pinned binary identity EXPLICITLY.  Role is
        # never derived from a frame, the pipe peer, or this module's guesses.
        if service_admission_pins is None:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_PINS_REQUIRED",
                "service_admission_pins is required: per service, the explicit role plus "
                "the owner-pinned image path, image content sha256 and serialized-"
                "descriptor sha256 from the original Bootstrap/companion plan")
        if (not isinstance(service_admission_pins, Mapping)
                or set(service_admission_pins) != set(names)):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_PINS_SET",
                "service_admission_pins must carry exactly the two pinned service names, "
                "independently - the companion's identity is its own pin, not the "
                "primary's")
        roles = []
        for name in names:
            pin = service_admission_pins[name]
            if (not isinstance(pin, Mapping) or set(pin) != set(PIN_KEYS)
                    or pin["role"] not in CHANNEL_ROLES
                    or type(pin["image_path"]) is not str
                    or not ntpath.isabs(pin["image_path"]) or not ntpath.dirname(pin["image_path"])
                    or "/" in pin["image_path"]
                    or not _is_sha(pin["image_sha256"])
                    or not _is_sha(pin["image_sd_sha256"])):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_PIN_INVALID",
                    name + " needs an explicit role plus the factory-pinned absolute image "
                    "path, image content sha256 and serialized-descriptor sha256 from the "
                    "original Bootstrap/companion plan")
            roles.append(pin["role"])
        if sorted(roles) != sorted(CHANNEL_ROLES):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_ROLE_SET",
                "the factory pins must declare exactly one " + ROLE_PRIMARY + " and one "
                + ROLE_COMPANION + " service; role is a factory fact, never a frame claim")
        for name in names:
            record = next(row for row in prepared if row["service_name"] == name)
            pin = service_admission_pins[name]
            expected_role = "primary" if pin["role"] == ROLE_PRIMARY else "companion"
            if record["service_role"] != expected_role:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_REQUEST_ROLE_SPLIT",
                    name + "'s integration role differs from the original image pin role")
        primary_names = {row["primary_service_name"] for row in prepared}
        primary_rows = [row for row in prepared if row["service_role"] == "primary"]
        companion_rows = [row for row in prepared if row["service_role"] == "companion"]
        if (len(primary_names) != 1 or len(primary_rows) != 1 or len(companion_rows) != 1
                or primary_rows[0]["service_name"] != primary_rows[0]["primary_service_name"]
                or companion_rows[0]["service_name"] == companion_rows[0]["primary_service_name"]
                or companion_rows[0]["bootstrap_request_path"] is not None):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_REQUEST_OWNER",
                "the two records must bind one primary name/role and a request pin on that primary only")
        plan = prepared[0]["plan_sha256"]
        self.plan_sha256 = plan
        self._entries: dict[str, dict[str, Any]] = {}
        for record in prepared:
            name = record["service_name"]
            pin = service_admission_pins[name]
            derived = fence.gate_names(plan, name)
            if derived == fence.gate_names(plan, "x" + name):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_BINDING_COLLISION",
                    "the binding derivation cannot separate the two service names")
            self._entries[name] = {
                "service_name": name,
                "service_sid": record["service_sid"],
                "role": pin["role"],
                "pin": {"image_path": pin["image_path"],
                        "image_path_norm": ntpath.normcase(pin["image_path"]),
                        "image_sha256": pin["image_sha256"],
                        "image_sd_sha256": pin["image_sd_sha256"]},
                "barrier_source_relpath": record["barrier_source_relpath"],
                "barrier_source_sha256": record["barrier_source_sha256"],
                "bootstrap_request_path": record["bootstrap_request_path"],
                "bootstrap_request_sha256": record["bootstrap_request_sha256"],
                "primary_service_name": record["primary_service_name"],
                "barrier_flag": record["barrier_flag"],
                "plan_sha256": record["plan_sha256"],
                "bindings": derived,
                "pipe_name": consumer.admission_channel_name(name),
                "sd_sddl": pipe_sd_sddl(record["service_sid"]),
                "state": STATE_SERVER,
                "pipe_handle": None,
                "client_process_handle": None,
                "image_handle": None,
                "token_handle": None,
                # False once an overlapped operation on this pipe could not be
                # settled; close() then retains the pipe instead of closing it.
                "io_settled": True,
                "connect_event": None,
                "io_event": None,
                "retained": [],
                "proven": None,
                "delivered": None,
                "frame_bytes": None,
                "failure": None,
            }
        if len({e["pipe_name"] for e in self._entries.values()}) != 2:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_PIPE_COLLISION",
                "the two services derive the same admission pipe name")
        self.provenance = ("w30-owner-admission-pipe/v1-"
                           + hashlib.sha256(os.urandom(16)).hexdigest()[:16])
        if fence.PROVENANCE_PATTERN.fullmatch(self.provenance) is None:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_PROVENANCE_INVALID", "the channel label is malformed")

    # ------------------------------------------------------------- the servers

    def create_servers(self) -> dict[str, Any]:
        """Create the pinned first-instance pipe for BOTH services.

        Call this BEFORE the first StartServiceW: the shipped consumer opens the
        pipe by name the moment the service process starts, and a name that
        does not exist yet only buys it a bounded wait.  Nothing here blocks:
        the accept happens later, inside _attest/_deliver, under a deadline.
        """
        with self._lock:
            if self._closed:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_CLOSED", "a closed channel never (re)opens a server")
            self._require_unfenced()
            if all(e["pipe_handle"] is not None for e in self._entries.values()):
                return self.integrity()
            created: list[str] = []
            try:
                for name in self._entries:
                    self._create_server(self._entries[name])
                    created.append(name)
            except BaseException:
                for name in created:
                    self._close_entry(self._entries[name])
                raise
            return self.integrity()

    def _create_server(self, e: dict[str, Any]) -> None:
        C = ctypes
        fn = self._fn
        slot, length = C.c_void_p(0), C.c_uint32(0)
        try:
            converted = fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"](
                e["sd_sddl"], SDDL_REVISION_1, C.byref(slot), C.byref(length))
        except Exception as exc:
            # The call may have written an out-pointer before the answer was
            # lost.  That pointer's allocation state is unknown, so it is
            # retained and never handed to LocalFree; the channel is fenced.
            partial = int(slot.value or 0)
            if partial:
                self._retain_allocation(partial, e["service_name"] + " partial creation SD")
            raise OwnerAdmissionChannelUnknown(
                "ADMISSION_CHANNEL_SD_CREATE_UNKNOWN",
                e["service_name"] + "'s pinned SDDL conversion did not answer cleanly; "
                "any partial descriptor pointer is retained and never freed") from exc
        sd_value = int(slot.value or 0)
        if not converted:
            if sd_value:
                self._retain_allocation(sd_value, e["service_name"] + " partial creation SD")
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_SD_CREATE_FAILED",
                e["service_name"] + "'s pinned pipe SDDL could not be compiled: "
                + str(self._last_error()))
        if not 20 <= int(length.value) <= MAX_SD_BYTES:
            self._local_free_checked(sd_value, e["service_name"] + " creation SD")
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_SD_BOUNDS",
                e["service_name"] + "'s compiled pipe SD is outside the bounded size window")
        try:
            raw = C.string_at(sd_value, int(length.value))
            self._check_pipe_sd(raw, e, "creation")
            storage = C.create_string_buffer(raw, len(raw))
            sa = _ChannelSecurityAttributes(C.sizeof(_ChannelSecurityAttributes),
                                            C.addressof(storage), 0)
            handle = fn["CreateNamedPipeW"](
                C.create_unicode_buffer(e["pipe_name"]),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_CREATE_PIPE_MODE,
                1, PIPE_IO_BUFFER_BYTES, PIPE_IO_BUFFER_BYTES, 0, C.byref(sa))
            value = int(getattr(handle, "value", handle) or 0) & 0xFFFFFFFFFFFFFFFF
            if value in (0, 0xFFFFFFFFFFFFFFFF):
                error = self._last_error()
                detail = ("an admission pipe instance already exists, so this is not the "
                          "first instance and the channel refuses"
                          if error == ERROR_ACCESS_DENIED else
                          "CreateNamedPipeW refused the pinned first instance")
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_PIPE_CREATE_FAILED",
                    e["service_name"] + ": " + detail + " (winerror " + str(error) + ")")
            e["pipe_handle"] = value
            e["retained"].append(("sd_storage+sa", (storage, sa)))
            readback = self._readback_sd(value, e["service_name"] + " pipe")
            self._check_pipe_sd(readback, e, "readback")
        finally:
            self._local_free_checked(sd_value, e["service_name"] + " creation SD")

    def _check_pipe_sd(self, raw: bytes, e: dict[str, Any], which: str) -> None:
        decoded = b.decode_sd(raw)
        # The readback must show the exact specific-bit masks: Windows maps
        # GENERIC_* at object creation, so a GENERIC_ALL (0x10000000) owner ACE
        # in the readback means the kernel did not honor the pinned shape.
        expected_aces = ((0, 0, PIPE_OWNER_ACE_MASK, b.SY),
                         (0, 0, PIPE_CLIENT_ACE_MASK, e["service_sid"]))
        if (decoded["owner"] != b.SY or decoded["group"] != b.BA
                or not decoded["control"] & 0x1000  # SE_DACL_PROTECTED
                or decoded["aces"] != expected_aces):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_PIPE_SD_DRIFT",
                e["service_name"] + "'s " + which + " pipe SD is not exactly the pinned "
                "SY/BA owner-only-plus-one-service-SID shape, so the connect fence is not "
                "what this module pinned")

    def _readback_sd(self, handle_value: int, label: str) -> bytes:
        """GetSecurityInfo(SE_FILE_OBJECT, OWNER|GROUP|DACL) for one live HANDLE.

        Named pipes and image files are SE_FILE_OBJECT securables; this uses
        the documented GetSecurityInfo route for their descriptors.  The
        returned LocalAlloc descriptor is sized by GetSecurityDescriptorLength,
        copied exactly, and released exactly once with LocalFree; a partial or
        unproven-released descriptor retains the raw pointer and fences.
        """
        C = ctypes
        fn = self._fn
        descriptor = C.c_void_p(0)
        try:
            status = int(fn["GetSecurityInfo"](handle_value, SE_FILE_OBJECT,
                                               SECURITY_OWNER_GROUP_DACL,
                                               None, None, None, None, C.byref(descriptor)))
        except Exception as exc:
            partial = int(descriptor.value or 0)
            if partial:
                self._retain_allocation(partial, label + " partial readback SD")
            raise OwnerAdmissionChannelUnknown(
                "ADMISSION_CHANNEL_SD_READBACK_UNKNOWN",
                "GetSecurityInfo on " + label + " did not answer cleanly") from exc
        value = int(descriptor.value or 0)
        if status != 0 or not value:
            if value:
                # A refused query that still wrote an out-pointer leaves an
                # allocation of unknown state: retain it, do NOT free it.
                self._retain_allocation(value, label + " partial readback SD")
            raise OwnerAdmissionChannelUnknown(
                "ADMISSION_CHANNEL_SD_READBACK_UNKNOWN",
                "GetSecurityInfo on " + label + " refused: security status " + str(status))
        try:
            size = int(fn["GetSecurityDescriptorLength"](value))
            if not 20 <= size <= MAX_SD_BYTES:
                raise OwnerAdmissionChannelUnknown(
                    "ADMISSION_CHANNEL_SD_READBACK_UNKNOWN",
                    label + " reported an unbounded security descriptor size")
            return bytes(C.string_at(value, size))
        finally:
            self._local_free_checked(value, label + " readback SD")

    # ------------------------------------------------- the bound capability dict

    def lifecycle_channel(self) -> dict[str, Any]:
        """The exact Bootstrap.admission_channel payload for the lifecycle.

        The same values every time: main assigns it once and
        verify_owner_channel_binding() re-checks it against this instance.  The
        callables are bound methods of THIS object - they carry the live pipe
        state and the kernel proofs; they are not standalone functions a
        caller could reimplement.
        """
        with self._lock:
            if self._closed:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_CLOSED", "a closed channel may not be bound")
            self._require_unfenced()
            if any(e["pipe_handle"] is None for e in self._entries.values()):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_SERVERS_UNCREATED",
                    "create_servers() must create both admission pipes before the channel "
                    "is handed to the lifecycle (the pipe must exist before StartServiceW)")
            if self._binding is None:
                one = self._entries[next(iter(self._entries))]
                self._binding = {
                    "delivery": self._deliver,
                    "provenance": self.provenance,
                    "attester": self._attest,
                    "attester_source": {"barrier_source_relpath": one["barrier_source_relpath"],
                                        "barrier_source_sha256": one["barrier_source_sha256"]},
                }
                if set(self._binding) != set(lifecycle.CHANNEL_KEYS):
                    raise OwnerAdmissionChannelRefused(
                        "ADMISSION_CHANNEL_KEYS_SPLIT",
                        "the lifecycle and this channel no longer agree on the channel keys")
            return dict(self._binding)

    def attester_source(self) -> dict[str, str]:
        with self._lock:
            one = self._entries[next(iter(self._entries))]
            return {"barrier_source_relpath": one["barrier_source_relpath"],
                    "barrier_source_sha256": one["barrier_source_sha256"]}

    def integrity(self) -> dict[str, Any]:
        with self._lock:
            return {"protocol": ADMISSION_PROTOCOL, "plan_sha256": self.plan_sha256,
                    "provenance": self.provenance, "closed": self._closed,
                    "services": [{"service_name": e["service_name"],
                                  "service_sid": e["service_sid"],
                                  "role": e["role"],
                                  "bootstrap_request_path": e["bootstrap_request_path"],
                                  "bootstrap_request_sha256": e["bootstrap_request_sha256"],
                                  "pipe_name": e["pipe_name"],
                                  "pipe_created": e["pipe_handle"] is not None,
                                  "state": e["state"],
                                  "binding_tokens": dict(e["bindings"])}
                                 for e in self._entries.values()],
                    "unknown_close_retained": len(self.unknown_close_retained),
                    "native_fence": (self._native_fence["code"]
                                     if self._native_fence else None)}

    # ----------------------------------------------------------- attestation

    def _attest(self, pid: Any, birth: Any) -> bool:
        """Return True ONLY for the kernel-proven peer of one of my pipes.

        quiescence.handoff calls this with the (pid, birth) its fence recorded
        at this owner's own start.  The accept, the kernel client-pid query and
        the retained-HANDLE birth/image proofs happen here, so the answer is a
        property of the live pipe, never of the arguments.
        """
        with self._lock:
            if self._closed:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_CHANNEL_CLOSED", "a closed channel attests nothing")
            self._require_unfenced()
            if (type(pid) is not int or not 0 < pid < 2 ** 32
                    or type(birth) is not int
                    or not consumer.FILETIME_EPOCH_100NS <= birth < 2 ** 64):
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_ATTEST_IDENTITY_UNBOUNDED",
                    "the fence identity to attest is outside the pid/FILETIME window")
            for e in self._entries.values():
                if (e["proven"] is not None and e["proven"]["pid"] == pid
                        and e["proven"]["birth_100ns"] == birth):
                    self._recheck_retained_identity(e)
                    return True
            target = None
            for e in self._entries.values():
                if e["state"] == STATE_SERVER:
                    target = e
                    break
            if target is None:
                raise self._fence_unknown(
                    "ADMISSION_ATTEST_NO_PENDING_PIPE",
                    "no undelivered server pipe is left, so this (pid,birth) cannot be "
                    "the peer of a live instance of this channel")
            try:
                self._accept(target, pid, birth)
            except OwnerAdmissionChannelError as exc:
                # Any accept failure (a refused image object, an ambiguous
                # kernel answer) makes this pipe's attempt terminal: the entry
                # is killed, never retried, and the original exception keeps
                # its code and its safe_retry=False.
                if target["state"] == STATE_SERVER:
                    self._kill(target,
                               str(getattr(exc, "code", "ADMISSION_ACCEPT_UNKNOWN")),
                               str(getattr(exc, "message", "")))
                raise
            return True

    def _accept(self, e: dict[str, Any], claimed_pid: int, claimed_birth: int) -> None:
        """Bounded overlapped connect, then the kernel names the peer."""
        C = ctypes
        fn = self._fn
        pipe = e["pipe_handle"]
        if pipe is None:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_SERVERS_UNCREATED",
                e["service_name"] + " has no server pipe to accept on")
        event = fn["CreateEventW"](None, 1, 0, None)
        event_value = int(getattr(event, "value", event) or 0)
        if event_value == 0:
            raise OwnerAdmissionChannelUnknown(
                "ADMISSION_ACCEPT_EVENT_UNKNOWN",
                "CreateEventW refused: " + str(self._last_error()))
        e["connect_event"] = event_value
        ov = _ChannelOverlapped()
        ov.h_event = event_value
        e["retained"].append(("connect_overlapped", ov))
        connected = False
        e["io_settled"] = False
        ok = fn["ConnectNamedPipe"](pipe, C.byref(ov))
        error = 0 if ok else self._last_error()
        if ok:
            # The connect completed synchronously: the OVERLAPPED never carried
            # an in-flight operation, so there is nothing to retrieve.
            e["io_settled"] = True
            connected = True
        elif error == ERROR_PIPE_CONNECTED:
            # A client connected BEFORE this call: Windows records that no
            # overlapped connect was submitted at all, so no GetOverlappedResult
            # may or must be issued for this OVERLAPPED.
            e["io_settled"] = True
            connected = True
        elif error == ERROR_IO_PENDING:
            e["io_settled"] = False
            deadline = self._clock() + CONNECT_LIMIT_S
            resolved = False
            while True:
                answer = fn["WaitForSingleObject"](event_value, POLL_MS)
                if answer == WAIT_OBJECT_0:
                    done, aborted = self._ov_resolve(e, ov)
                    if done and not aborted:
                        resolved = True
                        break
                    if aborted:
                        e["state"] = STATE_NO_CLIENT
                        raise OwnerAdmissionChannelRefused(
                            "ADMISSION_ACCEPT_NO_CLIENT",
                            e["service_name"] + "'s pending connect was answered as "
                            "aborted; the channel refuses this service without retry")
                elif answer == WAIT_FAILED:
                    self._kill(e, "ADMISSION_ACCEPT_WAIT_UNKNOWN",
                               "waiting the connect completion failed: "
                               + str(self._last_error()))
                    raise OwnerAdmissionChannelUnknown("ADMISSION_ACCEPT_WAIT_UNKNOWN",
                                                       "connect wait refused")
                if self._clock() >= deadline:
                    break
            if not resolved:
                if not fn["CancelIoEx"](pipe, C.byref(ov)):
                    self._kill(e, "ADMISSION_ACCEPT_CANCEL_UNKNOWN",
                               "the bounded connect could not be cancelled: "
                               + str(self._last_error()))
                    raise OwnerAdmissionChannelUnknown("ADMISSION_ACCEPT_CANCEL_UNKNOWN",
                                                       "cancel refused")
                if fn["WaitForSingleObject"](event_value, CANCEL_CONFIRM_MS) != WAIT_OBJECT_0:
                    self._kill(e, "ADMISSION_ACCEPT_UNRESOLVED_UNKNOWN",
                               "the cancelled connect did not signal within the confirmation bound")
                    raise OwnerAdmissionChannelUnknown("ADMISSION_ACCEPT_UNRESOLVED_UNKNOWN",
                                                       "cancel completion unresolved")
                done, aborted = self._ov_resolve(e, ov)
                if done and not aborted:
                    resolved = True  # the connect raced the cancellation
                elif aborted:
                    e["state"] = STATE_NO_CLIENT
                    raise OwnerAdmissionChannelRefused(
                        "ADMISSION_ACCEPT_NO_CLIENT",
                        e["service_name"] + " never connected to its pinned admission "
                        "pipe inside " + str(CONNECT_LIMIT_S) + "s; the accept was "
                        "cancelled and the channel refuses this service")
                else:
                    self._kill(e, "ADMISSION_ACCEPT_UNRESOLVED_UNKNOWN",
                               "the cancelled connect never returned a settled answer; "
                               "the OVERLAPPED and its event are retained, never re-used")
                    raise OwnerAdmissionChannelUnknown("ADMISSION_ACCEPT_UNRESOLVED_UNKNOWN",
                                                       "connect unresolved")
            connected = True
        else:
            e["io_settled"] = True
            self._kill(e, "ADMISSION_ACCEPT_UNKNOWN",
                       "ConnectNamedPipe answered winerror " + str(error))
            raise OwnerAdmissionChannelUnknown("ADMISSION_ACCEPT_UNKNOWN",
                                               "connect refused: " + str(error))
        # Windows defines no second-call "consumed" probe on GetOverlappedResult
        # and none is performed: an immediate success or ERROR_PIPE_CONNECTED
        # submitted no operation, and a pending connect was already retrieved
        # exactly once by _ov_resolve.  Any further confirmation would invent
        # kernel behavior and could reuse an OVERLAPPED Windows may still own.
        self._close_connect_event(e)
        value = C.c_uint32(0)
        if not fn["GetNamedPipeClientProcessId"](pipe, C.byref(value)):
            self._kill(e, "ADMISSION_PEER_PID_UNKNOWN",
                       "GetNamedPipeClientProcessId refused on a connected instance: "
                       + str(self._last_error()))
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_PID_UNKNOWN",
                                               "kernel client pid unknown")
        client_pid = int(value.value)
        if not 0 < client_pid < 2 ** 32:
            self._kill(e, "ADMISSION_PEER_PID_UNKNOWN", "the kernel client pid is unusable")
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_PID_UNKNOWN", "unusable pid")
        handle = fn["OpenProcess"](PROCESS_QUERY_LIMITED_INFORMATION, 0, client_pid)
        handle_value = int(getattr(handle, "value", handle) or 0)
        if handle_value in (0, 0xFFFFFFFFFFFFFFFF):
            self._kill(e, "ADMISSION_PEER_PROCESS_UNKNOWN",
                       "OpenProcess for the pipe peer refused: " + str(self._last_error()))
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_PROCESS_UNKNOWN",
                                               "peer process unopenable")
        e["client_process_handle"] = handle_value
        birth = self._birth_on(e["client_process_handle"])
        # The kernel-named pid and the full-100ns birth read on the FRESH
        # retained HANDLE are compared to what this owner's fence recorded
        # BEFORE any image or token probe: a peer that is not exactly that
        # process is never opened further.
        if client_pid != claimed_pid or birth != claimed_birth:
            self._kill(e, "ADMISSION_ATTEST_PEER_MISMATCH",
                       e["service_name"] + "'s pipe peer is kernel-proven "
                       "as pid " + str(client_pid) + " created at "
                       + str(birth) + ", but the fence recorded "
                       + str(claimed_pid) + "/" + str(claimed_birth)
                       + "; the channel is killed rather than retargeted")
            raise OwnerAdmissionChannelUnknown("ADMISSION_ATTEST_PEER_MISMATCH",
                                               "peer identity disagrees")
        image = self._image_on(e["client_process_handle"])
        image_proof = self._pin_image_file(e, image)
        token_proof = self._prove_token_identity(e, client_pid)
        e["state"] = STATE_PEER_PROVEN
        e["proven"] = {"pid": client_pid, "birth_100ns": birth, "image_path": image,
                       "image_sha256": image_proof["sha256"],
                       "image_size": image_proof["size"],
                       "image_sd_owner": image_proof["owner"],
                       "image_sd_group": image_proof["group"],
                       "image_sd_sha256": image_proof["sd_sha256"],
                       "image_handle_retained": True,
                       "handle_retained": True,
                       "role": e["role"],
                       "session_id": token_proof["session_id"],
                       "token_user": token_proof["token_user"],
                       "service_sid": e["service_sid"],
                       "service_sid_enabled": True,
                       "restricted_sids": list(token_proof["restricted_sids"])}

    def _ov_resolve(self, e: dict[str, Any],
                    ov: _ChannelOverlapped) -> tuple[bool, bool]:
        """Read a signalled completion without any further blocking wait."""
        C = ctypes
        used = C.c_uint32(0)
        if self._fn["GetOverlappedResult"](e["pipe_handle"], C.byref(ov), C.byref(used), 0):
            e["io_settled"] = True
            return (True, False)
        error = self._last_error()
        if error == ERROR_OPERATION_ABORTED:
            e["io_settled"] = True
            return (False, True)
        # An unresolved answer leaves the operation possibly live: the pipe,
        # OVERLAPPED and event stay retained and close() will not close the
        # pipe under it.
        e["io_settled"] = False
        return (False, False)

    def _birth_on(self, handle_value: int) -> int:
        C = ctypes
        times = [(C.c_uint32 * 2)() for _ in range(4)]
        if not self._fn["GetProcessTimes"](handle_value, *(C.byref(item) for item in times)):
            raise self._unknown("GetProcessTimes on the retained peer HANDLE refused: "
                                + str(self._last_error()))
        birth = int.from_bytes(bytes(times[0]), "little")
        if birth < consumer.FILETIME_EPOCH_100NS:
            raise self._unknown("the peer creation time is unbounded")
        return birth

    def _image_on(self, handle_value: int) -> str:
        C = ctypes
        buffer = C.create_unicode_buffer(32768)
        length = C.c_uint32(len(buffer))
        if not self._fn["QueryFullProcessImageNameW"](handle_value, 0, buffer, C.byref(length)):
            raise self._unknown("QueryFullProcessImageNameW on the retained peer HANDLE "
                                "refused: " + str(self._last_error()))
        image = str(buffer.value or "")[:int(length.value)]
        if not image:
            raise self._unknown("the peer image path is empty")
        return image

    def _pin_image_file(self, e: dict[str, Any], image_path: str) -> dict[str, Any]:
        """Pin the kernel-named peer image against THIS service's factory pin.

        The original owner supplies image_path / image_sha256 /
        image_sd_sha256 per service (and per explicit role) independently of
        this channel; nothing here is derived from the peer's own claims.  The
        normcased kernel path must equal the pinned path, the live serialized
        descriptor read back on the opened HANDLE must hash to the pinned
        descriptor digest, and the bytes must hash to the pinned content
        digest. On success the image HANDLE is retained with READ sharing only,
        so a new write or delete open cannot replace it under the proof.
        A definite refusal closes the HANDLE exactly once; an ambiguous answer
        leaves it in e["image_handle"] for close() to own.
        """
        C = ctypes
        fn = self._fn
        if not ntpath.isabs(image_path) or not ntpath.dirname(image_path):
            raise self._unknown("the peer image path is not an absolute Windows path: "
                                + repr(image_path))
        if ntpath.normcase(image_path) != e["pin"]["image_path_norm"]:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_PEER_IMAGE_PATH_DRIFT",
                e["service_name"] + "'s kernel-named image " + repr(image_path)
                + " is not the factory-pinned " + e["pin"]["image_path"]
                + " for role " + e["role"])
        handle = fn["CreateFileW"](C.create_unicode_buffer(image_path), IMAGE_FILE_ACCESS,
                                   FILE_SHARE_READ, None, OPEN_EXISTING,
                                   FILE_ATTRIBUTE_NORMAL, None)
        value = int(getattr(handle, "value", handle) or 0)
        if value in (0, 0xFFFFFFFFFFFFFFFF):
            raise self._unknown("CreateFileW on the peer image refused: "
                                + str(self._last_error()))
        e["image_handle"] = value
        try:
            raw_sd = self._readback_sd(value, "peer image")
            decoded = b.decode_sd(raw_sd)
            if decoded["owner"] != b.SY or decoded["group"] != b.BA or not decoded["aces"]:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_PEER_IMAGE_SD_REFUSED",
                    "the kernel-named peer image is not a TCB-owned (SY/BA) install-tree "
                    "object, so the peer is not running the pinned install's interpreter")
            from ._windows_t037_native import canonical_security_descriptor_sha256
            if canonical_security_descriptor_sha256(raw_sd) != e["pin"]["image_sd_sha256"]:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_PEER_IMAGE_SD_DIGEST_DRIFT",
                    e["service_name"] + "'s peer image security descriptor does not hash to "
                    "the factory-pinned descriptor digest for role " + e["role"])
            digest = hashlib.sha256()
            buffer = C.create_string_buffer(IO_CHUNK_BYTES)
            used = C.c_uint32(0)
            total = 0
            while True:
                if not fn["ReadFile"](value, buffer, IO_CHUNK_BYTES, C.byref(used), None):
                    raise self._unknown("ReadFile on the peer image refused: "
                                        + str(self._last_error()))
                count = int(used.value)
                if count == 0:
                    break
                total += count
                if total > IMAGE_HASH_LIMIT_BYTES:
                    raise OwnerAdmissionChannelRefused(
                        "ADMISSION_PEER_IMAGE_TOO_LARGE",
                        "the peer image exceeds the bounded hash window")
                digest.update(bytes(buffer.raw[:count]))
            if digest.hexdigest() != e["pin"]["image_sha256"]:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_PEER_IMAGE_DIGEST_DRIFT",
                    e["service_name"] + "'s peer image bytes do not hash to the "
                    "factory-pinned content digest for role " + e["role"])
        except OwnerAdmissionChannelRefused:
            # A definite answer about a known object: close exactly once and
            # leave nothing retained.
            e["image_handle"] = None
            self._close_handle_value(value, "peer image file")
            raise
        # An OwnerAdmissionChannelUnknown from here leaves the HANDLE retained
        # in e["image_handle"]; close() owns it and never re-reads it.
        return {"sha256": digest.hexdigest(), "sd_sha256": canonical_security_descriptor_sha256(raw_sd),
                "size": total, "owner": decoded["owner"], "group": decoded["group"]}

    def _token_rows(self, token_value: int, info_class: int,
                    single: bool = False) -> list[tuple[str, int]]:
        """One bounded two-call GetTokenInformation read, decoded from memory.

        TOKEN_USER's struct starts directly with its SID_AND_ATTRIBUTES;
        TOKEN_GROUPS and TOKEN_RESTRICTED_SIDS start with a DWORD count and
        pointer-aligned rows.  SIDs are read from the pointers the kernel
        wrote and parsed by the bootstrap's own bounded SID decoder.
        """
        C = ctypes
        fn = self._fn
        needed = C.c_uint32(0)
        if fn["GetTokenInformation"](token_value, info_class, None, 0, C.byref(needed)):
            raise self._unknown("GetTokenInformation answered class " + str(info_class)
                                + " without a buffer")
        wanted = int(needed.value)
        if (self._last_error() != ERROR_INSUFFICIENT_BUFFER
                or not 0 < wanted <= TOKEN_BLOB_LIMIT_BYTES):
            raise self._unknown("GetTokenInformation class " + str(info_class)
                                + " sizing refused: " + str(self._last_error()))
        buffer = C.create_string_buffer(wanted)
        if not fn["GetTokenInformation"](token_value, info_class, buffer, wanted,
                                         C.byref(needed)):
            raise self._unknown("GetTokenInformation class " + str(info_class) + " refused: "
                                + str(self._last_error()))
        used = int(needed.value)
        if not 0 < used <= wanted:
            raise self._unknown("GetTokenInformation returned an invalid completed length")
        raw = bytes(buffer.raw[:used])
        row_size = C.sizeof(_ChannelSidAndAttributes)
        pointer_size = C.sizeof(C.c_void_p)
        if single:
            count, array_offset = 1, 0
        else:
            if len(raw) < 4:
                raise self._unknown("token class " + str(info_class) + " lacks a count")
            count = int.from_bytes(raw[:4], "little")
            if count > SID_ARRAY_LIMIT:
                raise self._unknown("token class " + str(info_class)
                                    + " reports an unbounded SID count")
            alignment = C.alignment(_ChannelSidAndAttributes)
            array_offset = (4 + alignment - 1) & ~(alignment - 1)
        if len(raw) < array_offset + row_size * count:
            raise self._unknown("token class " + str(info_class) + " blob is short of its rows")
        rows = []
        for index in range(count):
            offset = array_offset + row_size * index
            sid_pointer = int.from_bytes(raw[offset:offset + pointer_size], "little")
            attributes = int.from_bytes(raw[offset + pointer_size:offset + pointer_size + 4],
                                        "little")
            relative = sid_pointer - C.addressof(buffer)
            if relative < 0 or relative + 8 > len(raw):
                raise self._unknown("token SID pointer falls outside the returned buffer")
            subauthorities = raw[relative + 1]
            sid_size = 8 + 4 * subauthorities
            if subauthorities > 15 or relative + sid_size > len(raw):
                raise self._unknown("token SID extends outside the returned buffer")
            try:
                sid, _end = b._sid(raw[relative:relative + sid_size])
            except Exception:
                raise self._unknown("the token SID in class " + str(info_class)
                                    + " does not decode as a bounded SID") from None
            rows.append((sid, attributes))
        return rows

    def _prove_token_identity(self, e: dict[str, Any], client_pid: int) -> dict[str, Any]:
        """Session0 + LocalSystem + the pinned service SID on the peer's token.

        ProcessIdToSessionId names the session for the kernel-named pid; the
        token must be LocalSystem's, must carry THIS service's pinned SID with
        SE_GROUP_ENABLED and not SE_GROUP_USE_FOR_DENY_ONLY. The primary must
        carry its service SID and S-1-5-33 in the restricted list; the companion
        must have no restricted SIDs. The token HANDLE is closed once on any
        definite answer and retained for close() after an ambiguous one.
        """
        C = ctypes
        fn = self._fn
        session = C.c_uint32(0)
        if not fn["ProcessIdToSessionId"](client_pid, C.byref(session)):
            raise self._unknown("ProcessIdToSessionId for the pipe peer refused: "
                                + str(self._last_error()))
        session_id = int(session.value)
        if session_id != 0:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_PEER_SESSION_REFUSED",
                "the pipe peer runs in session " + str(session_id) + ", not session 0, so it "
                "is not one of this install's SCM-started services")
        token = C.c_void_p(0)
        if not fn["OpenProcessToken"](e["client_process_handle"], TOKEN_QUERY, C.byref(token)):
            raise self._unknown("OpenProcessToken on the retained peer HANDLE refused: "
                                + str(self._last_error()))
        token_value = int(token.value or 0)
        if not token_value:
            raise self._unknown("OpenProcessToken wrote a null token HANDLE")
        e["token_handle"] = token_value
        try:
            users = self._token_rows(token_value, TOKEN_USER, single=True)
            groups = self._token_rows(token_value, TOKEN_GROUPS)
            restricted = self._token_rows(token_value, TOKEN_RESTRICTED_SIDS)
        except OwnerAdmissionChannelRefused:
            e["token_handle"] = None
            self._close_handle_value(token_value, "peer process token")
            raise
        e["token_handle"] = None
        self._close_handle_value(token_value, "peer process token")
        token_user = users[0][0]
        if token_user != LOCAL_SYSTEM_SID:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_PEER_TOKEN_USER_REFUSED",
                "the pipe peer token user is " + token_user + ", not LocalSystem (" +
                LOCAL_SYSTEM_SID + ")")
        service_rows = [attributes for sid, attributes in groups if sid == e["service_sid"]]
        if (len(service_rows) != 1 or not service_rows[0] & SE_GROUP_ENABLED
                or service_rows[0] & SE_GROUP_USE_FOR_DENY_ONLY):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_PEER_SERVICE_SID_REFUSED",
                e["service_name"] + "'s pinned service SID " + e["service_sid"]
                + " is not exactly one enabled, non-deny-only group of the peer token")
        sids = {sid for sid, _attributes in restricted}
        if ((e["role"] == ROLE_PRIMARY
             and (WRITE_RESTRICTED_SID not in sids or e["service_sid"] not in sids))
                or (e["role"] == ROLE_COMPANION and restricted)):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_PEER_RESTRICTED_TOKEN_REFUSED",
                "the primary must carry its write-restricted service SID and the companion "
                "must have an unrestricted LocalSystem token")
        return {"session_id": session_id, "token_user": token_user,
                "restricted_sids": [sid for sid, _attributes in restricted]}

    # --------------------------------------------------------------- delivery

    def _deliver(self, published: Any, bindings: Any, pid: Any, birth: Any) -> dict[str, Any]:
        """Send exactly ONE frame to the proven peer and consume exactly one ACK.

        Handles have already been injected into the peer process by the backend
        DuplicateHandle step, so any failure after this point is UNKNOWN with
        safe_retry=False by construction: the handles cannot be recalled and a
        second attempt could double-admit.
        """
        with self._lock:
            if self._closed:
                raise OwnerAdmissionChannelUnknown(
                    "ADMISSION_CHANNEL_CLOSED_DURING_HANDOFF",
                    "the channel closed while a handoff was in progress; the injected "
                    "handles cannot be recalled")
            self._require_unfenced()
            matches = [e for e in self._entries.values()
                       if e["proven"] is not None and e["proven"]["pid"] == pid
                       and e["proven"]["birth_100ns"] == birth]
            if len(matches) != 1:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_DELIVERY_PEER_UNPROVEN",
                    "exactly one pipe of this channel must have a kernel-proven peer with "
                    "this (pid,birth) before any frame is sent; "
                    + str(len(matches)) + " do")
            e = matches[0]
            if e["state"] == STATE_DELIVERED:
                raise OwnerAdmissionChannelUnknown(
                    "ADMISSION_DELIVERY_REPLAY_UNKNOWN",
                    e["service_name"] + " already received its one admission frame; a replay "
                    "would re-admit a service this owner has already fenced")
            if e["state"] != STATE_PEER_PROVEN:
                raise OwnerAdmissionChannelRefused(
                    "ADMISSION_DELIVERY_STATE_REFUSED",
                    e["service_name"] + "'s channel is " + e["state"])
            self._recheck_retained_identity(e)
            if (not isinstance(bindings, Mapping) or set(bindings) != set(GATE_ROLES)
                    or any(bindings[role] != e["bindings"][role] for role in GATE_ROLES)):
                self._kill(e, "ADMISSION_DELIVERY_BINDING_DRIFT",
                           e["service_name"] + "'s gate bindings disagree with this "
                           "channel's derivation of the pinned plan digest "
                           + e["plan_sha256"] + " for this service")
                raise OwnerAdmissionChannelUnknown("ADMISSION_DELIVERY_BINDING_DRIFT",
                                                   "binding drift")
            if (not isinstance(published, Mapping) or set(published) != set(GATE_ROLES)
                    or any(type(published[role]) is not int
                           or not 0 < published[role] <= 0xFFFFFFFFFFFFFFFF
                           for role in GATE_ROLES)
                    or len({int(published[role]) for role in GATE_ROLES}) != 4):
                self._kill(e, "ADMISSION_DELIVERY_HANDLES_REFUSED",
                           e["service_name"] + "'s published handles are not four distinct "
                           "bounded role values, so the frame cannot describe the fence")
                raise OwnerAdmissionChannelUnknown("ADMISSION_DELIVERY_HANDLES_REFUSED",
                                                   "handle set refused")
            frame = self._build_frame(e, published)
            self._write_frame(e, frame)
            ack = self._read_ack(e)
            e["state"] = STATE_DELIVERED
            e["delivered"] = {"plan_sha256": e["plan_sha256"],
                              "handles": {role: int(published[role]) for role in GATE_ROLES},
                              "ack": ack, "peer": dict(e["proven"])}
            return {"delivered": True, "service_name": e["service_name"],
                    "plan_sha256": e["plan_sha256"], "ack": ack}

    def _build_frame(self, e: dict[str, Any], published: Mapping[str, Any]) -> bytes:
        C = ctypes
        fn = self._fn
        owner_pid = int(fn["GetCurrentProcessId"]())
        if not 0 < owner_pid < 2 ** 32 or owner_pid == e["proven"]["pid"]:
            raise self._unknown("this owner's own pid is unusable or equals the peer's")
        times = [(C.c_uint32 * 2)() for _ in range(4)]
        if not fn["GetProcessTimes"](C.c_void_p(-1), *(C.byref(item) for item in times)):
            raise self._unknown("GetProcessTimes on this owner refused: "
                                + str(self._last_error()))
        owner_birth = int.from_bytes(bytes(times[0]), "little")
        if owner_birth < consumer.FILETIME_EPOCH_100NS:
            raise self._unknown("this owner's creation time is unbounded")
        buffer = C.create_unicode_buffer(32768)
        length = C.c_uint32(len(buffer))
        if not fn["QueryFullProcessImageNameW"](C.c_void_p(-1), 0, buffer, C.byref(length)):
            raise self._unknown("QueryFullProcessImageNameW on this owner refused: "
                                + str(self._last_error()))
        owner_image = str(buffer.value or "")[:int(length.value)]
        if not ntpath.isabs(owner_image) or not ntpath.dirname(owner_image):
            raise self._unknown("this owner's kernel image path is not absolute")
        frame = {"protocol": ADMISSION_PROTOCOL, "barrier_flag": e["barrier_flag"],
                 "barrier_source_relpath": e["barrier_source_relpath"],
                 "barrier_source_sha256": e["barrier_source_sha256"],
                 "plan_sha256": e["plan_sha256"], "service_name": e["service_name"],
                 "service_sid": e["service_sid"], "owner_pid": owner_pid,
                 "owner_birth_100ns": owner_birth, "owner_image_path": owner_image,
                 "own_pid": e["proven"]["pid"], "own_birth_100ns": e["proven"]["birth_100ns"],
                 "bindings": dict(e["bindings"]),
                 "handles": {role: int(published[role]) for role in GATE_ROLES}}
        if e["bootstrap_request_path"] is not None:
            frame["bootstrap_request_path"] = e["bootstrap_request_path"]
            frame["bootstrap_request_sha256"] = e["bootstrap_request_sha256"]
        if not (set(consumer.FRAME_KEYS) <= set(frame)
                <= set(consumer.FRAME_KEYS) | set(consumer.FRAME_REQUEST_KEYS)):
            raise self._unknown("the constructed frame does not carry the pinned key set")
        payload = json.dumps(frame, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if not 0 < len(payload) <= FRAME_LIMIT_BYTES:
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_FRAME_UNBOUNDED",
                "the admission frame is empty or exceeds " + str(FRAME_LIMIT_BYTES) + " bytes")
        e["frame_bytes"] = payload
        return payload

    def _write_frame(self, e: dict[str, Any], payload: bytes) -> None:
        C = ctypes
        fn = self._fn
        pipe = e["pipe_handle"]
        storage = C.create_string_buffer(payload, len(payload))
        used = C.c_uint32(0)
        event = fn["CreateEventW"](None, 1, 0, None)
        event_value = int(getattr(event, "value", event) or 0)
        if event_value == 0:
            raise self._unknown("CreateEventW for the frame write refused: "
                                + str(self._last_error()))
        ov = _ChannelOverlapped()
        ov.h_event = event_value
        e["io_event"] = event_value
        e["retained"].append(("frame_overlapped", (storage, ov)))
        e["io_settled"] = False
        ok = fn["WriteFile"](pipe, storage, len(payload), C.byref(used), C.byref(ov))
        if ok:
            e["io_settled"] = True
        if not ok:
            error = self._last_error()
            if error != ERROR_IO_PENDING:
                e["io_settled"] = True
                self._kill(e, "ADMISSION_FRAME_WRITE_FAILED",
                           "WriteFile on the admission pipe refused winerror " + str(error)
                           + "; in message mode the whole message either transfers or none "
                           "does, but the handles are already in the peer, so this stays UNKNOWN")
                raise OwnerAdmissionChannelUnknown("ADMISSION_FRAME_WRITE_FAILED",
                                                   "frame write refused")
            if not self._bounded_completion(e, ov, used):
                self._kill(e, "ADMISSION_FRAME_WRITE_UNKNOWN",
                           "the overlapped frame write ended without a settled answer")
                raise OwnerAdmissionChannelUnknown("ADMISSION_FRAME_WRITE_UNKNOWN",
                                                   "frame write unresolved")
        if int(used.value) != len(payload):
            self._kill(e, "ADMISSION_FRAME_PARTIAL_UNKNOWN",
                       "WriteFile confirmed " + str(int(used.value)) + " of "
                       + str(len(payload)) + " frame bytes")
            raise OwnerAdmissionChannelUnknown("ADMISSION_FRAME_PARTIAL_UNKNOWN",
                                               "partial frame write")
        e["io_event"] = None
        self._close_handle_value(event_value, "frame write event")

    def _read_ack(self, e: dict[str, Any]) -> dict[str, Any]:
        C = ctypes
        fn = self._fn
        pipe = e["pipe_handle"]
        buffer = C.create_string_buffer(FRAME_LIMIT_BYTES + 1)
        used = C.c_uint32(0)
        event = fn["CreateEventW"](None, 1, 0, None)
        event_value = int(getattr(event, "value", event) or 0)
        if event_value == 0:
            raise self._unknown("CreateEventW for the ACK read refused: "
                                + str(self._last_error()))
        ov = _ChannelOverlapped()
        ov.h_event = event_value
        e["io_event"] = event_value
        e["retained"].append(("ack_overlapped", (buffer, ov)))
        e["io_settled"] = False
        ok = fn["ReadFile"](pipe, buffer, FRAME_LIMIT_BYTES + 1, C.byref(used), C.byref(ov))
        if ok:
            e["io_settled"] = True
        if not ok:
            error = self._last_error()
            if error == ERROR_MORE_DATA:
                e["io_settled"] = True
                self._kill(e, "ADMISSION_ACK_OVERLONG_UNKNOWN",
                           "the ACK message exceeded the frame cap and was truncated by the "
                           "pipe; the channel cannot resynchronize, so it stays UNKNOWN")
                raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_OVERLONG_UNKNOWN",
                                                   "overlong ACK")
            if error != ERROR_IO_PENDING:
                e["io_settled"] = True
                self._kill(e, "ADMISSION_ACK_UNOBSERVED_UNKNOWN",
                           "ReadFile on the admission pipe refused winerror " + str(error)
                           + " while awaiting the consumer ACK; the frame was already sent")
                raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_UNOBSERVED_UNKNOWN",
                                                   "ACK unobserved")
            if not self._bounded_completion(e, ov, used):
                self._kill(e, "ADMISSION_ACK_UNKNOWN",
                           "the overlapped ACK read ended without a settled answer")
                raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_UNKNOWN", "ACK read unresolved")
        count = int(used.value)
        e["io_event"] = None
        self._close_handle_value(event_value, "ACK read event")
        if not 0 < count <= FRAME_LIMIT_BYTES:
            self._kill(e, "ADMISSION_ACK_EMPTY_UNKNOWN", "the ACK message was empty")
            raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_EMPTY_UNKNOWN", "empty ACK")
        try:
            ack = json.loads(bytes(buffer[:count]).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._kill(e, "ADMISSION_ACK_MALFORMED_UNKNOWN",
                       "the ACK is not one UTF-8 JSON object")
            raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_MALFORMED_UNKNOWN",
                                               "malformed ACK")
        if (not isinstance(ack, dict) or set(ack) != set(FRAME_ACK_KEYS)
                or ack["protocol"] != ADMISSION_PROTOCOL
                or ack["ack"] != FRAME_ACK_VALUE
                or ack["plan_sha256"] != e["plan_sha256"]
                or ack["consumer_source_relpath"] != e["barrier_source_relpath"]):
            self._kill(e, "ADMISSION_ACK_DRIFT_UNKNOWN",
                       "the consumer ACK does not name this protocol, this plan digest and "
                       "the pinned consumer source, so the receiving side is not the pinned "
                       "consumer of this install")
            raise OwnerAdmissionChannelUnknown("ADMISSION_ACK_DRIFT_UNKNOWN", "ACK drift")
        return dict(ack)

    def _bounded_completion(self, e: dict[str, Any], ov: _ChannelOverlapped,
                            used_ref: Any) -> bool:
        """Wait the bounded window and settle the op, writing the byte count
        into the CALLER's used reference (the same one the immediate path
        fills), so the caller's confirmation is the kernel's own answer.

        On expiry one CancelIoEx targets THIS OVERLAPPED. A bounded event wait
        and nonblocking GetOverlappedResult classify completion. A transfer
        racing cancellation still answers UNKNOWN and is never replayed.
        """
        C = ctypes
        fn = self._fn
        pipe = e["pipe_handle"]
        deadline = self._clock() + IO_LIMIT_S
        event = ov.h_event
        e["io_settled"] = False
        while True:
            answer = fn["WaitForSingleObject"](event, POLL_MS)
            if answer == WAIT_OBJECT_0:
                if fn["GetOverlappedResult"](pipe, C.byref(ov), used_ref, 0):
                    e["io_settled"] = True
                    return True
                if self._last_error() in (ERROR_OPERATION_ABORTED, ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                    e["io_settled"] = True
                return False
            if answer == WAIT_FAILED:
                e["io_settled"] = False
                return False
            if self._clock() >= deadline:
                if not fn["CancelIoEx"](pipe, C.byref(ov)):
                    e["io_settled"] = False
                    return False
                if fn["WaitForSingleObject"](event, CANCEL_CONFIRM_MS) == WAIT_OBJECT_0:
                    if fn["GetOverlappedResult"](pipe, C.byref(ov), used_ref, 0):
                        e["io_settled"] = True
                    elif self._last_error() in (ERROR_OPERATION_ABORTED, ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                        e["io_settled"] = True
                return False

    # ---------------------------------------------------------------- lifecycle

    def close(self) -> dict[str, Any]:
        """Known-close every HANDLE this channel created. Never retried.

        Main calls this after both fences retire (or after a refused start).
        A refused CloseHandle retains the value, records it, and this module
        never hands that value to CloseHandle again.
        """
        with self._lock:
            if self._closed:
                if self._close_error is not None:
                    raise self._close_error
                return dict(self._close_result or {})
            self._closed = True
            before = len(self.unknown_close_retained)
            try:
                for e in self._entries.values():
                    self._close_entry(e)
                if self.unknown_close_retained:
                    raise self._fence_unknown("ADMISSION_CHANNEL_CLOSE_UNKNOWN",
                                              "an original handle or allocation remains unproven")
            except OwnerAdmissionChannelUnknown as exc:
                self._close_error = exc
                _UNKNOWN_CHANNEL_OWNERS.append(self)
                raise
            self._close_result = {"closed": True,
                                  "unknown_close_retained": len(self.unknown_close_retained) - before,
                                  "services": {name: e["state"] for name, e in self._entries.items()}}
            return dict(self._close_result)

    def _close_entry(self, e: dict[str, Any]) -> None:
        if not e["io_settled"]:
            # A live kernel operation may still reference its pipe, event and
            # buffer. Retain this entire channel owner rather than freeing any.
            self.unknown_close_retained.append(
                {"label": e["service_name"] + " unsettled I/O",
                 "handle_value": e["pipe_handle"], "released": "RETAINED_UNSETTLED_IO",
                 "retried": False})
            raise self._fence_unknown("ADMISSION_CHANNEL_CLOSE_UNKNOWN",
                                      "the outstanding operation and all of its handles remain retained")
        for key, label in (("connect_event", "connect event"), ("io_event", "I/O event"),
                           ("token_handle", "peer token"), ("client_process_handle", "peer process"),
                           ("image_handle", "peer image"), ("pipe_handle", "pipe")):
            value, e[key] = e[key], None
            if value is not None:
                self._close_handle_value(value, e["service_name"] + " " + label)
        if e["state"] not in (STATE_FAILED, STATE_NO_CLIENT):
            e["state"] = STATE_CLOSED

    def _close_handle_value(self, value: int, label: str) -> None:
        if value in (0, 0xFFFFFFFFFFFFFFFF):
            return
        try:
            closed = self._fn["CloseHandle"](value)
        except BaseException as exc:
            self.unknown_close_retained.append(
                {"label": label, "handle_value": value, "released": "UNKNOWN", "retried": False})
            raise self._fence_unknown("ADMISSION_CHANNEL_CLOSE_UNKNOWN", label + " close is unproven") from exc
        if not closed:
            self.unknown_close_retained.append(
                {"label": label, "handle_value": value, "winerror": self._last_error(),
                 "released": "UNKNOWN", "retried": False})
            raise self._fence_unknown("ADMISSION_CHANNEL_CLOSE_UNKNOWN", label + " close is unproven")

    def _close_connect_event(self, e: dict[str, Any]) -> None:
        value = e["connect_event"]
        e["connect_event"] = None
        self._close_handle_value(value, e["service_name"] + " connect event")

    def _retain_allocation(self, value: int, label: str) -> None:
        # A native call that wrote an out-pointer without a clean answer left
        # an allocation of unknown state: it is retained forever, never handed
        # to LocalFree, and never re-read.
        self.unknown_close_retained.append(
            {"label": label, "handle_value": value, "released": "RETAINED_UNKNOWN",
             "retried": False})

    def _local_free_checked(self, value: int, label: str) -> None:
        if value == 0:
            return
        try:
            answer = self._fn["LocalFree"](value)
        except BaseException as exc:
            self.unknown_close_retained.append(
                {"label": label, "handle_value": value, "released": "UNKNOWN", "retried": False})
            raise self._fence_unknown("ADMISSION_CHANNEL_LOCALFREE_UNKNOWN",
                                      label + " release is unproven") from exc
        # LocalFree returns NULL (None through ctypes) on success; a non-null
        # return keeps the allocation pinned and this module never retries it.
        if not answer:
            return
        self.unknown_close_retained.append(
            {"label": label, "handle_value": value, "winerror": self._last_error(),
             "released": "UNKNOWN", "retried": False})
        raise self._fence_unknown("ADMISSION_CHANNEL_LOCALFREE_UNKNOWN", label + " release is unproven")

    # ---------------------------------------------------------------- helpers

    def _require_unfenced(self) -> None:
        if self._native_fence is not None:
            raise OwnerAdmissionChannelUnknown(
                self._native_fence["code"],
                "this channel already answered an ambiguous native outcome; every "
                "handle, buffer and OVERLAPPED stays retained and nothing here is retried",
                safe_retry=False)

    def _fence(self, code: str, message: str) -> None:
        if self._native_fence is None:
            self._native_fence = {"code": code, "message": message}
            _UNKNOWN_CHANNEL_OWNERS.append(self)

    def _fence_unknown(self, code: str, message: str) -> OwnerAdmissionChannelUnknown:
        self._fence(code, message)
        return OwnerAdmissionChannelUnknown(code, message, safe_retry=False)

    def _recheck_retained_identity(self, e: dict[str, Any]) -> None:
        """Re-prove birth, pinned image path and pinned descriptor digest.

        Every read happens on the RETAINED HANDLEs (the peer process handle
        from OpenProcess and the image handle opened by path ONCE during
        attestation and never re-opened), so a rename, re-open or recycled pid
        cannot pass a later use: drift kills the channel instead.
        """
        if e["client_process_handle"] is None:
            self._kill(e, "ADMISSION_PEER_HANDLE_LOST",
                       e["service_name"] + "'s peer process HANDLE was lost, so its exact "
                       "birth can no longer be re-read on the original HANDLE")
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_HANDLE_LOST", "handle lost")
        birth = self._birth_on(e["client_process_handle"])
        if birth != e["proven"]["birth_100ns"]:
            self._kill(e, "ADMISSION_PEER_BIRTH_DRIFT",
                       "the retained peer HANDLE reports birth " + str(birth)
                       + ", not the recorded " + str(e["proven"]["birth_100ns"]))
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_BIRTH_DRIFT", "birth drift")
        image = self._image_on(e["client_process_handle"])
        if (ntpath.normcase(image) != e["pin"]["image_path_norm"]
                or image != e["proven"]["image_path"]):
            self._kill(e, "ADMISSION_PEER_IMAGE_DRIFT",
                       "the retained peer HANDLE now reports image " + repr(image)
                       + ", not the pinned/proven " + repr(e["proven"]["image_path"])
                       + " for role " + e["role"])
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_IMAGE_DRIFT",
                                               "image path drift")
        if e["image_handle"] is None:
            self._kill(e, "ADMISSION_IMAGE_HANDLE_LOST",
                       e["service_name"] + "'s pinned image HANDLE was lost, so the exact "
                       "descriptor can no longer be re-read on the original HANDLE")
            raise OwnerAdmissionChannelUnknown("ADMISSION_IMAGE_HANDLE_LOST",
                                               "image handle lost")
        raw_sd = self._readback_sd(e["image_handle"], e["service_name"] + " retained image")
        from ._windows_t037_native import canonical_security_descriptor_sha256
        if canonical_security_descriptor_sha256(raw_sd) != e["pin"]["image_sd_sha256"]:
            self._kill(e, "ADMISSION_PEER_IMAGE_SD_DRIFT",
                       "the retained image HANDLE now reports a security descriptor that "
                       "does not hash to the factory-pinned descriptor digest")
            raise OwnerAdmissionChannelUnknown("ADMISSION_PEER_IMAGE_SD_DRIFT",
                                               "image descriptor drift")

    def _kill(self, e: dict[str, Any], code: str, message: str) -> None:
        e["state"] = STATE_FAILED
        e["failure"] = {"code": code, "message": message, "safe_retry": False}
        self._fence(code, message)

    def _unknown(self, message: str) -> OwnerAdmissionChannelUnknown:
        return self._fence_unknown("ADMISSION_CHANNEL_UNKNOWN", message)

    def _last_error(self) -> int:
        return int(self._fn["GetLastError"]())

    # -------------------------------------------------------------- per-service

    def status(self) -> dict[str, Any]:
        with self._lock:
            out = {}
            for name, e in self._entries.items():
                out[name] = {"state": e["state"], "pipe_name": e["pipe_name"],
                             "proven": dict(e["proven"]) if e["proven"] else None,
                             "delivered": ({"plan_sha256": e["delivered"]["plan_sha256"],
                                            "ack": e["delivered"]["ack"]}
                                           if e["delivered"] else None),
                             "failure": dict(e["failure"]) if e["failure"] else None,
                             "frame_bytes": e["frame_bytes"]}
            return out

    def delivered(self, service_name: str) -> bool:
        with self._lock:
            return self._entries[service_name]["state"] == STATE_DELIVERED


# ------------------------------------------------------------ integration seams

def create_owner_admission_channel(*, integration_records: Iterable[Mapping[str, Any]],
                                   service_admission_pins: Mapping[str, Mapping[str, Any]],
                                   native: dict[str, Any] | None = None,
                                   clock: Callable[[], float] = time.monotonic,
                                   sleep: Callable[[float], None] = time.sleep,
                                   provision_servers: bool = True
                                   ) -> WindowsBootstrapAdmissionChannel:
    """The ONLY supported construction path for the owner-side channel.

    integration_records must be the exact tuple returned by
    _windows_bootstrap_service_lifecycle._admission_records(bootstrap); every
    field is re-validated against the pinned consumer module here as well, so a
    hand-written record set cannot quietly disagree with the installed code.
    service_admission_pins is supplied INDEPENDENTLY by the original owner:
    one entry per pinned service name carrying {"role": ROLE_PRIMARY or
    ROLE_COMPANION, "image_path": absolute Windows path, "image_sha256":
    content digest, "image_sd_sha256": serialized-descriptor digest}, taken
    from the original Bootstrap/companion plan's own image pins (e.g. each
    target's service_image readback), never copied out of a frame or from the
    pipe peer.  Role is a factory fact; it is never derived later.
    With provision_servers=True both pinned first-instance pipes are created
    immediately - before any StartServiceW - and a refusal leaves no pipe open.
    """
    channel = WindowsBootstrapAdmissionChannel(
        records=integration_records,
        service_admission_pins=service_admission_pins,
        native=(default_channel_native_table() if native is None else native),
        clock=clock, sleep=sleep)
    if provision_servers:
        channel.create_servers()
    return channel


def verify_owner_channel_binding(channel: Any, channel_obj: Any) -> dict[str, Any]:
    """Fail closed unless ``channel`` is exactly THIS instance's live binding.

    This is the seam-check main must run after assigning
    Bootstrap.admission_channel and immediately before calling
    start_installed_services.  bind_delivery itself can only compare strings,
    so this check - identity of the instance behind each bound method plus the
    exact dict - is what turns "a callable pair" back into a capability.
    """
    if type(channel_obj) is not WindowsBootstrapAdmissionChannel:
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_INSTANCE_FOREIGN",
            "the retained channel object is not a WindowsBootstrapAdmissionChannel built "
            "by this module; attester/delivery provenance strings prove nothing on their own")
    if not isinstance(channel, dict) or set(channel) != set(CHANNEL_KEYS):
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_BINDING_KEYS",
            "Bootstrap.admission_channel must carry exactly the lifecycle channel keys")
    if channel_obj._closed:
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_BINDING_CLOSED", "a closed channel cannot back a start")
    for key, func_name in (("delivery", "_deliver"), ("attester", "_attest")):
        value = channel[key]
        if (getattr(value, "__self__", None) is not channel_obj
                or getattr(value, "__func__", None)
                is not getattr(WindowsBootstrapAdmissionChannel, func_name)):
            raise OwnerAdmissionChannelRefused(
                "ADMISSION_CHANNEL_BINDING_FOREIGN",
                "Bootstrap.admission_channel['" + key + "'] is not the live bound method of "
                "the retained channel instance, so the handoff is not bound to the kernel "
                "proofs that instance carries")
    if channel["provenance"] != channel_obj.provenance:
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_BINDING_PROVENANCE",
            "the provenance label does not match the retained channel instance")
    if channel["attester_source"] != channel_obj.attester_source():
        raise OwnerAdmissionChannelRefused(
            "ADMISSION_CHANNEL_BINDING_SOURCE",
            "the attester_source pair does not match the channel's pinned barrier source")
    return channel_obj.integrity()


__all__ = [
    "ADMISSION_PROTOCOL", "CHANNEL_KEYS", "GATE_ROLES", "FRAME_LIMIT_BYTES",
    "OwnerAdmissionChannelError", "OwnerAdmissionChannelRefused",
    "OwnerAdmissionChannelUnknown", "CHANNEL_NATIVE_EXPORTS",
    "configure_channel_native_signatures", "default_channel_native_table",
    "pipe_sd_sddl", "WindowsBootstrapAdmissionChannel",
    "create_owner_admission_channel", "verify_owner_channel_binding",
    "STATE_SERVER", "STATE_PEER_PROVEN", "STATE_DELIVERED", "STATE_NO_CLIENT",
    "STATE_FAILED", "STATE_CLOSED",
    "ROLE_PRIMARY", "ROLE_COMPANION", "CHANNEL_ROLES",
]
