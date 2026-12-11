"""Receive side of the W30 two-service startup admission barrier.

Both installed services (the restricted ControlDaemon and the sid_type=1 broker)
are the RECEIVING end of the owner's admission fence: the Bootstrap/lifecycle
owner provisions four UNNAMED gate events, duplicates exactly one event right of
each into the service process, and publishes those values over the startup
channel it bound as its delivery/attester pair (see
_windows_bootstrap_service_quiescence: provision / bind_delivery / handoff /
await_report / admit / close_gate / await_drained).

This module is the code that has to be running inside the service for any of
that to mean anything, and it is deliberately the single shared consumer source,
so the pinned admission declaration names ONE owned install-tree file for both
services:

    CONSUMER_SOURCE_RELPATH = "python312/tools/Lib/site-packages/comsol_mcp/
                               _windows_service_admission.py"
    BARRIER_FLAG            = "--windows-scm-admission-barrier"

Both service entrypoints select this route with that one binPath switch.  The
auto-start switch that would birth children before any bind
(--windows-scm-bootstrap-request) is refused on a barrier launch.

WHAT THIS SIDE PROVES BEFORE IT ALLOWS ANYTHING
  1. its own live command line carries the pinned barrier flag and NOT the
     forbidden auto-start flag -- the launch command read from this process' own
     GetCommandLineW, never from a config string;
  2. the frame arrives on the pinned per-service admission pipe and the kernel,
     not the sender, names the peer: GetNamedPipeServerProcessId on OUR client
     handle yields the server PID, and OpenProcess + GetProcessTimes +
     QueryFullProcessImageNameW on that PID must reproduce the exact full-100ns
     birth and the image the frame claims;
  3. the frame's own_pid / own_birth_100ns match this process' kernel values, so
     the handoff was addressed to THIS process, not to an earlier instance;
  4. service name and service SID match the identity the service pinned for
     itself before constructing this receiver;
  5. the binding tokens are the owner's derivation of the frame's plan digest for
     THIS service name, and the frame's barrier source is the pinned consumer
     path whose bytes this process hashes from the file it is executing;
  6. the four injected handles answer the pinned right split by capability
     (wait-valid plus SetEvent refused, or wait refused), which the kernel
     enforces from the granted mask recorded in THIS process' handle table.
  7. when the service's own profile/config lane pins an owner image (the
     installed daemon's barrier start takes that pin from the broker-config
     CORE its profile pins, whose nested receipt_channel publication carries
     the installer image, its sha256 and its canonical descriptor digest the
     ORIGINAL owner measured at install), this process re-measures the pinned
     path: kernel image path, content sha256 and OWNER|GROUP|DACL descriptor
     digest must all equal the pin.  The frame's owner claims are never the
     anchor for this -- they were already required to agree with kernel reads.

Until all six hold, effects_allowed() is False and no host effect or child birth
may be attempted.  After the owner asserts ADMIT the state becomes CONFIRMED.
On CLOSE the state becomes FROZEN for new work; the service's own stop path then
asserts DRAINED exactly once, and only after its serialized dispatch has finished
and the barrier's in-flight birth slots are zero.  A CLOSE that never arrived is
never answered with DRAINED.  An ambiguous native answer latches UNKNOWN with
safe_retry=False, and nothing in this file retries.

WHAT IS NOT PROVEN HERE (stated rather than hidden)
  * plan_sha256 cannot be pinned in the service before the handoff: the pinned
    broker config block carries exactly protocol / barrier_flag /
    barrier_source_relpath / barrier_source_sha256 (lifecycle._admission_records),
    so plan consistency is checked frame-internally -- the binding tokens must be
    the owner derivation of THAT plan digest for THIS service -- while protocol,
    flag, consumer path and consumer bytes are pinned here.  A plan digest the
    owner never pinned is refused by the owner's start gate, not by this side.
  * without an owner_pin, the owner image path is kernel-read and compared to
    the frame's claim, with no independent install pin on this side; a barrier
    start whose profile carries no publication is refused by the daemon's SCM
    wiring (SCM_ADMISSION_OWNER_PIN_UNPINNED) rather than run unpinned, and
    proofs["owner_pinned"] records which route a CONFIRMED process took.
  * frame authenticity still rides on whatever the owner bound as its
    delivery/attester pair.  quiescence states that the route stays BLOCKED until
    an unforgeable authenticated-session capability sits behind that attester;
    the kernel peer proof narrows the window but does not replace it.
  * every native rule used here is documentation-derived and NOT_RUN on a real
    Windows host by this work unit.

Native calls go through one pinned, prototyped ctypes table
(configure_admission_native_signatures), injectable for tests, in the shape the
broker's identity api already uses.  The frame transport is synchronous -- one
message-mode read of one frame, one message-mode write of the acknowledgement --
so there is no overlapped buffer whose lifetime this process could lose track of.
"""

from __future__ import annotations

import ctypes
import hashlib
import ntpath
import posixpath
import re
import threading
import time
from typing import Any, Callable, Mapping

# ---------------------------------------------------------------- pinned facts

# Restated on purpose (the owner side and the broker barrier restate it too) so
# that any drift between the three is a test failure, not a silent protocol split.
ADMISSION_PROTOCOL = "w30-admission-barrier/v1"
# The one binPath switch that selects this route in BOTH installed services.
BARRIER_FLAG = "--windows-scm-admission-barrier"
# The request switch has two shapes, and these pinned bytes give the second
# one its meaning.  On a NON-barrier start it still makes the installed daemon
# run one private request (children included) the moment SCM starts it.  On a
# barrier start the daemon must DEFER it -- no effect and no child birth --
# until this receiver proves the handoff and the owner asserts ADMIT, then
# dispatch exactly once behind a digest-bound re-read with no automatic
# replay.  A barrier launch may carry this switch only when the value token
# immediately after it names the exact request path this process' startup
# wiring deferred (_prove_own_command_line compares the live GetCommandLineW
# token against the constructor's pinned_request_path); no value, a different
# value, or a start with no deferring request lane (the companion broker)
# stays refused.
FORBIDDEN_AUTOSTART_FLAG = "--windows-scm-bootstrap-request"
# The owned install-tree object carrying this consumer, in canonical
# slash-separated Bootstrap inventory form (its _relative refuses a backslash).
CONSUMER_SOURCE_RELPATH = ("python312/tools/Lib/site-packages/comsol_mcp/"
                           "_windows_service_admission.py")
CONSUMER_BASENAME = CONSUMER_SOURCE_RELPATH.rsplit("/", 1)[-1]

# One message-mode pipe frame.  The channel name derives from the ONE fact both
# sides hold before any handoff -- the installed service name -- and NOT from the
# plan digest, which the service cannot know until the frame carries it.  The
# owner's delivery side must use this same name.
CHANNEL_PREFIX = "\\\\.\\pipe\\comsol-mcp-w30-admission-"
FRAME_LIMIT_BYTES = 16_384

# The contract both ends of the handoff must agree on, so the owner-side channel
# unit pins the same names instead of inventing its own.  These are the values
# this side refuses anything else on; they are pins, not a key exchange -- what
# they do NOT prove is listed in the module docstring.
ACK_KEYS = frozenset({"protocol", "ack", "plan_sha256", "consumer_source_relpath"})
TRUST_PIN_KEYS = ("ADMISSION_PROTOCOL", "BARRIER_FLAG", "FORBIDDEN_AUTOSTART_FLAG",
                  "CONSUMER_SOURCE_RELPATH", "CHANNEL_PREFIX", "FRAME_LIMIT_BYTES",
                  "FRAME_KEYS", "FRAME_ROLES", "ACK_KEYS")

# The closed shape of an owner IMAGE pin this service may receive from its own
# pinned profile/config lane (in the installed daemon that is the broker-config
# CORE the profile pins, whose nested receipt_channel publication carries the
# owner image the ORIGINAL owner measured at install time).  The frame never
# supplies these values: they are the independently trusted half of the owner
# check, and with a pin present the frame's owner claim is only ever a claim.
#
# AGREED SCHEMA (broker and daemon both build it with
# owner_pin_from_receipt_channel, never by hand):
#   owner_pid                  int, 0 < pid <= 0xFFFFFFFF
#   owner_birth_filetime_hex   str, raw 100ns creation FILETIME, 16 lowercase hex
#   image_path                 str, absolute path with a parent, no NUL
#   image_sha256               str, 64 lowercase hex (content digest)
#   image_security_sha256      str, 64 lowercase hex (canonical self-relative
#                                     OWNER|GROUP|DACL descriptor digest)
OWNER_PIN_KEYS = frozenset({"owner_pid", "owner_birth_filetime_hex", "image_path",
                            "image_sha256", "image_security_sha256"})

FRAME_KEYS = frozenset({
    "protocol", "barrier_flag", "barrier_source_relpath", "barrier_source_sha256",
    "plan_sha256", "service_name", "service_sid", "owner_pid", "owner_birth_100ns",
    "owner_image_path", "own_pid", "own_birth_100ns", "bindings", "handles"})
FRAME_REQUEST_KEYS = frozenset({"bootstrap_request_path", "bootstrap_request_sha256"})
FRAME_ROLES = ("admit", "report", "close", "drained")

CHANNEL_LIMIT_S = 120.0
ADMIT_LIMIT_S = 120.0
DRAIN_LIMIT_S = 120.0
POLL_S = 0.05
FILETIME_EPOCH_100NS = 116_444_736_000_000_000
# A raw creation FILETIME travels as 16 lowercase hex digits: as a JSON number a
# value this large is not exact, and a truncated birth cannot pin a process.
_FILETIME_HEX = re.compile(r"[0-9a-f]{16}")

STATE_CLOSED = "CLOSED"
STATE_CONFIRMED = "CONFIRMED"
STATE_REFUSED = "REFUSED"
STATE_FROZEN = "FROZEN"
STATE_DRAINED = "DRAINED"
STATE_UNKNOWN = "UNKNOWN"


class ServiceAdmissionError(Exception):
    """Base for this module: an answer here is never automatically retried."""

    def __init__(self, code: str, message: str = "", *, safe_retry: bool = False):
        super().__init__(code + (": " + message if message else ""))
        self.code = code
        self.message = message
        self.safe_retry = safe_retry


class ServiceAdmissionRefused(ServiceAdmissionError):
    """Refused before any host effect: nothing was attempted, nothing retries."""


class ServiceAdmissionUnknown(ServiceAdmissionError):
    """An answer at/past the handoff boundary is ambiguous: latched UNKNOWN.

    Carried in the same shape the daemon's host-change answers use, so an
    operator sees RECOVERY_REQUIRED rather than a plain failure: the owner's
    delivery call is already in flight, so its side of the protocol cannot be
    assumed untouched.  Nothing here is replayed.
    """

    execution_state = "UNKNOWN"
    host_change_state = "RECOVERY_REQUIRED"
    replayed = False


def admission_channel_name(service_name: Any) -> str:
    """The pinned admission pipe name for one installed service."""
    if type(service_name) is not str or not service_name or "\\" in service_name:
        raise ServiceAdmissionRefused("ADMISSION_SERVICE_NAME_INVALID",
                                      "the admission channel needs the exact service name")
    return CHANNEL_PREFIX + hashlib.sha256(service_name.encode("utf-8")).hexdigest()[:16]


def flag_token(flag: str) -> re.Pattern[str]:
    """Token-boundary match for one binPath switch, as both owner sides match it."""
    return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(flag) + r"(?![A-Za-z0-9_-])")


def request_flag_value(line: str, flag: str = FORBIDDEN_AUTOSTART_FLAG) -> str | None:
    """The value token named after one request switch in a raw command line.

    Returns None when the switch token does not appear at all.  When it does
    appear, the return is the following token with surrounding double quotes
    removed -- an empty return means the switch carries no usable value, which
    is exactly the "unpinned request" shape that must be refused.  Only the
    simple quoting the Bootstrap plan emitter produces is accepted (the whole
    path quoted, or bare when it needs no quoting); a Windows path cannot
    contain a double quote, so an unterminated quote reads as no value.
    """
    match = flag_token(flag).search(line)
    if match is None:
        return None
    if flag_token(flag).search(line, match.end()) is not None:
        # A second copy is not a second request: the installed binPath parser
        # refuses duplicate keys, and two copies here would let one stand
        # where a value belongs.  Refuse the whole shape as unpinned.
        return ""
    rest = line[match.end():]
    if not rest[:1].isspace():
        return ""
    rest = rest.lstrip()
    if rest[:1] == '"':
        end = rest.find('"', 1)
        return "" if end < 0 else rest[1:end]
    return rest.split()[0] if rest.split() else ""


def owner_gate_names(plan_sha256: str, service_name: str) -> dict[str, str]:
    """The owner's binding-token derivation, taken from the owner module itself.

    The import is deferred so a service process does not pull host-side install
    code until it actually needs the derivation; the broker barrier defers the
    same import for the same reason.
    """
    from . import _windows_bootstrap_service_quiescence as owner
    return owner.gate_names(plan_sha256, service_name)


def consumer_source_sha256() -> tuple[str, str]:
    """(basename, sha256) of the consumer source this process actually loaded."""
    try:
        with open(__file__, "rb") as handle:
            return ntpath.basename(__file__), hashlib.sha256(handle.read()).hexdigest()
    except OSError as exc:
        raise ServiceAdmissionRefused(
            "ADMISSION_CONSUMER_SOURCE_UNREADABLE",
            "the barrier consumer cannot read its own source file, so it cannot name "
            "the bytes it is running: " + type(exc).__name__) from None


# ------------------------------------------------------- pinned native surface

# (dll, export name, table key).  Listing the real exports is what stops a typo
# from becoming a silent attribute lookup on a WinDLL.
ADMISSION_NATIVE_EXPORTS = (
    ("kernel32", "GetCommandLineW", "GetCommandLineW"),
    ("kernel32", "GetCurrentProcessId", "GetCurrentProcessId"),
    ("kernel32", "CreateFileW", "CreateFileW"),
    ("kernel32", "GetNamedPipeServerProcessId", "GetNamedPipeServerProcessId"),
    ("kernel32", "ReadFile", "ReadFile"),
    ("kernel32", "WriteFile", "WriteFile"),
    ("kernel32", "OpenProcess", "OpenProcess"),
    ("kernel32", "GetProcessTimes", "GetProcessTimes"),
    ("kernel32", "QueryFullProcessImageNameW", "QueryFullProcessImageNameW"),
    ("kernel32", "WaitForSingleObject", "WaitForSingleObject"),
    ("kernel32", "SetEvent", "SetEvent"),
    ("kernel32", "CloseHandle", "CloseHandle"),
    ("kernel32", "GetLastError", "GetLastError"),
)

# Surfaces used only by the checks that exist to honour a pinned profile and a
# pinned channel contract: message-mode confirmation of the admission pipe, and
# the canonical self-relative security-descriptor digest of the pinned owner
# image.  They are deliberately NOT part of the required table: an injected
# table predating them SKIPS those checks rather than faking them, while the
# production table always binds them (kernel32 plus advapi32).
ADMISSION_OPTIONAL_NATIVE_EXPORTS = (
    # kernel32 exports the UNSUFFISED name: SetNamedPipeHandleState is the real
    # export (the W-suffixed spelling appears only as a header macro), so a
    # WinDLL lookup for SetNamedPipeHandleStateW fails on a real host.
    ("kernel32", "SetNamedPipeHandleState", "SetNamedPipeHandleState"),
    ("kernel32", "GetNamedPipeHandleStateW", "GetNamedPipeHandleStateW"),
    # the pipe TYPE and the server-side instance BOUND come from GetNamedPipeInfo;
    # GetNamedPipeHandleStateW answers only the read mode plus the CURRENT
    # instance count, which is not a bound.
    ("kernel32", "GetNamedPipeInfo", "GetNamedPipeInfo"),
    ("kernel32", "GetFileInformationByHandle", "GetFileInformationByHandle"),
    ("advapi32", "GetFileSecurityW", "GetFileSecurityW"),
    ("advapi32", "GetSecurityInfo", "GetSecurityInfo"),
    ("advapi32", "GetSecurityDescriptorControl", "GetSecurityDescriptorControl"),
    ("advapi32", "GetSecurityDescriptorLength", "GetSecurityDescriptorLength"),
    ("advapi32", "MakeSelfRelativeSD", "MakeSelfRelativeSD"),
    ("kernel32", "LocalFree", "LocalFree"),
)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
PIPE_ADMISSION_ACCESS = GENERIC_READ | GENERIC_WRITE
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x00000002
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
ERROR_ACCESS_DENIED = 5
ERROR_BAD_HANDLE = 6
ERROR_FILE_NOT_FOUND = 2
ERROR_MORE_DATA = 234
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
INVALID_HANDLE_VALUE = -1
PIPE_READMODE_MESSAGE = 0x00000002
# winbase.h vocabulary for the Get/SetNamedPipeHandleState lpMode/lpState pair:
# PIPE_NOWAIT (0x1) and PIPE_READMODE_MESSAGE (0x2) are the only bits it can
# carry.  PIPE_TYPE_MESSAGE (0x4) is NOT a legal value there, so a state read
# that appears to "confirm message type" is reading a bit the API never sets.
PIPE_NOWAIT_STATE = 0x00000001
# GetNamedPipeInfo lpFlags bits: which END this handle is and whether the pipe
# is message-typed; its last out-parameter is nMaxInstances (the bound), which
# the state query cannot report.
PIPE_SERVER_END = 0x00000001
PIPE_CLIENT_END = 0x00000000
PIPE_INFO_TYPE_MESSAGE = 0x00000004
# The owner creates the admission pipe with nMaxInstances=1
# (_windows_bootstrap_admission_channel.create_servers), so a pinned channel has
# exactly one server instance.
ADMISSION_PINNED_MAX_INSTANCES = 1
ERROR_INSUFFICIENT_BUFFER = 122

# Pinned-handle reading of the profile-pinned owner image.  FILE_READ_DATA only,
# and the share mask grants READ and nothing else: while this handle is held no
# other process can open the object for write or delete, so the bytes being
# hashed cannot be swapped underneath the digest.  The reparse-point flag makes
# the open refuse (or read) a link instead of silently following it to some other
# object.  IMAGE_MAX_BYTES bounds the whole measurement: an unbounded open() read
# would let an arbitrarily large object pin this process's time and memory.
FILE_READ_DATA = 0x00000001
FILE_READ_ATTRIBUTES = 0x00000080
READ_CONTROL = 0x00020000
# FILE_READ_DATA alone buys the bytes but not the descriptor: GetSecurityInfo
# (OWNER|GROUP|DACL) on this handle needs READ_CONTROL in the granted access, or
# every descriptor query on it fails ERROR_ACCESS_DENIED after the content
# digest was already taken.  The mask asks for both.
PINNED_IMAGE_ACCESS = FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL
FILE_SHARE_READ = 0x00000001
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
# winbase.h: FILE_FLAG_SEQUENTIAL_SCAN is 0x08000000.  0x02000000 is
# FILE_FLAG_BACKUP_SEMANTICS, which changes who may open the object and with
# what privilege, and is never requested here.
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
# WinNT.h FILE_ATTRIBUTE_*: 0x10 is DIRECTORY, 0x20 ARCHIVE, 0x40 DEVICE.
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_DEVICE = 0x00000040
IMAGE_MAX_BYTES = 64 * 1024 * 1024
IMAGE_READ_CHUNK_BYTES = 262_144
SE_FILE_OBJECT = 1
# OWNER|GROUP|DACL, matching the query the broker identity api pins digests
# with, so a descriptor digest measured here is comparable with one pinned by
# the profile/config lane.
OWNER_GROUP_DACL_QUERY = 0x00000001 | 0x00000002 | 0x00000004
SE_SELF_RELATIVE = 0x00008000
SECURITY_SACL_PRESENT = 0x00000010
FILE_SECURITY_MAX_BYTES = 131_072


class _ByHandleFileInformation(ctypes.Structure):
    """BY_HANDLE_FILE_INFORMATION exactly as winbase.h declares it.

    A FILETIME is TWO 32-bit DWORDs, not a 64-bit scalar.  Declaring c_uint64
    would make ctypes impose 8-byte alignment on a struct the SDK aligns to 4,
    so every field after the creation time would be read at the wrong offset --
    the size and hard-link counts would be taken out of the middle of a
    timestamp, and the pinned-image checks would then certify a fiction.  With
    all-DWORD fields the layout is the documented one on x64: attributes 0,
    creation time 4, last write 20, volume serial 28, hard links 40, size 52.
    """

    _fields_ = [("dwFileAttributes", ctypes.c_uint32),
                ("ftCreationTimeLow", ctypes.c_uint32),
                ("ftCreationTimeHigh", ctypes.c_uint32),
                ("ftLastAccessTimeLow", ctypes.c_uint32),
                ("ftLastAccessTimeHigh", ctypes.c_uint32),
                ("ftLastWriteTimeLow", ctypes.c_uint32),
                ("ftLastWriteTimeHigh", ctypes.c_uint32),
                ("dwVolumeSerialNumber", ctypes.c_uint32),
                ("nFileSizeHigh", ctypes.c_uint32),
                ("nFileSizeLow", ctypes.c_uint32),
                ("nNumberOfLinks", ctypes.c_uint32),
                ("nFileIndexHigh", ctypes.c_uint32),
                ("nFileIndexLow", ctypes.c_uint32)]


def _filetime_100ns(low: int, high: int) -> int:
    """Compose one 64-bit 100ns FILETIME from the two DWORDs the SDK stores."""
    return (int(high) << 32) | int(low)


# A native query that refused but still wrote an out-pointer leaves a LocalAlloc
# block whose state this process cannot know.  Freeing it could release memory
# this call does not own, so it is retained (never reused, never freed) and the
# answer is UNKNOWN -- the same policy the owner channel module applies.
_ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS: list[int] = []


def configure_admission_native_signatures(fn: dict[str, Any]) -> None:
    """Declare every prototype this module's calls actually use.

    A WinDLL without argtypes passes a 64-bit HANDLE through default int
    conversion, which truncates it; an omitted out-pointer turns a BOOL-returning
    query into an answer that was never written.
    """
    C = ctypes
    H, D = C.c_void_p, C.c_uint32
    LPW = C.c_wchar_p
    ft = C.c_uint32 * 2
    # LPWSTR, declared as a raw pointer on purpose: the two places that read this
    # value (this module and the broker identity api) dereference the returned
    # pointer with ctypes.wstring_at.  Declaring c_wchar_p instead would make
    # ctypes hand back a Python str, and wstring_at(str) raises TypeError -- a
    # crash on the exact call that decides whether the barrier code path is the one
    # this process is allowed to run.
    fn["GetCommandLineW"].argtypes, fn["GetCommandLineW"].restype = [], H
    fn["GetCurrentProcessId"].argtypes, fn["GetCurrentProcessId"].restype = [], D
    # HANDLE CreateFileW(LPCWSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD,
    # DWORD, HANDLE)
    fn["CreateFileW"].argtypes = [LPW, D, D, C.c_void_p, D, D, H]
    fn["CreateFileW"].restype = H
    # BOOL GetNamedPipeServerProcessId(HANDLE, LPDWORD)
    fn["GetNamedPipeServerProcessId"].argtypes = [H, C.POINTER(D)]
    fn["GetNamedPipeServerProcessId"].restype = C.c_int32
    fn["ReadFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), C.c_void_p]
    fn["ReadFile"].restype = C.c_int32
    fn["WriteFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), C.c_void_p]
    fn["WriteFile"].restype = C.c_int32
    fn["OpenProcess"].argtypes = [D, C.c_int32, D]
    fn["OpenProcess"].restype = H
    # BOOL GetProcessTimes(HANDLE, LPFILETIME x4): four out-pointers, in order.
    fn["GetProcessTimes"].argtypes = [H, C.POINTER(ft), C.POINTER(ft),
                                      C.POINTER(ft), C.POINTER(ft)]
    fn["GetProcessTimes"].restype = C.c_int32
    fn["QueryFullProcessImageNameW"].argtypes = [H, D, LPW, C.POINTER(D)]
    fn["QueryFullProcessImageNameW"].restype = C.c_int32
    fn["WaitForSingleObject"].argtypes = [H, D]
    fn["WaitForSingleObject"].restype = D
    fn["SetEvent"].argtypes = [H]
    fn["SetEvent"].restype = C.c_int32
    fn["CloseHandle"].argtypes = [H]
    fn["CloseHandle"].restype = C.c_int32
    fn["GetLastError"].argtypes, fn["GetLastError"].restype = [], D
    # Optional surfaces: prototyped only when the table carries them.  A WinDLL
    # without a prototype truncates handles and mis-sizes out-parameters, so a
    # present-but-unprototyped optional call would be worse than a missing one.
    # BOOL SetNamedPipeHandleState(HANDLE, LPDWORD lpMode,
    #     LPDWORD lpMaxCollectionCount, LPDWORD lpCollectDataTimeout).  Four
    # slots, and for a LOCAL pipe the last two MUST be NULL: passing non-NULL
    # collection counts for a local pipe is documented as an error, so the
    # prototype carries the slots and the call passes None in them.
    if "SetNamedPipeHandleState" in fn:
        fn["SetNamedPipeHandleState"].argtypes = [H, C.POINTER(D), C.POINTER(D),
                                                  C.POINTER(D)]
        fn["SetNamedPipeHandleState"].restype = C.c_int32
    if "GetNamedPipeHandleStateW" in fn:
        # BOOL GetNamedPipeHandleStateW(HANDLE, LPDWORD lpState,
        #     LPDWORD lpCurInstances, LPDWORD lpMaxCollectionCount,
        #     LPDWORD lpCollectDataTimeout, LPWSTR lpName, DWORD nBufSize).
        # The local-NULL rule applies here too, and lpName is NULL because this
        # call is asked only for the read mode.
        fn["GetNamedPipeHandleStateW"].argtypes = [H, C.POINTER(D), C.POINTER(D),
                                                   C.POINTER(D), C.POINTER(D), LPW, D]
        fn["GetNamedPipeHandleStateW"].restype = C.c_int32
    # BOOL GetNamedPipeInfo(HANDLE, LPDWORD lpFlags, LPDWORD lpInSize,
    #     LPDWORD lpOutSize, LPDWORD lpMaxServerInstances)
    if "GetNamedPipeInfo" in fn:
        fn["GetNamedPipeInfo"].argtypes = [H, C.POINTER(D), C.POINTER(D),
                                           C.POINTER(D), C.POINTER(D)]
        fn["GetNamedPipeInfo"].restype = C.c_int32
    # BOOL GetFileInformationByHandle(HANDLE, LPBY_HANDLE_FILE_INFORMATION)
    if "GetFileInformationByHandle" in fn:
        fn["GetFileInformationByHandle"].argtypes = [
            H, C.POINTER(_ByHandleFileInformation)]
        fn["GetFileInformationByHandle"].restype = C.c_int32
    # DWORD GetSecurityInfo(HANDLE, SE_OBJECT_TYPE, SECURITY_INFORMATION,
    #     PSECURITY_DESCRIPTOR *pOwner, PSECURITY_DESCRIPTOR *pGroup,
    #     PACL *pDacl, PACL *pSacl, PSECURITY_DESCRIPTOR *pSecurityDescriptor)
    # -- EIGHT slots; the SACL slot is separate from the returned descriptor.
    if "GetSecurityInfo" in fn:
        fn["GetSecurityInfo"].argtypes = [H, D, D, C.POINTER(H), C.POINTER(H),
                                          C.POINTER(H), C.POINTER(H), C.POINTER(H)]
        fn["GetSecurityInfo"].restype = D
    if "GetFileSecurityW" in fn:
        fn["GetFileSecurityW"].argtypes = [LPW, D, C.c_void_p, D, C.POINTER(D)]
        fn["GetFileSecurityW"].restype = C.c_int32
    if "GetSecurityDescriptorControl" in fn:
        fn["GetSecurityDescriptorControl"].argtypes = [H, C.POINTER(C.c_uint16),
                                                       C.POINTER(C.c_int32)]
        fn["GetSecurityDescriptorControl"].restype = C.c_int32
    if "GetSecurityDescriptorLength" in fn:
        fn["GetSecurityDescriptorLength"].argtypes = [H]
        fn["GetSecurityDescriptorLength"].restype = D
    if "MakeSelfRelativeSD" in fn:
        fn["MakeSelfRelativeSD"].argtypes = [H, C.c_void_p, C.POINTER(D)]
        fn["MakeSelfRelativeSD"].restype = C.c_int32
    # HLOCAL LocalFree(HLOCAL) -- unprototyped, a 64-bit heap pointer coming back
    # from the kernel is truncated by ctypes' default int return handling.
    if "LocalFree" in fn:
        fn["LocalFree"].argtypes = [H]
        fn["LocalFree"].restype = H


class WindowsAdmissionNative:
    """The receive side's own kernel surface: identity, channel, gate operations.

    Nothing here mutates the host: the writes are one acknowledgement frame on the
    admission pipe and SetEvent on the DRAINED gate the owner handed in.
    """

    def __init__(self, *, fn: dict[str, Any] | None = None):
        if fn is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            dlls = {"kernel32": kernel32, "advapi32": advapi32}
            fn = {}
            for _dll, export, key in ADMISSION_NATIVE_EXPORTS:
                fn[key] = getattr(kernel32, export)
            for dll_name, export, key in ADMISSION_OPTIONAL_NATIVE_EXPORTS:
                fn[key] = getattr(dlls[dll_name], export)
            self._kernel = kernel32
        else:
            missing = [key for _d, _e, key in ADMISSION_NATIVE_EXPORTS if key not in fn]
            if missing:
                raise ServiceAdmissionRefused(
                    "ADMISSION_NATIVE_TABLE_INCOMPLETE",
                    "the injected native table lacks " + ", ".join(sorted(missing)))
            self._kernel = None
        self._fn = fn
        configure_admission_native_signatures(fn)
        self.unknown_close_retained: list[dict[str, Any]] = []

    def last_error(self) -> int:
        return int(self._fn["GetLastError"]())

    def command_line(self) -> str:
        """This process' own launch command, from its own read-only image block."""
        address = self._fn["GetCommandLineW"]()
        if not address:
            # The call was attempted and answered nothing usable: whether the
            # barrier switch is present is then unknowable, not "absent".
            raise ServiceAdmissionUnknown("ADMISSION_COMMAND_LINE_UNAVAILABLE",
                                          "GetCommandLineW returned no pointer")
        if not isinstance(address, int):
            # The declared prototype hands back a pointer; anything else means the
            # table this process was given does not match this module's ABI, and
            # guessing at a launch command from it would be worse than refusing.
            raise ServiceAdmissionUnknown("ADMISSION_COMMAND_LINE_UNAVAILABLE",
                                          "GetCommandLineW did not answer a pointer")
        return str(ctypes.wstring_at(address))

    def current_process_id(self) -> int:
        return int(self._fn["GetCurrentProcessId"]())

    def _close_checked(self, handle: Any, label: str) -> None:
        # A FALSE CloseHandle is an unproven release: the original handle object
        # is retained, the answer becomes UNKNOWN, and the value is never handed
        # to CloseHandle again (a retry could release a recycled handle).
        if self._fn["CloseHandle"](handle):
            return
        self.unknown_close_retained.append({
            "label": label, "handle": handle,
            "handle_value": int(getattr(handle, "value", handle) or 0),
            "winerror": self.last_error(), "released": "UNKNOWN", "retried": False})
        raise ServiceAdmissionUnknown("ADMISSION_HANDLE_CLOSE_UNKNOWN",
                                      label + " release was refused")

    def _own_birth(self) -> int:
        C = ctypes
        # GetCurrentProcess() is the pseudo-handle (-1); GetProcessTimes accepts
        # it and needs no OpenProcess.
        handle = C.c_void_p(-1)
        times = [(C.c_uint32 * 2)() for _ in range(4)]
        if not self._fn["GetProcessTimes"](handle, *(C.byref(item) for item in times)):
            raise ServiceAdmissionUnknown("ADMISSION_OWN_BIRTH_UNKNOWN",
                                          "GetProcessTimes(GetCurrentProcess) failed: "
                                          + str(self.last_error()))
        return int.from_bytes(bytes(times[0]), "little")

    def own_identity(self) -> dict[str, Any]:
        birth = self._own_birth()
        if birth < FILETIME_EPOCH_100NS:
            raise ServiceAdmissionUnknown("ADMISSION_OWN_BIRTH_UNKNOWN",
                                          "this process reports an unbounded creation time")
        return {"pid": self.current_process_id(), "birth_100ns": birth}

    def open_admission_channel(self, pipe_name: str) -> Any:
        """Try once to open the owner's admission pipe as the client.

        None means "not open yet" (ERROR_FILE_NOT_FOUND before the owner created
        it, ERROR_PIPE_BUSY when every instance is connected): that is not an
        answer to report, it is the reason the caller is allowed to keep its one
        bounded wait.  Any other failure is an attempted IPC whose consequence the
        owner may already see, so it is UNKNOWN, not a refusal.
        """
        C = ctypes
        handle = self._fn["CreateFileW"](C.create_unicode_buffer(pipe_name),
                                         PIPE_ADMISSION_ACCESS, 0, None, OPEN_EXISTING,
                                         FILE_ATTRIBUTE_NORMAL, None)
        if handle is None or handle == INVALID_HANDLE_VALUE or handle == (1 << 64) - 1:
            winerror = self.last_error()
            if winerror in (ERROR_FILE_NOT_FOUND, ERROR_PIPE_BUSY):
                return None
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_UNOPENABLE",
                "CreateFileW on the admission channel failed: " + str(winerror))
        self._enforce_client_message_mode(handle)
        return handle

    def channel_server_pid(self, client_handle: Any) -> int:
        C = ctypes
        value = C.c_uint32(0)
        if not self._fn["GetNamedPipeServerProcessId"](client_handle, C.byref(value)):
            raise ServiceAdmissionUnknown("ADMISSION_CHANNEL_PEER_UNKNOWN",
                                          "GetNamedPipeServerProcessId failed: "
                                          + str(self.last_error()))
        pid = int(value.value)
        if not 0 < pid < 2 ** 32:
            raise ServiceAdmissionUnknown("ADMISSION_CHANNEL_PEER_UNKNOWN",
                                          "the pipe server pid is unusable")
        return pid

    def read_channel_frame(self, client_handle: Any) -> bytes:
        """One message-mode frame, read in one call.

        Synchronous read only: there is no OVERLAPPED whose buffer this process
        could lose track of, and an over-cap message is refused rather than
        reassembled.
        """
        C = ctypes
        buffer = C.create_string_buffer(FRAME_LIMIT_BYTES + 1)
        used = C.c_uint32(0)
        if not self._fn["ReadFile"](client_handle, buffer, FRAME_LIMIT_BYTES + 1,
                                    C.byref(used), None):
            # A failed read leaves the owner unable to tell whether a frame was
            # consumed, so the answer is ambiguous by construction.
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_READ_FAILED",
                "ReadFile on the admission channel failed: " + str(self.last_error()))
        count = int(used.value)
        if not 0 < count <= FRAME_LIMIT_BYTES:
            # The message was already taken out of the pipe by the kernel: it is
            # gone for the owner too, so this is not a safe pre-effect refusal.
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_FRAME_UNBOUNDED",
                "the admission frame is empty or exceeds the " + str(FRAME_LIMIT_BYTES)
                + " byte cap (read " + str(count) + ")")
        return bytes(buffer[:count])

    def write_channel_ack(self, client_handle: Any, payload: bytes) -> None:
        C = ctypes
        used = C.c_uint32(0)
        if not self._fn["WriteFile"](client_handle, payload, len(payload), C.byref(used),
                                     None) or int(used.value) != len(payload):
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_ACK_UNKNOWN",
                "WriteFile did not confirm the whole acknowledgement frame")

    def _enforce_client_message_mode(self, handle: Any) -> None:
        """Put THIS client handle into message read mode and prove the pinning.

        The owner creates the admission pipe exactly
        PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT |
        PIPE_REJECT_REMOTE_CLIENTS with nMaxInstances=1; a byte-mode
        client read could consume part of an over-cap message and leave the
        rest gone for the owner, which is precisely the ambiguous answer this
        module must never produce.  Setting the mode is local to a handle this
        process just opened, but the channel may already carry a queued frame,
        so any failure or readback disagreement is UNKNOWN, never a routine
        refusal.  TWO queries are needed because they answer different
        questions: Get/SetNamedPipeHandleState owns the read mode only -- its
        lpState can carry just PIPE_NOWAIT and PIPE_READMODE_MESSAGE, and its
        instance out-parameter is the CURRENT instance count, never the
        bound -- while GetNamedPipeInfo answers the pipe TYPE, which END this
        handle is, and the server-side instance BOUND.  Reporting a
        message-type or instance-bound proof from the state query alone would
        certify a bit the API never sets.  An injected table without these
        surfaces skips the check (the module never fakes it); the production
        table always carries them.
        """
        C = ctypes
        set_state = self._fn.get("SetNamedPipeHandleState")
        get_state = self._fn.get("GetNamedPipeHandleStateW")
        get_info = self._fn.get("GetNamedPipeInfo")
        if set_state is None or get_state is None or get_info is None:
            return
        readmode = C.c_uint32(PIPE_READMODE_MESSAGE)
        # a LOCAL pipe must be given NULL for both collection-count slots
        if not set_state(handle, C.byref(readmode), None, None):
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_MODE_UNKNOWN",
                "SetNamedPipeHandleState refused message read mode on the "
                "admission client handle: " + str(self.last_error()))
        state = C.c_uint32(0)
        current_instances = C.c_uint32(0)
        # lpMaxCollectionCount and lpCollectDataTimeout are NULL for a local
        # pipe, and lpName is NULL because this call asks for no name.
        if not get_state(handle, C.byref(state), C.byref(current_instances),
                         None, None, None, 0):
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_MODE_UNKNOWN",
                "GetNamedPipeHandleStateW could not read the admission pipe "
                "read mode back: " + str(self.last_error()))
        observed = int(state.value)
        if (observed & PIPE_NOWAIT_STATE) != 0:
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_STATE_MISMATCH",
                "the admission client handle reports PIPE_NOWAIT, so a read "
                "here could answer without a whole message waiting")
        if (observed & PIPE_READMODE_MESSAGE) != PIPE_READMODE_MESSAGE:
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_STATE_MISMATCH",
                "the admission client handle answers read mode " + str(observed)
                + ", not the pinned PIPE_READMODE_MESSAGE")
        flags = C.c_uint32(0)
        max_instances = C.c_uint32(0)
        # lpInBufferSize / lpOutBufferSize are NULL: this call is asked for the
        # type/end flags and the instance bound only.
        if not get_info(handle, C.byref(flags), None, None, C.byref(max_instances)):
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_MODE_UNKNOWN",
                "GetNamedPipeInfo could not read the admission pipe type or "
                "instance bound: " + str(self.last_error()))
        shape = int(flags.value)
        if shape & PIPE_SERVER_END:
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_STATE_MISMATCH",
                "the handle this process is about to read from is the SERVER end "
                "of a pipe, not the client end of the owner's channel")
        if not (shape & PIPE_INFO_TYPE_MESSAGE):
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_STATE_MISMATCH",
                "the admission pipe is byte-typed (flags " + str(shape) + "), so a "
                "read here could consume part of an over-cap frame")
        bounded = int(max_instances.value)
        if bounded != ADMISSION_PINNED_MAX_INSTANCES:
            raise ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_STATE_MISMATCH",
                "the admission pipe instance bound is " + str(bounded)
                + ", not the pinned single instance the owner creates with")

    def close_admission_channel(self, handle: Any) -> None:
        """Release this process' own client handle exactly once.

        The consumer owns that handle from CreateFileW until the frame
        exchange is complete.  A refused CloseHandle is an unproven release:
        the handle is retained, never handed to CloseHandle again, and the
        answer is UNKNOWN.
        """
        self._close_checked(handle, "admission channel")

    # ------------------------------------------------- pinned owner image reads
    #
    # These calls are the seam the admission object drives to measure the
    # profile-pinned owner image.  They answer for ONE object this process
    # opened and holds, so the content digest, the descriptor digest and the
    # identity check cannot describe three different objects.  An injected table
    # without this surface makes the pin check refuse (UNKNOWN) rather than
    # measure less.

    def open_pinned_image(self, path: Any) -> Any:
        """Open the pinned owner image for one bounded, unshared read.

        The access mask is FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL:
        the bytes, the attributes the identity check reads, and the READ_CONTROL
        right every descriptor query on this handle needs.  Asking for the bytes
        only would measure the content and then answer ERROR_ACCESS_DENIED for
        the descriptor of the same object.  The share mask is FILE_SHARE_READ and
        nothing else: while this handle is held no other process can open the
        same object for write or delete, so the bytes being hashed cannot be
        substituted underneath the digest.  OPEN_EXISTING plus
        FILE_FLAG_OPEN_REPARSE_POINT means a reparse point is read as itself
        instead of being followed to an object no pin ever named, and
        FILE_FLAG_SEQUENTIAL_SCAN is the read-ahead hint for one forward pass
        (0x08000000 -- NOT 0x02000000, which is FILE_FLAG_BACKUP_SEMANTICS and
        would change the privilege this open runs with).
        """
        C = ctypes
        handle = self._fn["CreateFileW"](
            C.create_unicode_buffer(str(path)), PINNED_IMAGE_ACCESS, FILE_SHARE_READ,
            None, OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_SEQUENTIAL_SCAN
            | FILE_ATTRIBUTE_NORMAL, None)
        if handle is None or handle == INVALID_HANDLE_VALUE or handle == (1 << 64) - 1:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_UNREADABLE",
                "CreateFileW on the pinned owner image failed: " + str(self.last_error()))
        return handle

    def pinned_image_info(self, handle: Any) -> dict[str, Any]:
        """What the kernel says the object BEHIND THIS HANDLE is."""
        C = ctypes
        # one struct layout for the module, prototyped in
        # configure_admission_native_signatures, so the call cannot be handed a
        # buffer whose fields sit at the wrong offsets.
        info = _ByHandleFileInformation()
        if not self._fn["GetFileInformationByHandle"](handle, C.byref(info)):
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                "GetFileInformationByHandle failed on the pinned owner image: "
                + str(self.last_error()))
        attributes = int(info.dwFileAttributes)
        if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_REPARSE",
                "the pinned owner image path is a reparse point, so the bytes "
                "behind it are not the object the profile measured")
        if attributes & FILE_ATTRIBUTE_DEVICE:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_DEVICE",
                "the pinned owner image path names a device object, not a file")
        if attributes & FILE_ATTRIBUTE_DIRECTORY:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_DIRECTORY",
                "the pinned owner image path names a directory, not the installed "
                "image file the profile measured")
        return {"volume_serial": int(info.dwVolumeSerialNumber),
                "size_bytes": (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow),
                "hard_links": int(info.nNumberOfLinks),
                "file_id": (int(info.nFileIndexHigh), int(info.nFileIndexLow)),
                "last_write_100ns": _filetime_100ns(info.ftLastWriteTimeLow,
                                                    info.ftLastWriteTimeHigh)}

    def read_pinned_image(self, handle: Any, count: int) -> bytes:
        """One bounded ReadFile against the handle this process opened."""
        C = ctypes
        if type(count) is not int or not 0 < count <= IMAGE_READ_CHUNK_BYTES:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                "the read request itself is outside the pinned chunk bound")
        buffer = C.create_string_buffer(count)
        used = C.c_uint32(0)
        if not self._fn["ReadFile"](handle, buffer, count, C.byref(used), None):
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                "ReadFile on the pinned owner image failed: " + str(self.last_error()))
        read = int(used.value)
        if not 0 <= read <= count:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                "ReadFile reported bytes outside the buffer it was given")
        return bytes(buffer[:read])

    def pinned_image_security_sha256(self, handle: Any) -> str:
        """Descriptor digest taken THROUGH the pinned image handle.

        GetSecurityInfo(SE_FILE_OBJECT, OWNER|GROUP|DACL) on the handle this
        process holds, so the content digest and the descriptor digest describe
        one object; the kernel allocates the descriptor and LocalFree releases it
        once the digest is taken.  The documented prototype has EIGHT arguments
        and the SACL out-slot is separate from the returned-descriptor slot; a
        seven-argument call hands the descriptor pointer to the SACL slot, so the
        answer this method hashes would be whatever the kernel wrote for a SACL
        this process never asked for.
        """
        for name in ("GetSecurityInfo", "GetSecurityDescriptorControl",
                     "GetSecurityDescriptorLength", "MakeSelfRelativeSD",
                     "LocalFree"):
            if name not in self._fn:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_FILE_SECURITY_SURFACE_UNBOUND",
                    "the native table this process was given has no " + name
                    + ", so the pinned owner descriptor cannot be measured")
        C = ctypes

        def unknown(reason: str) -> ServiceAdmissionUnknown:
            return ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN", reason)

        descriptor = C.c_void_p(0)
        try:
            code = int(self._fn["GetSecurityInfo"](
                handle, SE_FILE_OBJECT, OWNER_GROUP_DACL_QUERY,
                None,                      # pOwner
                None,                      # pGroup
                None,                      # pDacl
                None,                      # pSacl -- never requested
                C.byref(descriptor)))      # pSecurityDescriptor
        except Exception:
            partial = int(descriptor.value or 0)
            if partial:
                _ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS.append(partial)
            raise unknown("GetSecurityInfo on the pinned owner image handle did "
                          "not answer cleanly, so its descriptor state is unknown")
        value = int(descriptor.value or 0)
        if code != 0 or not value:
            if value:
                # refused, yet an out-pointer was written: the block exists in a
                # state this process cannot certify, so it is retained rather
                # than freed, exactly as the owner channel lane does.
                _ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS.append(value)
            raise unknown("GetSecurityInfo on the pinned owner image handle "
                          "failed: " + str(code))
        # The release is a native answer of its own, not a courtesy at the end of
        # a successful path: LocalFree returns NULL only when the block is gone,
        # so a non-NULL answer (or an exception) means a kernel heap block this
        # process cannot certify is still live.  It is retained and NEVER freed a
        # second time, and the whole measurement is answered UNKNOWN even though
        # the bytes hashed cleanly -- the same rule this module applies to a
        # refused CloseHandle.  Exactly one release attempt is made either way.
        released = False
        try:
            digest = self._descriptor_sha256(descriptor, FILE_SECURITY_MAX_BYTES,
                                             unknown)
        finally:
            released = self._release_allocation(descriptor, value)
        if not released:
            raise unknown("LocalFree did not prove the release of the pinned "
                          "owner image descriptor; the block is retained and "
                          "never freed again, so this measurement is not closed")
        return digest

    def _release_allocation(self, descriptor: Any, value: int) -> bool:
        """One LocalFree; a NULL answer is the only proof the block is gone.

        Returns True only for a clean release.  Anything else retains the pointer
        in the module's unproven-allocation list -- deliberately never handed back
        to LocalFree, because a second free of a block whose state is unknown is
        heap corruption, not a retry.
        """
        try:
            answer = self._fn["LocalFree"](descriptor)
        except Exception:
            _ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS.append(int(value))
            return False
        if answer is None or answer == 0:
            return True
        _ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS.append(int(value))
        return False

    def close_pinned_image(self, handle: Any) -> None:
        """Release the image handle exactly once; refusal is UNKNOWN."""
        self._close_checked(handle, "pinned owner image")

    def file_security_sha256(self, path: str) -> str:
        """Canonical self-relative descriptor digest of one file.

        Same measurement the broker identity api performs for the profile
        lane: GetFileSecurityW with OWNER|GROUP|DACL, each call answered for
        itself, a size believed only inside the probe-verified allocation,
        then canonical_security_descriptor_sha256 over the self-relative block
        (an absolute descriptor is converted first).  Any failure is UNKNOWN:
        this measurement only happens on the pin check past the handoff
        boundary, where the owner already has a delivery call in flight.
        """
        for name in ("GetFileSecurityW", "GetSecurityDescriptorControl",
                     "GetSecurityDescriptorLength", "MakeSelfRelativeSD"):
            if name not in self._fn:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_FILE_SECURITY_SURFACE_UNBOUND",
                    "the native table this process was given has no " + name
                    + ", so the pinned owner descriptor cannot be measured")
        def unknown(reason: str) -> ServiceAdmissionUnknown:
            return ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN", reason)
        C = ctypes

        wanted = C.c_uint32(0)
        probe = self._fn["GetFileSecurityW"](C.create_unicode_buffer(path),
                                             OWNER_GROUP_DACL_QUERY, None, 0,
                                             C.byref(wanted))
        if not probe and self.last_error() != ERROR_INSUFFICIENT_BUFFER:
            raise unknown("GetFileSecurityW size probe failed: "
                          + str(self.last_error()))
        if not 20 <= int(wanted.value) <= FILE_SECURITY_MAX_BYTES:
            raise unknown("GetFileSecurityW size probe is unbounded")
        allocated = int(wanted.value)
        buffer = C.create_string_buffer(allocated)
        written = C.c_uint32(0)
        if not self._fn["GetFileSecurityW"](C.create_unicode_buffer(path),
                                            OWNER_GROUP_DACL_QUERY, buffer,
                                            allocated, C.byref(written)):
            raise unknown("GetFileSecurityW failed: " + str(self.last_error()))
        used = int(written.value)
        if not 20 <= used <= allocated:
            raise unknown("GetFileSecurityW reported a descriptor length "
                          "outside the buffer it was given")
        return self._descriptor_sha256(C.c_void_p(C.addressof(buffer)), used, unknown)

    def _descriptor_sha256(self, descriptor: Any, bound: int, unknown) -> str:
        """Canonical self-relative digest of one SECURITY_DESCRIPTOR pointer.

        Shared by the by-path (GetFileSecurityW) and by-handle (GetSecurityInfo)
        measurements so both produce the same digest the profile lane pinned:
        the format is read from the descriptor itself, a self-relative block is
        hashed at its own GetSecurityDescriptorLength, and only an absolute
        descriptor is converted.  \"bound\" is the largest length this call may
        believe about the buffer it was handed.
        """
        from ._windows_t037_native import canonical_security_descriptor_sha256
        C = ctypes
        control = C.c_uint16(0)
        sacl_present = C.c_int32(0)
        if not self._fn["GetSecurityDescriptorControl"](descriptor, C.byref(control),
                                                        C.byref(sacl_present)):
            raise unknown("GetSecurityDescriptorControl failed: "
                          + str(self.last_error()))
        flags = int(control.value)
        if flags & SECURITY_SACL_PRESENT:
            raise unknown("a SACL was reported although none was requested")
        if flags & SE_SELF_RELATIVE:
            length = int(self._fn["GetSecurityDescriptorLength"](descriptor))
            if not 20 <= length <= min(bound, FILE_SECURITY_MAX_BYTES):
                raise unknown("self-relative descriptor size is unbounded")
            block = (C.c_char * length).from_address(int(descriptor.value))
            return canonical_security_descriptor_sha256(bytes(block))
        needed = C.c_uint32(0)
        self._fn["MakeSelfRelativeSD"](descriptor, None, C.byref(needed))
        if not 20 <= int(needed.value) <= FILE_SECURITY_MAX_BYTES:
            raise unknown("MakeSelfRelativeSD probe is unbounded")
        out = C.create_string_buffer(int(needed.value))
        if not self._fn["MakeSelfRelativeSD"](descriptor, out, C.byref(needed)):
            raise unknown("MakeSelfRelativeSD failed: " + str(self.last_error()))
        return canonical_security_descriptor_sha256(bytes(out[:int(needed.value)]))

    def process_proof(self, pid: int) -> dict[str, Any]:
        """Kernel birth + image of one pid, read through its own handle."""
        C = ctypes
        if not 0 < pid < 2 ** 32:
            raise ServiceAdmissionRefused("ADMISSION_PID_UNBOUNDED", str(pid))
        handle = self._fn["OpenProcess"](PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle or handle == INVALID_HANDLE_VALUE:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PROCESS_UNKNOWN",
                "OpenProcess for the claimed owner pid failed: " + str(self.last_error()))
        try:
            times = [(C.c_uint32 * 2)() for _ in range(4)]
            if not self._fn["GetProcessTimes"](handle, *(C.byref(item) for item in times)):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_BIRTH_UNKNOWN",
                    "GetProcessTimes failed: " + str(self.last_error()))
            birth = int.from_bytes(bytes(times[0]), "little")
            buffer = C.create_unicode_buffer(32768)
            length = C.c_uint32(len(buffer))
            if not self._fn["QueryFullProcessImageNameW"](handle, 0, buffer,
                                                          C.byref(length)):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_IMAGE_UNKNOWN",
                    "QueryFullProcessImageNameW failed: " + str(self.last_error()))
            image = str(buffer.value or "")[:int(length.value)]
        finally:
            self._close_checked(handle, "owner process")
        if birth < FILETIME_EPOCH_100NS:
            raise ServiceAdmissionUnknown("ADMISSION_OWNER_BIRTH_UNKNOWN",
                                          "the owner creation time is unbounded")
        if not image:
            raise ServiceAdmissionUnknown("ADMISSION_OWNER_IMAGE_UNKNOWN",
                                          "the owner image is empty")
        return {"pid": pid, "birth_100ns": birth, "image_path": image}

    def wait(self, handle: Any, milliseconds: int) -> int:
        return int(self._fn["WaitForSingleObject"](handle, int(milliseconds)))

    def set_event(self, handle: Any) -> bool:
        return bool(self._fn["SetEvent"](handle))


class AdmissionGateApi:
    """The gate-object surface BrokerBirthAdmissionBarrier expects from its api.

    The installed gates are UNNAMED: inside this process they exist only as the
    handles the owner duplicated in.  Opening a gate by name is therefore not a
    fallback but a protocol violation, so open_event refuses rather than reaching
    for OpenEventW, and the handed handles are never closed here.
    """

    SYNCHRONIZE = SYNCHRONIZE
    EVENT_MODIFY_STATE = EVENT_MODIFY_STATE
    WAIT_OBJECT_0 = WAIT_OBJECT_0
    WAIT_TIMEOUT = WAIT_TIMEOUT
    WAIT_FAILED = WAIT_FAILED

    def __init__(self, native: WindowsAdmissionNative):
        self.native = native

    def wait(self, handle: Any, milliseconds: int) -> int:
        return self.native.wait(handle, milliseconds)

    def set_event(self, handle: Any) -> bool:
        return self.native.set_event(handle)

    def last_error(self) -> int:
        return self.native.last_error()

    def close_handle(self, handle: Any) -> None:
        # Closing a handed gate handle here would remove the owner's own view of
        # whether this process is still inside the fence; the kernel releases it
        # when the process exits.
        raise ServiceAdmissionRefused(
            "ADMISSION_GATE_HANDLE_CLOSE_FORBIDDEN",
            "handed gate handles stay open until this process exits")

    def open_event(self, name: Any, desired_mask: int) -> Any:
        raise ServiceAdmissionRefused(
            "ADMISSION_GATE_NAME_OPEN_FORBIDDEN",
            "the installed admission gates are unnamed, so a name open can only "
            "select a different object than the owner created")


# ---------------------------------------------------------------- the frame

def _is_sha(value: Any) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def validate_owner_pin(pin: Any) -> dict[str, Any]:
    """Normalize and validate one owner pin; the single shape authority.

    The pin is the independently trusted half of the owner check: who the owner
    process INSTANCE is (pid plus full-precision creation FILETIME), which image
    it runs, and what its bytes and security descriptor measured to.  It is never
    taken from the handoff frame or the wire, only from this service's own pinned
    profile/config lane.  A malformed pin is a construction-time refusal: nothing
    about the handoff has been attempted yet, so refusing here is safe.
    """
    if not isinstance(pin, Mapping) or set(pin) != OWNER_PIN_KEYS:
        raise ServiceAdmissionRefused(
            "ADMISSION_OWNER_PIN_INVALID",
            "the owner pin must carry exactly owner_pid / owner_birth_filetime_hex "
            "/ image_path / image_sha256 / image_security_sha256 from this "
            "service's pinned profile or config")
    pid = pin["owner_pid"]
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        raise ServiceAdmissionRefused("ADMISSION_OWNER_PIN_INVALID",
                                      "the pinned owner pid is not a positive DWORD")
    birth = pin["owner_birth_filetime_hex"]
    if (type(birth) is not str or _FILETIME_HEX.fullmatch(birth) is None
            or int(birth, 16) < FILETIME_EPOCH_100NS):
        raise ServiceAdmissionRefused(
            "ADMISSION_OWNER_PIN_INVALID",
            "the pinned owner creation time is not a raw 100ns FILETIME in 16 "
            "lowercase hex digits")
    image = pin["image_path"]
    # Absolute, with a parent, and NUL-free: a relative pin would be measured
    # against whatever the service's working directory happens to be, which is no
    # trust anchor at all.  Either path dialect is accepted because the pin is
    # copied verbatim out of the config this service already validated: on the
    # only host where this module reaches production, Windows, the installed value
    # is drive-rooted (ntpath.isabs), and the digest comparison -- not this shape
    # test -- is what decides trust.
    if (type(image) is not str
            or not (ntpath.isabs(image) or posixpath.isabs(image))
            or not (ntpath.dirname(image) or posixpath.dirname(image))
            or chr(0) in image):
        raise ServiceAdmissionRefused("ADMISSION_OWNER_PIN_INVALID",
                                      "the pinned owner image path is not an "
                                      "absolute path")
    for name in ("image_sha256", "image_security_sha256"):
        if not _is_sha(pin[name]):
            raise ServiceAdmissionRefused(
                "ADMISSION_OWNER_PIN_INVALID",
                "the pinned owner image digests are not lowercase sha256")
    return {"owner_pid": int(pid),
            "owner_birth_filetime_hex": str(birth),
            "image_path": str(image),
            "image_sha256": str(pin["image_sha256"]),
            "image_security_sha256": str(pin["image_security_sha256"])}


def owner_pin_from_receipt_channel(publication: Any) -> dict[str, Any]:
    """The agreed owner-pin construction: receipt_channel fields -> pin keys.

    The nested receipt_channel publication of the broker config whose CORE this
    service's profile pins carries the five values the ORIGINAL owner measured of
    itself at install time.  This function does not decide trust -- the profile
    pin on the config CORE does -- it only re-names them into the closed pin shape
    and refuses a publication that does not carry all five, so the daemon and the
    companion broker take exactly the same pin from the same source.  A caller
    with no publication gets a refusal, never a partial or defaulted pin.
    """
    if not isinstance(publication, Mapping):
        raise ServiceAdmissionRefused(
            "ADMISSION_OWNER_PIN_UNPUBLISHED",
            "this service's pinned profile/config carries no receipt_channel "
            "publication, so nothing pinned names the owner instance, its bytes "
            "or its descriptor")
    renamed = (("owner_pid", "installer_pid"),
               ("owner_birth_filetime_hex", "installer_birth_filetime_hex"),
               ("image_path", "installer_image_path"),
               ("image_sha256", "installer_image_sha256"),
               ("image_security_sha256", "installer_image_security_sha256"))
    missing = [src for dst, src in renamed if src not in publication]
    if missing:
        raise ServiceAdmissionRefused(
            "ADMISSION_OWNER_PIN_UNPUBLISHED",
            "the pinned receipt_channel publication carries no "
            + ", ".join(missing))
    return validate_owner_pin({dst: publication[src] for dst, src in renamed})


def validate_admission_frame(frame: Any, *, service_name: str, service_sid: str,
                             own: Mapping[str, Any], consumer_sha: str,
                             gate_names: Mapping[str, Any],
                             pinned_request_path: str | None = None) -> dict[str, Any]:
    """Check the frame against everything this process already pins for itself.

    Every disagreement is named so an operator can tell a wrong service identity
    from a drifted install from a plan mismatch without reading source.  Each one
    answers ServiceAdmissionUnknown: the frame already crossed the channel, the
    owner has a delivery call in flight, and a disagreement there is an ambiguous
    protocol answer (RECOVERY_REQUIRED, never replayed), not a safe refusal.
    """
    if not isinstance(frame, dict):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_MALFORMED",
                                      "the admission frame is not one JSON object")
    if not (FRAME_KEYS <= set(frame) <= FRAME_KEYS | FRAME_REQUEST_KEYS):
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_KEYS",
            "the admission frame carries " + repr(sorted(set(frame)))
            + " instead of exactly the pinned key set")
    request_sha = frame.get("bootstrap_request_sha256")
    request_path = frame.get("bootstrap_request_path")
    if pinned_request_path is None:
        if request_sha is not None or request_path is not None:
            raise ServiceAdmissionUnknown("ADMISSION_FRAME_REQUEST_PIN",
                                          "an unbound service received a request pin")
    elif (not _is_sha(request_sha) or
          (request_path is not None and
           (type(request_path) is not str or
            ntpath.normcase(request_path) != ntpath.normcase(pinned_request_path)))):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_REQUEST_PIN",
                                      "the owner request digest or path is missing or mismatched")
    if frame["protocol"] != ADMISSION_PROTOCOL:
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_PROTOCOL",
                                      "the frame speaks " + repr(frame["protocol"])
                                      + ", not " + ADMISSION_PROTOCOL)
    if frame["barrier_flag"] != BARRIER_FLAG:
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_FLAG",
                                      "the frame declares barrier flag "
                                      + repr(frame["barrier_flag"]))
    if frame["barrier_source_relpath"] != CONSUMER_SOURCE_RELPATH:
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_CONSUMER_PATH",
            "the frame names " + repr(frame["barrier_source_relpath"])
            + " as the barrier consumer, which is not the pinned shared source "
            + CONSUMER_SOURCE_RELPATH)
    if not _is_sha(frame["barrier_source_sha256"]) \
            or frame["barrier_source_sha256"] != consumer_sha:
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_CONSUMER_BYTES",
            "the frame's barrier source digest does not match the bytes this process "
            "is actually running, so the code being admitted is not the pinned code")
    if not _is_sha(frame["plan_sha256"]):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_PLAN", "plan_sha256 is not a digest")
    if frame["service_name"] != service_name:
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_SERVICE_NAME",
                                      "the frame addresses " + repr(frame["service_name"])
                                      + ", this service is " + repr(service_name))
    if frame["service_sid"] != service_sid:
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_SERVICE_SID",
                                      "the frame names a service SID other than the one "
                                      "this process pinned for itself")
    if frame["own_pid"] != own["pid"] or frame["own_birth_100ns"] != own["birth_100ns"]:
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_OWN_IDENTITY",
            "the handoff was addressed to a different process identity than this one "
            "(kernel pid and creation time), so it belongs to another instance")
    owner_pid = frame["owner_pid"]
    owner_birth = frame["owner_birth_100ns"]
    if (type(owner_pid) is not int or not 0 < owner_pid < 2 ** 32
            or owner_pid == own["pid"]):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_OWNER_PID",
                                      "the claimed owner pid is unusable or is this process")
    if (type(owner_birth) is not int
            or not FILETIME_EPOCH_100NS <= owner_birth < 2 ** 64):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_OWNER_BIRTH",
                                      "the claimed owner creation time is unbounded")
    image = frame["owner_image_path"]
    # A claimed owner image path has to be absolute, with a parent and no NUL.
    # Either path dialect passes that gate: this is a shape gate on a value the
    # frame claims, and the claim is never trusted on its own -- the owner pid
    # is named by the kernel for this pipe handle and the image is re-read from
    # that pid (then compared with the profile pin when one is present).  A
    # relative claim is still refused, because it would be measured against
    # whichever working directory the service happens to have.
    if (type(image) is not str
            or not (ntpath.isabs(image) or posixpath.isabs(image))
            or not (ntpath.dirname(image) or posixpath.dirname(image))
            or "\x00" in image):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_OWNER_IMAGE",
                                      "the claimed owner image path is not an absolute path")
    bindings = frame["bindings"]
    if (not isinstance(bindings, dict) or set(bindings) != set(FRAME_ROLES)
            or any(bindings[role] != gate_names[role] for role in FRAME_ROLES)):
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_BINDINGS",
            "the binding tokens are not the owner derivation of this plan digest for "
            "this service name, so the frame describes another barrier instance")
    handles = frame["handles"]
    if not isinstance(handles, dict) or set(handles) != set(FRAME_ROLES):
        raise ServiceAdmissionUnknown("ADMISSION_FRAME_HANDLES",
                                      "the frame must carry exactly one handle per role")
    values = [handles[role] for role in FRAME_ROLES]
    if (any(type(value) is not int or not 0 < value <= 0xFFFFFFFFFFFFFFFF
            for value in values)
            or len({value for value in values}) != len(values)):
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_HANDLES",
            "a handed gate handle is not a bounded value or two roles share one object")
    return {"owner_pid": owner_pid, "owner_birth_100ns": owner_birth,
            "owner_image_path": image, "plan_sha256": frame["plan_sha256"],
            "bootstrap_request_sha256": request_sha,
            "bindings": dict(bindings),
            "handles": {role: int(handles[role]) for role in FRAME_ROLES}}


class WindowsServiceStartupAdmission:
    """The in-service half of the owner's admission fence.

    One instance per service process.  It is constructed with the identity the
    service pinned for itself (name plus read-back service SID) and a
    barrier_builder that returns the pinned barrier object for the frame's
    integration record -- in both installed services that is
    BrokerBirthAdmissionBarrier, which runs its own validation of protocol,
    roles, right split and gate-name derivation a second time on the record.

    The state machine is small and one-way:

        CLOSED     proofs incomplete -> every host effect refused
        CONFIRMED  every proof held and the owner asserted ADMIT -> effects allowed
        FROZEN     the owner asserted CLOSE -> new effects refused
        DRAINED    in-flight work finished and DRAINED asserted exactly once
        REFUSED    a proof disagreed -> latched, effects refused forever
        UNKNOWN    a native answer is ambiguous -> latched, effects refused forever

    No transition is ever retried, and a REFUSED or UNKNOWN process never serves
    another host effect.

WHERE THE REFUSED / UNKNOWN LINE IS DRAWN
  REFUSED is reserved for a decision this process can make without touching the
  handoff at all: its own launch command, its own pinned service identity, its
  own source bytes, a misuse of the gate api, or an effect request that is turned
  away before any work starts.  Those are safe to report as refusals because
  nothing on the other side is left mid-exchange.
  Everything at or past the channel boundary -- a CreateFileW/ReadFile/WriteFile
  answer, a frame that disagrees with anything this process pins, a kernel pid /
  creation-time / image mismatch, a gate wait that failed, a barrier that cannot
  honour its gates, an admit that never came, a drain that did not settle --
  answers ServiceAdmissionUnknown, because the owner already has a delivery call
  in flight and its state is now ambiguous: RECOVERY_REQUIRED, safe_retry=false,
  and never replayed from this side.  A refused identity or IPC boundary is
  therefore never reported as a retryable ordinary failure.
    """

    def __init__(self, *, native, service_name, service_sid, barrier_builder,
                 gate_api=None, channel=None, channel_limit_s=CHANNEL_LIMIT_S,
                 admit_limit_s=ADMIT_LIMIT_S, drain_limit_s=DRAIN_LIMIT_S,
                 sleep=time.sleep, inflight_observer=None, owner_pin=None,
                 pinned_request_path=None):
        if type(service_name) is not str or not service_name or "\\" in service_name:
            raise ServiceAdmissionRefused("ADMISSION_SERVICE_NAME_INVALID",
                                          "the pinned service name is unusable")
        if type(service_sid) is not str or re.fullmatch(r"S-\d(-\d+)+", service_sid) is None:
            raise ServiceAdmissionRefused("ADMISSION_SERVICE_SID_INVALID",
                                          "the pinned service SID is not a SID")
        if not callable(barrier_builder):
            raise ServiceAdmissionRefused("ADMISSION_BARRIER_BUILDER_UNBOUND",
                                          "no barrier builder was supplied, so nothing "
                                          "would honour the gates it is handed")
        # The owner image pin must come from the service's own pinned
        # profile/config lane (never from the frame, never from the wire).
        # Supplying it makes the owner check independent of the frame's claim:
        # the image path is the one the profile pins, and its bytes and
        # descriptor are measured against what the profile lane recorded.
        # Without a pin the owner is still proven kernel-to-kernel, but only
        # cross-checked against the frame's claim, and proofs never claim
        # owner_pinned.
        if owner_pin is None:
            self.owner_pin = None
        else:
            # One validator for every caller: the daemon and the
            # companion broker both build the pin with
            # owner_pin_from_receipt_channel.
            self.owner_pin = validate_owner_pin(owner_pin)
        # The one private host-control request path the daemon startup wiring
        # deferred for THIS process.  It is only a pin when supplied: a
        # barrier launch whose live command line carries the request switch
        # must name exactly this path in the token after the switch, and a
        # receiver constructed without one (the companion broker) can never
        # accept that switch at all.  Nothing here runs the request: this
        # receiver only proves the launch command and gates the effects.
        if pinned_request_path is None:
            self.pinned_request_path = None
        else:
            if (type(pinned_request_path) is not str or not pinned_request_path
                    or '"' in pinned_request_path
                    or any(character in pinned_request_path
                           for character in ("\r", "\n", "\t"))):
                raise ServiceAdmissionRefused(
                    "ADMISSION_REQUEST_PATH_INVALID",
                    "the deferred request path is not a clean path token")
            self.pinned_request_path = ntpath.normcase(pinned_request_path)
        self.native = native
        self.gate_api = gate_api if gate_api is not None else AdmissionGateApi(native)
        self.service_name = service_name
        self.service_sid = service_sid
        self.barrier_builder = barrier_builder
        self.channel = channel if channel is not None else admission_channel_name(service_name)
        self.channel_limit_s = float(channel_limit_s)
        self.admit_limit_s = float(admit_limit_s)
        self.drain_limit_s = float(drain_limit_s)
        self.sleep = sleep
        # The host's own in-flight bookkeeping, when it has any: the daemon counts
        # its serialized control dispatches and worker admissions this way, so the
        # drain waits on the loop semantics that already exist rather than on a
        # parallel second set of counters.
        self.inflight_observer = inflight_observer
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._slots: set[int] = set()
        self._next_slot = 0
        self._drain_answer: dict[str, Any] | None = None
        # Exactly one drain attempt may be live at a time: the CLOSE watcher and
        # the stop path both call the drain, and a second SetEvent(DRAINED) -- or a
        # retry after an ambiguous one -- would be a protocol lie.
        self._drain_in_progress = False
        self._close_observed = False
        self._stop = threading.Event()
        self._threads = []
        self._barrier = None
        self._channel_handle = None
        self._state = STATE_CLOSED
        self._reason = "constructed: no admission proof has been made yet"
        self.plan_sha256 = None
        self.owner = {}
        self.proofs = {
            "argv_barrier_flag": False, "argv_no_autostart_flag": False,
            "argv_autostart_request_pinned": False,
            "consumer_bytes": False, "channel_peer": False, "frame": False,
            "own_identity": False, "owner_birth_and_image": False,
            "gate_rights": False, "reported": False, "admitted": False}

    # ------------------------------------------------------------ state reads

    @property
    def required(self):
        """A constructed receiver is always required: there is no opt-out path."""
        return True

    @property
    def state(self):
        with self._lock:
            return self._state

    def effects_allowed(self):
        return self.state == STATE_CONFIRMED

    def latch(self, state, reason):
        with self._lock:
            if self._state in (STATE_REFUSED, STATE_UNKNOWN, STATE_DRAINED):
                return
            self._state = state
            self._reason = reason
            # State is watched (await_admission_open), so a settled state is
            # announced on the same condition the drain uses.  Waking waiters
            # changes no decision: they re-read the latched state under the
            # same lock.
            self._condition.notify_all()

    def await_admission_open(self, *, limit_s):
        """Watch this fence settle open or closed, exactly once, bounded.

        The pinned post-admission request route uses this instead of guessing
        a sleep: it returns CONFIRMED the moment the owner's ADMIT gate is
        answered, or the terminal REFUSED / UNKNOWN / FROZEN / DRAINED state
        when the fence will not open.  A CLOSED timeout is reported honestly
        as unsettled: nothing was dispatched and this method is never retried
        by the request route, so at most one dispatch can ever follow.
        """
        bound = float(limit_s)
        if not 0.0 < bound <= 3600.0:
            raise ServiceAdmissionRefused("ADMISSION_AWAIT_BOUND_INVALID",
                                          "the admission wait bound is outside its range")
        deadline = time.monotonic() + bound
        with self._condition:
            while True:
                state = self._state
                if state != STATE_CLOSED:
                    return {"open": state == STATE_CONFIRMED, "state": state,
                            "reason": self._reason, "settled": True,
                            "safe_retry": False}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"open": False, "state": state,
                            "reason": "the fence stayed " + state + " without settling "
                                      "within " + str(bound) + "s; nothing was dispatched "
                                      "and no automatic replay is attempted",
                            "settled": False, "safe_retry": False}
                self._condition.wait(min(remaining, POLL_S))

    def status(self):
        with self._lock:
            state = self._state
            reason = self._reason
        barrier = self._barrier
        return {"state": state, "reason": reason,
                "effects_allowed": state == STATE_CONFIRMED,
            # An UNKNOWN fence is not a closed door: it is an answer this process
            # cannot complete, and it needs operator recovery.  Callers must put
            # this on the wire instead of a plain retryable failure.
            "recovery": ("RECOVERY_REQUIRED" if state == STATE_UNKNOWN
                         else "NOT_APPLICABLE"),
            "safe_retry": False,
                "close_observed": self._close_observed,
                "inflight_effects": self.inflight_effects(),
                "inflight_births": self._barrier_inflight(),
                "drain_answer": (None if self._drain_answer is None
                                 else dict(self._drain_answer)),
                "protocol": ADMISSION_PROTOCOL, "barrier_flag": BARRIER_FLAG,
                "consumer_source_relpath": CONSUMER_SOURCE_RELPATH,
                "service_name": self.service_name, "service_sid": self.service_sid,
                "plan_sha256": self.plan_sha256, "owner": dict(self.owner),
                "proofs": dict(self.proofs),
                "barrier": None if barrier is None else {
                    "pinning": getattr(barrier, "pinning", None),
                    "pinned": bool(getattr(barrier, "pinned", False)),
                    "reported": bool(getattr(barrier, "reported", False)),
                    "frozen": bool(getattr(barrier, "frozen", False)),
                    "inflight_births": int(barrier.inflight()) if hasattr(barrier, "inflight") else None,
                    "drained_acknowledged": bool(getattr(barrier, "drained_acknowledged", False))},
                "unknown_close_retained": len(self.native.unknown_close_retained)}

    # ----------------------------------------------------------- the proofs

    # ------------------------------------------------------ effect accounting

    def open_effect(self, kind: str) -> int:
        """Take one host-effect slot; refused unless the fence is open.

        The state check and the take happen under one lock, so a CLOSE observed by
        the drain cannot slip between them: once FROZEN is latched no new effect
        can start, and any effect that already holds a slot stays counted until it
        releases.  A refusal here means no effect was attempted, which is the only
        place in this module where "refused" is honest about a dangerous operation:
        nothing reached the host and nothing reached the owner.  The refusal still
        says whether the fence was simply shut or is itself in doubt, because the
        caller has to answer RECOVERY_REQUIRED rather than a routine refusal in
        that case.
        """
        with self._condition:
            if self._state != STATE_CONFIRMED:
                unknown = self._state == STATE_UNKNOWN
                raise ServiceAdmissionRefused(
                    "ADMISSION_EFFECT_FENCE_UNKNOWN" if unknown
                    else "ADMISSION_EFFECT_CLOSED",
                    "the startup fence is " + self._state + ", so " + str(kind)
                    + " refuses before any effect is attempted"
                    + ("; that fence state is itself ambiguous and needs operator "
                       "recovery, not a retry" if unknown else ""))
            self._next_slot += 1
            self._slots.add(self._next_slot)
            return self._next_slot

    def close_effect(self, slot: int) -> None:
        """Release one host-effect slot; an unknown slot is simply not counted.

        Releasing is idempotent by design: a dispatch that answered UNKNOWN on the
        wire still has to give its slot back, and no accounting error here may
        turn into a stuck drain.
        """
        with self._condition:
            self._slots.discard(int(slot))
            self._condition.notify_all()

    def inflight_effects(self) -> int:
        """Slots this receiver holds plus whatever the host loop still counts."""
        with self._condition:
            slots = len(self._slots)
        observer = self.inflight_observer
        if observer is None:
            return slots
        try:
            seen = int(observer())
        except BaseException:
            # An observer that cannot answer is not a zero: the drain keeps
            # waiting and latches UNKNOWN at its deadline rather than pretending
            # the host is quiet.
            return slots + 1
        return slots + max(0, seen)

    def _barrier_inflight(self) -> int:
        barrier = self._barrier
        if barrier is None or not hasattr(barrier, "inflight"):
            return 0
        try:
            return int(barrier.inflight())
        except BaseException:
            return 1

    # ----------------------------------------------------------- the proofs

    def _prove_own_command_line(self):
        line = self.native.command_line()
        if flag_token(BARRIER_FLAG).search(line) is None:
            raise ServiceAdmissionRefused(
                "ADMISSION_BARRIER_FLAG_ABSENT",
                "this process' own launch command does not carry " + BARRIER_FLAG
                + ", so nothing pinned selects the admission-aware code path")
        self.proofs["argv_barrier_flag"] = True
        value = request_flag_value(line)
        if value is None:
            self.proofs["argv_no_autostart_flag"] = True
            return
        # The request switch shares this launch with the barrier.  That is the
        # post-admission request shape ONLY when the token after the switch
        # names exactly the path this process' startup wiring deferred: the
        # deferring code lives in the pinned consumer image this frame had to
        # match byte for byte, and no effect can pass this receiver until
        # CONFIRMED, so nothing -- children included -- can run before the
        # fence.  Any other appearance stays refused: no usable value token, a
        # different path than the wiring deferred, or no deferred wiring at
        # all (a companion broker start has no request lane).
        pinned = self.pinned_request_path
        if pinned is None:
            raise ServiceAdmissionRefused(
                "ADMISSION_AUTOSTART_FLAG_PRESENT",
                "the launch command carries " + FORBIDDEN_AUTOSTART_FLAG
                + " but this process deferred no request path, so the switch"
                " could only run a private request (children included) before"
                " any fence could bind")
        if not value or ntpath.normcase(value) != pinned:
            raise ServiceAdmissionRefused(
                "ADMISSION_AUTOSTART_REQUEST_UNPINNED",
                "the request switch in this launch command does not name the"
                " exact request path this process' startup wiring deferred, so"
                " the pinned request is not fully pinned and nothing is run")
        self.proofs["argv_autostart_request_pinned"] = True

    def _open_channel(self):
        """Wait for the owner's channel to exist; waiting is not a retried effect.

        The native answer distinguishes the two codes that genuinely mean "not
        open yet" (None) from every other CreateFileW failure, which is raised as
        UNKNOWN and never loops.  The deadline itself is UNKNOWN too: this side
        kept trying to reach an owner that never answered, which is exactly the
        ambiguous case the owner's recovery route has to see -- not a routine
        refusal it might assume a retry would fix.  There is never a second round
        after the deadline.
        """
        deadline = time.monotonic() + self.channel_limit_s
        attempts = 0
        while True:
            attempts += 1
            handle = self.native.open_admission_channel(self.channel)
            if handle is not None:
                self._channel_handle = handle
                return handle
            if self._stop.is_set() or time.monotonic() >= deadline:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_CHANNEL_TIMEOUT",
                    "the owner's admission channel never opened: " + str(attempts)
                    + " CreateFileW attempt(s) answered not-yet-open within "
                    + str(self.channel_limit_s) + "s")
            self.sleep(POLL_S)

    def _prove_owner_process(self, owner_pid, owner_birth, owner_image):
        peer = self.native.channel_server_pid(self._channel_handle)
        if peer != owner_pid:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PID_MISMATCH",
                "the kernel says the pipe server is pid " + str(peer)
                + ", the frame claims " + str(owner_pid))
        self.proofs["channel_peer"] = True
        proof = self.native.process_proof(owner_pid)
        if proof["birth_100ns"] != owner_birth:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_BIRTH_MISMATCH",
                "pid " + str(owner_pid) + " was created at " + str(proof["birth_100ns"])
                + " (100ns), not the " + str(owner_birth) + " the frame claims, so the "
                "pid was recycled between the claim and this read")
        if ntpath.normcase(proof["image_path"]) != ntpath.normcase(owner_image):
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_IMAGE_MISMATCH",
                "pid " + str(owner_pid) + " runs " + proof["image_path"]
                + ", not the image the frame claims")
        self.proofs["owner_birth_and_image"] = True
        self.owner = {"pid": owner_pid, "birth_100ns": owner_birth,
                      "image_path": proof["image_path"]}

    def _verify_owner_pin(self):
        """Check the kernel-measured owner against this service's own pin.

        Nothing here trusts the frame: the pid was named by the kernel for
        THIS client handle, the birth and image come from kernel reads of that
        pid, and the digests below are re-measured from the pinned image.  The
        frame's owner claims were already cross-checked against the kernel and
        are never inputs to this method.  A pin disagreement sits past the
        handoff boundary, so it is UNKNOWN (RECOVERY_REQUIRED), never a
        retryable refusal.

        The pinned pid and full-precision birth are checked first, because the
        pin identifies a process INSTANCE: an impostor running the same pinned
        bytes with the same image path is still not the owner the profile
        measured, and the receipt authority's lane applies the same rule.
        """
        pin = self.owner_pin
        if self.owner["pid"] != pin["owner_pid"]:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_PID_MISMATCH",
                "the kernel names pid " + str(self.owner["pid"]) + " as the server of "
                "this admission pipe, but this service's pinned profile names pid "
                + str(pin["owner_pid"]) + " as the install-session owner, so the "
                "handoff did not come from the pinned process instance")
        if self.owner["birth_100ns"] != int(pin["owner_birth_filetime_hex"], 16):
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_BIRTH_MISMATCH",
                "pid " + str(self.owner["pid"]) + " was created at "
                + str(self.owner["birth_100ns"]) + " (100ns), but this service's "
                "pinned profile names " + pin["owner_birth_filetime_hex"] + " for the "
                "owner instance, so that pid was recycled into a different process")
        if ntpath.normcase(self.owner["image_path"]) != ntpath.normcase(pin["image_path"]):
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_MISMATCH",
                "the kernel says the owner runs " + self.owner["image_path"]
                + ", but this service's pinned profile names " + pin["image_path"]
                + ", so the handoff did not come from the installed owner")
        measured, measured_sd = self._pinned_image_digests(pin["image_path"])
        if measured != pin["image_sha256"]:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_HASH_MISMATCH",
                "the bytes at the pinned owner image path do not match the digest "
                "this service's profile pinned, so the code being admitted is "
                "not the installed code the profile measured")
        if measured_sd != pin["image_security_sha256"]:
            raise ServiceAdmissionUnknown(
                "ADMISSION_OWNER_PIN_IMAGE_SECURITY_MISMATCH",
                "the security descriptor now on the pinned owner image differs "
                "from the descriptor digest this service's profile pinned")
        self.proofs["owner_pinned"] = True

    def _pinned_image_digests(self, path: str) -> tuple[str, str]:
        """Content and descriptor digest of the pinned image, from ONE handle.

        A plain open(path) tells this process nothing about what it measured: the
        object can be replaced or renamed mid-read, the read is unbounded, and the
        descriptor read is a second, unrelated lookup.  This route holds one
        handle the seam opened read-only with a share mask that refuses write and
        delete, opens with FILE_FLAG_OPEN_REPARSE_POINT so a link is not followed,
        takes the size from the handle and refuses anything above IMAGE_MAX_BYTES,
        hashes exactly that many bytes, refuses a hard-link count other than 1
        (the same bytes could then be renamed under a name no pin mentions),
        re-reads the handle information afterwards and requires the object to be
        the same one it started with, requires nothing to follow the declared
        size, and only then reads the descriptor through that same handle.  A seam
        without this surface is a refusal (UNKNOWN) -- never a partial check.
        """
        for name in ("open_pinned_image", "pinned_image_info", "read_pinned_image",
                     "pinned_image_security_sha256", "close_pinned_image"):
            if not callable(getattr(self.native, name, None)):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_MEASUREMENT_UNBOUND",
                    "the native seam this process was given has no " + name
                    + ", so the pinned owner image cannot be measured as one "
                    "object; a pin is never answered from a weaker read")
        handle = self.native.open_pinned_image(path)
        try:
            first = self.native.pinned_image_info(handle)
            if not isinstance(first, dict):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                    "the pinned image information is not a closed answer")
            size = first.get("size_bytes")
            if type(size) is not int or not 0 < size <= IMAGE_MAX_BYTES:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_IMAGE_SIZE_UNKNOWN",
                    "the pinned owner image reports no bounded size")
            if first.get("hard_links") != 1:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_IMAGE_ALIASED",
                    "the pinned owner image object carries "
                    + str(first.get("hard_links")) + " hard links, so the bytes "
                    "measured here are not reachable only through the pinned name")
            for key in ("volume_serial", "file_id", "last_write_100ns"):
                if first.get(key) is None:
                    raise ServiceAdmissionUnknown(
                        "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                        "the pinned image information has no " + key)
            digest = hashlib.sha256()
            measured_bytes = 0
            while measured_bytes < size:
                want = min(IMAGE_READ_CHUNK_BYTES, size - measured_bytes)
                chunk = self.native.read_pinned_image(handle, want)
                if not isinstance(chunk, bytes) or len(chunk) > want:
                    raise ServiceAdmissionUnknown(
                        "ADMISSION_OWNER_PIN_IMAGE_UNKNOWN",
                        "a pinned image read answered outside the bound it was given")
                if not chunk:
                    raise ServiceAdmissionUnknown(
                        "ADMISSION_OWNER_PIN_IMAGE_SHORT_READ",
                        "the pinned owner image ended after " + str(measured_bytes)
                        + " of " + str(size) + " bytes, so what was hashed is not "
                        "the object the profile measured")
                digest.update(chunk)
                measured_bytes += len(chunk)
            if self.native.read_pinned_image(handle, 1):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_IMAGE_CHANGED",
                    "the pinned owner image grew behind this handle during the read")
            after = self.native.pinned_image_info(handle)
            if after != first:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_OWNER_PIN_IMAGE_CHANGED",
                    "the object behind the pinned image handle is not the same "
                    "object before and after the digest, so the digest is not about "
                    "one measured object")
            measured_sd = self.native.pinned_image_security_sha256(handle)
        finally:
            # Exactly once, whatever happened above; a refused release is
            # UNKNOWN and is never attempted a second time.
            self.native.close_pinned_image(handle)
        return digest.hexdigest(), measured_sd

    # ----------------------------------------------------------- the sequence

    def start(self):
        """Run the receive sequence off the service's own startup path."""
        thread = threading.Thread(target=self._run, name="w30-admission-receive",
                                  daemon=True)
        self._threads.append(thread)
        thread.start()

    def _run(self):
        try:
            self.receive()
        except ServiceAdmissionRefused as exc:
            self.latch(STATE_REFUSED, exc.code + ": " + exc.message)
        except ServiceAdmissionUnknown as exc:
            self.latch(STATE_UNKNOWN, exc.code + ": " + exc.message)
        except BaseException as exc:
            # A service process must not die inside the receiver: an unexpected
            # answer is latched UNKNOWN, which refuses every effect.
            self.latch(STATE_UNKNOWN, "ADMISSION_RECEIVE_UNKNOWN: " + type(exc).__name__)

    def receive(self):
        with self._lock:
            if self._state != STATE_CLOSED:
                return self.status()
        # A failure latches here, not only in the thread wrapper: the service that
        # calls receive() synchronously must end in the same terminal state as one
        # that runs it on the startup thread.
        try:
            return self._receive_sequence()
        except ServiceAdmissionRefused as exc:
            self.latch(STATE_REFUSED, exc.code + ": " + exc.message)
            raise
        except ServiceAdmissionUnknown as exc:
            self.latch(STATE_UNKNOWN, exc.code + ": " + exc.message)
            raise
        except BaseException as exc:
            self.latch(STATE_UNKNOWN, "ADMISSION_RECEIVE_UNKNOWN: " + type(exc).__name__)
            raise

    def _receive_sequence(self):
        """Prove the handoff, adopt the gates, report, then wait for ADMIT."""
        self._prove_own_command_line()
        own = self.native.own_identity()
        self.proofs["own_identity"] = True
        base_name, consumer_sha = consumer_source_sha256()
        if base_name != CONSUMER_BASENAME:
            raise ServiceAdmissionRefused(
                "ADMISSION_CONSUMER_SOURCE_PATH",
                "this process loaded " + base_name + " as the barrier consumer, not "
                + CONSUMER_BASENAME)
        self.proofs["consumer_bytes"] = True
        handle = self._open_channel()
        raw = self.native.read_channel_frame(handle)
        frame = _parse_frame(raw)
        names = _binding_forecast(frame, self.service_name)
        checked = validate_admission_frame(frame, service_name=self.service_name,
                                           service_sid=self.service_sid, own=own,
                                           consumer_sha=consumer_sha, gate_names=names,
                                           pinned_request_path=self.pinned_request_path)
        self.proofs["frame"] = True
        self.plan_sha256 = checked["plan_sha256"]
        self._prove_owner_process(checked["owner_pid"], checked["owner_birth_100ns"],
                                  checked["owner_image_path"])
        if self.owner_pin is not None:
            self._verify_owner_pin()
        self._owner_approved_bootstrap_sha256 = checked["bootstrap_request_sha256"]
        record = {"protocol": ADMISSION_PROTOCOL, "service_name": self.service_name,
                  "service_sid": self.service_sid, "plan_sha256": checked["plan_sha256"],
                  "barrier_flag": BARRIER_FLAG,
                  "barrier_source_relpath": CONSUMER_SOURCE_RELPATH,
                  "barrier_source_sha256": consumer_sha}
        barrier = self._build_barrier(record)
        barrier.adopt_handed_handles(checked["handles"])
        barrier.verify_handed_rights()
        self.proofs["gate_rights"] = True
        self._barrier = barrier
        # The acknowledgement is what lets the owner's delivery call return; the
        # owner only proceeds to await_report and admit once this frame came back.
        self.native.write_channel_ack(handle, _ack_frame(checked["plan_sha256"]))
        # The consumer owns this client handle.  The exchange is complete once
        # the kernel accepted the acknowledgement, so the handle is released
        # here, exactly once; a refused close is an unproven release (UNKNOWN,
        # retained, never repeated) and stops the sequence rather than letting
        # the service report into a channel it no longer controls.
        self._channel_handle = None
        self.native.close_admission_channel(handle)
        barrier.report_barrier_arrived()
        self.proofs["reported"] = True
        self._await_admit(barrier)
        self.latch(STATE_CONFIRMED, "the owner asserted ADMIT for this proven process")
        watcher = threading.Thread(target=self._watch_close, name="w30-admission-close",
                                   daemon=True)
        self._threads.append(watcher)
        watcher.start()
        return self.status()

    def _build_barrier(self, record):
        barrier = self.barrier_builder(record)
        for name in ("adopt_handed_handles", "verify_handed_rights",
                     "report_barrier_arrived", "freeze_and_drain", "inflight"):
            if not callable(getattr(barrier, name, None)):
                raise ServiceAdmissionUnknown(
                    "ADMISSION_BARRIER_SHAPE_INVALID",
                    "the barrier this service built has no " + name
                    + ", so the handed gates would not be honoured")
        return barrier

    def _await_admit(self, barrier):
        deadline = time.monotonic() + self.admit_limit_s
        while True:
            answer = self.gate_api.wait(barrier.handles["admit"], int(POLL_S * 1000))
            if answer == WAIT_OBJECT_0:
                self.proofs["admitted"] = True
                return
            if answer == WAIT_FAILED:
                raise ServiceAdmissionUnknown(
                    "ADMISSION_GATE_WAIT_UNKNOWN",
                    "waiting the ADMIT gate failed: " + str(self.gate_api.last_error()))
            if answer != WAIT_TIMEOUT:
                raise ServiceAdmissionUnknown("ADMISSION_GATE_WAIT_UNKNOWN",
                                              "the ADMIT wait answered " + str(answer))
            if self._stop.is_set() or time.monotonic() >= deadline:
                # The acknowledgement and REPORT already travelled, so the owner
                # cannot be told "nothing happened": its half is mid-exchange.
                raise ServiceAdmissionUnknown(
                    "ADMISSION_NOT_OPEN",
                    "the owner never asserted ADMIT within " + str(self.admit_limit_s)
                    + "s, so no host effect may run")
            self.sleep(POLL_S)

    def _watch_close(self):
        """Drain and acknowledge the fence while this process is still alive.

        The owner asserts CLOSE and waits for DRAINED BEFORE it asks the SCM to
        stop, so the acknowledgement cannot wait for a shutdown hook: it happens
        here, on the watcher thread, with the service still serving.  The order is
        the one the owner's stop route expects -- freeze new work, let everything
        already started finish, then assert DRAINED exactly once.
        """
        barrier = self._barrier
        while not self._stop.is_set():
            answer = self.gate_api.wait(barrier.handles["close"], int(POLL_S * 1000))
            if answer == WAIT_OBJECT_0:
                with self._lock:
                    self._close_observed = True
                self._drain_and_ack(reason="the owner asserted CLOSE")
                return
            if answer == WAIT_FAILED:
                self.latch(STATE_UNKNOWN, "ADMISSION_GATE_WAIT_UNKNOWN: "
                           + str(self.gate_api.last_error()))
                return
            if answer != WAIT_TIMEOUT:
                self.latch(STATE_UNKNOWN, "ADMISSION_GATE_WAIT_UNKNOWN: answered "
                           + str(answer))
                return

    def stop_watchers(self):
        self._stop.set()

    def _drain_and_ack(self, *, reason: str, limit_s=None):
        """Freeze, wait out everything already started, then ack DRAINED once.

        Two counts have to reach zero, each read from whoever owns the accounting:
        the effect slots this receiver handed out (plus whatever the host's own
        loop still counts through inflight_observer), and the birth-admission
        tickets the barrier issued.  New slots are refused the moment FROZEN is
        latched, so the wait terminates rather than chasing new work.  If it does
        not terminate inside the bound the answer is UNKNOWN: never a DRAINED that
        was not observed, and never a thaw or a retry.

        The CLOSE watcher and a stop that arrives first can reach this at the same
        moment.  Only one of them runs the attempt; the other waits and is handed
        the same recorded answer marked ALREADY, so SetEvent(DRAINED) is tried at
        most once per process and a failed attempt is never tried again.
        """
        bound = self.drain_limit_s if limit_s is None else float(limit_s)
        self.latch(STATE_FROZEN, reason)
        with self._condition:
            while True:
                if self._drain_answer is not None:
                    answer = dict(self._drain_answer)
                    answer["acknowledged"] = ("ALREADY" if answer.get("drained")
                                              else answer.get("acknowledged"))
                    return answer
                if not self._drain_in_progress:
                    self._drain_in_progress = True
                    break
                self._condition.wait(POLL_S)
        try:
            try:
                answer = self._drain_once(reason=reason, bound=bound)
            except BaseException as exc:
                # _drain_once raised before recording any answer (an observer,
                # latch or accounting failure): the attempt is ambiguous by
                # construction.  One UNKNOWN answer is recorded, no SetEvent is
                # assumed to have travelled, and the finally below still
                # releases the single-flight marker so a racing caller is never
                # stranded waiting on an answer that will not come.  Nothing
                # retries.
                cause = str(getattr(exc, "code", None) or type(exc).__name__)
                self.latch(STATE_UNKNOWN, "ADMISSION_DRAIN_UNKNOWN: " + cause)
                answer = _unknown_answer(cause)
        finally:
            with self._condition:
                self._drain_in_progress = False
                self._drain_answer = answer
                self._condition.notify_all()
        return dict(answer)

    def _drain_once(self, *, reason: str, bound: float) -> dict[str, Any]:
        """The single drain attempt; writes no answer and never retries itself."""
        deadline = time.monotonic() + bound
        while True:
            effects = self.inflight_effects()
            births = self._barrier_inflight()
            if effects == 0 and births == 0:
                break
            if self._stop.is_set() or time.monotonic() >= deadline:
                self.latch(STATE_UNKNOWN,
                           "ADMISSION_DRAIN_UNKNOWN: " + str(effects)
                           + " host effect(s) and " + str(births)
                           + " birth admission(s) were still in flight")
                return _unknown_answer("inflight still non-zero",
                                       inflight_effects=effects,
                                       inflight_births=births)
            self.sleep(POLL_S)
        barrier = self._barrier
        try:
            answer = dict(barrier.freeze_and_drain(
                limit_s=max(0.0, deadline - time.monotonic())))
        except BaseException as exc:
            cause = str(getattr(exc, "code", None) or type(exc).__name__)
            self.latch(STATE_UNKNOWN, "ADMISSION_DRAIN_UNKNOWN: " + cause)
            return _unknown_answer(cause)
        answer["inflight_effects"] = 0
        answer["inflight_births"] = 0
        acknowledged = answer.get("acknowledged")
        protocol = answer.get("protocol")
        if (answer.get("drained") is not True
                or acknowledged not in (None, "ONCE", "ALREADY")
                or (protocol is not None and protocol != ADMISSION_PROTOCOL)
                or not bool(getattr(barrier, "drained_acknowledged", False))):
            # A dict that merely says "drained" is not a drain.  The DRAINED
            # gate assert has to have really travelled (the barrier owns that
            # flag), the answer must not contradict the protocol, and an
            # answer that never names its acknowledgement (or contradicts the
            # pinned protocol) is ambiguous by construction.  Latch UNKNOWN --
            # never announce a closed fence the barrier did not close, and
            # never try a second SetEvent to fix it.
            self.latch(STATE_UNKNOWN,
                       "ADMISSION_DRAIN_UNKNOWN: the barrier drain answer was "
                       "not a closed DRAINED success")
            return _unknown_answer("barrier answer not a closed DRAINED success",
                                   barrier_acknowledged=bool(
                                       getattr(barrier, "drained_acknowledged", False)),
                                   barrier_answer=answer)
        self.latch(STATE_DRAINED,
                   "host effects and birth admissions drained; DRAINED asserted once")
        return answer

    def drain_answer(self):
        """The answer this process gave for the drain, or None while it runs."""
        with self._lock:
            answer = self._drain_answer
        return None if answer is None else dict(answer)

    def ack_drain(self, *, limit_s=None):
        """The stop-path view of the same drain: never a second DRAINED assert.

        The normal route already ran on CLOSE while the process was alive.  A stop
        that arrives first still gets an honest answer: freeze, drain, assert once.
        A CLOSE that never arrived means the barrier itself refuses, which latches
        UNKNOWN: the service does not claim an empty fence the owner never closed.
        """
        with self._lock:
            state = self._state
            reason = self._reason
            barrier = self._barrier
        if state == STATE_DRAINED:
            return {"drained": True, "acknowledged": "ALREADY", "state": STATE_DRAINED}
        if barrier is None:
            # Nothing was ever adopted, so there is no gate to assert at all; that
            # is the primary fact and it is stated before any drain wording.
            raise ServiceAdmissionRefused(
                "ADMISSION_NEVER_ADMITTED" if state == STATE_REFUSED
                else "ADMISSION_BARRIER_UNBOUND",
                "no barrier was ever adopted by this process (it is " + state + "), so "
                "there is nothing to drain and no DRAINED gate to assert",
                safe_retry=False)
        if state == STATE_UNKNOWN:
            # The first attempt already gave an ambiguous answer.  Trying again
            # could assert DRAINED behind a SetEvent whose fate is unknown, so this
            # refuses the retry while the recorded state stays UNKNOWN.
            raise ServiceAdmissionRefused(
                "ADMISSION_DRAIN_NOT_REPLAYABLE",
                "this process already answered the drain ambiguously while " + reason
                + "; a second DRAINED attempt is forbidden and the fence needs "
                "operator recovery", safe_retry=False)
        if state == STATE_REFUSED:
            raise ServiceAdmissionRefused(
                "ADMISSION_NEVER_ADMITTED",
                "this process was " + state + " (" + reason
                + "), so it never entered the fence and may not acknowledge a drain")
        answer = self._drain_and_ack(
            limit_s=limit_s, reason="stop requested before CLOSE was observed")
        if answer.get("drained") is not True:
            raise ServiceAdmissionUnknown(
                str(answer.get("code")),
                "the drain answer was ambiguous: "
                + str(answer.get("cause_code")) + " " + str(answer.get("code")))
        return answer


def _parse_frame(raw: bytes) -> Any:
    import json
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ServiceAdmissionUnknown(
            "ADMISSION_FRAME_UNPARSEABLE",
            "the admission frame is not one UTF-8 JSON object") from None


def _unknown_answer(cause_code: str, **extra) -> dict[str, Any]:
    """One ambiguous answer shape, in the host-change vocabulary the daemon uses."""
    answer = {"drained": False, "safe_retry": False, "code": "ADMISSION_DRAIN_UNKNOWN",
              "cause_code": cause_code, "execution_state": "UNKNOWN",
              "host_change_state": "RECOVERY_REQUIRED", "replayed": False,
              "retry_attempted": False}
    answer.update(extra)
    return answer


def _binding_forecast(frame: Any, service_name: str) -> dict[str, str]:
    """The owner's binding tokens for the frame's plan, or blanks to refuse on.

    A frame without a usable plan digest cannot name its own bindings, so the
    caller compares it against blanks and refuses on the binding check.
    """
    if isinstance(frame, dict) and _is_sha(frame.get("plan_sha256")):
        return owner_gate_names(str(frame["plan_sha256"]), service_name)
    return {role: "" for role in FRAME_ROLES}


def _ack_frame(plan_sha256: str) -> bytes:
    """Public: the acknowledgement this side writes back on the same frame.

    Exposed (rather than only used here) so the owner's delivery side can pin the
    exact answer it must wait for; the owner must not accept a looser object.
    """
    import json
    frame = {"protocol": ADMISSION_PROTOCOL, "ack": "ADMISSION_FRAME_RECEIVED",
             "plan_sha256": plan_sha256,
             "consumer_source_relpath": CONSUMER_SOURCE_RELPATH}
    return json.dumps(frame, sort_keys=True, separators=(",", ":")).encode("utf-8")


ack_frame = _ack_frame


__all__ = [
    "ADMISSION_PROTOCOL", "BARRIER_FLAG", "FORBIDDEN_AUTOSTART_FLAG",
    "CONSUMER_SOURCE_RELPATH", "CONSUMER_BASENAME", "CHANNEL_PREFIX",
    "FRAME_KEYS", "FRAME_ROLES", "FRAME_LIMIT_BYTES", "ACK_KEYS", "TRUST_PIN_KEYS",
    "ServiceAdmissionError", "ServiceAdmissionRefused", "ServiceAdmissionUnknown",
    "admission_channel_name", "flag_token", "owner_gate_names",
    "request_flag_value",
    "consumer_source_sha256", "ADMISSION_NATIVE_EXPORTS",
    "ADMISSION_OPTIONAL_NATIVE_EXPORTS", "OWNER_PIN_KEYS",
    "validate_owner_pin", "owner_pin_from_receipt_channel",
    "configure_admission_native_signatures", "WindowsAdmissionNative",
    "AdmissionGateApi", "validate_admission_frame", "ack_frame",
    "WindowsServiceStartupAdmission",
    "STATE_CLOSED", "STATE_CONFIRMED", "STATE_REFUSED", "STATE_FROZEN",
    "STATE_DRAINED", "STATE_UNKNOWN",
]
