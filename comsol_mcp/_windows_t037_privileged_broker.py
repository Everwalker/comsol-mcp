"""Session-0 LocalSystem host-control broker companion service (T037 W30).

Proxies exactly three privileged host-effect families to a dedicated companion
SCM service (LocalSystem, unrestricted per-service SID, Session 0): the
Firewallapi loopback exemption list, the WFP provider/sublayer/filter
mutations, and the private window station/desktop pair used by the T037
winsta_desktop_launch route. The managed caller never receives native
handles: the broker process owns every desktop/station entry through the
existing NativeOwnedRegistry, and Job/child ownership stays unchanged in
the managed process.

Every wire mutation is bound to one plan/profile/phase/operation/admission
digest set plus a single-use request token, and both directions verify the
real PID, process creation time, and image identity of the peer. IPC loss,
broker crash, identity drift, or an ambiguous native result yields
UNKNOWN/RECOVERY_REQUIRED semantics with safe_retry=False. Nothing here
auto-compensates, auto-reconnects mid-request, or replays a mutation.

Exact SCM entry point and argv (pinned by WindowsHostBrokerIdentity):
    "<binary_path>" -B -I -m comsol_mcp._windows_t037_privileged_broker
    "<config_path>" --windows-scm-admission-barrier
The barrier switch is part of the pinned launch command: a broker-enabled plan
refuses to materialize unless both services' argv carry it, and seeing it in
this process' own command line is what marks the startup admission barrier
required.  validate_broker_service_command_line accepts exactly this shape.
Config JSON (comsol-mcp.windows-host-broker-config/1) closed fields, plus one
optional nested field the ORIGINAL Bootstrap owner publishes:
    {"schema", "profile_path", "profile_document_sha256", "store_path",
     "store_security_descriptor_sha256", "state_directory",
     "state_directory_security_descriptor_sha256"} plus optional "receipt_channel"
Hash-cycle-free pinning layout (coordinated with the bootstrap installer):
profile.windows_isolation.broker.config_sha256 pins the canonical digest of
the config CORE projection CONFIG_CORE_FIELDS (every closed field except
profile_document_sha256, including receipt_channel when the document carries
one); the config file pins profile_document_sha256 (the profile document's own
source digest).  Neither digest is computed over bytes that contain the other,
so no fixpoint is required: the nested receipt-channel publication itself
never carries a profile digest, a config digest or the companion intent
digest.  The complete config file bytes are bound by the
config_security_descriptor_sha256 ACL pin plus the SCM command line pin, and
the raw file digest belongs in the bootstrap install receipt, not in either
document.  The broker verifies core digest, profile digest, path, and the
config file security descriptor before serving anything.

Authority and one-dispatch claims (never client-authored, never defaulted):
    OperationStore  the daemon's own SQLite store, opened read-only: the
                    committed host_control_admissions row plus its durable
                    hash-chained mutation journal decide whether an effect is
                    authorized, which step is pending, and whether the
                    admission is fenced RECOVERY_REQUIRED.
    state_directory a bootstrap-created, config-pinned broker directory whose
                    security descriptor is verified before the broker opens
                    its claim table; a claim is inserted inside BEGIN
                    IMMEDIATE against a PRIMARY KEY, so no two processes can
                    claim one step and an unfinished claim blocks forever.
Both paths are pinned inside the config core digest, which the profile pins
through identity.config_sha256; nothing here defaults a path or creates a
state root.  A mutation without both a verified pending store step and a
fresh broker claim is refused before any native call.  Desktop (LAUNCH)
operations additionally need a persisted launch authority and are refused
fail closed until one is wired.
Read-only OBSERVE-phase preflights need no admission but are bounded to
profile-pinned resources and can never mutate.
"""
from __future__ import annotations

import sys

# Exact module the pinned SCM command line runs with -m.  Under -m this file executes
# first in the process __main__ namespace, while _windows_t037_broker_birth and
# _windows_t037_desktop import it canonically and compare exact classes
# (BrokerEffectClaimJournal, the launch admission authority).  Left alone, one service
# process would hold two distinct class registries and those identity checks would
# refuse a legitimate start.  The alias is installed only for a verified -m launch of
# this exact module, before any dependent relative import; every other entry point
# raises before a duplicate module can exist.  No package provenance is claimed here:
# which bytes were loaded stays the install bootstrap hold/ACL/hash question.
_CANONICAL_PACKAGE_NAME = "comsol_mcp"
_CANONICAL_MODULE_NAME = "comsol_mcp._windows_t037_privileged_broker"


def _install_main_module_alias() -> None:
    """Bind the running -m main module to its canonical name before any import.

    A second canonical module object would mean a second BrokerEffectClaimJournal,
    a second exact-type check and a second ledger policy in one service process, so
    the alias is installed exactly once or the start is refused.
    """
    main_module = sys.modules.get("__main__")
    if main_module is None or getattr(main_module, "__dict__", None) is not globals():
        raise RuntimeError(
            "host broker main identity refused: this code is not running in the process "
            "__main__ module namespace, so no canonical module identity can be bound"
        )
    module_spec = globals().get("__spec__")
    if module_spec is None or getattr(module_spec, "name", None) != _CANONICAL_MODULE_NAME:
        raise RuntimeError(
            "host broker main identity refused: start with python -m "
            "comsol_mcp._windows_t037_privileged_broker; direct file execution has no "
            "package identity for the required relative imports"
        )
    existing = sys.modules.get(_CANONICAL_MODULE_NAME)
    if existing is main_module:
        return
    if existing is not None:
        raise RuntimeError(
            "host broker main identity refused: a different "
            "comsol_mcp._windows_t037_privileged_broker module is already imported; "
            "refusing two BrokerEffectClaimJournal classes in one process"
        )
    package = sys.modules.get(_CANONICAL_PACKAGE_NAME)
    if package is None or getattr(package, "__name__", None) != _CANONICAL_PACKAGE_NAME:
        raise RuntimeError(
            "host broker main identity refused: the comsol_mcp package is not imported "
            "by -m startup"
        )
    package_attribute = getattr(package, "_windows_t037_privileged_broker", None)
    if package_attribute is not None and package_attribute is not main_module:
        raise RuntimeError(
            "host broker main identity refused: comsol_mcp._windows_t037_privileged_broker "
            "already refers to a foreign module object"
        )
    sys.modules[_CANONICAL_MODULE_NAME] = main_module
    package._windows_t037_privileged_broker = main_module


if __name__ == "__main__":
    _install_main_module_alias()

import ctypes
import hashlib
import json
import math
import ntpath
import os
import re
import secrets
import stat
import threading
import time
import sqlite3
from typing import Any, Callable, Mapping

from ._execution_contract import ExecutionContractError
from ._w26_os_resources import HostResourceProfile, WindowsHostBrokerIdentity
from ._windows_t037_native import canonical_security_descriptor_sha256

# QueryServiceConfigW's SCM RPC buffer limit is 8 KiB.
MAX_SCM_CONFIG_BUFFER = 8192

# /2 adds the raw creation FILETIME to HELLO and ACK.  A millisecond birth stamp
# cannot separate two processes started in the same millisecond, so a recycled
# PID could otherwise answer a re-check with a different process's identity;
# the version is raised instead of silently accepting two different closed
# field sets under one schema name.
WIRE_SCHEMA = "comsol-mcp.host-broker-wire/2"
CONFIG_SCHEMA = "comsol-mcp.windows-host-broker-config/1"
# The broker config's closed field set.  profile_document_sha256 is the only
# field that closes the hash loop (the profile document embeds the broker
# identity, which pins the config), so it is the only field excluded from the
# pinned core digest.  Every other field is security-relevant and must be
# covered: the two descriptor digests decide which principals may write the
# OperationStore authority and the claim ledger, so leaving either one out of
# the pin would let a config edit re-point an ACL pin while the pin still
# matched.
# "receipt_channel" is the ONE optional closed field: it is absent exactly when
# the install plan materialized no Bootstrap receipt namespace, and present as
# the closed nested publication document (validated by
# _windows_bootstrap_receipt_authority.validate_receipt_channel_document)
# whenever the original owner compiled one.  Its presence is inside the pinned
# CORE, so the profile pin itself decides which of the two exact shapes the
# frozen bytes must carry: a document without it and a document with it can
# never share one pinned digest.  The publication carries no profile digest,
# no config digest and no companion intent digest (the companion plan already
# covers the frozen bytes), so embedding it here opens no hash cycle.
CONFIG_CLOSED_FIELDS = ("schema", "profile_path", "profile_document_sha256", "store_path",
                        "store_security_descriptor_sha256", "state_directory",
                        "state_directory_security_descriptor_sha256", "receipt_channel")
CONFIG_OPTIONAL_FIELDS = ("receipt_channel",)
CONFIG_REQUIRED_FIELDS = tuple(name for name in CONFIG_CLOSED_FIELDS
                               if name not in CONFIG_OPTIONAL_FIELDS)
CONFIG_CORE_FIELDS = tuple(name for name in CONFIG_CLOSED_FIELDS
                           if name != "profile_document_sha256")


def config_field_set_ok(fields: Any) -> bool:
    """True exactly for the required closed set, or that set plus receipt_channel."""
    required, full = set(CONFIG_REQUIRED_FIELDS), set(CONFIG_CLOSED_FIELDS)
    return set(fields) == required or set(fields) == full
MAX_FRAME_BYTES = 262_144
_SHA = re.compile(r"[0-9a-f]{64}")
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_ADMISSION = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_OP_NAME = re.compile(r"[a-z][a-z0-9_.]{0,63}")
# A raw FILETIME is a 64-bit count of 100ns intervals since 1601-01-01.  The
# current value (~1.3e18) is past 2**53, where JSON numbers stop being exact,
# and 16 lower-case hex digits carry every tick with no ambiguity.
FILETIME_HEX = re.compile(r"[0-9a-f]{16}")
FILETIME_EPOCH_100NS = 116_444_736_000_000_000  # 1601-01-01 as 100ns intervals
# Terminal-services session id of the services session.  SCM starts registered
# services there, but the broker measures ProcessIdToSessionId for every process
# it attests instead of relying on that invariant: an unknown session refuses.
SESSION_ZERO = 0
LOCAL_SYSTEM_SID = "S-1-5-18"
STILL_ACTIVE = 259
# winsvc.h: SERVICE_SID_TYPE_NONE/UNRESTRICTED/RESTRICTED (0x1 / 0x3).
SERVICE_SID_TYPE_NONE = 0x0
SERVICE_SID_TYPE_UNRESTRICTED = 0x1
SERVICE_SID_TYPE_RESTRICTED = 0x3
SERVICE_CONFIG_SERVICE_SID_INFO = 0x5
# Documented QueryServiceConfig2W info level for SERVICE_SID_INFO is 5; 0x9 is
# SERVICE_CONFIG_PREFERRED_NODE and would query an unrelated struct, so live
# sid_type validation would read wrong data. (winsvc.h / learn.microsoft.com
# QueryServiceConfig2W; the native path itself stays NOT_RUN offline.)
# Effects whose broker-side read-back must be nameable, because a later restore is
# bound to the resource digest they produced.
_OBSERVED_EFFECT_OPS = frozenset({"loopback.write", "wfp.create_provider",
                                  "wfp.create_sublayer", "wfp.create_filter"})
_PHASES = frozenset({"APPLY", "RESTORE", "LAUNCH", "OBSERVE"})
_MUTATION_PHASES = frozenset({"APPLY", "RESTORE", "LAUNCH"})

MUTATION_OPS = frozenset({
    "loopback.write",
    "wfp.create_provider", "wfp.create_sublayer", "wfp.create_filter",
    "wfp.delete_provider", "wfp.delete_sublayer", "wfp.delete_filter",
    "desktop.create", "desktop.launch_create", "desktop.settle",
})
READ_OPS = frozenset({
    "loopback.read",
    "wfp.preflight_security_descriptors", "wfp.observe_snapshot",
    "wfp.read_provider", "wfp.read_sublayer", "wfp.read_filter",
})
ALL_OPS = MUTATION_OPS | READ_OPS
_LAUNCH_OPS = frozenset({"desktop.create", "desktop.launch_create", "desktop.settle"})
_HOST_CHANGE_OPS = MUTATION_OPS - _LAUNCH_OPS
# CreateNamedPipeW pipe mode: byte stream, byte read, blocking, and remote
# clients rejected: the broker only ever serves local Session-0 service peers.
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_PINNED_MODE = PIPE_REJECT_REMOTE_CLIENTS
# CreateNamedPipeW dwOpenMode (parameter 2): duplex, overlapped so a pending
# connect or read can be cancelled when the SCM asks the service to stop, and
# FILE_FLAG_FIRST_PIPE_INSTANCE, which belongs to the open mode and not to the
# pipe mode.  Passing it in dwPipeMode leaves the first-instance guarantee
# unenforced while the pipe mode carries an undefined bit.
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_ACCESS_FLAGS = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE
# CreateNamedPipeW dwPipeMode (parameter 3): byte mode and byte read mode are
# both zero, so the only mode bit carried here is the local-only guarantee.
PIPE_PIPE_FLAGS = PIPE_PINNED_MODE
assert PIPE_PIPE_FLAGS & FILE_FLAG_FIRST_PIPE_INSTANCE == 0
# CreateFileW dwFlagsAndAttributes for the client: overlapped, matching the
# OVERLAPPED structures every read/write passes.
PIPE_CLIENT_FLAGS = 0x40000000
# CreateFileW sharing for every pinned durable object (OperationStore, broker
# claim ledger).  FILE_SHARE_DELETE is deliberately absent: while the broker
# holds such a handle open, no other process can delete or rename that
# directory entry, so the pinned path cannot be re-pointed at another file
# underneath the broker, and "open by path" cannot be tricked by a
# swap-then-swap-back race.  A pinned handle is therefore only meaningful when
# it is opened once and retained for the whole service lifetime.
#
# That guarantee needs both halves of [MS-FSA] 2.1.5.1.2.2 to hold.  The
# sharing check is entered only when the NEW open's DesiredAccess contains one
# of FILE_READ_DATA | FILE_EXECUTE | FILE_WRITE_DATA | FILE_APPEND_DATA | DELETE,
# and each existing open is considered only when ITS GrantedAccess contains one
# of those same classes; the missing FILE_SHARE_DELETE then refuses any later
# open that requests DELETE.  A metadata-only grant (FILE_READ_ATTRIBUTES alone)
# fails that precondition, so such a handle is never refused by an earlier
# handle AND never refuses a later delete/rename: it pins nothing.  The pin
# below is therefore granted a share-checked class.  Whether some other live
# DELETE-granted handle makes this pin impossible to take is decided by the same
# algorithm, and that is a proof condition, not something to relax by adding
# FILE_SHARE_DELETE.  Native Windows behaviour stays NOT_RUN: this applies the
# documented rule to the call, it is not OS evidence.
FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE = 0x00000001, 0x00000002, 0x00000004
PINNED_FILE_SHARE = FILE_SHARE_READ | FILE_SHARE_WRITE
assert PINNED_FILE_SHARE & FILE_SHARE_DELETE == 0
READ_ATTRIBUTES = 0x00000080
FILE_READ_DATA = 0x00000001        # FILE_LIST_DIRECTORY, same bit, on a directory
FILE_EXECUTE = 0x00000020
FILE_READ_EA = 0x00000008
# The access classes the sharing algorithm considers.  A retained handle that
# grants none of them takes no part in the check in either direction.
SHARE_CHECKED_ACCESS = (FILE_READ_DATA | FILE_EXECUTE | 0x00000002 | 0x00000004
                        | 0x00010000)
# Read data is the smallest class that enters the check.  The pin never asks for
# write or delete, so it cannot itself mutate or remove the durable object.
PINNED_PIN_ACCESS = FILE_READ_DATA | READ_ATTRIBUTES
assert PINNED_PIN_ACCESS & SHARE_CHECKED_ACCESS
# Deliberately share-exempt (no data/execute/delete class) and maximally shared:
# it can neither block nor be blocked.  Its only job is to keep one specific
# object alive across a handle handoff, so its volume+file id cannot be recycled
# in the gap while the share-checked pin is taken by path.
METADATA_BRIDGE_ACCESS = READ_ATTRIBUTES | FILE_READ_EA
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
# GetFileAttributesW signals failure with this value; reading it as a
# plain attribute set would treat an unreadable chain as a clean one.
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
# Broker-side suspended AppContainer birth: exactly the T037 base flags; the
# server refuses any other creation bit rather than trusting the client's.
LAUNCH_REQUIRED_FLAGS = 0x00000004 | 0x00000400 | 0x00080000  # SUSPENDED|UNICODE_ENV|EXTENDED_STARTUPINFO
LAUNCH_ALLOWED_FLAGS = LAUNCH_REQUIRED_FLAGS | 0x00000200     # + CREATE_NEW_PROCESS_GROUP
LAUNCH_FORBIDDEN_FLAGS = 0x00000010 | 0x08000000              # NEW_CONSOLE | NO_WINDOW


def validate_launch_flags(flags: Any) -> None:
    if (type(flags) is not int
            or flags & LAUNCH_REQUIRED_FLAGS != LAUNCH_REQUIRED_FLAGS
            or flags & LAUNCH_FORBIDDEN_FLAGS
            or flags & ~LAUNCH_ALLOWED_FLAGS):
        raise ExecutionContractError(
            "HOST_BROKER_FLAGS_UNPINNED",
            "creation flags differ from the pinned suspended/unicode/extended-startupinfo set",
            safe_retry=False, stage="validation")


LAUNCH_BIRTH_SCHEMA = "comsol-mcp.host-broker-launch-birth/1"


def launch_birth_admission_sha256(*, operation_id: str, job_id: str, request_hash: str,
                                  birth_sequence: int, role: str, argv_sha256: str,
                                  profile_sha256: str) -> str:
    """The digest a real launch authority must mint for exactly one child birth.

    Coordination contract for the qualification owner: it binds the daemon's
    durable session.start operation/job/request identity, a single-use birth
    sequence, the role and the argv digest.  A profile digest cannot stand in:
    it is identical for every child of the same profile, so it names no
    operation or admission and makes no birth single-use.
    """
    if (type(birth_sequence) is not int or birth_sequence < 1
            or not all(isinstance(value, str) and value for value in
                       (operation_id, job_id, request_hash, role, argv_sha256,
                        profile_sha256))):
        _fail("HOST_BROKER_LAUNCH_BIRTH_UNBOUND",
              "launch birth admission inputs are incomplete", refused=False)
    return canonical_sha({"schema": LAUNCH_BIRTH_SCHEMA, "operation_id": operation_id,
                          "job_id": job_id, "request_hash": request_hash,
                          "birth_sequence": birth_sequence, "role": role,
                          "argv_sha256": argv_sha256, "profile_sha256": profile_sha256})


def validate_launch_birth_admission(value: Any, *, profile_sha256: str) -> str:
    """Refuse a birth binding that is not a per-birth durable admission.

    The profile digest and any other value shared by every child of a profile
    are refused: they cannot bind one operation/admission, and they cannot make
    a desktop launch single-use, so the launch route stays fail closed instead
    of running on a stand-in digest.
    """
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail("HOST_BROKER_LAUNCH_BIRTH_UNBOUND",
              "the birth binding is not a SHA-256 digest", refused=False)
    if value == profile_sha256:
        _fail("HOST_BROKER_LAUNCH_BIRTH_UNBOUND",
              "the profile digest is not a per-birth launch admission: it repeats for every "
              "child of the same profile, names no operation and is not single-use",
              refused=False)
    return value


class WindowsBrokerError(ExecutionContractError):
    """Typed broker refusal or failure; every instance is safe_retry=False."""


class WindowsBrokerRefusedError(WindowsBrokerError):
    """Pre-dispatch refusal: the broker proved no native effect was attempted."""


class WindowsBrokerEffectUnknownError(WindowsBrokerError):
    """The mutation was dispatched and its outcome cannot be proven.

    Callers must persist UNKNOWN/RECOVERY_REQUIRED for the originating
    admission. The broker journals the admission server-side and refuses any
    later mutation for the same admission+operation; the client never resends.
    """


class BrokerEffectUnknown(Exception):
    """Backend-raised marker: the native call was attempted and is ambiguous."""

    def __init__(self, code: str, *, cause_code: str | None = None):
        # An ambiguous native outcome is never automatically retried: durable
        # state stays RECOVERY_REQUIRED until an operator reconciles it.
        self.safe_retry = False
        super().__init__(code)
        self.code, self.cause_code = code, cause_code


def _fail(code: str, message: str, *, refused: bool = True) -> None:
    error_type = WindowsBrokerRefusedError if refused else WindowsBrokerError
    raise error_type(code, message, safe_retry=False, stage="validation")


def canonical_sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _require_sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail("HOST_BROKER_BINDING_INVALID", f"{what} must be a lowercase SHA-256 digest")
    return value


def _require_nonce(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _NONCE.fullmatch(value):
        _fail("HOST_BROKER_BINDING_INVALID", f"{what} must be a 43-character urlsafe nonce")
    return value


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def session_key(client_nonce: str, server_nonce: str) -> str:
    return hashlib.sha256(f"hb1|{client_nonce}|{server_nonce}".encode("utf-8")).hexdigest()


def request_token(*, key: str, request_id: str, op: str, phase: str, plan_sha256: str,
                  profile_sha256: str, admission_id: str | None, request_sha256: str) -> str:
    fields = "|".join((key, request_id, op, phase, plan_sha256, profile_sha256,
                       admission_id or "-", request_sha256))
    return hashlib.sha256(fields.encode("utf-8")).hexdigest()


def config_core_sha256(document: Mapping[str, Any]) -> str:
    """The cycle-free config pin digest: canonical core, never the full file.

    identity.config_sha256 pins exactly this digest.  The full config file
    additionally carries profile_document_sha256, which hashes the profile
    document that itself embeds identity.config_sha256; pinning the raw file
    digest inside the profile would be a fixpoint.  The core projection
    breaks exactly that cycle: it covers every other closed field, including
    both security-descriptor pins, so no path or ACL pin can drift while the
    pinned digest still matches, and it covers the nested receipt_channel
    whenever the document carries one -- presence and content are both inside
    the pin.  The projection is built from CONFIG_CORE_FIELDS, so a future
    closed field cannot be silently dropped.
    """
    if not config_field_set_ok(document):
        _fail("HOST_BROKER_CONFIG_INVALID",
              "broker config fields are not the closed schema", refused=False)
    return canonical_sha({name: document[name] for name in CONFIG_CORE_FIELDS
                          if name in document})


class StrictJSONError(ValueError):
    """A duplicate JSON key or a non-finite JSON number in closed broker text."""


def _strict_object(pairs: list) -> dict[str, Any]:
    """Build a JSON object, refusing a key that appears twice."""
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise StrictJSONError(f"duplicate key {key!r}")
        document[key] = value
    return document


def _strict_constant(text: str) -> float:
    raise StrictJSONError(f"JSON constant {text} is not a finite number")


def _strict_float(text: str) -> float:
    "A decimal literal can overflow to infinity without naming it."
    value = float(text)
    if not math.isfinite(value):
        raise StrictJSONError(f"JSON number {text} is not a finite number")
    return value


def strict_json_loads(text: str) -> Any:
    """Parse closed broker JSON: no duplicate keys, no NaN/Infinity.

    json.loads silently keeps the last value of two identical keys, so one
    document text can carry two meanings.  That is unacceptable for the broker
    config, a wire frame, the claim-ledger binding, or an admission record read
    back from the store: the digest bound to an effect must describe exactly one
    document.  NaN/Infinity are accepted by the default decoder but are not
    stable values inside a digested authorization, and a decimal literal such as
    1e999 silently overflows to infinity, so every non-finite number is refused.
    """
    return json.loads(text, object_pairs_hook=_strict_object,
                      parse_constant=_strict_constant, parse_float=_strict_float)


def strict_json_document(text: str, *, what: str, code: str) -> Any:
    """strict_json_loads with the caller's refusal code; fails closed."""
    try:
        return strict_json_loads(text)
    except StrictJSONError as exc:
        _fail(code, f"{what} is not strict closed JSON: {exc}")
    except (TypeError, ValueError) as exc:
        _fail(code, f"{what} is not readable JSON")


LOCAL_PATH_MAX = 32_000
# Bytes that may stay literal in the path component of a SQLite file: URI.
# SQLite percent-decodes that component and ends the filename at a raw question
# mark, so everything outside this set must be escaped or the connection can
# open a different object than the one whose descriptor and file id were pinned.
_SQLITE_URI_LITERAL = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    + "/\\:.-_~ ")


def _uri_decode(encoded: str) -> str:
    """Percent-decode a URI path exactly as the SQLite parser does, or raise."""
    raw = bytearray()
    index = 0
    while index < len(encoded):
        character = encoded[index]
        if character == "%":
            digits = encoded[index + 1:index + 3]
            if len(digits) != 2 or any(digit not in "0123456789ABCDEF"
                                       for digit in digits):
                raise StrictJSONError("invalid percent escape in the URI path")
            raw.append(int(digits, 16))
            index += 3
            continue
        if character in "?#":
            raise StrictJSONError("unescaped query or fragment in the URI path")
        raw.append(ord(character))
        index += 1
    return raw.decode("utf-8")


def validate_local_absolute_path(value: Any, field: str, *,
                                code: str = "HOST_BROKER_PATH_INVALID") -> str:
    """Require a plain absolute local path; refuse every other object form.

    The config names the three objects the broker trusts: the profile, the
    OperationStore authority, and its own state directory.  A UNC share points an
    authority at a remote or spoofable object, the Windows device namespaces (a
    leading double-backslash prefix) reach objects outside the file system, an
    alternate data stream selects a different object than the one whose security
    descriptor was pinned, and a "." or ".." segment makes the pinned text differ
    from the path actually opened.  Control characters, wildcards, empty or
    doubled separators and trailing separators are refused for the same reason:
    the pinned string has to name exactly one object.
    """
    if not isinstance(value, str) or not 0 < len(value) <= LOCAL_PATH_MAX:
        _fail(code, f"{field} must be a bounded nonempty path string")
    if any(ord(character) < 32 or ord(character) == 0x7F for character in value):
        _fail(code, f"{field} contains control characters")
    if any(character in value for character in '*?"<>|'):
        _fail(code, f"{field} contains a wildcard or reserved character")
    if value.startswith("\\") or value.startswith("//"):
        _fail(code, f"{field} must be local: UNC and device namespaces are refused")
    drive = (len(value) >= 3 and value[1] == ":" and value[0].isascii()
             and value[0].isalpha() and value[2] in "/\\")
    if not drive and not value.startswith("/"):
        _fail(code, f"{field} must be an absolute local path, drive-rooted or /-rooted")
    parts = re.split(r"[/\\]", value[3:] if drive else value[1:])
    if parts and parts[-1] == "":
        parts.pop()
    if not parts or any(not part for part in parts):
        _fail(code, f"{field} has an empty path component")
    if any(part in (".", "..") for part in parts):
        _fail(code, f"{field} has a dot or traversal component")
    if any(":" in part for part in parts):
        _fail(code, f"{field} addresses an alternate data stream")
    return value


def sqlite_local_uri(path: str, *, mode: str, code: str) -> str:
    """A SQLite URI whose path component cannot be re-parsed to another file.

    "file:" + path + "?mode=ro" is not safe.  SQLite ends the filename at the
    first raw question mark, so C:\\state\\a?b.db resolves to C:\\state\\a - and
    because the mode parameter is then swallowed, the read-only guard is lost and
    the wrong object is created read-write.  A hash mark truncates the same way and
    a percent sign introduces an escape that can name a different object.  Every
    byte outside the literal set is escaped, and the result is checked to decode
    back to exactly the pinned path before it is used.
    """
    validate_local_absolute_path(path, "sqlite path", code=code)
    pieces: list[str] = []
    for character in path:
        if character in _SQLITE_URI_LITERAL:
            pieces.append(character)
        else:
            pieces.extend("%%%02X" % byte for byte in character.encode("utf-8"))
    encoded = "".join(pieces)
    try:
        decoded = _uri_decode(encoded)
    except (StrictJSONError, UnicodeDecodeError) as exc:
        _fail(code, "the SQLite URI for the pinned path is not reversible", refused=False)
    if decoded != path:
        _fail(code, "the SQLite URI for the pinned path is not reversible", refused=False)
    return "file:" + encoded + "?mode=" + mode



# winsvc.h access rights, named so a handle is never opened with a right the
# broker does not need.  The broker only reads SCM state: 0x0010 on a service
# handle is SERVICE_START, which would let this code start a service, and on
# the manager handle 0x0010 is SC_MANAGER_QUERY_LOCK_STATUS.  Neither is
# needed.
SC_MANAGER_CONNECT = 0x00000001
SERVICE_QUERY_CONFIG = 0x00000001
SERVICE_QUERY_STATUS = 0x00000004
SERVICE_RUNNING = 0x00000004
# SERVICE_STATUS_PROCESS is SERVICE_STATUS (7 DWORDs) plus dwProcessId and
# dwServiceFlags: dwCurrentState is at byte offset 4, dwProcessId at 28.
SERVICE_STATUS_PROCESS_SIZE = 36
SERVICE_STATUS_STATE_OFFSET = 4
SERVICE_STATUS_PID_OFFSET = 28
# The only info level QueryServiceStatusEx accepts.
SC_STATUS_PROCESS_INFO = 0
# The SCM database handle only ever needs SC_MANAGER_CONNECT: the service
# object rights come from SERVICE_QUERY_ONLY_RIGHTS below, which is the
# exact query-only grant Bootstrap installs for the main ControlDaemon SID.
NATIVE_SC_MANAGER_RIGHTS = SC_MANAGER_CONNECT


def _service_status_process(status: bytes) -> tuple[int, int]:
    """(dwCurrentState, dwProcessId) from a fixed-width SERVICE_STATUS_PROCESS."""
    if len(status) < SERVICE_STATUS_PROCESS_SIZE:
        raise LookupError("SERVICE_STATUS_PROCESS is shorter than the fixed layout")
    state = int.from_bytes(status[SERVICE_STATUS_STATE_OFFSET:
                               SERVICE_STATUS_STATE_OFFSET + 4], "little")
    pid = int.from_bytes(status[SERVICE_STATUS_PID_OFFSET:
                                SERVICE_STATUS_PID_OFFSET + 4], "little")
    return state, pid

def parse_service_binary_path(service_command_line: str) -> str | None:
    """Extract the executable path from a complete SCM binary path/command line.

    QUERY_SERVICE_CONFIGW.lpBinaryPathName holds the full service command
    line, not an image path, so it must never be compared equal to a pinned
    exe path.  Quoted forms are exact; unquoted forms take the leading
    token, which is the only conservative parse for a local absolute path.
    """
    text = str(service_command_line or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 1 else None
    return text.split(" ", 1)[0] or None


BROKER_MODULE_ARGUMENT = "comsol_mcp._windows_t037_privileged_broker"
# The bootstrap companion installs exactly this interpreter invocation, and the
# isolation flags are part of the security contract: -I removes PYTHONPATH and
# user-site injection from the interpreter's search path, and -B stops the
# interpreter writing .pyc files.  Neither flag fixes which code is imported:
# a pre-existing readable __pycache__ or package tree stays importable, and the
# pinned image hash describes python.exe, never the broker's modules, their
# imports or their cache paths.  Code provenance can therefore only come from
# the install bootstrap's hold/ACL/hash over the protected install tree.
# BLOCKER: this module has no in-broker read-back of that install-tree
# protection, so it must not claim the running code is pinned by the image
# digest; starting without the flags is still refused because it widens the
# search path.
BROKER_INTERPRETER_FLAGS = frozenset({"-B", "-I"})


def split_service_command_line(command_line: str) -> list[str]:
    text = str(command_line or "").strip()
    tokens: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char == '"':
            end = text.find('"', index + 1)
            if end < 0:
                return []
            tokens.append(text[index + 1:end])
            index = end + 1
            continue
        end = text.find(" ", index)
        if end < 0:
            end = len(text)
        tokens.append(text[index:end])
        index = end
    return tokens


def validate_broker_service_command_line(command_line: str, *, config_path: str,
                                         binary_path: str) -> None:
    """Pin the full SCM argv shape, not just its digest.

    The expected form is
    "<pinned python>" -B -I -m comsol_mcp._windows_t037_privileged_broker
    "<pinned config>" --windows-scm-admission-barrier, which is exactly what a
    broker-enabled host bootstrap companion installs: the materialization lane
    refuses a broker plan whose primary argv lacks the barrier switch, and the
    SAME switch is in the pinned launch command of both services, so a broker
    without it has no admitted birth path.  The digest pin alone would still
    accept a command line that dropped -I/-B, dropped the switch, or added an
    argument, because the profile could have pinned that weaker line; this
    check accepts exactly the pinned shape and nothing else.
    """
    from . import _windows_service_admission as receiver
    tokens = split_service_command_line(command_line)
    ok = len(tokens) == 7 and tokens[3] == "-m" and tokens[4] == BROKER_MODULE_ARGUMENT \
        and frozenset(tokens[1:3]) == BROKER_INTERPRETER_FLAGS \
        and tokens[6] == receiver.BARRIER_FLAG \
        and ntpath.normcase(tokens[0]) == ntpath.normcase(binary_path) \
        and ntpath.normcase(tokens[5]) == ntpath.normcase(config_path)
    if not ok:
        _fail("HOST_BROKER_SELF_COMMAND_LINE_MISMATCH",
              "service command line is not <pinned python> -B -I -m "
              + BROKER_MODULE_ARGUMENT + " <pinned config> " + receiver.BARRIER_FLAG,
              refused=False)


class QUERY_SERVICE_CONFIGW(ctypes.Structure):
    """winsvc.h QUERY_SERVICE_CONFIGW, member-for-member.

    The header order is dwServiceType, dwStartType, dwErrorControl,
    lpBinaryPathName, lpLoadOrderGroup, dwTagId, lpDependencies,
    lpServiceStartName, lpDisplayName: the DWORD dwTagId sits between the load
    order group and the dependencies, so pointer offsets depend on it.  There
    is no service-principal-name member (that name lives in a separate
    QueryServiceConfig2 level) and no dwLoadOrderGroupFlags member.
    lpBinaryPathName is the complete service command line, never an image
    path: bind it by digest and parse the image out of it.
    """
    _fields_ = [("dwServiceType", ctypes.c_uint32),
                ("dwStartType", ctypes.c_uint32),
                ("dwErrorControl", ctypes.c_uint32),
                ("lpBinaryPathName", ctypes.c_wchar_p),
                ("lpLoadOrderGroup", ctypes.c_wchar_p),
                ("dwTagId", ctypes.c_uint32),
                ("lpDependencies", ctypes.c_void_p),
                ("lpServiceStartName", ctypes.c_wchar_p),
                ("lpDisplayName", ctypes.c_wchar_p)]


def effect_resource_sha(op: str, payload: Any) -> str:
    """The exact admitted resource identity for one broker mutation.

    The durable journal key is (admission_id, op, this digest), which both
    forbids replaying one effect and permits several distinct legitimate
    effects (for example multiple pinned WFP filters) under one admission.
    """
    if not isinstance(payload, dict):
        _fail("HOST_BROKER_PAYLOAD_INVALID", "mutation payload must be an object")
    if op == "loopback.write":
        return _require_sha(payload.get("expected_post_sha256"), "expected_post_sha256")
    if op.startswith("wfp."):
        action = payload.get("action")
        if not isinstance(action, dict):
            _fail("HOST_BROKER_PAYLOAD_INVALID", "wfp mutation requires a closed action object")
        kind, key = action.get("resource_kind"), action.get("resource_key")
        if kind not in {"wfp_provider", "wfp_sublayer", "wfp_filter"} \
                or not isinstance(key, str) or not key:
            _fail("HOST_BROKER_ACTION_UNBOUND", "wfp mutation action lacks a closed resource binding")
        from ._windows_t037_wfp import guid_key
        return canonical_sha({"resource_kind": kind, "resource_key": guid_key(key)})
    if op == "desktop.create":
        if set(payload) != {"birth_binding_sha256"}:
            _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.create fields are not closed")
        digest = _require_sha(payload["birth_binding_sha256"], "birth_binding_sha256")
        return canonical_sha({"desktop": "create", "birth_binding_sha256": digest})
    if op == "desktop.launch_create":
        if set(payload) != {"desktop_id", "application_path", "command_line",
                            "command_line_sha256", "environment", "creation_flags",
                            "working_directory", "stdio_handles", "token_handle"}:
            _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.launch_create fields are not closed")
        validate_local_absolute_path(payload.get("working_directory"),
                                     "desktop.launch_create working_directory",
                                     code="HOST_BROKER_PAYLOAD_INVALID")
        for field in ("desktop_id", "application_path"):
            if not isinstance(payload.get(field), str) or not 0 < len(payload[field]) <= 32768:
                _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.launch_create string field malformed")
        if (not isinstance(payload.get("command_line"), str)
                or not 0 < len(payload["command_line"]) <= 32768
                or not isinstance(payload.get("environment"), list)
                or any(not isinstance(item, str) or not 0 < len(item) <= 32768
                       for item in payload["environment"])
                or type(payload.get("creation_flags")) is not int
                or not isinstance(payload.get("stdio_handles"), list)
                or len(payload["stdio_handles"]) > 3
                or any(type(item) is not int or item <= 0 for item in payload["stdio_handles"])
                or type(payload.get("token_handle")) is not int
                or payload["token_handle"] <= 0):
            _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.launch_create launch spec is malformed")
        return canonical_sha({
            "desktop": "launch",
            "desktop_id": payload["desktop_id"],
            "application_path": ntpath.normcase(payload["application_path"]),
            "command_line_sha256": _require_sha(payload.get("command_line_sha256"),
                                                "command_line_sha256"),
            # token_handle and the stdio integers name objects in the
            # authenticated peer's handle table; they are pull locators, so
            # only their count travels in the resource digest and every one
            # of them is verified by the pull itself.
            "stdio_count": len(payload["stdio_handles"]),
            "working_directory": ntpath.normcase(payload["working_directory"])})
    if op == "desktop.settle":
        if (set(payload) != {"desktop_id", "child_exit_attested"}
                or type(payload["child_exit_attested"]) is not bool):
            _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.settle fields are not closed")
        if not isinstance(payload["desktop_id"], str) or not 0 < len(payload["desktop_id"]) <= 128:
            _fail("HOST_BROKER_PAYLOAD_INVALID", "desktop.settle desktop_id malformed")
        return canonical_sha({"desktop": "settle", "desktop_id": payload["desktop_id"]})
    _fail("HOST_BROKER_OP_UNKNOWN", "operation is outside the closed broker surface")


def validate_launch_token_authority(authority: Any) -> None:
    """Refuse a birth unless the authority can hand over a verified token.

    CreateProcessAsUserW is only equivalent to the managed T037 launch when the
    base token is the primary token the daemon derived with CreateRestrictedToken
    for this exact birth.  The broker runs as LocalSystem: duplicating its own
    token would give the child every LocalSystem right, and an AppContainer SID
    does not undo that.  The authority therefore has to expose both the handed-
    over token and the OS-read identity digest it must match, and the broker
    compares them itself before creating anything.
    """
    provider = getattr(authority, "restricted_primary_token", None)
    binding = getattr(authority, "token_binding_sha256", None)
    if not callable(provider) or not callable(binding):
        raise ExecutionContractError(
            "HOST_BROKER_LAUNCH_TOKEN_PROVENANCE_UNVERIFIED",
            "the launch authority provides no restricted primary token and OS-read token "
            "binding, so the broker refuses to create the child from its own LocalSystem "
            "token; the handoff must cross the pipe and be verified against the birth",
            safe_retry=False, stage="validation")


def wfp_action_profile_bound(profile: HostResourceProfile, action: Any) -> bool:
    """True only when the action names exactly the profile-pinned WFP object."""
    policy = profile.windows_isolation
    if policy is None or not isinstance(action, dict):
        return False
    from ._windows_t037_wfp import guid_key
    kind, key = action.get("resource_kind"), action.get("resource_key")
    if not isinstance(key, str) or not key:
        return False
    if kind == "wfp_provider":
        return guid_key(key) == guid_key(policy.wfp_provider_key)
    if kind == "wfp_sublayer":
        return guid_key(key) == guid_key(policy.wfp_sublayer_key)
    if kind == "wfp_filter":
        return (guid_key(key) in {guid_key(item) for item in policy.wfp_filter_keys}
                and guid_key(str(action.get("provider_key", ""))) == guid_key(policy.wfp_provider_key)
                and guid_key(str(action.get("sublayer_key", ""))) == guid_key(policy.wfp_sublayer_key))
    return False


def _validate_read_payload(profile: HostResourceProfile, op: str, payload: Any) -> None:
    """Independent bounded check for OBSERVE reads; no admission, no effect."""
    if not isinstance(payload, dict):
        _fail("HOST_BROKER_PAYLOAD_INVALID", "read payload must be an object")
    policy = profile.windows_isolation
    assert policy is not None
    if op in {"loopback.read", "wfp.observe_snapshot"}:
        if payload != {}:
            _fail("HOST_BROKER_PAYLOAD_INVALID", f"{op} takes no payload fields")
        return
    if op == "wfp.preflight_security_descriptors":
        if (set(payload) != {"actions"} or not isinstance(payload["actions"], list)
                or not 0 < len(payload["actions"]) <= 64):
            _fail("HOST_BROKER_ACTION_UNBOUND", "wfp preflight actions are not a bounded list")
        for action in payload["actions"]:
            if not wfp_action_profile_bound(profile, action):
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "wfp preflight action does not name a profile-pinned resource")
        return
    if op == "wfp.read_provider":
        from ._windows_t037_wfp import guid_key
        if set(payload) != {"provider_key"} \
                or guid_key(str(payload["provider_key"])) != guid_key(policy.wfp_provider_key):
            _fail("HOST_BROKER_ACTION_UNBOUND", "wfp read target differs from the pinned provider")
        return
    if op == "wfp.read_sublayer":
        from ._windows_t037_wfp import guid_key
        if set(payload) != {"sublayer_key"} \
                or guid_key(str(payload["sublayer_key"])) != guid_key(policy.wfp_sublayer_key):
            _fail("HOST_BROKER_ACTION_UNBOUND", "wfp read target differs from the pinned sublayer")
        return
    if op == "wfp.read_filter":
        from ._windows_t037_wfp import guid_key
        if set(payload) != {"filter_key"} \
                or guid_key(str(payload["filter_key"])) not in \
                {guid_key(item) for item in policy.wfp_filter_keys}:
            _fail("HOST_BROKER_ACTION_UNBOUND", "wfp read target differs from the pinned filters")

def broker_pipe_sddl(profile: HostResourceProfile) -> str:
    """The only accepted pipe DACL shape; the bootstrap pins its descriptor hash."""
    policy = profile.windows_isolation
    if policy is None or policy.broker is None:
        _fail("HOST_BROKER_IDENTITY_REQUIRED", "pipe SDDL requires the pinned broker identity")
    return ("D:P(A;;GA;;;SY)(A;;GRGWGX;;;BA)"
            f"(A;;GRGW;;;{policy.service_sid})(A;;GRGW;;;{policy.broker.service_sid})")


def load_broker_config(path: str) -> tuple[dict[str, str], str]:
    """Parse the closed broker config document and return (config, raw_sha256)."""
    if not isinstance(path, str) or not path or len(path) > 32768:
        _fail("HOST_BROKER_CONFIG_INVALID", "broker config path is not a bounded string")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_FRAME_BYTES + 1)
    except OSError as exc:
        raise WindowsBrokerRefusedError(
            "HOST_BROKER_CONFIG_UNREADABLE", "broker config could not be read",
            safe_retry=False, stage="pre_dispatch") from exc
    if len(raw) > MAX_FRAME_BYTES:
        _fail("HOST_BROKER_CONFIG_INVALID", "broker config exceeds the bounded size")
    document = strict_json_document(raw.decode("utf-8"), what="broker config",
                                    code="HOST_BROKER_CONFIG_INVALID")
    if (not isinstance(document, dict) or not config_field_set_ok(document)
            or document["schema"] != CONFIG_SCHEMA):
        _fail("HOST_BROKER_CONFIG_INVALID", "broker config fields are not the closed schema")
    for field in ("profile_path", "store_path", "state_directory"):
        validate_local_absolute_path(document[field], f"config {field}",
                                     code="HOST_BROKER_CONFIG_INVALID")
    for field in ("profile_document_sha256", "store_security_descriptor_sha256",
                  "state_directory_security_descriptor_sha256"):
        _require_sha(document[field], field)
    if "receipt_channel" in document:
        # Shape-only here: the trust decision is the profile-pinned core digest,
        # which covers this nested field.  The publication's own closed field
        # set, bounded strings and digests are the receipt authority's contract.
        from . import _windows_bootstrap_receipt_authority as receipt_authority
        try:
            receipt_authority.validate_receipt_channel_document(document["receipt_channel"])
        except ExecutionContractError:
            _fail("HOST_BROKER_CONFIG_INVALID",
                  "the nested receipt_channel is not the closed publication document")
    return document, hashlib.sha256(raw).hexdigest()


def _profile_with_identity(profile: Any) -> tuple[HostResourceProfile, WindowsHostBrokerIdentity]:
    if type(profile) is not HostResourceProfile or profile.platform != "windows":
        _fail("HOST_BROKER_PROFILE_INVALID", "broker requires the exact windows HostResourceProfile")
    policy = profile.windows_isolation
    if policy is None or policy.broker is None:
        _fail("HOST_BROKER_IDENTITY_REQUIRED", "profile.windows_isolation.broker is not configured")
    return profile, policy.broker


# ---------------------------------------------------------------------------
# Wire frames
# ---------------------------------------------------------------------------

def encode_frame(message: Mapping[str, Any]) -> bytes:
    frame = json.dumps(message, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(frame) > MAX_FRAME_BYTES:
        _fail("HOST_BROKER_FRAME_TOO_LARGE", "wire frame exceeds the bounded size")
    return len(frame).to_bytes(4, "big") + frame


def _decode_one(data: bytes, offset: int) -> tuple[dict[str, Any], int]:
    if offset + 4 > len(data):
        _fail("HOST_BROKER_FRAME_TRUNCATED", "frame length prefix is truncated")
    size = int.from_bytes(data[offset:offset + 4], "big")
    if not 0 < size <= MAX_FRAME_BYTES or offset + 4 + size > len(data):
        _fail("HOST_BROKER_FRAME_TRUNCATED", "frame body is missing or exceeds the bound")
    message = strict_json_document(data[offset + 4:offset + 4 + size].decode("utf-8"),
                                   what="wire frame", code="HOST_BROKER_FRAME_INVALID")
    if not isinstance(message, dict):
        _fail("HOST_BROKER_FRAME_INVALID", "frame body is not an object")
    if message.get("schema") != WIRE_SCHEMA:
        _fail("HOST_BROKER_FRAME_INVALID", "frame schema differs from the pinned wire schema")
    return message, offset + 4 + size


def decode_frames(data: bytes) -> list[dict[str, Any]]:
    frames, offset = [], 0
    while offset < len(data):
        message, offset = _decode_one(data, offset)
        frames.append(message)
    return frames


def filetime_to_hex(creation_100ns: Any) -> str:
    """Closed 16-hex rendering of a raw FILETIME, for peers and test fixtures.

    Callers that hold a FILETIME from another provenance (a retained child's
    birth_filetime_100ns, a stand-in DLL's recorded value) must be able to name
    the same birth the wire carries, so the encoding is public rather than an
    internal detail of process_identity.
    """
    if type(creation_100ns) is not int or creation_100ns < FILETIME_EPOCH_100NS:
        _fail("HOST_BROKER_FRAME_INVALID", "the raw creation FILETIME is not bounded",
              refused=False)
    return format(creation_100ns, "016x")


def _require_filetime_hex(value: Any, field: str) -> str:
    if not isinstance(value, str) or FILETIME_HEX.fullmatch(value) is None:
        _fail("HOST_BROKER_FRAME_INVALID",
              "a birth claim is not a raw 100ns FILETIME in sixteen lower-case hex digits")
    return value


def _require_session_zero(observed: Mapping[str, Any], *, code: str, mismatch_code: str,
                          what: str, refused: bool = True) -> None:
    """Prove a queried process identity is actually in the services session.

    SCM registration, the service name, the pinned SID and the token all say what
    a process is supposed to be; none of them says which session the running
    process is in.  Only ProcessIdToSessionId answers that, so the session id must
    be part of the measured identity.  An identity row without it means the
    measurement never happened, which is an unknown session and refuses rather
    than assuming Session 0.
    """
    if not isinstance(observed, Mapping) or "session_id" not in observed:
        _fail(code, "the queried " + what + " process identity carries no measured "
                    "terminal-services session id, so Session-0 membership is not proven",
              refused=refused)
    session = observed["session_id"]
    if type(session) is not int or session != SESSION_ZERO:
        _fail(mismatch_code, "the measured " + what + " terminal-services session id is "
                            "not the services session (0)", refused=refused)


def _proven_birth_hex(observed: Mapping[str, Any], *, code: str) -> str:
    """Full-precision birth of a queried process, or a refusal to treat it as proven.

    Truncating to milliseconds is not a degraded-but-usable measurement: two
    processes can be created inside one millisecond, and PID reuse then makes
    the two indistinguishable.  An identity source that answers without the raw
    FILETIME has not measured the birth at all, so the check fails closed.
    """
    hex_value = observed.get("creation_filetime_hex")
    if not isinstance(hex_value, str) or FILETIME_HEX.fullmatch(hex_value) is None:
        _fail(code, "the queried process identity carries no raw 100ns creation "
                    "FILETIME, so this process birth is not proven at full precision")
    hundred_ns = observed.get("creation_filetime_100ns")
    if type(hundred_ns) is not int or format(hundred_ns, "016x") != hex_value:
        _fail(code, "the queried process identity's two creation FILETIME forms disagree")
    return hex_value


def _validate_hello(message: Mapping[str, Any]) -> dict[str, Any]:
    fields = {"schema", "type", "client_nonce", "client_pid", "client_creation_epoch_ms",
              "client_creation_filetime_hex", "client_image"}
    if set(message) != fields or message["type"] != "HELLO":
        _fail("HOST_BROKER_FRAME_INVALID", "HELLO fields are not closed")
    pid = message["client_pid"]
    birth_ms = message["client_creation_epoch_ms"]
    birth_hex = _require_filetime_hex(message["client_creation_filetime_hex"],
                                      "client_creation_filetime_hex")
    image = message["client_image"]
    if (type(pid) is not int or not 0 < pid < 2**32
            or type(birth_ms) is not int or not 0 < birth_ms <= 2**53 - 1
            or birth_ms != (int(birth_hex, 16) - FILETIME_EPOCH_100NS) // 10_000
            or not isinstance(image, str) or not 0 < len(image) <= 32768):
        _fail("HOST_BROKER_FRAME_INVALID",
              "HELLO process claims are malformed, or the millisecond and raw "
              "FILETIME birth forms do not describe one process start")
    return {"client_nonce": _require_nonce(message["client_nonce"], "client_nonce"),
            "client_pid": pid, "client_creation_epoch_ms": birth_ms,
            "client_creation_filetime_hex": birth_hex, "client_image": image}


def _validate_request(message: Mapping[str, Any]) -> dict[str, Any]:
    fields = {"schema", "type", "request_id", "op", "phase", "plan_sha256", "profile_sha256",
              "admission_id", "request_sha256", "token", "payload"}
    if set(message) != fields or message["type"] != "REQ":
        _fail("HOST_BROKER_FRAME_INVALID", "REQ fields are not closed")
    op = message["op"]
    if not isinstance(op, str) or op not in ALL_OPS or not _OP_NAME.fullmatch(op):
        _fail("HOST_BROKER_OP_UNKNOWN", "requested operation is outside the closed broker surface")
    if message["phase"] not in _PHASES:
        _fail("HOST_BROKER_BINDING_INVALID", "phase must be APPLY, RESTORE or LAUNCH")
    admission = message["admission_id"]
    if admission is not None and (not isinstance(admission, str)
                                  or not _ADMISSION.fullmatch(admission)):
        _fail("HOST_BROKER_BINDING_INVALID", "admission_id is malformed")
    # The frame's own request digest must recompute from the op and payload it
    # carries.  The session token is derived from this digest, so accepting a
    # self-consistent token over a payload that does not hash to the claimed
    # digest would let one request's authorization cover a different effect.
    if _require_sha(message["request_sha256"], "request_sha256") != canonical_sha(
            {"op": op, "payload": message["payload"]}):
        _fail("HOST_BROKER_REQUEST_SHA_MISMATCH",
              "request_sha256 does not recompute from the request op and payload")
    return {"request_id": _require_nonce(message["request_id"], "request_id"), "op": op,
            "phase": message["phase"],
            "plan_sha256": _require_sha(message["plan_sha256"], "plan_sha256"),
            "profile_sha256": _require_sha(message["profile_sha256"], "profile_sha256"),
            "admission_id": admission,
            "request_sha256": _require_sha(message["request_sha256"], "request_sha256"),
            "token": _require_sha(message["token"], "token"), "payload": message["payload"]}


def _validate_ack(message: Mapping[str, Any]) -> dict[str, Any]:
    fields = {"schema", "type", "server_nonce", "service_name", "service_sid", "pid",
              "process_start_epoch_ms", "process_start_filetime_hex"}
    if set(message) != fields or message["type"] != "ACK":
        _fail("HOST_BROKER_FRAME_INVALID", "ACK fields are not closed")
    pid, birth_ms = message["pid"], message["process_start_epoch_ms"]
    birth_hex = _require_filetime_hex(message["process_start_filetime_hex"],
                                      "process_start_filetime_hex")
    if (type(pid) is not int or not 0 < pid < 2**32
            or type(birth_ms) is not int or not 0 < birth_ms <= 2**53 - 1
            or birth_ms != (int(birth_hex, 16) - FILETIME_EPOCH_100NS) // 10_000):
        _fail("HOST_BROKER_FRAME_INVALID",
              "ACK process claims are malformed, or the millisecond and raw "
              "FILETIME birth forms do not describe one process start")
    if not isinstance(message["service_name"], str) or not isinstance(message["service_sid"], str):
        _fail("HOST_BROKER_FRAME_INVALID", "ACK service identity claims are malformed")
    return {"server_nonce": _require_nonce(message["server_nonce"], "server_nonce"),
            "service_name": message["service_name"], "service_sid": message["service_sid"],
            "pid": pid, "process_start_epoch_ms": birth_ms,
            "process_start_filetime_hex": birth_hex}


def _response(request_id: str, status: str, *, code: str | None, result: Any,
              effect_attempted: bool) -> dict[str, Any]:
    return {"schema": WIRE_SCHEMA, "type": "RES", "request_id": request_id, "status": status,
            "code": code, "result": result, "effect_attempted": bool(effect_attempted)}


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class WindowsHostBrokerClient:
    """Managed-side broker client with pinned two-way identity verification.

    Transport is injected: production uses the named pipe, software tests use
    an in-process pipe. One request may be in flight; after any transport
    error on a mutation the session is poisoned and the caller receives
    WindowsBrokerEffectUnknownError. The client never reconnects or replays
    by itself; open() starts a brand-new authenticated session.
    """

    def __init__(self, profile: HostResourceProfile, *, transport_factory: Callable[[], Any],
                 identity_api: Any = None):
        self.profile, self.identity = _profile_with_identity(profile)
        if not callable(transport_factory):
            _fail("HOST_BROKER_TRANSPORT_REQUIRED", "transport_factory is required")
        self._transport_factory = transport_factory
        self._identity_api = identity_api
        self._lock = threading.RLock()
        self._transport: Any = None
        self._key: str | None = None
        self._server_pid: int | None = None
        # The full-precision creation FILETIME of the broker peer this session
        # authenticated; every later request re-proves it before dispatch.
        self._server_birth_hex: str | None = None
        self._used_request_ids: set[str] = set()
        self._note: dict[str, Any] | None = None
        self._poisoned = False
        # A transport whose close() failed is held here forever: its pipe
        # handle may still be live, and any second close() could release an
        # OS handle number the kernel has already recycled to another object.
        # The failure is kept so every later caller sees the same unknown
        # close outcome instead of a silently "completed" teardown.
        self._close_unconfirmed: list[Any] = []
        self._close_unknown: BaseException | None = None
        # Managed session ownership.  The broker serves one instance and its
        # pipe accepts one authenticated connection at a time, so an admitted
        # operation may hold a live session only for the duration of its own
        # dispatch: _scope_lock serialises scopes, _session_owner names the
        # admission whose scope opened the session, and _scope_thread records
        # which thread may nest a scope without re-acquiring the lock.
        #
        # Lock discipline (deadlock rule): _lock is held across pipe I/O, so
        # no thread may ever wait on _lock inside scope arbitration.  Scope
        # bookkeeping (_scope_thread, _session_owner, _session_depth,
        # _host_scope_takeover, _host_launch_authorized) therefore lives under
        # its own _scope_guard, which is only ever held for bounded in-memory
        # critical sections - never across transport calls or store reads.
        # Order is _scope_lock -> _scope_guard; _lock sections run sequentially
        # after a guard section, never nested inside one.
        self._scope_lock = threading.Lock()
        self._scope_guard = threading.Lock()
        self._scope_thread: int | None = None
        self._session_owner: str | None = None
        self._session_depth = 0
        # A host APPLY/RESTORE session is claimed under the durable broker-
        # preflight row's identity and handed to the committed host admission
        # in exactly one trusted hop (host_scope_takeover).  While such a scope
        # is live this names (host admission id, phase, store-backed per-birth
        # launch-lineage verifier); it is dropped when the scope releases.
        self._host_scope_takeover: tuple[str, str, Any] | None = None
        # birth: owners whose qualification-launch lineage the takeover verifier
        # proved for the CURRENT host scope generation only.
        self._host_launch_authorized: set[str] = set()

    # -- session ------------------------------------------------------------

    def open(self) -> None:
        claim_thread = self._scope_thread
        if claim_thread is not None and threading.get_ident() != claim_thread:
            # A scoped claim is live: its owning scope opened and will close
            # this session.  A raw open from another thread would park a
            # second unowned session behind the claim, so it is refused
            # before any transport is built and no effect is attempted.
            _fail("HOST_BROKER_SCOPE_REQUIRED",
                  "a broker scope currently claims this session; open() is reserved "
                  "to the claiming scope's own thread, and nothing was sent")
        with self._lock:
            if self._transport is not None:
                _fail("HOST_BROKER_SESSION_ACTIVE", "call close() before opening a new session")
            if self._close_unknown is not None or self._close_unconfirmed:
                # An unresolved transport close means a pipe handle from an earlier
                # session may still be live and owned here.  Starting a fresh
                # authenticated session on top of that ambiguity would let two
                # sessions coexist over handles nobody can account for, so the
                # fence blocks open as well as close until the process restarts.
                raise WindowsBrokerError(
                    "HOST_BROKER_IPC_CLOSE_UNKNOWN",
                    "an earlier broker session close (or the cleanup of a failed open) "
                    "ended unknown; its transport is retained, no new session is opened, "
                    "and the outcome must stay UNKNOWN with no replay",
                    safe_retry=False, stage="execution") from self._close_unknown
            # A phase/plan/admission note is bound to one authenticated session.
            # It must never survive a re-open, or a stale admission could bind a
            # request on a pipe whose peer was re-verified independently.
            self._note = None
            if self._identity_api is None:
                self._identity_api = CtypesBrokerIdentityApi()
            transport = self._transport_factory()
            try:
                claims = self._own_process_claims()
                hello = {"schema": WIRE_SCHEMA, "type": "HELLO", "client_nonce": new_nonce(),
                         "client_pid": claims["pid"],
                         "client_creation_epoch_ms": claims["creation_epoch_ms"],
                         "client_creation_filetime_hex": claims["creation_filetime_hex"],
                         "client_image": claims["image_path"]}
                raw = transport.request(encode_frame(hello))
                ack = _validate_ack(_decode_one(raw, 0)[0])
                peer_pid = transport.peer_pid()
                if type(peer_pid) is not int or not 0 < peer_pid < 2**32:
                    _fail("HOST_BROKER_TRANSPORT_PEER_REQUIRED",
                          "the transport must report the real pipe server PID")
                self._verify_server(ack, peer_pid)
            except BaseException:
                # The original open failure keeps propagating; a failed
                # transport close is retained and marked unknown instead of
                # being swallowed or retried.  The same persistent fence that a
                # failed close() sets applies here, because the half-opened
                # transport may still hold a live pipe handle.
                close_error = self._close_once(transport)
                if close_error is not None:
                    self._close_unknown = close_error
                raise
            self._transport = transport
            self._key = session_key(hello["client_nonce"], ack["server_nonce"])
            self._server_pid = peer_pid
            self._server_birth_hex = ack["process_start_filetime_hex"]
            self._used_request_ids = set()
            self._poisoned = False
        # A fresh authenticated session never inherits a previous session's
        # host-scope takeover or its memoized nested-launch proofs.  Scope
        # bookkeeping is cleared under its own guard, after the _lock section:
        # the two lock families are never nested.
        with self._scope_guard:
            self._host_scope_takeover = None
            self._host_launch_authorized = set()

    def close(self) -> None:
        claim_thread = self._scope_thread
        if claim_thread is not None and threading.get_ident() != claim_thread:
            # Releasing the pipe handle of a claimed session belongs to the
            # claiming scope alone; a foreign close would tear down a session
            # another admitted operation is still driving.  Refused before any
            # handle is released.
            _fail("HOST_BROKER_SCOPE_REQUIRED",
                  "a broker scope currently claims this session; close() is reserved "
                  "to the claiming scope's own thread, and no handle was released")
        # Scope bookkeeping is cleared before the transport section: clearing
        # happens even when _close_once below ends unknown, exactly as before,
        # and the two lock families are never nested.
        with self._scope_guard:
            self._session_owner = None
            self._host_scope_takeover = None
            self._host_launch_authorized = set()
        with self._lock:
            if self._close_unknown is not None:
                # One-time fence: a session whose close failed keeps its
                # transport object held and is never closed a second time;
                # every caller keeps receiving the same UNKNOWN outcome.
                raise WindowsBrokerError(
                    "HOST_BROKER_IPC_CLOSE_UNKNOWN",
                    "a previous broker session close ended unknown; the transport "
                    "handle is retained, no further close is attempted, and the "
                    "outcome must be reported as UNKNOWN with no replay",
                    safe_retry=False, stage="execution") from self._close_unknown
            transport, self._transport = self._transport, None
            self._key = None
            self._server_pid = None
            self._note = None
            close_error = self._close_once(transport)
            if close_error is not None:
                self._close_unknown = close_error
                raise WindowsBrokerError(
                    "HOST_BROKER_IPC_CLOSE_UNKNOWN",
                    "the broker session close failed; the outcome is unknown, the "
                    "transport handle is retained, and the close must be reported "
                    "as UNKNOWN without relabeling any committed effect as safe to "
                    "retry",
                    safe_retry=False, stage="execution") from close_error

    def _close_once(self, transport: Any) -> BaseException | None:
        """Close a transport at most once; a failure is retained, never retried."""
        if transport is None:
            return None
        try:
            transport.close()
        except BaseException as exc:
            self._close_unconfirmed.append(transport)
            return exc
        return None

    # -- scoped session ownership ------------------------------------------

    SESSION_SCOPE_WAIT_S = 30.0

    def session_scope(self, owner: str) -> "_BrokerSessionScope":
        """One authenticated broker IPC lifecycle owned by one admitted step.

        The desktop create/launch/settle steps of a birth are separate admitted
        operations on a pipe that the broker serves one connection at a time.
        Whoever calls ``call()`` must therefore own an explicitly opened and
        explicitly closed session; the previous behaviour of assuming that a
        session opened for some other operation is still live is exactly what
        this replaces.

        ``owner`` is the admission id the step's requests are bound to
        (``birth:<32 hex>`` for one birth, the job/operation id for a host
        change).  The rules are fail closed:

        * scopes are serialised process-wide, so two admitted operations never
          interleave requests over one session and a scope can never hijack a
          session another operation is using;
        * a session this scope did not open is adopted only when its binding
          note already names exactly this owner, so a birth step cannot ride an
          APPLY/RESTORE host-change session, an unbound session, or another
          birth's session, and never closes a session it did not open;
        * a scope holds the session only for the enclosed dispatch, so an idle
          client cannot park the single-instance pipe;
        * an unresolved open or close leaves the existing one-time
          ``HOST_BROKER_IPC_CLOSE_UNKNOWN`` fence in place, which blocks every
          later open and close.  No scope retries or reconnects.
        """
        if not isinstance(owner, str) or not _ADMISSION.fullmatch(owner):
            _fail("HOST_BROKER_BINDING_INVALID",
                  "session scope owner must be a bounded admission id")
        return _BrokerSessionScope(self, owner)

    def host_scope_takeover(self, previous_owner: str, admission_id: str, *,
                            phase: str, nested_verifier: Any = None) -> None:
        """Move the daemon's host-control scope to its committed admission, once.

        A host control operation's loopback and WFP observation preflights run
        before the executor admits anything, so the daemon claims the session
        scope under the pre-committed broker-preflight row's operation id and
        calls this exactly once from inside that still-held scope, immediately
        after the store commits the host-control admission and the executor
        notes it on this same session.  Every rule is fail closed:

        * the caller thread must be the scope-owning thread at scope depth one,
          so only the daemon dispatch holding the claim can move it;
        * the live, unpoisoned session must still be owned by previous_owner
          and must never have been taken over before;
        * the session's current binding note must already name admission_id
          under exactly phase - the new owner is bound to the admission the
          store committed and the executor noted, never accepted as a
          caller-supplied string;
        * after the hop the original admission id stays immutable for the rest
          of the operation, and no takeover ever re-binds an already-owned or
          foreign session.

        nested_verifier is provided for APPLY only: a daemon callback that must
        prove from durable store state that one birth: LAUNCH scope is a
        qualification child of this exact admission.  RESTORE admits no
        children, so any cross-owner nesting under a RESTORE scope is refused.
        """
        if phase not in {"APPLY", "RESTORE"}:
            _fail("HOST_BROKER_BINDING_INVALID",
                  "host scope takeover phase must be APPLY or RESTORE")
        if not isinstance(previous_owner, str) or not _ADMISSION.fullmatch(previous_owner):
            _fail("HOST_BROKER_BINDING_INVALID",
                  "takeover previous owner must be a bounded admission id")
        if not isinstance(admission_id, str) or not _ADMISSION.fullmatch(admission_id):
            _fail("HOST_BROKER_BINDING_INVALID",
                  "takeover admission id must be a bounded admission id")
        if phase == "APPLY":
            if nested_verifier is None or not callable(nested_verifier):
                _fail("HOST_BROKER_BINDING_INVALID",
                      "an APPLY takeover must carry the daemon's durable launch-lineage verifier")
        elif nested_verifier is not None:
            _fail("HOST_BROKER_BINDING_INVALID",
                  "only an APPLY host admission may admit nested birth launch scopes")
        # Scope state and transport state are checked in two sequential
        # critical sections (guard, then lock): the caller is the scope-owning
        # thread holding the scope lock, open()/close()/call() from any other
        # thread are refused on _scope_thread, so nothing can move the live
        # session between the sections.
        thread = threading.get_ident()
        with self._scope_guard:
            if (self._host_scope_takeover is not None
                    or self._scope_thread != thread
                    or self._session_owner != previous_owner
                    or self._session_depth != 1):
                _fail("HOST_BROKER_SCOPE_TAKEOVER_REFUSED",
                      "this thread does not hold the claimed host scope at depth one, "
                      "or the host scope already took over; no ownership moved and no "
                      "request was sent")
        with self._lock:
            if self._transport is None or self._key is None or self._poisoned:
                _fail("HOST_BROKER_SCOPE_TAKEOVER_REFUSED",
                      "the claimed host scope has no live authenticated session; no "
                      "ownership moved and no request was sent")
            note = self._note
        if (note is None or note.get("phase") != phase
                or note.get("admission_id") != admission_id):
            _fail("HOST_BROKER_SCOPE_TAKEOVER_REFUSED",
                  "the session note does not bind this admission id under this phase; a "
                  "takeover may only name the durable admission already noted on this session")
        with self._scope_guard:
            self._session_owner = admission_id
            self._host_scope_takeover = (admission_id, phase, nested_verifier)
            self._host_launch_authorized = set()

    def _own_process_claims(self) -> dict[str, Any]:
        api = self._identity_api
        if api is None:
            _fail("HOST_BROKER_IDENTITY_API_REQUIRED", "client identity API is unavailable")
        claims = api.process_identity(api.current_process_id())
        # The client asserts its own birth to the broker, and the broker re-reads
        # it live on every privileged effect.  An identity source that reports only
        # a millisecond birth cannot separate a PID recycled inside that
        # millisecond, so the session must not start on an unproven claim.
        _proven_birth_hex(claims, code="HOST_BROKER_CLIENT_BIRTH_UNPROVEN")
        return claims

    def _verify_server(self, ack: dict[str, Any], transport_peer_pid: int) -> None:
        identity = self.identity
        api = self._identity_api
        if (ack["service_name"].casefold() != identity.service_name.casefold()
                or ack["service_sid"].casefold() != identity.service_sid.casefold()):
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "broker hello identity differs from the pinned profile identity")
        if api.lookup_service_sid(identity.service_name) != identity.service_sid:
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "live service SID differs from the pinned broker SID")
        if api.service_sid_type(identity.service_name) != SERVICE_SID_TYPE_UNRESTRICTED:
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "live broker service sid_type is not the pinned UNRESTRICTED (1)")

        # The SCM name matching the pin is not enough: whoever can write the service
        # object can re-point its binary path and argv, which would leave every
        # content check below verifying a different service.  So the service object
        # itself is pinned and its DACL is read live, with READ_CONTROL only -
        # exactly what Bootstrap grants this peer.
        reader = getattr(api, "service_security_sha256", None)
        if reader is None:
            _fail("HOST_BROKER_SERVER_SERVICE_DESCRIPTOR_UNVERIFIED",
                  "the identity API cannot read the broker service security descriptor",
                  refused=False)
        if reader(identity.service_name) != identity.service_security_descriptor_sha256:
            _fail("HOST_BROKER_SERVER_SERVICE_DESCRIPTOR_MISMATCH",
                  "broker service security descriptor differs from the pinned digest",
                  refused=False)
        acl_reader = getattr(api, "service_security_acl", None)
        if acl_reader is None:
            _fail("HOST_BROKER_SERVER_SERVICE_DESCRIPTOR_UNVERIFIED",
                  "the identity API cannot read the broker service DACL",
                  refused=False)
        verify_service_acl(
            acl_reader(identity.service_name), service_sid=identity.service_sid,
            peer_sid=policy_service_sid(self.profile),
            code_prefix="HOST_BROKER_SERVER_SERVICE")
        config = api.service_config(identity.service_name)
        command_line = str(config.get("service_command_line", ""))
        parsed_image = parse_service_binary_path(command_line)
        if (not command_line
                or hashlib.sha256(command_line.encode("utf-8")).hexdigest()
                != identity.command_line_sha256
                or parsed_image is None
                or ntpath.normcase(parsed_image) != ntpath.normcase(identity.binary_path)
                or str(config.get("start_name", "")).casefold() != "localsystem"):
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "SCM full command line, parsed image path, or logon account differs from the pins")
        # The real pipe-transported server PID (GetNamedPipeServerProcessId on
        # production), the live SCM PID for the broker service, and the ACK
        # claim must all be the one same process.
        if (api.service_running_pid(identity.service_name) != transport_peer_pid
                or ack["pid"] != transport_peer_pid):
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "SCM-reported service PID differs from the transport-authenticated peer")
        observed = api.process_identity(transport_peer_pid)
        # Full 100ns equality: a millisecond birth stamp would let a process
        # created in the same millisecond as the real broker answer this check.
        _require_session_zero(observed, code="HOST_BROKER_SERVER_SESSION_UNPROVEN",
                              mismatch_code="HOST_BROKER_SERVER_SESSION_MISMATCH",
                              what="broker service")
        if (_proven_birth_hex(observed, code="HOST_BROKER_SERVER_BIRTH_UNPROVEN")
                != ack["process_start_filetime_hex"]
                or ntpath.normcase(observed["image_path"]) != ntpath.normcase(identity.binary_path)):
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "peer process birth time or image differs from the pins")
        # A LocalSystem service process carries TokenUser S-1-5-18; the
        # per-service SID is an SCM/virtual-account binding, never TokenUser.
        if observed["token_user_sid"].casefold() != LOCAL_SYSTEM_SID.casefold():
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "broker peer TokenUser is not LocalSystem (S-1-5-18)")
        # TokenUser being LocalSystem proves nothing about *which* service this
        # is: every LocalSystem service has it.  For sid_type UNRESTRICTED (1)
        # Windows adds the per-service SID to TOKEN_GROUPS, and that is where
        # the pinned broker SID must appear.  Another LocalSystem service, or a
        # peer that only names the SID in its ACK, is refused here.
        if identity.service_sid.casefold() == LOCAL_SYSTEM_SID.casefold():
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "pinned broker service SID must not be LocalSystem")
        groups = _token_group_sids(observed)
        if identity.service_sid.casefold() not in groups:
            _fail("HOST_BROKER_SERVER_SID_GROUP_MISSING",
                  "broker peer TOKEN_GROUPS do not carry the pinned per-service broker SID")
        _require_usable_group_sid(observed, identity.service_sid,
                                  attrs_code="HOST_BROKER_SERVER_SID_GROUP_ATTRS_UNREADABLE",
                                  unusable_code="HOST_BROKER_SERVER_SID_GROUP_NOT_ENABLED",
                                  who="broker peer")
        # The SCM configuration says what the service is supposed to be; the
        # token says what the running process actually is, and a service whose
        # sid_type was changed keeps its old token until it restarts.  A
        # UNRESTRICTED (1) token still answers TOKEN_RESTRICTED_SIDS, with a
        # readable GroupCount of zero: an unreadable list is not proof of an
        # unconstrained token, and a non-empty list is a RESTRICTED token.
        if "token_restricted_sids" not in observed:
            _fail("HOST_BROKER_SERVER_RESTRICTED_SID_UNREADABLE",
                  "broker peer TOKEN_RESTRICTED_SIDS did not return a readable structure")
        if list(observed["token_restricted_sids"]):
            _fail("HOST_BROKER_SERVER_RESTRICTED_SID_UNEXPECTED",
                  "broker peer token carries restricted SIDs although the profile pins an "
                  "UNRESTRICTED (1) broker service")
        if api.file_sha256(identity.binary_path) != identity.binary_sha256:
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "broker image content differs from the pinned binary hash")
        # The bytes alone are not enough: an attacker who can swap the image can
        # also re-point it, so the image's security descriptor is pinned too.
        if (api.file_security_sha256(identity.binary_path)
                != identity.binary_security_descriptor_sha256):
            _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                  "broker image security descriptor differs from the pinned descriptor")

    # -- binding note --------------------------------------------------------

    def note_admission(self, *, phase: str, plan_sha256: str, admission_id: str,
                       effects: tuple[Mapping[str, str], ...] = ()) -> None:
        """Bind this session's wire requests to the caller's admitted plan.

        This is a request-binding note only: it names the plan/phase/admission
        the executor was admitted under so every request token is bound, and
        it authorizes nothing by itself.  The broker decides by reading back
        the daemon's committed OperationStore admission and its durable
        journal, so a note here cannot open an effect the store did not
        commit, and the effects argument is accepted but ignored.
        """
        if phase not in _MUTATION_PHASES:
            _fail("HOST_BROKER_BINDING_INVALID",
                  "note phase must be APPLY, RESTORE or LAUNCH")
        _require_sha(plan_sha256, "plan_sha256")
        if not isinstance(admission_id, str) or not _ADMISSION.fullmatch(admission_id):
            _fail("HOST_BROKER_BINDING_INVALID", "note admission_id is required and must be well formed")
        effects_list = []
        for effect in effects:
            if not isinstance(effect, Mapping) or set(effect) != {"op", "resource_sha256"} \
                    or effect["op"] not in MUTATION_OPS:
                _fail("HOST_BROKER_BINDING_INVALID", "note effect rows are not closed mutation ops")
            effects_list.append({"op": str(effect["op"]),
                                 "resource_sha256": _require_sha(effect["resource_sha256"],
                                                                 "effect resource_sha256")})
        with self._lock:
            self._note = {"phase": phase, "plan_sha256": plan_sha256,
                          "admission_id": admission_id}

    # -- calls ---------------------------------------------------------------

    def _reverify_server_peer(self) -> None:
        """Re-prove the broker side of this session before any request dispatch.

        A connected named pipe does not notice its peer process being replaced: the
        broker service can restart, be reconfigured, or have its PID recycled while
        the pipe still carries bytes.  open() measured the peer exactly once, so each
        request re-checks the live SCM binding, that PID's full-precision birth and
        its measured Session-0 membership against what open() proved.  Any drift
        poisons the session: no further request leaves this process, and nothing is
        replayed on the stale connection.
        """
        api = self._identity_api
        if api is None or self._server_pid is None or self._server_birth_hex is None:
            self._poisoned = True
            _fail("HOST_BROKER_SERVER_IDENTITY_UNKNOWN",
                  "this broker session has no recorded server binding to re-verify")
        identity = self.identity
        try:
            # Fresh kernel fact first: GetNamedPipeServerProcessId on THIS
            # retained client handle, not the connect-time cache.  A connected
            # pipe does not notice its server process being replaced, so every
            # request re-asks the pipe itself and refuses drift closed.
            if self._transport.peer_pid() != self._server_pid:
                _fail("HOST_BROKER_SERVER_PEER_DRIFT",
                      "the live pipe reports a server process different from the peer "
                      "this session authenticated, so the connection no longer denotes it")
            if api.service_running_pid(identity.service_name) != self._server_pid:
                _fail("HOST_BROKER_SERVER_SERVICE_DRIFT",
                      "the SCM-reported broker PID is no longer the pipe peer this session "
                      "authenticated")
            if api.service_sid_type(identity.service_name) != SERVICE_SID_TYPE_UNRESTRICTED:
                _fail("HOST_BROKER_SERVER_SERVICE_DRIFT",
                      "the live broker sid_type is no longer the pinned UNRESTRICTED (1)")
            if api.lookup_service_sid(identity.service_name) != identity.service_sid:
                _fail("HOST_BROKER_SERVER_SERVICE_DRIFT",
                      "the live broker service SID is no longer the pinned broker SID")
            observed = api.process_identity(int(self._server_pid))
            if (_proven_birth_hex(observed, code="HOST_BROKER_SERVER_BIRTH_UNPROVEN")
                    != self._server_birth_hex):
                _fail("HOST_BROKER_SERVER_BIRTH_FORGED",
                      "the broker peer's creation FILETIME differs from the birth this "
                      "session authenticated, so the pipe no longer denotes that process")
            _require_session_zero(observed, code="HOST_BROKER_SERVER_SESSION_UNPROVEN",
                                  mismatch_code="HOST_BROKER_SERVER_SESSION_MISMATCH",
                                  what="broker service")
            observed_image = observed.get("image_path")
            if not isinstance(observed_image, str) or not observed_image:
                _fail("HOST_BROKER_SERVER_IMAGE_UNPROVEN",
                      "the queried broker peer identity carries no observed image path, "
                      "so the pinned binary binding is not proven")
            if ntpath.normcase(observed_image) != ntpath.normcase(identity.binary_path):
                _fail("HOST_BROKER_SERVER_IDENTITY_MISMATCH",
                      "the broker peer image differs from the pinned broker binary")
        except WindowsBrokerError:
            # Every identity-query or identity-validation failure fences the
            # session, including an observation that merely lacks the proof the
            # check needs (unproven birth, missing session id or image path).
            # Nothing was dispatched here -- reverify runs before a request
            # leaves -- so no effect is outstanding, but the session must never
            # serve again on an unproven identity, and every later call answers
            # HOST_BROKER_SESSION_REQUIRED rather than re-querying.
            self._poisoned = True
            raise
        except BaseException as exc:
            self._poisoned = True
            raise WindowsBrokerError(
                "HOST_BROKER_SERVER_IDENTITY_UNKNOWN",
                "the broker peer could not be re-queried or its observation was "
                "malformed; the session is closed to further requests and no effect "
                "is replayed",
                safe_retry=False, stage="execution") from exc

    def call(self, op: str, payload: Any, *, phase: str | None = None,
             plan_sha256: str | None = None, admission_id: str | None = None) -> Any:
        if op not in ALL_OPS or not _OP_NAME.fullmatch(op):
            _fail("HOST_BROKER_OP_UNKNOWN", "operation is outside the closed broker surface")
        with self._lock:
            if self._transport is None or self._key is None or self._poisoned:
                _fail("HOST_BROKER_SESSION_REQUIRED",
                      "no live authenticated broker session; open() explicitly, never auto-replay")
            claim_thread = self._scope_thread
            if claim_thread is not None and threading.get_ident() != claim_thread:
                # While a scope claim is live only that scope's thread may put
                # requests on the session: a foreign raw call could interleave
                # between the admitted operation's requests and ride its
                # authenticated session.  Refused before anything is sent; the
                # session state is untouched and no effect is attempted.
                _fail("HOST_BROKER_SCOPE_REQUIRED",
                      "a broker scope currently claims this session; requests are reserved "
                      "to the claiming scope's own thread, and nothing was sent")
            self._reverify_server_peer()
            if op in READ_OPS:
                # Loopback baseline reads and WFP observe/preflight run before
                # any executor admission.  They carry a fixed OBSERVE binding
                # and are independently bounded server-side: the phase can
                # never authorize a mutation, and no preflight note can be
                # smuggled into a read or vice versa.
                if phase is not None or plan_sha256 is not None or admission_id is not None:
                    _fail("HOST_BROKER_BINDING_INVALID",
                          "observe reads carry no mutation binding")
                use_phase, use_plan, use_admission = "OBSERVE", self.profile.sha256, None
            else:
                binding_note = self._note
                use_phase = phase or (binding_note or {}).get("phase")
                use_plan = plan_sha256 or (binding_note or {}).get("plan_sha256")
                use_admission = admission_id if admission_id is not None \
                    else (binding_note or {}).get("admission_id")
                if use_phase is None or use_plan is None or use_admission is None:
                    _fail("HOST_BROKER_BINDING_REQUIRED",
                          "mutations require a current admission/plan/phase note")
                if op in _LAUNCH_OPS and use_phase != "LAUNCH":
                    _fail("HOST_BROKER_BINDING_INVALID", "desktop operations are LAUNCH-phase only")
                if op in _HOST_CHANGE_OPS and use_phase not in {"APPLY", "RESTORE"}:
                    _fail("HOST_BROKER_BINDING_INVALID",
                          "host-change mutations are APPLY/RESTORE-phase only")
            _require_sha(use_plan, "plan_sha256")
            request_id = new_nonce()
            if request_id in self._used_request_ids:
                _fail("HOST_BROKER_REQUEST_REPLAYED", "request nonce collision inside one session")
            self._used_request_ids.add(request_id)
            request_sha256 = canonical_sha({"op": op, "payload": payload})
            token = request_token(key=self._key, request_id=request_id, op=op,
                                  phase=use_phase, plan_sha256=use_plan,
                                  profile_sha256=self.profile.sha256,
                                  admission_id=use_admission, request_sha256=request_sha256)
            frame = encode_frame({"schema": WIRE_SCHEMA, "type": "REQ", "request_id": request_id,
                                  "op": op, "phase": use_phase, "plan_sha256": use_plan,
                                  "profile_sha256": self.profile.sha256,
                                  "admission_id": use_admission,
                                  "request_sha256": request_sha256, "token": token,
                                  "payload": payload})
            try:
                raw = self._transport.request(frame)
            except BaseException as exc:
                # IPC loss is UNKNOWN in BOTH directions.  The request already
                # left this process, so a read that loses its transport is not a
                # definite negative either: the broker may have answered, have
                # answered partially, or already applied the rule the read was
                # meant to confirm.  Returning an ordinary refusal here would let
                # a caller conclude "no baseline / not present" from a state this
                # process never observed.  The session is fenced once and the
                # transport closed once in both cases; a new session requires an
                # explicit open(), never an implicit retry.
                self._poisoned = True
                transport, self._transport = self._transport, None
                close_error = self._close_once(transport)
                if op in MUTATION_OPS:
                    raise WindowsBrokerEffectUnknownError(
                        "HOST_BROKER_IPC_UNKNOWN",
                        "the mutation was dispatched and the broker connection was lost; "
                        "durable state must stay RECOVERY_REQUIRED and automatic replay is forbidden",
                        safe_retry=False, stage="execution",
                        details={"op": op, "admission_id": use_admission,
                                 "cause_type": type(exc).__name__,
                                 "close_state": "UNKNOWN" if close_error else "CLOSED",
                                 "close_cause_type": (type(close_error).__name__
                                                      if close_error else None)}) from None
                raise WindowsBrokerEffectUnknownError(
                    "HOST_BROKER_IPC_UNKNOWN",
                    "the read was dispatched and the broker connection was lost before any "
                    "response; the observation is unestablished rather than answered, so the "
                    "caller must report UNKNOWN and re-read only on an explicitly opened "
                    "session, never as an automatic retry",
                    safe_retry=False, stage="execution",
                    details={"op": op, "effect_attempted": False, "read_state": "UNKNOWN",
                             "observation_state": "UNKNOWN",
                             "cause_type": type(exc).__name__,
                             "close_state": "UNKNOWN" if close_error else "CLOSED",
                             "close_cause_type": (type(close_error).__name__
                                                  if close_error else None),
                             "replayed": False}) from None
            # Everything from here runs AFTER the request was dispatched: any
            # decode or closed-envelope failure of the response (truncated,
            # schema-forged, wrong request_id, contradictory REFUSED with
            # effect_attempted) is classified like an ambiguous native answer,
            # never as a "no effect" refusal. The session is poisoned once, a
            # mutation session is closed once, and nothing is replayed.
            try:
                response = _validate_response(raw, request_id)
            except BaseException as exc:
                self._poisoned = True
                close_error = None
                if op in MUTATION_OPS:
                    transport, self._transport = self._transport, None
                    close_error = self._close_once(transport)
                raise WindowsBrokerEffectUnknownError(
                    "HOST_BROKER_RESPONSE_UNKNOWN",
                    "the response on the authenticated session failed closed-envelope "
                    "validation after the request was dispatched; the effect state is "
                    "unestablished, this session is fenced, and automatic replay is "
                    "forbidden",
                    safe_retry=False, stage="execution",
                    details={"op": op, "admission_id": use_admission,
                             "cause_code": (getattr(exc, "code", None)
                                            or type(exc).__name__),
                             "close_state": ("UNKNOWN" if close_error else "CLOSED"
                                             if op in MUTATION_OPS else "OPEN"),
                             "close_cause_type": (type(close_error).__name__
                                                  if close_error else None)}) from None
            status = response["status"]
            if status == "OK":
                return response["result"]
            if status == "REFUSED":
                raise WindowsBrokerRefusedError(
                    response["code"] or "HOST_BROKER_REFUSED",
                    "the broker refused the request before dispatching a native effect",
                    safe_retry=False, stage="execution",
                    details={"op": op, "admission_id": use_admission})
            close_error = None
            self._poisoned = True
            if op in MUTATION_OPS:
                transport, self._transport = self._transport, None
                close_error = self._close_once(transport)
            raise WindowsBrokerEffectUnknownError(
                response["code"] or "HOST_BROKER_EFFECT_UNKNOWN",
                "the broker dispatched the native effect and cannot prove its outcome; "
                "durable state must stay RECOVERY_REQUIRED and automatic replay is forbidden",
                safe_retry=False, stage="execution",
                details={"op": op, "admission_id": use_admission,
                         "close_state": ("UNKNOWN" if close_error else "CLOSED"
                                         if op in MUTATION_OPS else "OPEN"),
                         "close_cause_type": (type(close_error).__name__
                                              if close_error else None)})

    # -- route adapters -------------------------------------------------------

    def loopback_api(self) -> "WindowsBrokerLoopbackApi":
        return WindowsBrokerLoopbackApi(self)

    def wfp_mutation_api(self) -> "WindowsWfpBrokerMutationApi":
        return WindowsWfpBrokerMutationApi(self)

    def launch_api(self) -> WindowsBrokerLaunchApi:
        return WindowsBrokerLaunchApi(self)

    def duplicate_to_broker(self, handle: int) -> int:
        """Refused: the managed process never opens the broker process.

        Duplicating from here needs PROCESS_DUP_HANDLE on the sid_type=1 broker,
        a new cross-service right for the sid_type=3 ControlDaemon that a
        restricted service normally cannot obtain in the first place.  The safe
        direction is the opposite one: the broker duplicates the specific object
        out of the peer it already authenticated by PID, birth and image, and
        verifies that object's provenance before using it.  No handle therefore
        crosses the pipe from this side.
        """
        _fail("HOST_BROKER_HANDLE_DIRECTION_REFUSED",
              "the managed side may not duplicate handles into the broker process: "
              "the broker must pull a specific handle from the authenticated peer")

    @staticmethod
    def launch_admission_id(birth_admission_sha256: str) -> str:
        return "birth:" + birth_admission_sha256[:32]

    def record_launch_authority(self, birth_admission_sha256: str, *,
                                effects: tuple[Mapping[str, str], ...] = ()) -> str:
        """Note the LAUNCH-phase binding for one birth digest.

        The T037 launch route calls this after its in-process birth gates so
        the wire token carries the birth-derived admission id.  It is a note
        only: the broker executes a desktop operation only against a persisted
        launch authority it can read back itself, and refuses fail closed
        until such an authority is wired.
        """
        validate_launch_birth_admission(birth_admission_sha256,
                                        profile_sha256=self.profile.sha256)
        admission_id = self.launch_admission_id(birth_admission_sha256)
        self.note_admission(phase="LAUNCH", plan_sha256=self.profile.sha256,
                            admission_id=admission_id, effects=effects)
        return admission_id

    def desktop_create(self, *, birth_admission_sha256: str) -> dict[str, Any]:
        validate_launch_birth_admission(birth_admission_sha256,
                                        profile_sha256=self.profile.sha256)
        result = self.call("desktop.create",
                           {"birth_binding_sha256": birth_admission_sha256})
        if not isinstance(result, dict) or set(result) != {"desktop_id", "station_name",
                                                           "lp_desktop", "lp_desktop_sha256"}:
            raise WindowsBrokerEffectUnknownError(
                "HOST_BROKER_RESULT_UNKNOWN",
                "the broker desktop create response is malformed and its effect is unproven",
                safe_retry=False, stage="execution")
        _require_sha(result["lp_desktop_sha256"], "lp_desktop_sha256")
        return result


class _BrokerSessionScope:
    """Context manager returned by ``WindowsHostBrokerClient.session_scope``.

    Entering claims the single broker pipe session for one admitted step.  If no
    session is live, the scope opens one itself and closes it on exit; if a
    session is already live it is adopted only when its binding note already
    names this same owner, and then it is left open for whoever opened it.
    Nested scopes for the same owner (a step that must note its admission and
    dispatch inside one authenticated session) reuse the live session.  Every
    other case is refused before a request leaves this process, with no effect
    attempted and no retry.

    One exception is checked, never assumed: a host APPLY scope may nest the
    desktop steps of one DISTINCT birth: owner on its own thread, because the
    qualification route launches its Session-0 probe child inside the APPLY it
    was admitted under.  That nesting is admitted only when the client's host
    scope carries the daemon's store-backed per-birth verifier and the verifier
    proves this exact birth: owner names a stored launch admission of this exact
    committed APPLY admission (see host_scope_takeover).  The nested scope never
    owns or closes the host session, restores the enclosing host note when it
    exits, and its release is close-once: release()/__exit__ after the first
    completion is a no-op, so a finally block can never re-attempt an
    ambiguous close.
    """

    __slots__ = ("_client", "_owner", "_owns_transport",
                 "_nested", "_prior_note", "_released")

    def __init__(self, client: "WindowsHostBrokerClient", owner: str) -> None:
        self._client = client
        self._owner = owner
        self._owns_transport = False
        self._nested = False
        self._prior_note = None
        self._released = False

    def _release_claim(self) -> None:
        """Undo an outermost claim; used on refusal and on final exit."""
        client = self._client
        with client._scope_guard:
            client._session_depth = 0
            client._session_owner = None
            # A host scope takeover and its memoized nested-launch proofs belong
            # to exactly one outermost scope generation.  No other thread can be
            # claiming while a live host scope holds the scope lock, so clearing
            # here can only drop the generation this release ends.
            client._host_scope_takeover = None
            client._host_launch_authorized = set()
            client._scope_thread = None
        client._scope_lock.release()

    def _authorized_qualified_nesting(self, client) -> bool:
        """True only for a birth: LAUNCH scope the host APPLY proves right now.

        Called with only the scope lock held (never the client _lock, which is
        held across pipe I/O) from the same-thread, different-owner entry case.
        Nesting under a foreign owner is admitted only while the
        live host scope is an APPLY that completed its store-bound takeover, and
        the daemon-supplied verifier proves this exact birth: owner is a stored
        launch admission of that exact committed admission.  The proof is then
        memoized for this host scope generation only (a birth enters its
        desktop.create, launch_create and settle scopes repeatedly).  A False,
        missing or raising verifier is a refusal: no request leaves.  This is
        client-side scope arbitration only; it never authorizes an effect - the
        broker re-reads the whole birth/host admission chain server-side first.
        """
        with client._scope_guard:
            takeover = client._host_scope_takeover
            if (takeover is None or client._session_owner != takeover[0]
                    or takeover[1] != "APPLY"):
                return False
            if self._owner in client._host_launch_authorized:
                return True
            verifier = takeover[2]
        if verifier is None:
            return False
        try:
            proven = bool(verifier(self._owner))
        except BaseException:
            return False
        if not proven:
            return False
        with client._scope_guard:
            # Only the scope-owning thread moves this generation's bookkeeping
            # and the verifier ran synchronously on that same thread, so the
            # memo still belongs to the generation the snapshot named.
            client._host_launch_authorized.add(self._owner)
        return True

    def __enter__(self) -> "_BrokerSessionScope":
        client = self._client
        thread = threading.get_ident()
        # _scope_thread is a single atomic reference read: a foreign thread
        # never waits on _lock (which is held across pipe I/O) here, so an
        # unrelated birth contends only on _scope_lock and fails bounded.
        if client._scope_thread == thread:
            with client._scope_guard:
                if client._session_owner == self._owner:
                    # Same thread, same owner: nesting inside one admitted step.
                    client._session_depth += 1
                    return self
            # Same thread, different owner: refused unless this is one of
            # the proven qualification-child birth scopes of the live host
            # APPLY on this very thread; the owner string proves nothing.
            if not self._authorized_qualified_nesting(client):
                _fail("HOST_BROKER_SESSION_BUSY",
                      "this thread already holds a broker session scope for a "
                      "different admission; scopes nest only inside one owner, or "
                      "inside a host APPLY whose durable birth lineage was proven")
            self._nested = True
            self._prior_note = dict(client._note) if client._note is not None else None
            with client._scope_guard:
                client._session_depth += 1
            return self
        if not client._scope_lock.acquire(timeout=client.SESSION_SCOPE_WAIT_S):
            _fail("HOST_BROKER_SESSION_BUSY",
                  "another admitted operation currently owns the single broker pipe "
                  "session; no request was sent for this admission and nothing here retries")
        client._scope_thread = thread
        with client._scope_guard:
            client._session_depth = 1
            prior_owner = client._session_owner
            client._session_owner = self._owner
        with client._lock:
            transport_live = client._transport is not None
            note = client._note
        if transport_live:
            if (prior_owner is not None or note is None
                    or note.get("phase") != "LAUNCH"
                    or note.get("admission_id") != self._owner):
                self._release_claim()
                _fail("HOST_BROKER_SESSION_OWNED_ELSEWHERE",
                      "a live broker session belongs to another admitted operation "
                      "or was opened outside session-scope ownership; this step is "
                      "refused before any request leaves")
            # Already bound to exactly this admitted birth, so driving it
            # here adds no new authority; its own opener closes it.
            self._owns_transport = False
        else:
            self._owns_transport = True
        if self._owns_transport:
            try:
                client.open()
            except BaseException:
                # open() already retained a transport whose cleanup failed and
                # set the persistent close fence; drop only this scope's claim.
                self._owns_transport = False
                self._release_claim()
                raise
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._released:
            # Close-once: a scope that already completed (normally or through an
            # ambiguous close) never re-enters, so a later finally block cannot
            # re-attempt a close whose outcome is unknown.
            return False
        self._released = True
        client = self._client
        with client._scope_guard:
            client._session_depth -= 1
            if client._session_depth < 1:
                # This object is the outermost (and therefore last) live scope.
                client._session_depth = 0
            depth = client._session_depth
        if depth >= 1 and self._nested and self._prior_note is not None:
            # A qualified nested birth step re-noted this session for its own
            # LAUNCH binding.  Restore the enclosing host note when leaving,
            # but only if the live note still names this scope's owner, so a
            # later request over the host session keeps binding the original
            # APPLY admission rather than a finished child's birth id.
            with client._lock:
                note = client._note
                if note is not None and note.get("admission_id") == self._owner:
                    client._note = dict(self._prior_note)
        if depth != 0:
            return False
        owns = self._owns_transport
        self._owns_transport = False
        try:
            if owns:
                try:
                    client.close()
                except BaseException:
                    if exc_type is None:
                        raise
                    # The step failed and its session teardown is unresolved at
                    # the same time.  The step's own error (UNKNOWN or refusal)
                    # keeps propagating so the caller reports the original
                    # effect state; close() has already set the persistent
                    # HOST_BROKER_IPC_CLOSE_UNKNOWN fence, which blocks every
                    # later open/close, so neither ambiguity can be replayed.
        finally:
            self._release_claim()
        return False

    def release(self) -> None:
        """End this scope; after the first completion this is a no-op."""
        self.__exit__(None, None, None)

def _validate_response(raw: bytes, request_id: str) -> dict[str, Any]:
    frames = decode_frames(raw)
    if len(frames) != 1:
        _fail("HOST_BROKER_FRAME_INVALID", "exactly one response frame is required")
    response = frames[0]
    fields = {"schema", "type", "request_id", "status", "code", "result", "effect_attempted"}
    if (set(response) != fields or response["type"] != "RES"
            or response["request_id"] != request_id
            or response["status"] not in {"OK", "REFUSED", "UNKNOWN"}):
        _fail("HOST_BROKER_FRAME_INVALID", "response envelope is forged or mismatched")
    if response["code"] is not None and not isinstance(response["code"], str):
        _fail("HOST_BROKER_FRAME_INVALID", "response code is malformed")
    if type(response["effect_attempted"]) is not bool:
        _fail("HOST_BROKER_FRAME_INVALID", "response effect_attempted must be a strict bool")
    if response["status"] == "REFUSED" and response["effect_attempted"]:
        # REFUSED claims the broker proved no native effect was attempted; the
        # same answer claiming effect_attempted=true is self-contradictory and
        # forged-shaped.  The caller must accept neither claim, so the envelope
        # fails here and the dispatched-call path classifies the answer as
        # effect-UNKNOWN behind a poisoned session.
        _fail("HOST_BROKER_FRAME_INVALID",
              "a REFUSED response cannot claim effect_attempted=true")
    return response


class WindowsBrokerLoopbackApi:
    """Firewallapi-compatible reader/writer that only proxies to the broker.

    Assigned to ``executor._loopback_native_api`` so the existing
    ``_windows_loopback_exemption.config_bridge`` binds it unchanged. A write
    failure is ALWAYS effect-unknown: this adapter never re-reads-and-writes
    a baseline by itself, matching the loopback no-automatic-compensation rule.
    """

    def __init__(self, client: WindowsHostBrokerClient):
        if not isinstance(client, WindowsHostBrokerClient):
            _fail("HOST_BROKER_CLIENT_REQUIRED", "loopback adapter requires the broker client")
        self._client = client

    def read(self) -> list[dict[str, Any]]:
        entries = self._client.call("loopback.read", {})
        if not isinstance(entries, list):
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_RESULT_UNKNOWN", "loopback read returned a malformed list",
                safe_retry=False, stage="execution")
        from ._windows_loopback_exemption import validate_entries
        return validate_entries(entries)

    def write(self, entries: list[dict[str, Any]]) -> None:
        from ._windows_loopback_exemption import config_sha, validate_entries
        validated = validate_entries(entries)
        result = self._client.call("loopback.write",
                                   {"entries": validated,
                                    "expected_post_sha256": config_sha(validated)})
        if not isinstance(result, dict) or result.get("post_config_sha256") != config_sha(validated):
            raise WindowsBrokerEffectUnknownError(
                "HOST_BROKER_LOOPBACK_POST_UNVERIFIED",
                "the broker wrote the loopback list but its post-state could not be verified; "
                "automatic compensation is forbidden",
                safe_retry=False, stage="execution")


class WindowsWfpBrokerMutationApi:
    """Exact-type WFP api for WindowsHostChangeExecutor on the broker route.

    The method surface mirrors CtypesWindowsWfpMutationApi for the executor's
    calls. Mutations are single-dispatch: after any effect-unknown the client
    session is poisoned and the broker journal refuses the same admission+op,
    so a later RESTORE must come from a fresh admitted plan.
    """

    def __init__(self, client: WindowsHostBrokerClient):
        if not isinstance(client, WindowsHostBrokerClient):
            _fail("HOST_BROKER_CLIENT_REQUIRED", "WFP adapter requires the broker client")
        self._client = client

    @staticmethod
    def _profile_marker(value: Any, client: WindowsHostBrokerClient) -> str:
        from ._w26_os_resources import HostResourceProfile as _Profile
        if type(value) is _Profile and value.sha256 == client.profile.sha256:
            return value.sha256
        _fail("HOST_BROKER_BINDING_MISMATCH",
              "WFP calls must pass the exact profile bound to this broker client")

    def preflight_security_descriptors(self, actions: Any) -> None:
        self._client.call("wfp.preflight_security_descriptors",
                          {"actions": [dict(action) for action in actions]})

    def observe_snapshot(self) -> dict[str, Any]:
        return self._client.call("wfp.observe_snapshot", {})

    def read_provider(self, provider_key: str) -> dict[str, Any] | None:
        return self._client.call("wfp.read_provider", {"provider_key": provider_key})

    def read_sublayer(self, sublayer_key: str) -> dict[str, Any] | None:
        return self._client.call("wfp.read_sublayer", {"sublayer_key": sublayer_key})

    def read_filter(self, filter_key: str) -> dict[str, Any] | None:
        return self._client.call("wfp.read_filter", {"filter_key": filter_key})

    def create_provider(self, *, action: Mapping[str, Any]) -> dict[str, Any]:
        return self._client.call("wfp.create_provider", {"action": dict(action)})

    def create_sublayer(self, *, action: Mapping[str, Any],
                        expected_provider_sha256: str) -> dict[str, Any]:
        # The real CtypesWindowsWfpMutationApi.create_sublayer contract binds
        # the sublayer birth to the current provider row via
        # expected_provider_sha256; the wire must carry that exact field and
        # never an expected_resource_sha256 substitute.
        return self._client.call("wfp.create_sublayer",
                                 {"action": dict(action),
                                  "expected_provider_sha256":
                                      _require_sha(expected_provider_sha256,
                                                   "expected_provider_sha256")})

    def create_filter(self, *, profile: Any, action: Mapping[str, Any],
                      **rest: Any) -> dict[str, Any]:
        marker = self._profile_marker(profile, self._client)
        return self._client.call("wfp.create_filter",
                                 {"profile_sha256": marker, "action": dict(action),
                                  "rest": rest})

    def delete_provider(self, *, action: Mapping[str, Any],
                        expected_resource_sha256: str) -> None:
        self._client.call("wfp.delete_provider",
                          {"action": dict(action),
                           "expected_resource_sha256": expected_resource_sha256})

    def delete_sublayer(self, *, action: Mapping[str, Any],
                        expected_resource_sha256: str) -> None:
        self._client.call("wfp.delete_sublayer",
                          {"action": dict(action),
                           "expected_resource_sha256": expected_resource_sha256})

    def delete_filter(self, *, profile: Any, action: Mapping[str, Any],
                      **rest: Any) -> None:
        marker = self._profile_marker(profile, self._client)
        self._client.call("wfp.delete_filter",
                          {"profile_sha256": marker, "action": dict(action), "rest": rest})


class WindowsBrokerLaunchApi:
    """Broker-side AppContainer suspended-child birth for the T037 route.

    The private desktop pair and the CreateProcessAsUserW call both run
    inside the sid_type=1 broker process.  Nothing is ever pushed into the
    broker: the wire carries only integer locators inside the
    pipe-authenticated ControlDaemon's own handle table - the exact birth
    token handle from its OriginalBirthPreparation and up to three stdio
    handles - and the broker pulls each one out of that live process with
    its own DuplicateHandle, verifies what it read back, and closes the
    duplicates once the native call is classified.  The broker then
    duplicates the resulting process/thread handles back to the client and
    keeps its own copies registered until desktop.settle proves the child
    exit.  An ambiguous birth is never re-dispatched.
    """

    def __init__(self, client: WindowsHostBrokerClient):
        if not isinstance(client, WindowsHostBrokerClient):
            _fail("HOST_BROKER_CLIENT_REQUIRED", "launch adapter requires the broker client")
        self._client = client

    def duplicate_to_broker(self, handle: int) -> int:
        return self._client.duplicate_to_broker(handle)

    def create_suspended(self, *, desktop_id: str, application_path: str,
                         command_line: str, environment: list[str],
                         creation_flags: int, stdio_handles: list[int],
                         token_handle: int, working_directory: str) -> dict[str, Any]:
        """Request one broker birth using this process's own handle values.

        token_handle and stdio_handles are handle values inside this (the
        authenticated peer) process.  They authorize nothing by themselves:
        the broker resolves each in this process's live handle table,
        duplicates it into the broker, and only its own read-backs (the
        restricted-token reduction and the inheritable named-pipe stdio
        checks) decide whether the birth runs.
        """
        payload = {"desktop_id": desktop_id, "application_path": application_path,
                   "working_directory": working_directory,
                   "command_line": command_line,
                   "command_line_sha256": hashlib.sha256(
                       command_line.encode("utf-16-le")).hexdigest(),
                   "environment": list(environment), "creation_flags": int(creation_flags),
                   "stdio_handles": [int(value) for value in stdio_handles],
                   "token_handle": int(token_handle)}
        result = self._client.call("desktop.launch_create", payload)
        if not isinstance(result, dict) or set(result) != {
                "pid", "thread_id", "birth_filetime_100ns", "process_handle", "thread_handle"} \
                or any(type(result[field]) is not int or result[field] <= 0
                       for field in ("pid", "thread_id", "process_handle", "thread_handle")) \
                or type(result["birth_filetime_100ns"]) is not int \
                or result["birth_filetime_100ns"] <= 0:
            raise WindowsBrokerEffectUnknownError(
                "HOST_BROKER_RESULT_UNKNOWN",
                "the broker launched a child but its response is malformed and the "
                "effect remains unproven; automatic replay is forbidden",
                safe_retry=False, stage="execution")
        return result


# ---------------------------------------------------------------------------
# Authority: the admitted ControlDaemon's committed OperationStore admission
#
# A record written by the process that asks for an effect is not authority:
# the admitted ControlDaemon could then author its own permission.  The only
# accepted authority is the row that the daemon's own OperationStore committed
# under its one-use scoped-provider gate (begin_host_control_operation), plus
# the durable hash-chained mutation journal the daemon appends before it calls
# the broker and after it reads the effect back.  The broker opens that
# database read-only, recomputes every binding the store pinned (project,
# host, root identity, profile, plan, phase, both restore receipts, the scope
# digest, the baseline digest, and the job/operation internal host-control
# binding), replays the journal chain itself, and dispatches only while that
# chain holds exactly one pending step whose binding equals the request.  A
# wire claim therefore authorizes nothing by itself, and any row or journal
# record edited outside SQLite fails a recomputed digest or the
# state-versus-journal-history check.
#
# The broker's own one-dispatch claim is a separate durable record in a
# broker-owned SQLite file inside the config-pinned state directory.  Claims
# are inserted inside BEGIN IMMEDIATE against a PRIMARY KEY, so two processes
# cannot both claim one step, and a CLAIM that never reached DONE blocks that
# step forever after a crash or a broker restart.  The state directory is
# never defaulted and never created by the broker: the bootstrap installer
# creates it with the pinned DACL and the broker verifies that descriptor
# before it opens anything.
# ---------------------------------------------------------------------------

_SEQUENCE_OP = {
    ("APPLY", "wfp_provider"): "wfp.create_provider",
    ("APPLY", "wfp_sublayer"): "wfp.create_sublayer",
    ("APPLY", "wfp_filter"): "wfp.create_filter",
    ("RESTORE", "wfp_filter"): "wfp.delete_filter",
    ("RESTORE", "wfp_sublayer"): "wfp.delete_sublayer",
    ("RESTORE", "wfp_provider"): "wfp.delete_provider",
    ("APPLY", "windows_loopback_exemption"): "loopback.write",
    ("RESTORE", "windows_loopback_exemption"): "loopback.write",
}
# Only these admitted sequence schemas name an effect the sid_type=1 broker
# executes.  Service-SID and AppContainer leaves run inside the daemon itself
# and are refused here instead of being guessed at.
#
# sequence/11 is the single-filter route: exactly one wfp_filter step per phase,
# no provider/sublayer create, a dependency digest that must recompute here from
# the provider/sublayer rows the admission persisted, and a filter action closed
# field for field against the plan payload in broker_authority_plan.  A /11 row
# missing any of those proofs stays refused.
SINGLE_FILTER_SEQUENCE_SCHEMA = "comsol-mcp.host-control-mutation-sequence/11"
BROKER_SEQUENCE_SCHEMAS = frozenset({
    "comsol-mcp.host-control-mutation-sequence/2",
    "comsol-mcp.host-control-mutation-sequence/3",
    "comsol-mcp.host-control-mutation-sequence/7",
    "comsol-mcp.host-control-mutation-sequence/8",
    SINGLE_FILTER_SEQUENCE_SCHEMA,
})
_JOURNAL_EVENT_NAME = "HostControlMutationJournalV2"
_JOURNAL_SCHEMA = "comsol-mcp.host-control-mutation-journal/2"
_RECOVERY_EVENT = "RECOVERY_REQUIRED"
_STEP_FIELDS = frozenset({"step_index", "action_id", "resource_kind", "resource_key",
                          "identity_sha256", "dependency_sha256", "expected_resource_sha256"})
_INTENT_FIELDS = {"APPLY": frozenset({"step_index", "action_id", "resource_kind", "resource_key",
                                      "desired_identity_sha256", "dependency_sha256"}),
                  "RESTORE": frozenset({"step_index", "action_id", "resource_kind", "resource_key",
                                        "expected_resource_sha256", "dependency_sha256"})}
_VERIFIED_EXTRA = {"APPLY": "created_resource_sha256", "RESTORE": "removed_resource_sha256"}
_RECORD_FIELDS = frozenset({"schema", "admission_id", "job_id", "operation_id", "project_id",
                            "host_id", "root_identity", "profile_sha256", "plan_sha256",
                            "source_plan_sha256", "source_receipt_sha256", "phase", "sequence",
                            "previous_sha256", "event", "payload", "record_sha256"})
_FINAL_STATES = ("ADMITTED", "APPLIED", "RESTORED", "RECOVERY_REQUIRED")


def _store_canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _store_digest(value: Any) -> str:
    return hashlib.sha256(_store_canonical(value).encode("utf-8")).hexdigest()


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _step_shape_ok(step: Any, *, phase: str, allowed_kinds: set[str], index: int) -> bool:
    if (not isinstance(step, dict) or set(step) != _STEP_FIELDS
            or type(step.get("step_index")) is not int or step["step_index"] != index
            or not isinstance(step.get("action_id"), str) or not step["action_id"]
            or step.get("resource_kind") not in allowed_kinds
            or not isinstance(step.get("resource_key"), str) or not step["resource_key"]
            or not _is_sha(step.get("identity_sha256"))
            or not _is_sha(step.get("dependency_sha256"))):
        return False
    if phase == "APPLY":
        return step.get("expected_resource_sha256") is None
    return _is_sha(step.get("expected_resource_sha256"))


def _canonical_guid(value: Any) -> str:
    from ._windows_t037_wfp import guid_key
    from uuid import UUID
    try:
        return "{" + str(UUID(guid_key(value).strip("{}"))).upper() + "}"
    except (AttributeError, TypeError, ValueError) as exc:
        raise WindowsBrokerRefusedError(
            "HOST_BROKER_ADMISSION_SEQUENCE_INVALID", "admitted resource key is not a GUID",
            safe_retry=False, stage="validation") from exc


class OperationStoreAdmissionAuthority:
    """Read-only verifier of the daemon's committed host-change admission."""

    def __init__(self, profile: Any, *, store_path: Any,
                 store_security_descriptor_sha256: str, allowed_writer_sids: Any = None,
                 forbidden_writer_sids: Any = None, identity_api: Any = None):
        _profile_with_identity(profile)
        validate_local_absolute_path(store_path, "the pinned OperationStore path",
                                     code="HOST_BROKER_AUTHORITY_UNBOUND")
        _require_sha(store_security_descriptor_sha256, "store_security_descriptor_sha256")
        self.profile = profile
        self.store_path = store_path
        self.store_pin = store_security_descriptor_sha256
        if not tuple(allowed_writer_sids or ()) or not tuple(forbidden_writer_sids or ()):
            _fail("HOST_BROKER_AUTHORITY_ACL_UNBOUND",
                  "the authority needs the allowed and forbidden writer SID sets: a "
                  "descriptor digest cannot show the store DACL is restrictive", refused=False)
        self.allowed_writer_sids = tuple(str(item) for item in allowed_writer_sids)
        self.forbidden_writer_sids = tuple(str(item) for item in forbidden_writer_sids)
        self._identity_api = identity_api
        self._pinned_file: tuple[Any, ...] | None = None
        self._pinned_handle: Any = None
        self._fenced = False
        # A close whose native result is unknown is never retried: the handle value
        # stays owned here so it cannot be closed a second time.
        self._close_unknown = False

    @staticmethod
    def _api(identity_api: Any) -> Any:
        if identity_api is None:
            _fail("HOST_BROKER_AUTHORITY_UNBOUND",
                  "the store descriptor and identity pins need the native identity API",
                  refused=False)
        return identity_api

    def _descriptor(self) -> str:
        api = self._api(self._identity_api)
        try:
            return api.file_security_sha256(self.store_path)
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the pinned OperationStore descriptor could not be read",
                safe_retry=False, stage="execution") from exc

    def _fence(self, code: str, message: str) -> None:
        # Once the pinned object changed, every later lookup would read a store
        # nobody admitted.  The authority therefore never recovers inside this
        # service run: it fences until the service restarts.
        self._fenced = True
        raise WindowsBrokerError(code, message, safe_retry=False, stage="execution")

    def verify_store_identity(self) -> None:
        """Pin the store *object*, then keep a handle that blocks its removal.

        The descriptor digest proves who may write the file.  The retained
        handle is opened with a share mode that excludes FILE_SHARE_DELETE, so
        from this moment the directory entry cannot be deleted or renamed by
        any other process, and its (volume, file id) is read from that handle
        rather than from the path.  A later swap-then-swap-back of the path is
        then not merely detected, it is prevented; the per-request rechecks
        below confirm the pin still holds and fence the authority if it does
        not.
        """
        api = self._api(self._identity_api)
        if self._pinned_file is not None or self._pinned_handle is not None:
            # Re-pinning would let a later swap of the path redefine what the
            # authority is bound to, so the pin is taken exactly once per run.
            _fail("HOST_BROKER_AUTHORITY_ALREADY_PINNED",
                  "the OperationStore authority is already pinned", refused=False)
        descriptor = self._descriptor()
        if descriptor != self.store_pin:
            _fail("HOST_BROKER_AUTHORITY_DESCRIPTOR_MISMATCH",
                  "OperationStore security descriptor differs from the config pin", refused=False)
        reader = getattr(api, "security_acl", None)
        if reader is None:
            _fail("HOST_BROKER_AUTHORITY_ACL_UNVERIFIED",
                  "the identity API cannot read the OperationStore DACL", refused=False)
        try:
            verify_ledger_acl(reader(self.store_path),
                                  allowed_writers=self.allowed_writer_sids,
                                  forbidden_writers=self.forbidden_writer_sids,
                                  code_prefix="HOST_BROKER_AUTHORITY")
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_ACL_UNVERIFIED",
                "the OperationStore DACL could not be read", safe_retry=False,
                stage="execution") from exc
        try:
            handle, identity = api.open_pinned_handle(self.store_path)
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the pinned OperationStore could not be pinned with a delete-denying handle",
                safe_retry=False, stage="execution") from exc
        if self._pinned_handle is not None:
            api.close_pinned_handle(self._pinned_handle)
        self._pinned_handle, self._pinned_file = handle, identity

    def _recheck_store(self) -> None:
        api = self._api(self._identity_api)
        if self._fenced:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH",
                "the OperationStore authority is fenced after its backing object changed; "
                "no further admission may be dispatched",
                safe_retry=False, stage="execution")
        if self._pinned_handle is None or self._pinned_file is None:
            _fail("HOST_BROKER_AUTHORITY_UNBOUND",
                  "the store file identity was never pinned at service start", refused=False)
        descriptor = self._descriptor()
        if descriptor != self.store_pin:
            self._fence("HOST_BROKER_AUTHORITY_DESCRIPTOR_MISMATCH",
                        "OperationStore security descriptor differs from the config pin")
        try:
            verify_ledger_acl(self._identity_api.security_acl(self.store_path),
                                  allowed_writers=self.allowed_writer_sids,
                                  forbidden_writers=self.forbidden_writer_sids,
                                  code_prefix="HOST_BROKER_AUTHORITY")
        except WindowsBrokerError as exc:
            self._fence(exc.code, "the OperationStore DACL no longer restricts writers")
        try:
            by_handle = api.identity_from_handle(self._pinned_handle)
            by_path = api.file_identity(self.store_path)
        except BaseException as exc:
            # A failed identity read is not a clean pass: the store object may be
            # gone, replaced, or momentarily unreadable.  The authority must stop
            # trusting its pinned handle in every one of those cases, so the read
            # failure fences rather than passing through unfenced.
            self._fence(str(getattr(exc, "code", None) or "HOST_BROKER_AUTHORITY_UNREADABLE"),
                        "the pinned OperationStore object identity could no longer be read")
        if by_handle != self._pinned_file:
            self._fence("HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH",
                        "the retained OperationStore handle no longer denotes the pinned file")
        if by_path != self._pinned_file:
            self._fence("HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH",
                        "the pinned OperationStore path no longer resolves to the pinned file")

    def close(self) -> None:
        """Release the retained handle; verification then fails closed.

        A failed CloseHandle is not a completed close.  The handle value stays
        owned by this authority, the authority is marked close-unknown, and any
        later close is refused: re-closing a value whose disposition is unknown can
        close a different object the OS already re-used that number for.
        """
        if self._close_unknown:
            raise WindowsBrokerError(
                "HOST_BROKER_STORE_CLOSE_UNKNOWN",
                "an earlier close of the pinned OperationStore handle did not complete; the "
                "handle stays owned here and is never closed twice or re-pinned",
                safe_retry=False, stage="recovery")
        api, handle = self._identity_api, self._pinned_handle
        if handle is not None and api is not None:
            try:
                api.close_pinned_handle(handle)
            except BaseException as exc:
                self._close_unknown = True
                raise WindowsBrokerError(
                    "HOST_BROKER_STORE_CLOSE_UNKNOWN",
                    "the pinned OperationStore handle could not be closed; it stays owned by "
                    "this authority and is not retried",
                    safe_retry=False, stage="recovery") from exc
        self._pinned_handle = None


    def _connect(self) -> Any:
        import sqlite3
        try:
            handle = sqlite3.connect(
                sqlite_local_uri(self.store_path, mode="ro",
                                 code="HOST_BROKER_AUTHORITY_UNBOUND"),
                uri=True, check_same_thread=False)
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the pinned OperationStore could not be opened read-only",
                safe_retry=False, stage="execution") from exc
        handle.row_factory = sqlite3.Row
        return handle

    @staticmethod
    def _refuse(code: str, message: str) -> None:
        _fail(code, message)

    def verify_admission(self, *, admission_id: Any, phase: str, plan_sha256: str,
                         profile_sha256: str, op: str, payload: Any,
                         session: Mapping[str, Any]) -> dict[str, Any]:
        """Return the one pending admitted step, or refuse before any effect.

        The session argument names the pipe-authenticated peer; the wire's
        admission id, plan and phase are only lookups into the store's
        committed row.  Everything that authorizes the effect is read back.
        """
        if not isinstance(session, Mapping) or not isinstance(session.get("client_pid"), int):
            self._refuse("HOST_BROKER_SESSION_REQUIRED",
                         "authority verification needs the authenticated session peer")
        if not isinstance(admission_id, str) or not _ADMISSION.fullmatch(admission_id):
            self._refuse("HOST_BROKER_BINDING_INVALID", "admission_id is malformed")
        if phase not in {"APPLY", "RESTORE"}:
            self._refuse("HOST_BROKER_BINDING_INVALID",
                         "authority verification is APPLY/RESTORE only")
        # Re-bind before every lookup: the descriptor pin and the file identity
        # are checked against this exact open, not only at service start.
        self._recheck_store()
        handle = self._connect()
        try:
            found = handle.execute(
                "SELECT a.*, j.status AS job_status, j.metadata AS job_metadata,"
                " o.status AS operation_status, o.operation AS operation_name,"
                " o.metadata AS operation_metadata FROM host_control_admissions a"
                " JOIN jobs j ON j.job_id=a.job_id AND j.operation_id=a.operation_id"
                " JOIN operations o ON o.operation_id=a.operation_id"
                " WHERE a.admission_id=?", (admission_id,)).fetchone()
            if found is None:
                self._refuse("HOST_BROKER_ADMISSION_UNRECORDED",
                             "the admitted OperationStore holds no committed row for this admission")
            row = dict(found)
            events = handle.execute(
                "SELECT id, metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id",
                (row["job_id"], _JOURNAL_EVENT_NAME)).fetchall()
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the committed admission could not be read back",
                safe_retry=False, stage="execution") from exc
        finally:
            handle.close()
        self._verify_row_bindings(row, phase=phase, plan_sha256=plan_sha256,
                                  profile_sha256=profile_sha256)
        baseline = self._verify_baseline(row)
        steps = self._verify_sequence(row, baseline)
        state, pending, intent_record = self._replay_journal(row, steps, events)
        if state != row["state"]:
            self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                         "admission state differs from the durable journal history")
        if state == _RECOVERY_EVENT:
            self._refuse("HOST_BROKER_ADMISSION_RECOVERY_REQUIRED",
                         "the admitted mutation is fenced RECOVERY_REQUIRED; replay is forbidden")
        if pending is None or intent_record is None:
            self._refuse("HOST_BROKER_ADMISSION_NO_PENDING_STEP",
                         "no committed durable intent names the effect being requested")
        expected_op = _SEQUENCE_OP.get((phase, str(pending.get("resource_kind"))))
        if expected_op is None or expected_op != op:
            self._refuse("HOST_BROKER_ACTION_UNBOUND",
                         "the requested operation differs from the admitted pending step effect")
        leaf = None
        if pending["resource_kind"] == "windows_loopback_exemption":
            leaf = self._verify_loopback_leaf(row, baseline, phase=phase)
        if str(pending["resource_kind"]).startswith("wfp_"):
            # The wire action is only a request: its content is closed here
            # against the plan document the admission itself persisted, not
            # against the digests the wire chose to carry.
            self._verify_plan_action(row, baseline, steps, pending, payload)
        source = None
        if phase == "RESTORE":
            # A restore is the reversal of an effect somebody already performed and
            # read back.  Nothing inside this admission row can show that, so the
            # original apply is re-read from the durable store before any wire value
            # is bound to it.
            source = self._verify_restore_source(row, steps)
        self._bind_wire(pending, op=op, phase=phase, payload=payload, leaf=leaf)
        proof = {"admission_id": row["admission_id"], "phase": phase,
                 "plan_sha256": row["plan_sha256"], "step_index": pending["step_index"],
                 "action_id": pending["action_id"], "resource_kind": pending["resource_kind"],
                 "resource_key": pending["resource_key"],
                 "intent_record_sha256": intent_record}
        if source is not None:
            proof["restore_source"] = source
        return proof

    def _verify_row_bindings(self, row: dict[str, Any], *, phase: str, plan_sha256: str,
                             profile_sha256: str) -> None:
        profile = self.profile
        if (row["profile_sha256"] != profile.sha256 or profile_sha256 != profile.sha256
                or row["project_id"] != profile.project_id or row["host_id"] != profile.host_id):
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "admission project/host/profile differs from the broker profile")
        try:
            root_identity = strict_json_loads(row["root_identity_json"])
        except (TypeError, ValueError) as exc:
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "admission root identity is not readable")
        if root_identity != profile.root.as_dict():
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "admission project root identity differs from the broker profile")
        if row["phase"] != phase or row["plan_sha256"] != plan_sha256:
            self._refuse("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                         "admission phase or plan digest differs from the wire claim")
        if (row["operation_name"] != "host.change." + str(row["phase"]).lower()
                or row["operation_status"] != "RUNNING" or row["job_status"] != "RUNNING"):
            self._refuse("HOST_BROKER_ADMISSION_NOT_RUNNING",
                         "admission is not an exact running host-change operation row")
        if str(row["phase"]) == "APPLY":
            if row["source_plan_sha256"] is not None or row["source_receipt_sha256"] is not None:
                self._refuse("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                             "apply admission names a restore source")
        elif not (_is_sha(row["source_plan_sha256"]) and _is_sha(row["source_receipt_sha256"])):
            self._refuse("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                         "restore admission lacks both source plan and receipt digests")
        binding = {"schema": "comsol-mcp.internal-host-control-operation/1",
                   "admission_id": row["admission_id"], "phase": row["phase"],
                   "project_id": row["project_id"], "host_id": row["host_id"],
                   "root_identity": root_identity, "profile_sha256": row["profile_sha256"],
                   "plan_sha256": row["plan_sha256"],
                   "source_plan_sha256": row["source_plan_sha256"],
                   "source_receipt_sha256": row["source_receipt_sha256"]}
        for column in ("job_metadata", "operation_metadata"):
            try:
                metadata = strict_json_loads(row[column] or "{}")
            except (TypeError, ValueError) as exc:
                self._refuse("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                             "admission job/operation metadata is not readable")
            if (metadata.get("host_control") != binding
                    or metadata.get("project_id") != row["project_id"]
                    or metadata.get("host_id") != row["host_id"]
                    or metadata.get("project_root_identity") != root_identity.get("file_id")
                    or metadata.get("project_root_volume_id") != root_identity.get("volume_id")
                    or metadata.get("project_root_owner_id") != root_identity.get("owner_id")):
                self._refuse("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                             "job/operation metadata no longer matches the admitted scope")
        from ._host_scoped_provider import scope_sha256
        scope = {"root": root_identity, "host_id": row["host_id"],
                 "profile_sha256": row["profile_sha256"], "plan_sha256": row["plan_sha256"],
                 "phase": row["phase"], "source_plan_sha256": row["source_plan_sha256"],
                 "source_receipt_sha256": row["source_receipt_sha256"]}
        if scope_sha256(row["project_id"], "host.change." + str(row["phase"]).lower(),
                       scope) != row["scope_sha256"]:
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_DIGEST_MISMATCH",
                         "admission scope digest does not recompute from its own row")

    @staticmethod
    def _verify_baseline(row: dict[str, Any]) -> dict[str, Any]:
        try:
            baseline = strict_json_loads(row["baseline_json"])
        except (TypeError, ValueError) as exc:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                "admission baseline document is not readable",
                safe_retry=False, stage="validation") from exc
        if not isinstance(baseline, dict) or _store_digest(baseline) != row["baseline_sha256"]:
            _fail("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                  "admission baseline digest does not recompute from its own row")
        return baseline

    def _verify_sequence(self, row: dict[str, Any],
                       baseline: dict[str, Any]) -> list[dict[str, Any]]:
        sequence = baseline.get("mutation_sequence")
        if (not isinstance(sequence, dict)
                or set(sequence) != {"schema", "phase", "plan_sha256", "steps"}
                or sequence.get("schema") not in BROKER_SEQUENCE_SCHEMAS
                or sequence.get("phase") != row["phase"]
                or sequence.get("plan_sha256") != row["plan_sha256"]
                or not isinstance(sequence.get("steps"), list)
                or not 1 <= len(sequence["steps"]) <= 4098):
            self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                         "admission lacks a broker-executable bounded mutation sequence")
        schema = str(sequence["schema"])
        loopback = schema in {"comsol-mcp.host-control-mutation-sequence/7",
                              "comsol-mcp.host-control-mutation-sequence/8"}
        single_filter = schema == SINGLE_FILTER_SEQUENCE_SCHEMA
        allowed_kinds = ({"wfp_filter"} if single_filter
                         else {"windows_loopback_exemption"} if loopback
                         else {"wfp_provider", "wfp_sublayer", "wfp_filter"})
        steps: list[dict[str, Any]] = []
        dependencies: set[str] = set()
        for index, step in enumerate(sequence["steps"]):
            if not _step_shape_ok(step, phase=str(row["phase"]),
                                 allowed_kinds=allowed_kinds, index=index):
                self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                             "admitted mutation step is malformed")
            if _canonical_guid(step["resource_key"]) != step["resource_key"]:
                self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                             "admitted resource key is not canonically encoded")
            dependencies.add(str(step["dependency_sha256"]))
            steps.append(step)
        if len(dependencies) != 1:
            self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                         "admitted steps do not share one dependency digest")
        kinds = [step["resource_kind"] for step in steps]
        if loopback:
            expected = ["windows_loopback_exemption"]
        elif single_filter:
            # sequence/11 is exactly one filter step.  Its provider and sublayer
            # already exist, so a create step inside a /11 admission would name a
            # different effect than the daemon committed.
            expected = ["wfp_filter"]
        else:
            length = len(kinds)
            # The daemon's store admits sequence/2 only at 2 or 3 steps and
            # sequence/3 (owned filter groups) at 6..4098 steps; the broker
            # must re-derive exactly those bounds instead of comparing the
            # length against a sample set that rejected legal groups.
            bounded = (length in {2, 3}
                       if schema == "comsol-mcp.host-control-mutation-sequence/2"
                       else 6 <= length <= 4098)
            if not bounded:
                self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                             "WFP sequence length is outside the admitted order")
            expected = (["wfp_provider", "wfp_sublayer"]
                        + ["wfp_filter"] * (len(kinds) - 2))
            if row["phase"] == "RESTORE":
                expected = list(reversed(expected))
        if kinds != expected:
            self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                         "admitted step order differs from the phase dependency order")
        if single_filter:
            # The single filter is admitted against an already existing
            # provider/sublayer pair, so the step's dependency digest must
            # recompute from the exact rows the baseline persisted.  Otherwise a
            # /11 row could bind a filter to a pair nobody ever observed.
            provider_row = baseline.get("provider")
            sublayer_row = baseline.get("sublayer")
            dependency = baseline.get("dependency_sha256")
            if (not isinstance(provider_row, dict) or not isinstance(sublayer_row, dict)
                    or dependency != steps[0]["dependency_sha256"]
                    or _store_digest({"provider": provider_row, "sublayer": sublayer_row})
                    != dependency):
                self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                             "the single-filter admission dependency digest does not "
                             "recompute from its persisted existing provider and sublayer")
        return steps

    def _verify_plan_action(self, row: dict[str, Any], baseline: dict[str, Any],
                            steps: list[dict[str, Any]], pending: dict[str, Any],
                            payload: Any) -> None:
        """Close the requested WFP action against the plan the admission persisted.

        Recomputing the digest of a wire-supplied desired object proves only
        that the wire is self-consistent: the ownership GUID and the grant
        actually consumed by create_filter/delete_filter still escape any
        step-identity check.  The admitted baseline therefore carries the
        exact original HostChangePlan payload; the broker re-validates that
        plan against its own pinned profile, re-derives every action with the
        production normalizer, and requires the requested action to equal the
        derived one field for field.  A restore filter row has no plan-side
        counterpart (its resource digest carries native runtime fields), so
        that one binding stays journal/receipt-bound and is verified by
        bind_wire against the journaled expected resource.  The same holds for a
        restored provider or sublayer: its journaled digest is the APPLY read-back
        row carried by the durable receipt, which includes native runtime fields no
        plan ever names, so comparing it to a plan-derived row would refuse a real
        restore.  Without a closed broker_authority_plan that binds this row's own
        plan (APPLY) or its source plan (RESTORE), every WFP effect is refused.
        """
        from ._w26_os_resources import HostChangePlan, MAX_HOST_PLAN_BYTES
        # The store persists the approved plan inside the closed WFP baseline under
        # one exact key set.  There is no fallback to a top-level key, to the
        # wire's digests or to the step identities, because those are exactly the
        # values a forged request controls.
        plan_binding = baseline.get("broker_authority_plan")
        source_sha = (row["plan_sha256"] if row["phase"] == "APPLY"
                      else row["source_plan_sha256"])
        if (not isinstance(plan_binding, dict)
                or set(plan_binding) != {"payload_json", "sha256"}):
            self._refuse("HOST_BROKER_PLAN_UNBOUND",
                         "the admitted baseline carries no closed broker_authority_plan; "
                         "the wire's own digests cannot close the requested action")
        document, payload_sha = (plan_binding["payload_json"], plan_binding["sha256"])
        if (not isinstance(document, str) or not _is_sha(payload_sha)
                or payload_sha != source_sha
                or len(document.encode("utf-8")) > min(MAX_HOST_PLAN_BYTES, 1024 * 1024)):
            self._refuse("HOST_BROKER_PLAN_UNBOUND",
                         "the admitted baseline plan payload does not bind this admission's "
                         "plan (APPLY) or source (RESTORE) digest, or exceeds its bound")
        try:
            from ._windows_host_change import _normalize_supported_actions
            actions = _normalize_supported_actions(
                HostChangePlan(payload_json=document, sha256=str(payload_sha)),
                self.profile)[1]
        except ExecutionContractError as exc:
            self._refuse("HOST_BROKER_PLAN_UNBOUND",
                         "the persisted plan payload no longer validates as the exact "
                         "admitted WFP plan: " + str(getattr(exc, "code", exc)))
        except (TypeError, ValueError, KeyError):
            self._refuse("HOST_BROKER_PLAN_UNBOUND",
                         "the persisted plan payload is malformed")
        ordered = list(actions) if row["phase"] == "APPLY" else list(reversed(actions))
        if len(steps) != len(ordered):
            self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                         "admitted steps do not cover the persisted plan's exact actions")
        for step, derived in zip(steps, ordered):
            clean = {key: value for key, value in derived.items()
                     if key != "group_plan_payload"}
            if (step["action_id"] != clean.get("action_id")
                    or step["resource_kind"] != clean.get("resource_kind")
                    or step["resource_key"] != clean.get("resource_key")
                    or step["identity_sha256"] != clean.get("desired_identity_sha256")):
                self._refuse("HOST_BROKER_ADMISSION_SEQUENCE_INVALID",
                             "an admitted step differs from the plan's derived action")
            # A filter action carries no plan-side expected_resource by design:
            # the row that identifies a live filter includes native runtime fields
            # (filter id, effective weight, provider context) that no plan names.
            # Its restore binding is the durable receipt's journaled digest, which
            # _bind_wire requires the wire to equal exactly.
        if ("filter_group_plan" in baseline
                and baseline["filter_group_plan"] != strict_json_loads(document)):
            self._refuse("HOST_BROKER_PLAN_UNBOUND",
                         "the persisted group plan differs from the persisted plan payload")
        action = payload.get("action") if isinstance(payload, Mapping) else None
        if not isinstance(action, dict):
            self._refuse("HOST_BROKER_ACTION_UNBOUND",
                         "wfp mutation payload lacks the action object")
        member = ordered[pending["step_index"]]
        derived = {key: value for key, value in member.items()
                   if key != "group_plan_payload"}
        wire = {key: value for key, value in action.items() if key != "group_plan_payload"}
        if _store_digest(derived) != _store_digest(wire):
            self._refuse("HOST_BROKER_ACTION_UNBOUND",
                         "the requested action differs field-for-field from the exact "
                         "admitted plan action")
        # The group payload still has to be bound: nothing else in this check
        # compares it, and it is the whole approved filter group travelling with every
        # member action.  A member action carrying a group payload the persisted plan
        # never derived, or dropping one it did derive, would make an unapproved
        # filter set look admitted.  The filter_group_plan comparison above only
        # proves the persisted plan is internally consistent; this binds the wire.
        if action.get("group_plan_payload") != member.get("group_plan_payload"):
            self._refuse("HOST_BROKER_ACTION_UNBOUND",
                         "the requested action's filter-group payload differs from the "
                         "exact group plan the admitted plan derives for this step")

    # Closed shapes of the durable apply receipt the broker re-derives.  A
    # pre-sequence /1 receipt names neither resource_kind nor resource_key, so its
    # rows cannot be matched to admitted steps at all; a restore of such an effect
    # stays refused rather than guessed at.
    _RECEIPT_FIELDS = frozenset({"schema", "plan_sha256", "host_id", "platform", "actions",
                                 "receipt_sha256"})
    _RECEIPT_ACTION_FIELDS = frozenset({"action_id", "resource_kind", "resource_key",
                                        "created_resource_sha256", "prior_resource_sha256",
                                        "prior_backup_path"})
    _SOURCE_RECEIPT_SCHEMAS = frozenset({"comsol-mcp.applied-host-change-receipt/2",
                                         "comsol-mcp.applied-host-change-receipt/3",
                                         "comsol-mcp.applied-host-change-receipt/5"})

    def _verify_restore_source(self, row: dict[str, Any],
                               steps: list[dict[str, Any]]) -> dict[str, Any]:
        """Bind a RESTORE row to the durable APPLY that really created the resource.

        source_plan_sha256 and source_receipt_sha256 are two digests inside a row the
        restricted daemon wrote, and that same row carries each step's
        expected_resource_sha256.  Comparing those digests to one another proves only
        that the row is self-consistent: with the original apply result deleted, or
        with no apply ever having run, a caller could still name the digest of a live
        filter or provider and have the broker delete it.  The broker therefore
        re-reads the original effect from the pinned store: exactly one terminal
        successful APPLY admission for this plan in this scope, its durable receipt
        re-hashed from its own body, each step's read-back digest re-derived from that
        apply's hash-chained journal, and every restore step required to expect
        exactly the digest that apply read back.  The returned provenance also lets the
        server require this broker's own claim ledger to attest each apply step, which
        no daemon-writable table can supply.
        """
        self._recheck_store()
        handle = self._connect()
        try:
            candidates = handle.execute(
                "SELECT a.*, j.status AS job_status, o.status AS operation_status,"
                " o.operation AS operation_name, o.result AS result"
                " FROM host_control_admissions a"
                " JOIN jobs j ON j.job_id=a.job_id AND j.operation_id=a.operation_id"
                " JOIN operations o ON o.operation_id=a.operation_id"
                " WHERE a.phase='APPLY' AND a.plan_sha256=? AND a.project_id=?"
                " AND a.host_id=? AND a.profile_sha256=?",
                (row["source_plan_sha256"], row["project_id"], row["host_id"],
                 row["profile_sha256"])).fetchall()
            if len(candidates) != 1:
                self._refuse("HOST_BROKER_RESTORE_SOURCE_UNBOUND",
                             "exactly one durable apply admission in this scope may back"
                             " this restore; found " + str(len(candidates)))
            source = dict(candidates[0])
            events = handle.execute(
                "SELECT id, metadata FROM job_events WHERE job_id=? AND event=?"
                " ORDER BY id", (source["job_id"], _JOURNAL_EVENT_NAME)).fetchall()
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the original durable apply admission could not be read back",
                safe_retry=False, stage="execution") from exc
        finally:
            handle.close()

        if (source["phase"] != "APPLY" or source["state"] != "APPLIED"
                or source["operation_name"] != "host.change.apply"
                or source["operation_status"] != "SUCCEEDED"
                or source["job_status"] != "SUCCEEDED"
                or source["source_plan_sha256"] is not None
                or source["source_receipt_sha256"] is not None
                or source["root_identity_json"] != row["root_identity_json"]):
            self._refuse("HOST_BROKER_RESTORE_SOURCE_UNBOUND",
                         "the original apply admission is not a terminal successful apply"
                         " for this exact plan, host and project root")
        try:
            result = strict_json_loads(source["result"])
        except (TypeError, ValueError) as exc:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_RESTORE_SOURCE_UNBOUND",
                "the original apply operation carries no readable terminal result",
                safe_retry=False, stage="execution") from exc
        receipt_sha = str(row["source_receipt_sha256"])
        applied = result.get("applied_receipt") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get("operation") != "host.change.apply"
                or result.get("success") is not True
                or result.get("execution_state") != "SUCCEEDED"
                or result.get("safe_retry") is not False
                or result.get("plan_sha256") != source["plan_sha256"]
                or result.get("profile_sha256") != row["profile_sha256"]
                or result.get("receipt_sha256") != receipt_sha
                or not isinstance(applied, dict)
                or set(applied) != self._RECEIPT_FIELDS
                or applied.get("schema") not in self._SOURCE_RECEIPT_SCHEMAS
                or applied.get("plan_sha256") != source["plan_sha256"]
                or applied.get("host_id") != row["host_id"]
                or applied.get("platform") != "windows"
                or applied.get("receipt_sha256") != receipt_sha
                or _store_digest({key: value for key, value in applied.items()
                                  if key != "receipt_sha256"}) != receipt_sha):
            self._refuse("HOST_BROKER_RESTORE_RECEIPT_UNBOUND",
                         "the durable apply result carries no receipt that recomputes to"
                         " this restore's source receipt")
        actions = applied["actions"]
        if not isinstance(actions, list) or len(actions) != len(steps):
            self._refuse("HOST_BROKER_RESTORE_RECEIPT_UNBOUND",
                         "the durable apply receipt does not cover exactly the steps this"
                         " restore reverses")
        created: dict[str, dict[str, Any]] = {}
        for item in actions:
            if (not isinstance(item, dict) or set(item) != self._RECEIPT_ACTION_FIELDS
                    or not isinstance(item.get("action_id"), str) or not item["action_id"]
                    or item["action_id"] in created
                    or not _is_sha(item.get("created_resource_sha256"))
                    or not (item.get("prior_resource_sha256") is None
                            or _is_sha(item.get("prior_resource_sha256")))
                    or not (item.get("prior_backup_path") is None
                            or (isinstance(item.get("prior_backup_path"), str)
                                and item["prior_backup_path"]))):
                self._refuse("HOST_BROKER_RESTORE_RECEIPT_UNBOUND",
                             "a durable apply receipt row is malformed or duplicated")
            created[str(item["action_id"])] = item
        for step in steps:
            item = created.get(step["action_id"])
            if (item is None or item["resource_kind"] != step["resource_kind"]
                    or item["resource_key"] != step["resource_key"]
                    or item["created_resource_sha256"] != step["expected_resource_sha256"]):
                self._refuse("HOST_BROKER_RESTORE_RECEIPT_UNBOUND",
                             "the restore step expects a resource the durable apply never"
                             " read back for this action")

        # The apply's own hash-chained journal must be a complete terminal apply,
        # and its per-step read-back digests must be the ones the receipt claims.
        source_baseline = self._verify_baseline(source)
        source_steps = self._verify_sequence(source, source_baseline)
        state, pending, _ = self._replay_journal(source, source_steps, events)
        if state != "APPLIED" or pending is not None:
            self._refuse("HOST_BROKER_RESTORE_SOURCE_UNBOUND",
                         "the original apply journal is not a complete terminal apply")
        intents: dict[int, str] = {}
        readbacks: dict[int, str] = {}
        for event_row in events:
            try:
                record = strict_json_loads(event_row["metadata"])
            except (TypeError, ValueError):
                self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                             "the original apply journal row is not readable")
            payload = record["payload"]
            index = int(payload["step_index"])
            if record["event"] == "APPLY_STEP_INTENT":
                intents[index] = str(record["record_sha256"])
            elif record["event"] == "APPLY_STEP_READBACK_VERIFIED":
                readbacks[index] = str(payload["created_resource_sha256"])
        apply_steps: list[dict[str, Any]] = []
        for index, step in enumerate(source_steps):
            effect = _SEQUENCE_OP.get(("APPLY", str(step["resource_kind"])))
            item = created.get(step["action_id"])
            if (effect is None or index not in intents or index not in readbacks
                    or item is None or readbacks[index] != item["created_resource_sha256"]):
                self._refuse("HOST_BROKER_RESTORE_RECEIPT_UNBOUND",
                             "the original apply journal does not prove the read-back its"
                             " terminal receipt claims")
            apply_steps.append({"step_index": index, "op": effect,
                                "intent_record_sha256": intents[index],
                                "resource_sha256": readbacks[index]})
        return {"admission_id": source["admission_id"], "job_id": source["job_id"],
                "operation_id": source["operation_id"],
                "plan_sha256": source["plan_sha256"], "receipt_sha256": receipt_sha,
                "apply_steps": apply_steps}

    def _verify_loopback_leaf(self, row: dict[str, Any], baseline: dict[str, Any],
                              *, phase: str) -> dict[str, Any]:
        """Re-derive the admitted loopback effect from the persisted leaf.

        The admission baseline carries the complete captured exemption list,
        the exact target entry, and the journaled effect mode.  Re-validating
        that document here means the broker writes only the list the daemon
        committed before any effect, and never a list the wire chose.
        """
        from ._windows_loopback_exemption import (
            MODE_NO_OP_PREEXISTING, config_sha, digest, target_entry, validate_entries,
            validate_journal_leaf, validate_restore_journal_leaf)
        try:
            if phase == "APPLY":
                validate_journal_leaf(baseline, row)
            else:
                validate_restore_journal_leaf(baseline, row)
        except ExecutionContractError as exc:
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "persisted loopback leaf no longer proves its admitted effect: "
                         + str(getattr(exc, "code", exc)))
        except (TypeError, ValueError, KeyError, AttributeError):
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "persisted loopback leaf is malformed")
        policy = self.profile.windows_isolation
        assert policy is not None
        try:
            pinned_target = target_entry(policy)
            baseline_entries = validate_entries(baseline["loopback_baseline"]["entries"])
        except ExecutionContractError as exc:
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "persisted loopback leaf does not bind a valid exemption list: "
                         + str(getattr(exc, "code", exc)))
        if baseline["loopback_target"] != pinned_target:
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "persisted loopback target differs from this broker profile")
        if config_sha(baseline_entries) != baseline["loopback_baseline"]["baseline_sha256"]:
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "loopback baseline digest differs from its captured entries")
        if baseline["dependency_sha256"] != digest(
                {"target": pinned_target,
                 "baseline": baseline["loopback_baseline"]}):
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "loopback dependency digest differs from target plus baseline")
        no_op = any(item["sid_hex"] == pinned_target["sid_hex"] for item in baseline_entries)
        if no_op != (baseline.get("loopback_apply_mode") == MODE_NO_OP_PREEXISTING):
            self._refuse("HOST_BROKER_ADMISSION_BASELINE_MISMATCH",
                         "loopback journaled effect mode contradicts the captured baseline")
        applied_entries = baseline_entries if no_op else baseline_entries + [pinned_target]
        return {"baseline_entries": baseline_entries,
                "applied_entries": applied_entries,
                "baseline_post_sha256": config_sha(baseline_entries),
                "applied_post_sha256": config_sha(applied_entries)}

    def _replay_journal(self, row: dict[str, Any], steps: list[dict[str, Any]],
                        events: list[Any]) -> tuple[str, dict[str, Any] | None, str | None]:
        phase = str(row["phase"])
        intent_name = phase + "_STEP_INTENT"
        verified_name = phase + "_STEP_READBACK_VERIFIED"
        previous, state, next_index = "0" * 64, "ADMITTED", 0
        pending: dict[str, Any] | None = None
        intent_record: str | None = None
        root_identity = strict_json_loads(row["root_identity_json"])
        for ordinal, record_row in enumerate(events):
            try:
                record = strict_json_loads(record_row["metadata"])
            except (TypeError, ValueError) as exc:
                self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                             "durable journal row is not readable")
            if (not isinstance(record, dict) or set(record) != _RECORD_FIELDS
                    or record.get("schema") != _JOURNAL_SCHEMA
                    or type(record.get("sequence")) is not int or record["sequence"] != ordinal
                    or record.get("previous_sha256") != previous
                    or record.get("admission_id") != row["admission_id"]
                    or record.get("job_id") != row["job_id"]
                    or record.get("operation_id") != row["operation_id"]
                    or record.get("project_id") != row["project_id"]
                    or record.get("host_id") != row["host_id"]
                    or record.get("profile_sha256") != row["profile_sha256"]
                    or record.get("plan_sha256") != row["plan_sha256"]
                    or record.get("source_plan_sha256") != row["source_plan_sha256"]
                    or record.get("source_receipt_sha256") != row["source_receipt_sha256"]
                    or record.get("phase") != phase
                    or not isinstance(record.get("payload"), dict)
                    or record.get("root_identity") != root_identity):
                self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                             "durable journal chain scope is invalid")
            body = {key: value for key, value in record.items() if key != "record_sha256"}
            if _store_digest(body) != record.get("record_sha256"):
                self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                             "durable journal record digest is invalid")
            event, payload = record["event"], record["payload"]
            if event == _RECOVERY_EVENT:
                if pending is None:
                    self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                                 "recovery marker does not bind a pending step")
                state, pending, intent_record = _RECOVERY_EVENT, None, None
            elif event == intent_name:
                fields = _INTENT_FIELDS[phase]
                step = steps[next_index] if next_index < len(steps) else None
                if (pending is not None or step is None or set(payload) != fields
                        or payload.get("step_index") != next_index
                        or payload.get("action_id") != step["action_id"]
                        or payload.get("resource_kind") != step["resource_kind"]
                        or payload.get("resource_key") != step["resource_key"]
                        or payload.get("dependency_sha256") != step["dependency_sha256"]
                        or (phase == "APPLY" and payload.get("desired_identity_sha256")
                            != step["identity_sha256"])
                        or (phase == "RESTORE" and payload.get("expected_resource_sha256")
                            != step["expected_resource_sha256"])):
                    self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                                 "durable intent differs from the admitted ordered action")
                pending, intent_record = dict(payload), str(record["record_sha256"])
                state = phase + "_STEP_INTENT:" + str(next_index)
            elif event == verified_name:
                fields = _INTENT_FIELDS[phase] | {_VERIFIED_EXTRA[phase]}
                if (pending is None or set(payload) != fields
                        or any(payload.get(key) != pending.get(key)
                               for key in fields - {_VERIFIED_EXTRA[phase]})):
                    self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                                 "durable readback does not confirm its pending intent")
                observed = payload.get(_VERIFIED_EXTRA[phase])
                if (not _is_sha(observed) or (phase == "RESTORE"
                                              and observed != pending.get(
                                                  "expected_resource_sha256"))):
                    self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                                 "durable readback does not prove the exact resource effect")
                pending, intent_record = None, None
                next_index += 1
                state = (("APPLIED" if phase == "APPLY" else "RESTORED")
                         if next_index == len(steps)
                         else phase + "_STEP_VERIFIED:" + str(next_index - 1))
            else:
                self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                             "durable journal contains an unknown event")
            previous = str(record["record_sha256"])
        if state not in _FINAL_STATES and not state.startswith(
                (phase + "_STEP_INTENT:", phase + "_STEP_VERIFIED:")):
            self._refuse("HOST_BROKER_ADMISSION_JOURNAL_MISMATCH",
                         "derived admission state is outside the closed state machine")
        return state, pending, intent_record

    @staticmethod
    def _bind_wire(pending: dict[str, Any], *, op: str, phase: str, payload: Any,
                   leaf: Mapping[str, Any] | None) -> None:
        """Require the wire action to name exactly the admitted pending step."""
        if op == "loopback.write":
            from ._windows_loopback_exemption import validate_entries
            if not isinstance(payload, dict) or leaf is None:
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "loopback write lacks its persisted leaf binding")
            wanted = (leaf["applied_entries"] if phase == "APPLY"
                      else leaf["baseline_entries"])
            wanted_post = (leaf["applied_post_sha256"] if phase == "APPLY"
                           else leaf["baseline_post_sha256"])
            try:
                submitted = validate_entries(payload.get("entries"))
            except ExecutionContractError:
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "loopback entries are not a valid exemption list")
            if submitted != list(wanted):
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "loopback entries differ from the admitted captured list")
            if payload.get("expected_post_sha256") != wanted_post:
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "loopback post-state digest differs from the admitted leaf effect")
            return
        action = payload.get("action") if isinstance(payload, dict) else None
        if not isinstance(action, dict):
            _fail("HOST_BROKER_ACTION_UNBOUND", "mutation payload lacks the action object")
        if _canonical_guid(action.get("resource_key")) != pending["resource_key"]:
            _fail("HOST_BROKER_ACTION_UNBOUND",
                  "requested resource differs from the admitted pending step")
        rest = payload.get("rest") if isinstance(payload.get("rest"), Mapping) else None
        if phase == "APPLY":
            if action.get("desired_identity_sha256") != pending["desired_identity_sha256"]:
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "requested desired identity differs from the admitted step")
            if op.endswith("_filter") and (rest is None or rest.get("expected_dependency_sha256")
                                           != pending["dependency_sha256"]):
                _fail("HOST_BROKER_ACTION_UNBOUND",
                      "filter dependency differs from the admitted step binding")
            return
        holder: Any = rest if op.endswith("_filter") else payload
        if not isinstance(holder, Mapping) or holder.get("expected_resource_sha256") != (
                pending["expected_resource_sha256"]):
            _fail("HOST_BROKER_ACTION_UNBOUND",
                  "expected resource differs from the admitted restore step")
        if op.endswith("_filter") and (rest is None or rest.get("expected_dependency_sha256")
                                       != pending["dependency_sha256"]):
            _fail("HOST_BROKER_ACTION_UNBOUND",
                  "filter dependency differs from the admitted step binding")


# Access rights that let a principal replace or empty a durable ledger.  The
# mask names come from wingdi/wingbase.h: FILE_WRITE_DATA, FILE_APPEND_DATA,
# FILE_WRITE_EA, FILE_WRITE_ATTRIBUTES, FILE_DELETE_CHILD, DELETE, WRITE_DAC and
# WRITE_OWNER, plus the generic grants a raw ACE can carry.  READ_CONTROL
# (0x00020000) is deliberately absent: being able to read a DACL does not let a
# principal write the object, and treating it as a write right would refuse every
# real descriptor.
LEDGER_WRITE_RIGHTS = (0x00000002 | 0x00000004 | 0x00000010 | 0x00000040 | 0x00000100
                       | 0x00010000 | 0x00040000 | 0x00080000 | 0x10000000 | 0x40000000)
ACE_ACCESS_ALLOWED = 0
ACE_ACCESS_DENIED = 1
# Object-qualified ACE types carry a GUID and are not interpretable for a
# service or file SecObject here, so they are refused rather than skipped.
ACE_OBJECT_TYPES = frozenset({5, 6, 7, 8, 9, 10, 11})
ACE_KNOWN_TYPES = frozenset({ACE_ACCESS_ALLOWED, ACE_ACCESS_DENIED})
# Inheritance flags are meaningless on a service or single-file object; an ACE
# that carries them is not the shape the pinned install is expected to have.
ACE_INHERIT_FLAGS = 0x0000001F
# The pinned broker state directory grants its two broker-side writers with
# exactly OBJECT_INHERIT | CONTAINER_INHERIT, because the claim ledger and its
# binding are created inside that directory with no DACL of their own: this
# inheritable ACE is what puts the closed policy on them, and on the transient
# SQLite rollback journal.  Any other inheritance/control bit stays unreadable.
CONTAINER_INHERITABLE_ACE_FLAGS = 0x00000003
# Generic bits map onto the object's standard rights at access-check time, so a
# bare GENERIC_ALL or GENERIC_WRITE grant must be read as the mutation it allows.
GENERIC_READ_RIGHT = 0x80000000
GENERIC_WRITE_RIGHT = 0x40000000
GENERIC_EXECUTE_RIGHT = 0x20000000
GENERIC_ALL_RIGHT = 0x10000000
GENERIC_MUTATING_RIGHTS = GENERIC_ALL_RIGHT | GENERIC_WRITE_RIGHT
GENERIC_ANY_RIGHTS = (GENERIC_READ_RIGHT | GENERIC_WRITE_RIGHT | GENERIC_EXECUTE_RIGHT
                      | GENERIC_ALL_RIGHT)
# Widely reachable trustees that must never hold write rights on the ledger.
# Stored casefolded because every trustee read back is casefolded.
BROAD_WRITE_TRUSTEES = frozenset({"s-1-1-0", "s-1-5-11", "s-1-5-32-545", "s-1-5-4",
                                  "s-1-5-1", "s-1-5-7"})


def _canonical_sid(value: Any) -> str:
    """One spelling for a SID text, so a set lookup cannot be defeated by case."""
    return str(value).casefold()


def _ace_entry(ace: Any, label: str, container: bool = False) -> tuple[int, int, int, str]:
    """One ACE, verified to be a shape this verifier can actually interpret.

    'container' is not a caller preference: the journal passes True only after it
    proved, from its own attribute read and the identity API's native object
    type, that the pinned path really is the ledger directory.  Inheritance is
    meaningless on a service object or a plain file, so the two ledger files and
    every store/service check keep the original flag-free requirement, and even
    for the directory only OBJECT_INHERIT|CONTAINER_INHERIT is admissible.
    """
    if container is not True and container is not False:
        _fail("HOST_BROKER_ACE_FLAGS_UNVERIFIED",
              "the container proof is not a strict boolean", refused=False)
    if not isinstance(ace, (tuple, list)) or len(ace) != 4:
        _fail("HOST_BROKER_ACE_SHAPE_UNVERIFIED", f"{label} ACE shape is unexpected",
              refused=False)
    ace_type, mask, flags, trustee = ace
    if type(ace_type) is not int or type(mask) is not int or type(flags) is not int:
        _fail("HOST_BROKER_ACE_SHAPE_UNVERIFIED", f"{label} ACE fields are not integers",
              refused=False)
    if ace_type in ACE_OBJECT_TYPES or ace_type not in ACE_KNOWN_TYPES:
        _fail("HOST_BROKER_ACE_TYPE_UNVERIFIED",
              f"{label} carries an ACE type that cannot be interpreted here", refused=False)
    if not 0 <= mask <= 0xFFFF_FFFF:
        _fail("HOST_BROKER_ACE_MASK_UNVERIFIED", f"{label} ACE mask is out of range",
              refused=False)
    if container:
        if flags & ACE_INHERIT_FLAGS and flags & ~CONTAINER_INHERITABLE_ACE_FLAGS:
            _fail("HOST_BROKER_ACE_FLAGS_UNVERIFIED",
                  f"{label} carries inheritance flags beyond object/container "
                  "inherit on the ledger directory", refused=False)
    elif flags & ACE_INHERIT_FLAGS:
        _fail("HOST_BROKER_ACE_FLAGS_UNVERIFIED",
              f"{label} carries inheritance flags on a non-container object", refused=False)
    return ace_type, mask, flags, _canonical_sid(trustee)


def verify_ledger_acl(acl: Mapping[str, Any], *, allowed_writers: Any,
                      forbidden_writers: Any,
                      code_prefix: str = "HOST_BROKER_JOURNAL",
                      container: bool = False) -> None:
    """Require the pinned ledger location to be writable only by the broker side.

    A descriptor digest pin only proves the descriptor is unchanged; it cannot
    show the pinned value was ever restrictive.  This check reads the actual
    owner and DACL and refuses unless every write-capable grant belongs to an
    explicitly allowed principal, the ControlDaemon service SID holds no write
    right, and no widely reachable group does either.

    'container=True' is only for an object the caller proved is the ledger
    directory, and it relaxes exactly one thing: those ACEs may carry
    OBJECT_INHERIT|CONTAINER_INHERIT, the shape the approved install publishes so
    the ledger files inherit the closed policy.  Owner, allowed/forbidden writer
    sets, deny handling and the broad-trustee rules are unchanged, and the two
    ledger objects themselves stay verified with container=False.
    """
    allowed = {str(item).casefold() for item in allowed_writers}
    forbidden = {str(item).casefold() for item in forbidden_writers}
    if not allowed or not forbidden:
        _fail(code_prefix + "_ACL_UNVERIFIED",
              "the ledger ACL gate needs both allowed and forbidden writer sets", refused=False)
    aces = acl.get("aces")
    if not isinstance(aces, list) or not acl.get("dacl_present"):
        _fail(code_prefix + "_ACL_UNVERIFIED",
              "the ledger security descriptor has no verifiable DACL", refused=False)
    owner = _canonical_sid(acl.get("owner") or "")
    if owner not in allowed:
        _fail(code_prefix + "_ACL_NOT_RESTRICTED",
              "the ledger owner is not an allowed broker-side principal", refused=False)
    for ace in aces:
        if not isinstance(ace, (tuple, list)) or len(ace) != 4:
            _fail(code_prefix + "_ACL_UNVERIFIED", "ledger ACE shape is unexpected",
                  refused=False)
        ace_type, mask, _flags, trustee = _ace_entry(ace, "ledger", container)
        if not (mask & LEDGER_WRITE_RIGHTS):
            continue
        if ace_type == ACE_ACCESS_DENIED and trustee in allowed:
            _fail(code_prefix + "_ACL_NOT_RESTRICTED",
                  "an allowed broker principal is denied write access to the ledger",
                  refused=False)
        if int(ace_type) != ACE_ACCESS_ALLOWED:
            continue
        if trustee in forbidden or trustee in BROAD_WRITE_TRUSTEES:
            _fail(code_prefix + "_ACL_NOT_RESTRICTED",
                  "a non-broker principal holds write access to the ledger location",
                  refused=False)
        if trustee not in allowed:
            _fail(code_prefix + "_ACL_NOT_RESTRICTED",
                  "an unlisted principal holds write access to the ledger location",
                  refused=False)


# Right bits on a service SecObject (winsvc.h plus the standard rights).
# The companion service object must stay query-only for the main ControlDaemon:
# Bootstrap installs exactly READ_CONTROL | SERVICE_QUERY_CONFIG |
# SERVICE_QUERY_STATUS (0x20005) for that SID and never a right that could
# re-point the service binary or its argv.
READ_CONTROL_RIGHT = 0x00020000
SERVICE_CHANGE_CONFIG = 0x00000002
SERVICE_START_RIGHT = 0x00000010
SERVICE_STOP_RIGHT = 0x00000020
SERVICE_PAUSE_CONTINUE_RIGHT = 0x00000040
SERVICE_INTERROGATE_RIGHT = 0x00000080
SERVICE_USER_DEFINED_CONTROL_RIGHT = 0x00000100
WRITE_DAC_RIGHT = 0x00040000
WRITE_OWNER_RIGHT = 0x00080000
DELETE_RIGHT = 0x00010000
# Anything that could change what the companion service is, or run it.
SERVICE_MUTATING_RIGHTS = (SERVICE_CHANGE_CONFIG | SERVICE_START_RIGHT
                           | SERVICE_STOP_RIGHT | SERVICE_PAUSE_CONTINUE_RIGHT
                           | SERVICE_INTERROGATE_RIGHT
                           | SERVICE_USER_DEFINED_CONTROL_RIGHT | WRITE_DAC_RIGHT
                           | WRITE_OWNER_RIGHT | DELETE_RIGHT)
SERVICE_ENUMERATE_DEPENDENTS = 0x00000008
SERVICE_READ_RIGHTS = (READ_CONTROL_RIGHT | SERVICE_QUERY_CONFIG
                       | SERVICE_QUERY_STATUS | SERVICE_ENUMERATE_DEPENDENTS)
# What Bootstrap pins for the primary ControlDaemon SID on this object: the
# broker's own identity readers must never ask for more, and SERVICE_START
# (0x10) in particular would let an identity reader start a service.
SERVICE_QUERY_ONLY_RIGHTS = (READ_CONTROL_RIGHT | SERVICE_QUERY_CONFIG
                             | SERVICE_QUERY_STATUS)
assert SERVICE_QUERY_ONLY_RIGHTS == 0x00020005
assert not SERVICE_QUERY_ONLY_RIGHTS & SERVICE_START_RIGHT
# BUILTIN Administrators (S-1-5-32-544) is part of the pinned install shape for
# the companion service object: Bootstrap installs O:SY G:BA with full control
# for both LocalSystem and Administrators, which is also the SCM default for
# every service object on Windows.  It is therefore not treated as a foreign
# writer; what is refused is any principal or right outside the pinned shape.
BUILTIN_ADMINISTRATORS_SID = "S-1-5-32-544"
# winsvc.h SERVICE_ALL_ACCESS, plus SYNCHRONIZE, which the sibling components
# also carry on this object and which grants no mutating right.  This is the
# maximum the owner-side trustees (LocalSystem, Administrators, the service's
# own SID) may hold; anything above it, including a bare GENERIC_ALL (0x10000000)
# or GENERIC_WRITE (0x40000000), is refused rather than mapped by guesswork.
SERVICE_ALL_ACCESS_RIGHTS = 0x000F01FF
SYNCHRONIZE_RIGHT = 0x00100000
SERVICE_PINNED_FULL_RIGHTS = SERVICE_ALL_ACCESS_RIGHTS | SYNCHRONIZE_RIGHT
assert SERVICE_PINNED_FULL_RIGHTS == 0x001F01FF
assert SERVICE_MUTATING_RIGHTS & SERVICE_PINNED_FULL_RIGHTS == SERVICE_MUTATING_RIGHTS
assert SERVICE_READ_RIGHTS & SERVICE_PINNED_FULL_RIGHTS == SERVICE_READ_RIGHTS
assert SERVICE_QUERY_ONLY_RIGHTS & SERVICE_PINNED_FULL_RIGHTS == SERVICE_QUERY_ONLY_RIGHTS
assert not SERVICE_PINNED_FULL_RIGHTS & GENERIC_ANY_RIGHTS


def verify_service_acl(acl: Mapping[str, Any], *, service_sid: str, peer_sid: str,
                       code_prefix: str = "HOST_BROKER_SERVICE") -> None:
    """Require the companion service object to match the pinned install shape.

    A service-descriptor digest only proves the object is unchanged since that
    digest was minted; it cannot show the pinned value was ever restrictive.  So
    the DACL is read with READ_CONTROL during peer verification and interpreted.
    The object Bootstrap installs is, in SDDL:

        O:SY G:BA D:P(A;;0xf01ff;;;SY)(A;;0xf01ff;;;BA)(A;;0x20005;;;<primary>)

    LocalSystem and BUILTIN Administrators hold the SCM default full control and
    the main ControlDaemon service SID holds exactly
    READ_CONTROL|SERVICE_QUERY_CONFIG|SERVICE_QUERY_STATUS.  Every other
    principal is refused regardless of the rights it names, and no trustee may
    exceed its pinned maximum.  That is what keeps the A1 boundary: the daemon
    can read the companion service but cannot change its binary or argv, and a
    group like Everyone, Authenticated Users, BUILTIN Users or NT AUTHORITY
    INTERACTIVE cannot be added without failing the check.  Without this gate a
    writer holding SERVICE_CHANGE_CONFIG could re-point the companion binary or
    its argv while every content pin still matched.
    """
    aces = acl.get("aces")
    if not isinstance(aces, list) or not acl.get("dacl_present"):
        _fail(code_prefix + "_ACL_UNVERIFIED",
              "the service security descriptor has no verifiable DACL", refused=False)
    full = SERVICE_PINNED_FULL_RIGHTS
    peer = _canonical_sid(peer_sid)
    service = _canonical_sid(service_sid)
    if peer in (LOCAL_SYSTEM_SID.casefold(), BUILTIN_ADMINISTRATORS_SID.casefold(), service):
        _fail(code_prefix + "_ACL_UNVERIFIED",
              "the peer must be the pinned main ControlDaemon service SID, distinct "
              "from LocalSystem, Administrators and the broker service identity",
              refused=False)
    maxima = {LOCAL_SYSTEM_SID.casefold(): full, BUILTIN_ADMINISTRATORS_SID.casefold(): full,
              service: full, peer: SERVICE_QUERY_ONLY_RIGHTS}
    if _canonical_sid(acl.get("owner") or "") != LOCAL_SYSTEM_SID.casefold():
        _fail(code_prefix + "_ACL_NOT_RESTRICTED",
              "the service object owner is not LocalSystem, as Bootstrap installs it",
              refused=False)
    peer_grants = 0
    for ace in aces:
        if not isinstance(ace, (tuple, list)) or len(ace) != 4:
            _fail(code_prefix + "_ACL_UNVERIFIED", "service ACE shape is unexpected",
                  refused=False)
        _ace_type, mask, _flags, trustee = _ace_entry(ace, "service")
        maximum = maxima.get(trustee)
        if maximum is None:
            # No ACE on this object may name anyone else: not a widely reachable
            # group, not another service SID, not an object-qualified or
            # otherwise uninterpretable principal, and not a DENY ACE either,
            # because the pinned install carries allow ACEs only.
            _fail(code_prefix + "_ACL_NOT_RESTRICTED",
                  "the service DACL names a principal outside the pinned install shape",
                  refused=False)
        if mask & ~maximum:
            _fail(code_prefix + "_ACL_NOT_RESTRICTED",
                  "a pinned trustee holds service rights beyond its pinned maximum",
                  refused=False)
        if trustee == peer:
            peer_grants += 1
    if peer_grants == 0:
        _fail(code_prefix + "_ACL_NOT_PINNED",
              "the service DACL carries no query grant for the pinned ControlDaemon SID",
              refused=False)


# SERVICE_SID_INFO: a RESTRICTED service token carries the service SID and this
# write well-known SID in TOKEN_RESTRICTED_SIDS.
SERVICE_SID_WRITE_WELL_KNOWN = "S-1-5-33"


def policy_service_sid(profile: Any) -> str:
    """The pinned main ControlDaemon service SID (the sid_type=3 peer)."""
    policy, _identity = _profile_with_identity(profile)
    return str(policy.windows_isolation.service_sid)


class BrokerEffectClaimJournal:
    """Durable, cross-process one-dispatch claims in a broker-owned ledger.

    The claim table is the only record that an admitted step whose durable
    intent is already committed was dispatched, so it is load-bearing for
    anti-replay.  Two rules keep it trustworthy.

    The broker never creates it.  Only the explicit provision() bootstrap
    entry point does, once, and that provisioning writes a sidecar binding
    recording the profile, the provisioning generation and the
    (volume serial, file id) of the ledger object it created.  A later open
    that cannot match that binding refuses every mutation instead of starting
    from an empty table, which is what would let an already executed effect
    run a second time.

    The ledger object is pinned with a retained delete-denying handle and
    re-verified before every durable write.  A replaced, recreated, deleted or
    foreign ledger fences the journal for the rest of the service run.
    """

    CLAIM_FILE = "host-broker-effect-claims.sqlite3"
    PROVISION_FILE = "host-broker-effect-claims.provision"
    # /2 adds resource_sha256: the digest of the resource state the broker itself
    # read back from the native effect.  A ledger written by the earlier shape cannot
    # answer whether a DONE claim carries that proof, so the anchor generation and the
    # exact column set both change; an old ledger is refused rather than trusted.
    ANCHOR_SCHEMA = "comsol-mcp.host-broker-effect-claims-anchor/2"
    PROVISION_SCHEMA = "comsol-mcp.host-broker-effect-claims-provision/1"
    _COLUMNS = (("claim_sha256", "TEXT"), ("admission_id", "TEXT"), ("op", "TEXT"),
                ("step_index", "INTEGER"), ("state", "TEXT"), ("resource_sha256", "TEXT"),
                ("created_at", "TEXT"))
    _ANCHOR_COLUMNS = (("anchor_schema", "TEXT"), ("profile_sha256", "TEXT"),
                       ("provision_generation", "INTEGER"))

    def __init__(self, *, state_directory: Any,
                 state_directory_security_descriptor_sha256: str, identity_api: Any,
                 profile_sha256: Any, allowed_writer_sids: Any = None,
                 forbidden_writer_sids: Any = None,
                 provision_generation: int | None = None):
        validate_local_absolute_path(state_directory, "the pinned broker state directory",
                                     code="HOST_BROKER_JOURNAL_UNBOUND")
        _require_sha(state_directory_security_descriptor_sha256,
                     "state_directory_security_descriptor_sha256")
        if identity_api is None:
            _fail("HOST_BROKER_JOURNAL_UNBOUND",
                  "the broker state directory pin needs the native identity API", refused=False)
        if provision_generation is not None and (
                type(provision_generation) is not int or provision_generation < 1):
            _fail("HOST_BROKER_JOURNAL_UNBOUND",
                  "provision_generation is an explicit positive bootstrap integer", refused=False)
        self.state_directory = state_directory
        self.pin = state_directory_security_descriptor_sha256
        self.profile_sha256 = _require_sha(profile_sha256, "profile_sha256")
        self.provision_generation = provision_generation
        if allowed_writer_sids is None or forbidden_writer_sids is None:
            _fail("HOST_BROKER_JOURNAL_ACL_UNBOUND",
                  "the claim ledger needs the allowed and forbidden writer SID sets from "
                  "the pinned profile; without them the ledger DACL cannot be verified",
                  refused=False)
        self.allowed_writer_sids = tuple(str(item) for item in allowed_writer_sids)
        self.forbidden_writer_sids = tuple(str(item) for item in forbidden_writer_sids)
        self._identity_api = identity_api
        self._lock = threading.Lock()
        self._pinned_file: tuple[Any, ...] | None = None
        self._pinned_marker_sha256: str | None = None
        self._pinned_handle: Any = None
        self._marker_handle: Any = None
        self._marker_identity: tuple[Any, ...] | None = None
        self._marker_descriptor_pin: str | None = None
        # The claim ledger's own security descriptor, read off the pinned object
        # at open and re-read before every durable write.
        self._claim_descriptor_pin: str | None = None
        self._fenced = False
        # Set when a close (ledger connection or a retained pin) did not complete.
        # The object stays owned here and no second close is attempted.
        self._close_unknown = False
        # Provisioning that fails after creating its own pair keeps those objects
        # (never a path-based unlink) and records what it created here, so only an
        # explicitly confirmed, identity-proven teardown can remove them.
        self._provision_incomplete: dict[str, Any] | None = None
        self._provisioning_abandoned = False
        self._db = self._open()

    @classmethod
    def provision(cls, *, state_directory: Any,
                  state_directory_security_descriptor_sha256: str, identity_api: Any,
                  profile_sha256: Any,
                  allowed_writer_sids: Any, forbidden_writer_sids: Any,
                  provision_generation: int = 1) -> "BrokerEffectClaimJournal":
        """Install-time bootstrap: create the ledger once and bind it durably.

        This is the only path allowed to create the claim file, and the SCM
        service path never calls it: service start opens an existing ledger or
        refuses, so a deleted ledger can never be silently replaced by an empty
        one that re-dispatches an already executed effect.
        """
        return cls(state_directory=state_directory,
                   state_directory_security_descriptor_sha256=
                       state_directory_security_descriptor_sha256,
                   identity_api=identity_api, profile_sha256=profile_sha256,
                   allowed_writer_sids=allowed_writer_sids,
                   forbidden_writer_sids=forbidden_writer_sids,
                   provision_generation=provision_generation)

    @property
    def claim_path(self) -> str:
        return os.path.join(self.state_directory, self.CLAIM_FILE)

    @property
    def provision_path(self) -> str:
        return os.path.join(self.state_directory, self.PROVISION_FILE)

    def _lost(self, message: str) -> None:
        # The ledger was provisioned once and is no longer the object that
        # provisioning bound, so whether an admitted effect already ran is
        # unknowable: recovery required, never a safe retry.  That verdict is
        # permanent for this journal object: a later call must not read whatever
        # file now sits at the same path and treat it as the claim record.
        self._fenced = True
        raise WindowsBrokerError("HOST_BROKER_JOURNAL_LEDGER_LOST", message,
                                 safe_retry=False, stage="recovery")

    def _read_marker(self) -> dict[str, Any]:
        try:
            with open(self.provision_path, "r", encoding="utf-8") as handle:
                document = strict_json_loads(handle.read())
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger binding could not be read",
                safe_retry=False, stage="execution") from exc
        if (not isinstance(document, dict)
                or document.get("schema") != self.PROVISION_SCHEMA
                or document.get("profile_sha256") != self.profile_sha256
                or document.get("claim_file") != self.CLAIM_FILE
                or type(document.get("provision_generation")) is not int
                or document["provision_generation"] < 1
                or type(document.get("volume_serial")) is not int
                or type(document.get("file_id")) is not int):
            self._lost("the broker claim ledger binding is malformed or belongs to "
                       "another profile")
        return document

    def _write_marker(self, identity: tuple[Any, ...], generation: int) -> dict[str, Any]:
        document = {"schema": self.PROVISION_SCHEMA, "profile_sha256": self.profile_sha256,
                    "claim_file": self.CLAIM_FILE, "provision_generation": generation,
                    "volume_serial": int(identity[0]), "file_id": int(identity[1])}
        payload = (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")
        descriptor = os.open(self.provision_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        written = 0
        try:
            while written < len(payload):
                # os.write may return a short count.  Treating one call as a complete
                # write leaves a truncated binding, and a later open could not tell
                # that from a binding belonging to someone else.  The partial object
                # is left in place and the caller fences: nothing here retries or
                # deletes by path.
                step = os.write(descriptor, payload[written:])
                if type(step) is not int or step <= 0:
                    raise WindowsBrokerError(
                        "HOST_BROKER_JOURNAL_UNAVAILABLE",
                        "the broker claim ledger binding write made no progress; the partial "
                        "binding is retained and provisioning is fenced instead of retried",
                        safe_retry=False, stage="execution")
                written += step
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return document

    def _verify_written_marker(self, expected: dict[str, Any],
                               claim_identity: tuple[Any, ...]) -> None:
        """Prove the binding on disk is the one this provisioning just wrote.

        O_EXCL succeeding proves only that this call created *an* object at that
        path.  Between creation and pinning the object can be replaced, and the
        bytes can name a different ledger.  The binding is therefore read back and
        compared field by field with what was written and with the ledger object
        identity this same call pinned.
        """
        document = self._read_marker()
        if (document != expected
                or document["schema"] != self.PROVISION_SCHEMA
                or document["profile_sha256"] != self.profile_sha256
                or document["claim_file"] != self.CLAIM_FILE
                or int(document["provision_generation"]) != int(expected["provision_generation"])
                or (int(document["volume_serial"]), int(document["file_id"]))
                != (int(claim_identity[0]), int(claim_identity[1]))):
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNBOUND",
                "the broker claim ledger binding read back is not the binding this "
                "provisioning wrote for the pinned ledger object",
                safe_retry=False, stage="execution")
        if (self._marker_identity is None or self._pinned_file is None
                or (int(expected["volume_serial"]), int(expected["file_id"]))
                != (int(self._pinned_file[0]), int(self._pinned_file[1]))):
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNBOUND",
                "the broker claim ledger binding or ledger object was never pinned by this "
                "provisioning", safe_retry=False, stage="execution")

    def abandon_provisioning(self, *, confirm: str) -> None:
        """Audited removal of a pair this instance created and can still prove.

        Never automatic, and never by pathname.  The previous order verified the
        pair, closed both pins, and only then unlinked the two paths, which left an
        interval in which another creator could place a new object under either
        name; that unlink would have destroyed an object this provisioning never
        owned.  Removal now runs through a handle that itself carries DELETE access
        and shares nothing but READ, so while it is held no other principal can
        delete, rename or write that entry, and every identity comparison reads the
        object that handle denotes rather than whatever the path resolves to.  Any
        missing proof, failed mark, or uncleared disposition leaves the objects in
        place and reports UNKNOWN.
        """
        if confirm != "ABANDON_INCOMPLETE_BROKER_PROVISIONING":
            _fail("HOST_BROKER_JOURNAL_ABORT_UNCONFIRMED",
                  "an incomplete broker provisioning is never removed automatically: the "
                  "caller must pass the explicit confirmation string", refused=False)
        record = self._provision_incomplete
        if not record:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNBOUND",
                "this broker claim journal never failed mid-provisioning, so it has no "
                "partial pair to abandon", safe_retry=False, stage="recovery")
        if self._close_unknown:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_CLOSE_UNKNOWN",
                "this journal already has an unresolved close, so no teardown may proceed",
                safe_retry=False, stage="recovery")
        if (not record.get("claim_identity") or not record.get("marker_identity")
                or record.get("marker_document") is None):
            self._fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNPROVEN",
                "this provisioning cannot name both objects it created with handle-proven "
                "identity, so neither present object can be shown to be its own; both are "
                "retained", safe_retry=False, stage="recovery")
        self._check_state_directory()
        api = self._identity_api
        released: list[BaseException] = []
        self._close_pinned_handle(report=released)
        if released:
            self._close_unknown = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNKNOWN",
                "the retained provisioning pins could not be released; both objects stay in "
                "place and their teardown outcome is unknown",
                safe_retry=False, stage="recovery") from released[0]
        claim_handle = marker_handle = None
        marked: list[Any] = []
        closed: list[BaseException] = []
        try:
            claim_handle, claim_identity = api.open_delete_retained_handle(self.claim_path)
            marker_handle, marker_identity = api.open_delete_retained_handle(self.provision_path)
            if (tuple(claim_identity) != tuple(record["claim_identity"])
                    or tuple(marker_identity) != tuple(record["marker_identity"])
                    or tuple(api.identity_from_handle(claim_handle)) != tuple(claim_identity)
                    or tuple(api.identity_from_handle(marker_handle)) != tuple(marker_identity)):
                self._lost("the incomplete provisioning pair no longer resolves to the objects "
                           "this provisioning created, so nothing is removed")
            document = self._read_marker()
            # The binding names the ledger object by (volume, file id); the
            # identity read from the delete-retained handle is the full
            # (volume, file id, attributes, path) tuple, so only its first two
            # members are comparable here.
            if (document != record["marker_document"]
                    or (int(document["volume_serial"]), int(document["file_id"]))
                    != (int(claim_identity[0]), int(claim_identity[1]))
                    or document["profile_sha256"] != self.profile_sha256
                    or int(document["provision_generation"])
                    != int(self.provision_generation or 0)):
                self._lost("the retained provisioning binding is not the document this "
                           "provisioning wrote for its pinned ledger")
            self._verify_acl(self.claim_path, "claim ledger")
            self._verify_acl(self.provision_path, "claim ledger binding")
            # Binding first, then ledger: an interrupted teardown leaves the durable
            # claim table surviving but unbound, which is safer than losing an
            # anti-replay record.
            api.mark_disposition_delete(marker_handle)
            marked.append(marker_handle)
            api.mark_disposition_delete(claim_handle)
            marked.append(claim_handle)
        except WindowsBrokerError:
            # An identity or DACL proof failure removes nothing: no disposition was
            # set on this path, and the pair stays exactly as found.
            self._fenced = True
            raise
        except BaseException as exc:
            undo: list[BaseException] = [exc]
            for handle in marked:
                try:
                    api.mark_disposition_delete(handle, delete=False)
                except BaseException as undo_exc:
                    undo.append(undo_exc)
            self._fenced = True
            if len(undo) > 1:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_ABORT_UNDONE",
                    "the provisioning teardown was interrupted and its disposition mark could "
                    "not be reversed; whether either object survives is unknown",
                    safe_retry=False, stage="recovery") from exc
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNKNOWN",
                "the provisioning pair could not be prepared for audited removal; both objects "
                "are retained",
                safe_retry=False, stage="recovery") from exc
        finally:
            for handle in (claim_handle, marker_handle):
                if handle is None:
                    continue
                try:
                    api.close_pinned_handle(handle)
                except BaseException as close_exc:
                    self._close_unknown = True
                    closed.append(close_exc)
        if closed:
            self._fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNKNOWN",
                "closing the delete-retained provisioning handles failed, so whether the marked "
                "removal completed is unknown; no retry or re-provisioning is attempted",
                safe_retry=False, stage="recovery") from closed[0]
        if os.path.exists(self.claim_path) or os.path.exists(self.provision_path):
            self._fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ABORT_UNKNOWN",
                "the marked removal left an object behind; its state is unknown and the pair is "
                "left exactly as found",
                safe_retry=False, stage="recovery")
        self._provision_incomplete = None
        self._provisioning_abandoned = True

    def _check_state_directory(self) -> None:
        if not os.path.isdir(self.state_directory):
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the pinned broker state directory does not exist; the broker never creates it",
                safe_retry=False, stage="execution")
        try:
            observed = self._identity_api.file_security_sha256(self.state_directory)
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the pinned broker state directory descriptor could not be read",
                safe_retry=False, stage="execution") from exc
        if observed != self.pin:
            _fail("HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH",
                  "broker state directory security descriptor differs from the pin", refused=False)
        # The digest pin only says the descriptor is unchanged; it cannot show
        # the pinned value was ever restrictive.  Read the DACL and refuse
        # unless only broker-side principals may write here, so the ControlDaemon
        # or a group principal cannot replace or empty the ledger.
        # The installed policy grants the two broker writers with
        # OBJECT_INHERIT|CONTAINER_INHERIT so the ledger pair inherits it; that
        # shape is admissible only after this object is proven to be a directory,
        # and never for the claim file or its binding.
        self._verify_acl(self.state_directory, "state directory", container=True)

    def _require_container(self, path: Any, what: str) -> None:
        """Prove the pinned path itself is a container before any ACE flag is read.

        Inheritance flags exist only on containers.  The journal therefore proves
        the object type twice - its own attribute read of the exact pinned path,
        plus the identity API's native object-type reader when it provides one -
        so a plain file (or a symlink target re-pointed at the ledger path) can
        never borrow the container rules and pick up an inheritable ACE that would
        then propagate into the claim ledger.
        """
        try:
            info = os.stat(str(path))
        except OSError as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the " + what + " object type could not be inspected",
                safe_retry=False, stage="execution") from exc
        if not stat.S_ISDIR(info.st_mode):
            _fail("HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED",
                  "the " + what + " is not a container, so inheritable ACE flags "
                  "are not admissible", refused=False)
        probe = getattr(self._identity_api, "is_container", None)
        if probe is not None:
            try:
                observed = probe(str(path))
            except BaseException as exc:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_ACL_UNVERIFIED",
                    "the " + what + " object type could not be read natively",
                    safe_retry=False, stage="execution") from exc
            if observed is not True:
                _fail("HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED",
                      "the " + what + " is not proven to be a container by the "
                      "identity API", refused=False)

    def _verify_acl(self, path: Any, what: str, *, container: bool = False) -> None:
        if container:
            self._require_container(path, what)
        api = self._identity_api
        reader = getattr(api, "security_acl", None)
        if reader is None:
            _fail("HOST_BROKER_JOURNAL_ACL_UNVERIFIED",
                  "the identity API cannot read the " + what + " DACL, so ledger durability "
                  "cannot be established", refused=False)
        try:
            acl = reader(str(path))
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_ACL_UNVERIFIED",
                "the " + what + " DACL could not be read", safe_retry=False,
                stage="execution") from exc
        verify_ledger_acl(acl, allowed_writers=self.allowed_writer_sids,
                          forbidden_writers=self.forbidden_writer_sids,
                          container=container)

    def _open(self) -> Any:
        self._check_state_directory()
        marker_exists = os.path.exists(self.provision_path)
        claim_exists = os.path.exists(self.claim_path)
        if self.provision_generation is None:
            if not claim_exists and not marker_exists:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_UNPROVISIONED",
                    "no broker claim ledger was provisioned for this state directory and the "
                    "broker never creates one, so no effect may be dispatched",
                    safe_retry=False, stage="execution")
            if not claim_exists or not marker_exists:
                self._lost("the provisioned broker claim ledger or its binding is missing; "
                           "whether an admitted effect already ran is unknowable")
            marker = self._read_marker()
        else:
            if claim_exists or marker_exists:
                _fail("HOST_BROKER_JOURNAL_ALREADY_PROVISIONED",
                      "a broker claim ledger already exists in this state directory",
                      refused=False)
            marker = None
            written_marker: dict[str, Any] | None = None
            # Create with the final mode before SQLite opens it, so the claim
            # file is never briefly accessible to another account.
            descriptor = os.open(self.claim_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
        try:
            handle, identity = self._identity_api.open_pinned_handle(self.claim_path)
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger could not be pinned with a delete-denying handle",
                safe_retry=False, stage="execution") from exc
        self._pinned_handle, self._pinned_file = handle, identity
        try:
            if marker is not None:
                if (identity[0], identity[1]) != (marker["volume_serial"],
                                                  marker["file_id"]):
                    self._close_pinned_handle()
                    self._lost("the broker claim ledger is not the object provisioning bound")
            else:
                written_marker = self._write_marker(identity, int(self.provision_generation))
            self._pin_marker()
            self._verify_claim_object(pin=True)
            if marker is None:
                # The binding just written is read back and compared field by field
                # against this call's own document and against the ledger object this
                # same call pinned.  A creator that won the O_EXCL race, or a binding
                # swapped between creation and pinning, is refused here instead of
                # being adopted as the durability binding.
                self._verify_written_marker(written_marker, identity)
            self._pinned_marker_sha256 = self._marker_digest()
            return self._open_db(marker)
        except BaseException as exc:
            if self.provision_generation is None:
                raise
            # Provisioning failed after this call created the ledger and its binding.
            # Nothing is removed by path: between CREATE and this failure the object
            # at that path may have been replaced, so an unlink could destroy another
            # owner's file while still leaving this provisioning's own partial pair
            # behind.  The pair is retained, this journal object is fenced, and the
            # outcome is reported as an incomplete provisioning whose effect status is
            # unknown.  Clearing it requires abandon_provisioning(), which re-pins both
            # objects and proves they are still exactly the ones created here.
            self._close_pinned_handle()
            self._fenced = True
            self._provision_incomplete = {
                "claim_path": self.claim_path,
                "provision_path": self.provision_path,
                "claim_identity": list(self._pinned_file or ()),
                # Empty when this call never pinned the binding object: then no
                # later teardown can prove the object at that path is its own, so
                # abandon refuses and both objects stay retained.
                "marker_identity": list(self._marker_identity or ()),
                "marker_document": (dict(written_marker)
                                    if isinstance(written_marker, dict) else None)}
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_PROVISION_INCOMPLETE",
                "broker claim ledger provisioning failed; the partial ledger and binding are "
                "retained and this journal is fenced, because deleting them by path could "
                "destroy a replaced object and re-provisioning could replay an effect that "
                "was already dispatched", safe_retry=False, stage="recovery") from exc

    def _pin_marker(self) -> None:
        # The binding file is part of the durability chain: it gets the same
        # delete-denying retained handle, object identity and descriptor pin as
        # the ledger itself, and its DACL is checked the same way.
        api = self._identity_api
        self._verify_acl(self.provision_path, "claim ledger binding")
        try:
            handle, identity = api.open_pinned_handle(self.provision_path)
            descriptor = api.file_security_sha256(self.provision_path)
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger binding could not be pinned",
                safe_retry=False, stage="execution") from exc
        if self._marker_handle is not None:
            api.close_pinned_handle(self._marker_handle)
        self._marker_handle, self._marker_identity = handle, identity
        self._marker_descriptor_pin = descriptor

    def _verify_claim_object(self, *, pin: bool) -> None:
        """Verify the claim ledger object's own DACL and pin its descriptor.

        The state-directory gate says who may create or replace an entry in the
        ledger directory; it says nothing about the DACL the ledger file itself
        carries.  provision() creates that file with no explicit DACL (its
        protection arrives by inheritance from the directory) and SQLite then
        opens it by path, so an object swapped in under the pinned name could be
        writable by a non-broker principal while every directory-level pin still
        matched.  This reads the ledger object's DACL and security descriptor
        with the non-container rules - an inheritable ACE is never admissible on
        the file itself - and brackets both reads with the pinned object
        identity, proved from the retained handle and from the path before the
        read and again after it.  What gets verified and pinned is therefore the
        object this journal pinned, never whatever the path resolved to in
        between; a swap during the read fences instead of being adopted.

        'pin=True' records the descriptor for the lifetime of this journal
        object (open/provision).  'pin=False' compares against that record, so a
        mid-session DACL or descriptor change fences permanently rather than
        re-pinning whatever the file now looks like.
        """
        api = self._identity_api
        if self._pinned_handle is None or self._pinned_file is None:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNBOUND",
                "the broker claim ledger was never pinned, so its own DACL cannot "
                "be verified", safe_retry=False, stage="execution")
        try:
            before = (api.identity_from_handle(self._pinned_handle),
                      api.file_identity(self.claim_path))
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger object identity could not be read before its "
                "own DACL was verified", safe_retry=False, stage="execution") from exc
        if before != (self._pinned_file, self._pinned_file):
            self._lost("the broker claim ledger is not the pinned object at the moment "
                       "its own DACL is read")
        self._verify_acl(self.claim_path, "claim ledger")
        try:
            observed = api.file_security_sha256(self.claim_path)
            after = (api.identity_from_handle(self._pinned_handle),
                     api.file_identity(self.claim_path))
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger security descriptor could not be read on the "
                "pinned object", safe_retry=False, stage="execution") from exc
        if after != (self._pinned_file, self._pinned_file):
            self._lost("the broker claim ledger object changed while its own DACL was "
                       "being read; the verified bytes do not denote this ledger")
        if pin:
            self._claim_descriptor_pin = observed
            return
        if self._claim_descriptor_pin is None or observed != self._claim_descriptor_pin:
            self._fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH",
                "the broker claim ledger security descriptor differs from the descriptor "
                "this journal pinned; no further effect may be dispatched",
                safe_retry=False, stage="recovery")

    def _open_db(self, marker: Any) -> Any:
        # The connection is opened against the already pinned object; the caller
        # keeps it, because losing it would silently drop every durable claim.
        try:
            # mode=rw: SQLite may never create or replace the ledger object.
            db = sqlite3.connect(
                sqlite_local_uri(self.claim_path, mode="rw",
                                 code="HOST_BROKER_JOURNAL_UNBOUND"),
                uri=True, timeout=30.0, isolation_level=None, check_same_thread=False)
        except BaseException as exc:
            self._close_pinned_handle()
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim journal could not be opened read-write without creating it",
                safe_retry=False, stage="execution") from exc
        try:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            if str(db.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
                raise WindowsBrokerError("HOST_BROKER_JOURNAL_CORRUPT",
                                         "broker claim journal fails its integrity check",
                                         safe_retry=False, stage="execution")
            claims = tuple((item[1], (item[2] or "").upper()) for item in
                           db.execute("PRAGMA table_info(broker_effect_claims)"))
            anchor = tuple((item[1], (item[2] or "").upper()) for item in
                           db.execute("PRAGMA table_info(broker_claim_anchor)"))
            if self.provision_generation is not None:
                if claims or anchor:
                    raise WindowsBrokerError(
                        "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED",
                        "the claim ledger is not a fresh empty database",
                        safe_retry=False, stage="execution")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE broker_effect_claims("
                           "claim_sha256 TEXT PRIMARY KEY NOT NULL,admission_id TEXT NOT NULL,"
                           "op TEXT NOT NULL,step_index INTEGER NOT NULL,state TEXT NOT NULL,"
                           "resource_sha256 TEXT,"
                           "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                db.execute("CREATE TABLE broker_claim_anchor("
                           "anchor_schema TEXT NOT NULL,profile_sha256 TEXT NOT NULL,"
                           "provision_generation INTEGER NOT NULL)")
                db.execute("INSERT INTO broker_claim_anchor VALUES(?,?,?)",
                           (self.ANCHOR_SCHEMA, self.profile_sha256,
                            int(self.provision_generation)))
                db.execute("COMMIT")
            elif claims != self._COLUMNS or anchor != self._ANCHOR_COLUMNS:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_CORRUPT",
                    "broker claim journal tables differ from the pinned shape",
                    safe_retry=False, stage="execution")
            rows = db.execute("SELECT anchor_schema, profile_sha256, provision_generation"
                              " FROM broker_claim_anchor").fetchall()
            expected = (self.ANCHOR_SCHEMA, self.profile_sha256,
                        marker["provision_generation"] if marker is not None
                        else int(self.provision_generation))
            if len(rows) != 1 or tuple(rows[0]) != expected:
                self._lost("the broker claim ledger anchor belongs to another profile, "
                           "generation or provisioning")
        except BaseException:
            db.close()
            self._close_pinned_handle()
            raise
        return db

    def _marker_digest(self) -> str:
        try:
            with open(self.provision_path, "rb") as handle:
                return hashlib.sha256(handle.read()).hexdigest()
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim ledger binding could not be read",
                safe_retry=False, stage="execution") from exc

    def _close_pinned_handle(self, *, report: list | None = None) -> None:
        """Release both pins (ledger and its binding) without hiding an ambiguity.

        A failed close keeps the handle recorded: this object still owns it, and a
        retried CloseHandle on the same value could close an unrelated object the
        kernel already re-used that value for.  When called while another failure
        is unwinding, the error is recorded (report plus the close-unknown flag)
        instead of replacing the primary error.
        """
        for attribute in ("_pinned_handle", "_marker_handle"):
            handle = getattr(self, attribute)
            if handle is None:
                continue
            try:
                self._identity_api.close_pinned_handle(handle)
            except BaseException as exc:
                self._close_unknown = True
                if report is not None:
                    report.append(exc)
                continue
            setattr(self, attribute, None)

    def _recheck(self) -> None:
        # Re-bind the ledger to the pinned objects before every durable write.
        # The claim table is the only anti-replay record for an admitted step
        # whose durable intent exists but whose effect is still unverified, so
        # a replaced or recreated file must never be mistaken for that record:
        # the journal fences itself instead of continuing.
        if self._fenced:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_LEDGER_LOST",
                "the broker claim journal is fenced after its backing object changed; "
                "re-dispatch is forbidden",
                safe_retry=False, stage="recovery")
        if self._pinned_handle is None or self._pinned_file is None:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNBOUND",
                "the broker claim ledger was never pinned", safe_retry=False, stage="execution")
        try:
            self._check_state_directory()
            self._verify_claim_object(pin=False)
            by_handle = self._identity_api.identity_from_handle(self._pinned_handle)
            by_path = self._identity_api.file_identity(self.claim_path)
            marker_by_handle = self._identity_api.identity_from_handle(self._marker_handle)
            marker_by_path = self._identity_api.file_identity(self.provision_path)
            marker_descriptor = self._identity_api.file_security_sha256(self.provision_path)
            marker_sha256 = self._marker_digest()
        except BaseException as exc:
            # Every failure here is a durability measurement that no longer holds,
            # and that includes the WindowsBrokerError cases (state-directory
            # descriptor mismatch, unreadable or permissive DACL).  They fence too:
            # someone who opens the DACL, watches the refusal, then restores it must
            # not find a journal that resumed as if the interval never happened.
            self._fenced = True
            if isinstance(exc, WindowsBrokerError):
                raise
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_UNAVAILABLE",
                "the broker claim journal object identity could no longer be read",
                safe_retry=False, stage="execution") from exc
        if (by_handle != self._pinned_file or by_path != self._pinned_file
                or marker_by_handle != self._marker_identity
                or marker_by_path != self._marker_identity
                or marker_descriptor != self._marker_descriptor_pin
                or marker_sha256 != self._pinned_marker_sha256):
            self._fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_LEDGER_LOST",
                "the broker claim journal no longer resolves to the provisioned object",
                safe_retry=False, stage="recovery")

    @staticmethod
    def claim_key(admission_id: str, op: str, step_index: int, intent_record_sha256: str) -> str:
        return canonical_sha({"admission_id": admission_id, "op": op, "step_index": step_index,
                              "intent_record_sha256": intent_record_sha256})

    def claim(self, claim_sha256: str, *, admission_id: str, op: str, step_index: int) -> bool:
        """Atomically take the one dispatch claim; False means already claimed."""
        import sqlite3
        if not _SHA.fullmatch(claim_sha256 or ""):
            _fail("HOST_BROKER_JOURNAL_KEY_INVALID", "claim key must be a SHA-256 digest")
        with self._lock:
            self._recheck()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO broker_effect_claims(claim_sha256,admission_id,op,step_index,state)"
                    " VALUES(?,?,?,?,?)", (claim_sha256, admission_id, op, step_index, "CLAIMED"))
                self._db.execute("COMMIT")
            except sqlite3.IntegrityError:
                self._db.execute("ROLLBACK")
                return False
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
            self._db.execute("PRAGMA synchronous=FULL")
            return True

    def finish(self, claim_sha256: str, state: str, *,
               observed_resource_sha256: str | None = None) -> None:
        """Move one claim from CLAIMED to its single terminal state, exactly once.

        observed_resource_sha256 is the digest of the resource state this broker read
        back from its own native call, recorded here rather than in the admission store
        the restricted daemon writes.  A later restore must match that value: without
        it, a caller could rewrite the store's journal and receipt to a substituted
        resource digest while reusing the same intent key, and the broker would delete a
        resource nobody here ever observed.  A claim that is already terminal is never
        rewritten.
        """
        if state not in {"DONE", "UNKNOWN", "REFUSED"}:
            _fail("HOST_BROKER_JOURNAL_STATE_INVALID", "journal finish state is not closed")
        if observed_resource_sha256 is not None and (
                state != "DONE" or not _SHA.fullmatch(observed_resource_sha256)):
            _fail("HOST_BROKER_JOURNAL_STATE_INVALID",
                  "only a DONE claim may carry a broker-observed resource digest")
        with self._lock:
            self._recheck()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "UPDATE broker_effect_claims SET state=?,resource_sha256=?"
                    " WHERE claim_sha256=? AND state='CLAIMED'",
                    (state, observed_resource_sha256, claim_sha256))
                if cursor.rowcount != 1:
                    self._db.execute("ROLLBACK")
                    _fail("HOST_BROKER_JOURNAL_STATE_CONFLICT",
                          "this claim is absent or already terminal, so its durability"
                          " record cannot be rewritten", refused=False)
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def observed_resource(self, claim_sha256: str) -> tuple[str, str | None] | None:
        """Return (state, broker-observed resource digest) for one durable claim."""
        with self._lock:
            if self._fenced:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_LEDGER_LOST",
                    "the broker claim journal is fenced; no claim state can be trusted",
                    safe_retry=False, stage="recovery")
            row = self._db.execute(
                "SELECT state,resource_sha256 FROM broker_effect_claims WHERE claim_sha256=?",
                (claim_sha256,)).fetchone()
        if row is None:
            return None
        return str(row[0]), (None if row[1] is None else str(row[1]))

    def state_of(self, claim_sha256: str) -> str | None:
        with self._lock:
            if self._fenced:
                raise WindowsBrokerError(
                    "HOST_BROKER_JOURNAL_LEDGER_LOST",
                    "the broker claim journal is fenced; no claim state can be trusted",
                    safe_retry=False, stage="recovery")
            row = self._db.execute("SELECT state FROM broker_effect_claims WHERE claim_sha256=?",
                                   (claim_sha256,)).fetchone()
        return None if row is None else str(row[0])

    def close(self) -> None:
        """Close the ledger connection and both pins, reporting an ambiguity.

        Dropping the connection reference and swallowing the error would leave a
        ledger whose write state is unknown while this object looks finished, and a
        later open could then read a ledger whose anti-replay claims were never
        flushed.  On failure the connection and pins stay owned here, the journal
        is marked close-unknown, and a second close is refused.
        """
        if self._close_unknown:
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_CLOSE_UNKNOWN",
                "an earlier close of this broker claim journal did not complete; the ledger "
                "connection and its pins stay owned here and are never closed twice",
                safe_retry=False, stage="recovery")
        errors: list[BaseException] = []
        try:
            self._db.close()
        except BaseException as exc:
            errors.append(exc)
        self._close_pinned_handle(report=errors)
        if errors or self._close_unknown:
            self._close_unknown = True
            raise WindowsBrokerError(
                "HOST_BROKER_JOURNAL_CLOSE_UNKNOWN",
                "the broker claim journal could not be closed cleanly; the ledger connection "
                "and pins stay owned here and no retry is attempted",
                safe_retry=False, stage="recovery") from (errors[0] if errors else None)
        self._db = None



class LaunchAdmissionAuthority:
    """Marker interface for a persisted, independently verifiable birth gate.

    The three desktop operations have no host-change admission row, so the
    broker will not execute them on a client note alone.  A production launch
    authority must read back the daemon's persisted birth qualification
    receipt (path and digest pinned outside this process) and prove the same
    birth binding the wire names.  Until such an authority is wired, the
    server refuses every desktop operation fail closed.
    """

    def verify_launch_admission(self, *, admission_id: Any, phase: str, plan_sha256: str,
                                profile_sha256: str, op: str, payload: Any,
                                session: Mapping[str, Any]) -> dict[str, Any]:
        """Abstract hook implemented structurally by OperationStoreLaunchAdmissionAuthority."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

class WindowsHostBrokerServer:
    """In-service request server. One connection handler at a time is bounded.

    ``backend`` supplies the three native route families (production glue uses
    the real Firewallapi/WFP/desktop implementations; software tests inject
    typed fakes). ``identity_api`` verifies connecting clients, ``pipe_api``
    runs the accept loop. ``verified_self`` must come from the SCM self-check
    before serving; the server never self-asserts identity.
    """

    def __init__(self, profile: HostResourceProfile, *, backend: Any,
                 identity_api: Any, verified_self: Mapping[str, Any],
                 authority: Any = None, journal: Any = None,
                 launch_authority: Any = None):
        self.profile, self.identity = _profile_with_identity(profile)
        if backend is None or identity_api is None:
            _fail("HOST_BROKER_BACKEND_REQUIRED", "server requires backend and identity apis")
        self._backend = backend
        self._identity_api = identity_api
        for field in ("service_name", "service_sid", "pid", "process_start_epoch_ms",
                      "process_start_filetime_hex"):
            if field not in verified_self:
                _fail("HOST_BROKER_SELF_IDENTITY_REQUIRED",
                      "verified service identity fields are missing")
        # The ACK asserts this birth to every client, which proves it against a
        # live query, and every later effect re-checks it.  A self identity that
        # names only milliseconds would make that re-check blind to a service
        # restart whose new process reused the old PID, so it is refused.
        self_birth_hex = _require_filetime_hex(verified_self["process_start_filetime_hex"],
                                               "process_start_filetime_hex")
        if (type(verified_self["process_start_epoch_ms"]) is not int
                or verified_self["process_start_epoch_ms"]
                != (int(self_birth_hex, 16) - FILETIME_EPOCH_100NS) // 10_000):
            _fail("HOST_BROKER_SELF_IDENTITY_REQUIRED",
                  "the verified self identity's millisecond and raw FILETIME birth "
                  "forms do not describe one process start")
        self._self = dict(verified_self)
        if (str(verified_self["service_name"]).casefold() != self.identity.service_name.casefold()
                or str(verified_self["service_sid"]).casefold()
                != self.identity.service_sid.casefold()):
            _fail("HOST_BROKER_SELF_IDENTITY_MISMATCH",
                  "verified service identity differs from the pinned broker identity")
        self._lock = threading.RLock()
        # No default: authority comes from the daemon's committed store and
        # claims from a pinned broker state directory.  Leaving either unbound
        # refuses every mutation instead of trusting a self-authored record.
        self._authority = authority
        self._journal = journal
        self._launch_authority = launch_authority
        self._session_used: dict[str, set[str]] = {}
        self._session_peer: dict[str, dict[str, Any]] = {}
        # The receive side of the owner's startup fence for THIS process (see
        # _windows_service_admission).  None means this start declared no barrier
        # switch; a bound receiver refuses every mutation op until the owner
        # proved this process and asserted ADMIT, and refuses them again after the
        # owner asserts CLOSE.
        self._startup_admission: Any = None
        self._startup_admission_drain: dict[str, Any] | None = None
        self._serving = True
        # Pinning the store object is done here rather than left to the
        # caller: there is no wiring order in which an unpinned OperationStore
        # path is ever trusted.  (The claim ledger validated its provisioning
        # when it was constructed.)
        if authority is not None:
            authority.verify_store_identity()

    def stop(self) -> None:
        with self._lock:
            self._serving = False

    def bind_startup_admission(self, admission: Any) -> None:
        """Bind the in-process receive side of the startup fence; never from the wire.

        Only the shared receiver may gate this process: it holds the proofs, and no
        wire request can bind, replace or unbind it.
        """
        from . import _windows_service_admission as receiver
        if not isinstance(admission, receiver.WindowsServiceStartupAdmission):
            _fail("HOST_BROKER_SERVICE_ADMISSION_INVALID",
                  "only the shared receive-side admission object may be bound here")
        with self._lock:
            if self._startup_admission is not None:
                _fail("HOST_BROKER_SERVICE_ADMISSION_ALREADY_BOUND",
                      "this broker process already bound its startup admission")
            self._startup_admission = admission

    def startup_admission_status(self) -> dict[str, Any] | None:
        """The fence state this process can report, or None when unfenced."""
        admission = self._startup_admission
        return None if admission is None else admission.status()

    def note_startup_admission_drain(self, answer: Mapping[str, Any]) -> None:
        """Keep the drain answer this process gave at stop, for later observation.

        A refused or UNKNOWN drain is kept as it was given: it is the record that
        this service never acknowledged an empty fence, and it is never retried.
        """
        with self._lock:
            self._startup_admission_drain = dict(answer)

    def startup_admission_drain(self) -> dict[str, Any] | None:
        return getattr(self, "_startup_admission_drain", None)

    def revoke_session(self, key: Any) -> None:
        """Retire the in-memory state of one closed connection.

        Every managed host operation opens its own authenticated session, so a
        peer binding plus its request-id memo must not outlive the connection
        that created it: otherwise the service dictionary grows for the life of
        the service and a key from a dead connection is still accepted.  The
        durable exactly-once guarantee for host effects is the pinned broker
        claim ledger, a separate object that this never touches; dropping a
        session only means its wire key now fails closed with
        HOST_BROKER_SESSION_REQUIRED until a fresh HELLO re-authenticates the
        peer over the pipe.
        """
        if not isinstance(key, str) or not key:
            return
        with self._lock:
            self._session_peer.pop(key, None)
            self._session_used.pop(key, None)


    def verify_client(self, hello: dict[str, Any], pipe_peer_pid: int) -> None:
        if pipe_peer_pid != hello["client_pid"]:
            _fail("HOST_BROKER_CLIENT_PID_FORGED",
                  "claimed client PID differs from the pipe-transported client PID")
        # The wire claim and the live query meet only at 100ns precision; the
        # millisecond form stays on the frame as auxiliary data but never decides.
        self._live_client_attestation(hello["client_pid"],
                                      hello["client_creation_filetime_hex"],
                                      hello["client_image"])

    def _reverify_peer(self, peer: Mapping[str, Any]) -> None:
        """Re-prove the cached session peer before every privileged effect.

        HELLO verification is a point-in-time measurement.  The
        ControlDaemon can restart under the same name, its service
        configuration (image, argv, sid_type) or token restriction can drift,
        and a recycled PID can answer later queries with different evidence.
        Every privileged effect therefore re-runs the live SCM, process
        birth/image, launcher-content and token proofs against the peer
        first bound to this session, and re-reads the broker service's own
        SCM binding; any drift refuses before dispatch so the daemon keeps
        the admission UNKNOWN/RECOVERY_REQUIRED instead of replaying an
        effect through a stale session.

        Both sides are bound by the raw creation FILETIME rather than a
        millisecond truncation: a ControlDaemon or broker restarted within the
        same millisecond as the peer first authenticated would otherwise keep a
        cached session valid for a different process.
        """
        if (not isinstance(peer, Mapping) or type(peer.get("client_pid")) is not int
                or not isinstance(peer.get("client_image"), str)
                or not isinstance(peer.get("creation_filetime_hex"), str)
                or FILETIME_HEX.fullmatch(peer["creation_filetime_hex"]) is None):
            _fail("HOST_BROKER_CLIENT_IDENTITY_UNKNOWN",
                  "the cached session peer is incomplete")
        self._live_client_attestation(int(peer["client_pid"]),
                                      str(peer["creation_filetime_hex"]),
                                      str(peer["client_image"]))
        api = self._identity_api
        if (api.service_running_pid(self.identity.service_name) != self._self["pid"]
                or api.service_sid_type(self.identity.service_name)
                != SERVICE_SID_TYPE_UNRESTRICTED):
            _fail("HOST_BROKER_SELF_SERVICE_DRIFT",
                  "the running broker service no longer matches the verified SCM binding")
        # The SCM-reported broker PID alone does not prove the broker is still the
        # process verified at service start: a restart can recycle the PID, and a
        # stopped service can be replaced by an unrelated process.  The full
        # precision birth recorded in verified_self must still describe it.
        try:
            own = api.process_identity(self._self["pid"])
        except BrokerClientUnverified as exc:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_SELF_SERVICE_DRIFT",
                "the broker's own process identity could no longer be queried",
                safe_retry=False, stage="validation") from exc
        if (_proven_birth_hex(own, code="HOST_BROKER_SELF_SERVICE_DRIFT")
                != self._self["process_start_filetime_hex"]):
            _fail("HOST_BROKER_SELF_SERVICE_DRIFT",
                  "the SCM-reported broker PID is no longer the process whose birth "
                  "was verified at service start")
        # A service can be reconfigured and restarted into another session while
        # keeping its name and SCM-reported PID; the session is re-measured with
        # the birth, so a same-PID restart outside the services session drifts.
        _require_session_zero(own, code="HOST_BROKER_SELF_SESSION_UNPROVEN",
                              mismatch_code="HOST_BROKER_SELF_SESSION_MISMATCH",
                              what="broker")

    def _live_client_attestation(self, client_pid: int, claimed_birth_hex: str,
                                 claimed_image: str) -> None:
        policy = self.profile.windows_isolation
        assert policy is not None
        try:
            observed = self._identity_api.process_identity(client_pid)
        except BrokerClientUnverified as exc:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_CLIENT_IDENTITY_UNKNOWN",
                "client process identity could not be verified",
                safe_retry=False, stage="validation") from exc
        # PID + full FILETIME birth, not PID + millisecond: two processes created
        # inside one millisecond would otherwise be interchangeable under a
        # recycled PID, which is exactly the drift a re-check must catch.
        if (_proven_birth_hex(observed, code="HOST_BROKER_CLIENT_BIRTH_UNPROVEN")
                != claimed_birth_hex):
            _fail("HOST_BROKER_CLIENT_BIRTH_FORGED",
                  "claimed client creation FILETIME differs from the queried process time")
        if ntpath.normcase(observed["image_path"]) != ntpath.normcase(claimed_image):
            _fail("HOST_BROKER_CLIENT_IMAGE_FORGED",
                  "claimed client image differs from the queried process image")
        # The peer must be the profile's single launcher executable.  Matching
        # any launch image row would let the COMSOL server or worker binary
        # stand in for the ControlDaemon service identity, which is exactly the
        # confusion this check exists to prevent; the bytes at that path must
        # also still match the pinned content hash.
        launcher_rows = [image for image in self.profile.launch_images
                         if image.role == "launcher"]
        if len(launcher_rows) != 1:
            _fail("HOST_BROKER_CLIENT_IMAGE_UNPINNED",
                  "the profile does not pin exactly one launcher launch image")
        launcher = launcher_rows[0]
        if ntpath.normcase(observed["image_path"]) != ntpath.normcase(launcher.path):
            _fail("HOST_BROKER_CLIENT_IMAGE_NOT_LAUNCHER",
                  "pipe peer image is not the pinned launcher executable")
        if self._identity_api.file_sha256(launcher.path) != launcher.image_sha256:
            _fail("HOST_BROKER_CLIENT_IMAGE_HASH_MISMATCH",
                  "client image content differs from the pinned launcher hash")
        # The connecting process must be the live SCM-managed process of the
        # pinned main ControlDaemon service, not merely another LocalSystem
        # service or the broker itself.
        if self._identity_api.service_running_pid(policy.service_name) != client_pid:
            _fail("HOST_BROKER_CLIENT_NOT_SCM_DAEMON",
                  "pipe peer is not the live SCM-reported ControlDaemon service PID")
        # Session membership is measured for the exact PID the pipe carried.  SCM
        # reports which PID its service is running, never which session that
        # process is in, so "it is a service" is not a Session-0 proof.
        _require_session_zero(
            observed, code="HOST_BROKER_CLIENT_SESSION_UNPROVEN",
            mismatch_code="HOST_BROKER_CLIENT_SESSION_MISMATCH", what="client")
        if self._identity_api.service_sid_type(policy.service_name) != SERVICE_SID_TYPE_RESTRICTED:
            _fail("HOST_BROKER_CLIENT_SID_REJECTED",
                  "main ControlDaemon service sid_type is not the pinned RESTRICTED (3)")
        # The live SCM command line of the main service must be exactly the
        # launcher argv the profile pinned: the executable alone would accept
        # the same image started with another module, config or privilege path.
        daemon_argv = split_service_command_line(str(
            self._identity_api.service_config(policy.service_name).get(
                "service_command_line", "")))
        from . import _windows_host_bootstrap as bootstrap
        if (not daemon_argv
                or ntpath.normcase(daemon_argv[0]) != ntpath.normcase(launcher.path)
                or bootstrap.digest(bootstrap.canonical(list(daemon_argv)))
                != launcher.argv_sha256):
            _fail("HOST_BROKER_CLIENT_COMMAND_LINE_UNBOUND",
                  "live ControlDaemon SCM command line differs from the pinned launcher argv")
        # A LocalSystem service process has TokenUser S-1-5-18.  The service
        # identity is proven by the pinned per-service SID appearing in
        # TokenGroups; TokenUser is never treated as the service SID, and an
        # unrelated LocalSystem service without that group is refused.
        if observed["token_user_sid"].casefold() != LOCAL_SYSTEM_SID.casefold():
            _fail("HOST_BROKER_CLIENT_TOKEN_USER_NOT_LOCALSYSTEM",
                  "client TokenUser is not LocalSystem (S-1-5-18)")
        groups = {str(sid).casefold() for sid in observed.get("token_group_sids", ())}
        if policy.service_sid.casefold() not in groups:
            _fail("HOST_BROKER_CLIENT_SID_REJECTED",
                  "pinned ControlDaemon service SID is not present in the client TokenGroups")
        _require_usable_group_sid(observed, policy.service_sid,
                                  attrs_code="HOST_BROKER_CLIENT_SID_GROUP_ATTRS_UNREADABLE",
                                  unusable_code="HOST_BROKER_CLIENT_SID_GROUP_NOT_ENABLED",
                                  who="client")
        # The SCM configuration says what the service is supposed to be; the
        # token says what the running process actually is.  A sid_type=1 token
        # also carries the service SID in TokenGroups, and a service changed to
        # RESTRICTED keeps its old token until it restarts.  SERVICE_SID_INFO
        # places the service SID plus the write well-known SID in the token's
        # restricted-SID list, so that list is the runtime restriction proof.
        restricted = {str(sid).casefold() for sid in observed.get("token_restricted_sids", ())}
        if str(policy.service_sid_type).upper() == "RESTRICTED":
            # An unreadable restriction list is not an unconstrained token: the
            # measurement has to have actually seen the structure before any
            # SID in it can count as proof.
            if "token_restricted_sids" not in observed:
                _fail("HOST_BROKER_CLIENT_RESTRICTED_SID_UNREADABLE",
                      "the client TOKEN_RESTRICTED_SIDS query did not return a readable "
                      "structure, so its RESTRICTED (3) restriction cannot be proven")
            if policy.service_sid.casefold() not in restricted:
                _fail("HOST_BROKER_CLIENT_RESTRICTED_SID_MISSING",
                      "client TOKEN_RESTRICTED_SIDS lacks the pinned service SID, so the "
                      "running token is not a RESTRICTED (3) service token")
            if SERVICE_SID_WRITE_WELL_KNOWN.casefold() not in restricted:
                _fail("HOST_BROKER_CLIENT_RESTRICTED_SID_MISSING",
                      "client TOKEN_RESTRICTED_SIDS lacks the SERVICE_SID_INFO write "
                      "well-known SID")
        elif restricted:
            _fail("HOST_BROKER_CLIENT_RESTRICTED_SID_UNEXPECTED",
                  "client token carries restricted SIDs although the profile pins no "
                  "RESTRICTED service")

    def handle_frames(self, frames: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        with self._lock:
            used = self._session_used.setdefault(key, set())
            if key not in self._session_peer:
                return [_response(str(frame.get("request_id") if isinstance(frame, dict) else "-"),
                                  "REFUSED", code="HOST_BROKER_SESSION_REQUIRED",
                                  effect_attempted=False, result=None) for frame in frames]
        return [self._guarded_request(message, key, used) for message in frames]

    def _guarded_request(self, message: dict[str, Any], key: str,
                         used: set[str]) -> dict[str, Any]:
        """Dispatch one frame with the startup fence's effect slot taken around it.

        The slot is what makes an in-service drain provable: this pipe loop
        dispatches one request at a time, so at most one slot is ever open, and the
        watcher that saw the owner's CLOSE waits for that dispatch to return
        instead of the service having to stop first.  The op read here is still
        untrusted: it only decides whether a slot is taken.  _handle_request
        re-validates the request and asks the fence again on the validated op, so
        no mutation can slip past the gate by naming something else here.
        """
        gate = self._startup_admission
        if gate is None:
            return self._handle_request(message, key, used)
        candidate = message.get("op") if isinstance(message, dict) else None
        if candidate not in MUTATION_OPS:
            return self._handle_request(message, key, used)
        from . import _windows_service_admission as receiver
        request_id = str(message.get("request_id") or "-") if isinstance(message, dict) else "-"
        try:
            slot = gate.open_effect(str(candidate))
        except BaseException:
            # A fence that will not open is answered by what the fence itself is:
            # a shut fence is a refusal, a fence whose own answer is ambiguous is
            # UNKNOWN.  Both say effect_attempted=false and neither is replayable.
            return self._startup_fence_refusal(gate, request_id)
        try:
            return self._handle_request(message, key, used)
        finally:
            gate.close_effect(slot)

    def _startup_fence_refusal(self, gate: Any, request_id: str) -> dict[str, Any]:
        """One answer shape for a startup fence that will not admit this request.

        The distinction matters for recovery: REFUSED means the fence is simply shut
        and the request was never attempted, while UNKNOWN means the handoff itself
        is in doubt, so the caller must treat the operation as RECOVERY_REQUIRED.
        A refused identity or IPC boundary is never dressed up as a retryable
        ordinary failure -- and neither answer is replayed by this service.
        """
        from . import _windows_service_admission as receiver
        try:
            state = str(gate.status()["state"])
        except BaseException:
            state = receiver.STATE_UNKNOWN
        unknown = state == receiver.STATE_UNKNOWN
        return _response(request_id, "UNKNOWN" if unknown else "REFUSED",
                         code=("HOST_BROKER_SERVICE_ADMISSION_UNKNOWN" if unknown
                               else "HOST_BROKER_SERVICE_ADMISSION_CLOSED"),
                         effect_attempted=False, result=None)

    def _handle_request(self, message: dict[str, Any], key: str,
                        used: set[str]) -> dict[str, Any]:
        claim_key: str | None = None
        try:
            try:
                request = _validate_request(message)
            except WindowsBrokerError as exc:
                return _response(str(message.get("request_id") or "-"), "REFUSED",
                                 code=exc.code, result=None, effect_attempted=False)
            request_id = request["request_id"]
            if request_id in used:
                return _response(request_id, "REFUSED", code="HOST_BROKER_REQUEST_REPLAYED",
                                 effect_attempted=False, result=None)
            used.add(request_id)
            expected = request_token(key=key, request_id=request_id, op=request["op"],
                                     phase=request["phase"], plan_sha256=request["plan_sha256"],
                                     profile_sha256=request["profile_sha256"],
                                     admission_id=request["admission_id"],
                                     request_sha256=request["request_sha256"])
            if request["token"] != expected:
                return _response(request_id, "REFUSED", code="HOST_BROKER_TOKEN_MISMATCH",
                                 effect_attempted=False, result=None)
            if request["profile_sha256"] != self.profile.sha256:
                return _response(request_id, "REFUSED", code="HOST_BROKER_PROFILE_MISMATCH",
                                 effect_attempted=False, result=None)
            with self._lock:
                if not self._serving:
                    return _response(request_id, "REFUSED", code="HOST_BROKER_STOPPING",
                                     effect_attempted=False, result=None)
                peer = self._session_peer.get(key)
            if peer is None:
                return _response(request_id, "REFUSED", code="HOST_BROKER_SESSION_REQUIRED",
                                 effect_attempted=False, result=None)
            # Both dispatch classes re-prove the pipe-authenticated peer live: a
            # HELLO verified once must not age into a blank check inside a long
            # session.  Reads are included because an observe response seeds the
            # daemon's later admission, restore and dependency decisions, so a peer
            # that drifted after HELLO must not be able to feed them either.
            try:
                self._reverify_peer(peer)
            except WindowsBrokerError as exc:
                return _response(request_id, "REFUSED", code=exc.code,
                                 effect_attempted=False, result=None)
            except (BrokerClientUnverified, TypeError, ValueError, KeyError):
                return _response(request_id, "REFUSED",
                                 code="HOST_BROKER_CLIENT_IDENTITY_UNKNOWN",
                                 effect_attempted=False, result=None)
            op = request["op"]
            if op in READ_OPS:
                # Read preflights carry the fixed OBSERVE binding and are
                # bounded independently against the profile; they never
                # touch the durable effect journal.
                if request["phase"] != "OBSERVE" or request["admission_id"] is not None \
                        or request["plan_sha256"] != self.profile.sha256:
                    return _response(request_id, "REFUSED", code="HOST_BROKER_BINDING_INVALID",
                                     effect_attempted=False, result=None)
                try:
                    _validate_read_payload(self.profile, op, request["payload"])
                except ExecutionContractError as exc:
                    return _response(request_id, "REFUSED", code=getattr(exc, "code",
                                                                         "HOST_BROKER_REFUSED"),
                                     effect_attempted=False, result=None)
                except (TypeError, ValueError, KeyError):
                    return _response(request_id, "REFUSED", code="HOST_BROKER_PAYLOAD_INVALID",
                                     effect_attempted=False, result=None)
                try:
                    result = self._backend_call(request, peer)
                except (ExecutionContractError, TypeError, ValueError, KeyError) as exc:
                    # The read backend was already invoked: an escape from inside
                    # cannot be relabeled "refused before any effect" or assumed
                    # retryable, so it answers UNKNOWN. A read has no durable
                    # host effect, so there is nothing to journal and
                    # effect_attempted stays honestly False.
                    return _response(request_id, "UNKNOWN",
                                     code=getattr(exc, "code", None)
                                     or "HOST_BROKER_READ_UNKNOWN",
                                     result=None, effect_attempted=False)
                return _response(request_id, "OK", code=None, result=result,
                                 effect_attempted=False)
            # Everything below is a mutation op.  The startup fence is asked
            # before the durable claim is taken and before any native call: a
            # service that was started for a barrier it has not proven-and-admitted
            # (or that the owner has since closed) refuses here, effect_attempted
            # stays False, and nothing on this path retries.
            gate = self._startup_admission
            if gate is not None and op in MUTATION_OPS and not gate.effects_allowed():
                return self._startup_fence_refusal(gate, request_id)
            if request["admission_id"] is None:
                return _response(request_id, "REFUSED", code="HOST_BROKER_BINDING_REQUIRED",
                                 effect_attempted=False, result=None)
            if request["phase"] not in _MUTATION_PHASES:
                return _response(request_id, "REFUSED", code="HOST_BROKER_BINDING_INVALID",
                                 effect_attempted=False, result=None)
            if op in _LAUNCH_OPS and request["phase"] != "LAUNCH":
                return _response(request_id, "REFUSED", code="HOST_BROKER_BINDING_INVALID",
                                 effect_attempted=False, result=None)
            if op in _HOST_CHANGE_OPS and request["phase"] not in {"APPLY", "RESTORE"}:
                return _response(request_id, "REFUSED", code="HOST_BROKER_BINDING_INVALID",
                                 effect_attempted=False, result=None)
            if op.startswith("wfp.") and not wfp_action_profile_bound(
                    self.profile, request["payload"].get("action") if isinstance(
                        request["payload"], dict) else None):
                return _response(request_id, "REFUSED", code="HOST_BROKER_ACTION_UNBOUND",
                                 effect_attempted=False, result=None)
            try:
                effect_resource_sha(op, request["payload"])
            except WindowsBrokerError as exc:
                return _response(request_id, "REFUSED", code=exc.code,
                                 effect_attempted=False, result=None)
            # The wire's plan/admission claims are only lookups.  Authority is
            # the daemon's committed OperationStore admission plus its durable
            # journal, read back here; the broker's own claim table then makes
            # the dispatch exactly-once across processes and restarts.
            if op in _LAUNCH_OPS:
                # A birth binding equal to the profile digest names no
                # operation/admission and repeats for every child of the
                # profile, so it can never authorize a desktop effect.
                try:
                    if isinstance(request["payload"], Mapping) \
                            and "birth_binding_sha256" in request["payload"]:
                        validate_launch_birth_admission(
                            request["payload"]["birth_binding_sha256"],
                            profile_sha256=self.profile.sha256)
                except WindowsBrokerError as exc:
                    return _response(request_id, "REFUSED", code=exc.code,
                                     effect_attempted=False, result=None)
                if self._launch_authority is None:
                    return _response(request_id, "REFUSED",
                                     code="HOST_BROKER_LAUNCH_AUTHORITY_UNBOUND",
                                     effect_attempted=False, result=None)
                try:
                    step = self._launch_authority.verify_launch_admission(
                        admission_id=request["admission_id"], phase=request["phase"],
                        plan_sha256=request["plan_sha256"],
                        profile_sha256=request["profile_sha256"], op=op,
                        payload=request["payload"], session=peer)
                except WindowsBrokerError as exc:
                    return _response(request_id, "REFUSED", code=exc.code,
                                     effect_attempted=False, result=None)
                except (TypeError, ValueError, KeyError, NotImplementedError):
                    return _response(request_id, "REFUSED",
                                     code="HOST_BROKER_LAUNCH_AUTHORITY_UNVERIFIED",
                                     effect_attempted=False, result=None)
            else:
                if self._authority is None:
                    return _response(request_id, "REFUSED",
                                     code="HOST_BROKER_AUTHORITY_UNBOUND",
                                     effect_attempted=False, result=None)
                try:
                    step = self._authority.verify_admission(
                        admission_id=request["admission_id"], phase=request["phase"],
                        plan_sha256=request["plan_sha256"],
                        profile_sha256=request["profile_sha256"], op=op,
                        payload=request["payload"], session=peer)
                except WindowsBrokerError as exc:
                    return _response(request_id, "REFUSED", code=exc.code,
                                     effect_attempted=False, result=None)
                except (TypeError, ValueError, KeyError):
                    return _response(request_id, "REFUSED",
                                     code="HOST_BROKER_ADMISSION_UNRECORDED",
                                     effect_attempted=False, result=None)
            if self._journal is None:
                return _response(request_id, "REFUSED", code="HOST_BROKER_JOURNAL_UNBOUND",
                                 effect_attempted=False, result=None)
            if step["phase"] == "RESTORE":
                refusal = self._restore_effect_refusal(step)
                if refusal is not None:
                    return _response(request_id, "REFUSED", code=refusal,
                                     effect_attempted=False, result=None)
            claim_key = self._journal.claim_key(
                str(request["admission_id"]), op, int(step["step_index"]),
                str(step["intent_record_sha256"]))
            try:
                with self._lock:
                    claimed = self._journal.claim(
                        claim_key, admission_id=str(request["admission_id"]), op=op,
                        step_index=int(step["step_index"]))
            except WindowsBrokerError as exc:
                # The anti-replay ledger is unavailable, unprovisioned, or fenced:
                # no effect has been attempted for this request and none may be.
                return _response(request_id, "REFUSED", code=exc.code,
                                 effect_attempted=False, result=None)
            if not claimed:
                return _response(request_id, "REFUSED",
                                 code="HOST_BROKER_ADMISSION_ALREADY_DISPATCHED",
                                 effect_attempted=False, result=None)
            try:
                result = self._backend_call(
                    request, peer,
                    launch_proof=step if op in _LAUNCH_OPS else None)
            except BrokerEffectUnknown as exc:
                # The claim is kept: a crashed or ambiguous dispatch can never
                # be re-dispatched for this admitted step, in this process or
                # after a broker restart.
                self._journal.finish(claim_key, "UNKNOWN")
                return _response(request_id, "UNKNOWN", code=exc.code,
                                 result={"cause_code": exc.cause_code},
                                 effect_attempted=True)
            except ExecutionContractError as exc:
                # _backend_call has already begun, so a typed contract escape
                # from inside it cannot be distinguished from one raised after
                # the native effect ran (desktop.create, for example, builds
                # its own proof record from session keys after creating the
                # desktop).  Journal UNKNOWN and answer UNKNOWN: the step can
                # never be re-dispatched, and REFUSED must not be believed as
                # proof of "no effect" past the invocation boundary.  Definite
                # pre-effect refusals belong to the separate validation blocks
                # above the claim, which stay REFUSED.
                self._journal.finish(claim_key, "UNKNOWN")
                return _response(request_id, "UNKNOWN",
                                 code=getattr(exc, "code", None)
                                 or "HOST_BROKER_EFFECT_UNKNOWN",
                                 result=None, effect_attempted=True)
            except (TypeError, ValueError, KeyError):
                self._journal.finish(claim_key, "UNKNOWN")
                return _response(request_id, "UNKNOWN", code="HOST_BROKER_EFFECT_UNKNOWN",
                                 result=None, effect_attempted=True)
            observed = self._observed_effect_digest(op, result)
            if observed is None and op in _OBSERVED_EFFECT_OPS:
                # The effect ran, but this broker cannot name what it saw.  The claim
                # stays UNKNOWN so neither this step nor any restore of it can be
                # treated as proven.
                self._journal.finish(claim_key, "UNKNOWN")
                return _response(request_id, "UNKNOWN",
                                 code="HOST_BROKER_EFFECT_READBACK_UNBOUND",
                                 result=None, effect_attempted=True)
            self._journal.finish(claim_key, "DONE", observed_resource_sha256=observed)
            return _response(request_id, "OK", code=None, result=result, effect_attempted=True)
        except BaseException:
            # An unexpected internal failure after the request entered dispatch
            # is indeterminate: journal UNKNOWN so the same admission+operation
            # can never be replayed, and answer UNKNOWN, never a bare raise
            # through the transport.
            if claim_key is not None and self._journal is not None:
                try:
                    self._journal.finish(claim_key, "UNKNOWN")
                except BaseException:
                    pass
            return _response(str(message.get("request_id") if isinstance(message, dict) else "-"),
                             "UNKNOWN", code="HOST_BROKER_INTERNAL_UNKNOWN", result=None,
                             effect_attempted=True)

    def _observed_effect_digest(self, op: str, result: Any) -> str | None:
        """Digest the resource state this broker read back from its own native call.

        The admission store's read-back event is written by the restricted daemon, so it
        is not evidence of what the broker saw.  These digests are computed here, from
        the value the broker's own WFP/loopback call returned, using the same canonical
        form the host owner digests resource rows with.
        """
        if op == "loopback.write":
            value = result.get("post_config_sha256") if isinstance(result, Mapping) else None
            return value if _is_sha(value) else None
        if op.startswith("wfp.create_") or op.startswith("wfp.delete_"):
            if isinstance(result, Mapping):
                return _store_digest(dict(result))
            if isinstance(result, (list, tuple)):
                return _store_digest([dict(item) if isinstance(item, Mapping) else item
                                      for item in result])
        return None

    def _restore_effect_refusal(self, step: Mapping[str, Any]) -> str | None:
        """Require this broker's own durable ledger to attest the original apply.

        The admission store records what the restricted daemon committed.  Only the
        broker's claim ledger, in a directory the daemon cannot write, records that
        this broker itself dispatched and settled each original apply step.  A restore
        of an apply this broker never performed is refused, as is any restore whose
        original claim is UNKNOWN, REFUSED or simply absent.
        """
        source = step.get("restore_source")
        if not isinstance(source, Mapping) or not isinstance(source.get("apply_steps"), list):
            return "HOST_BROKER_RESTORE_SOURCE_UNBOUND"
        for item in source["apply_steps"]:
            if not isinstance(item, Mapping):
                return "HOST_BROKER_RESTORE_SOURCE_UNBOUND"
            try:
                key = self._journal.claim_key(
                    str(source["admission_id"]), str(item["op"]), int(item["step_index"]),
                    str(item["intent_record_sha256"]))
                claim = self._journal.observed_resource(key)
            except WindowsBrokerError as exc:
                return exc.code
            except (TypeError, ValueError, KeyError):
                return "HOST_BROKER_RESTORE_SOURCE_UNBOUND"
            if claim is None or claim[0] != "DONE":
                return "HOST_BROKER_RESTORE_EFFECT_UNATTESTED"
            # The claim's state alone is not enough: a DONE claim under the same intent
            # key proves the broker dispatched this step, not what it saw.  The resource
            # digest the admission store now names must be the one the broker itself
            # recorded from its own native read-back.
            if (claim[1] is None or item.get("resource_sha256") is None
                    or claim[1] != str(item["resource_sha256"])):
                return "HOST_BROKER_RESTORE_EFFECT_UNATTESTED"
        return None

    def _backend_call(self, request: dict[str, Any], session: Mapping[str, Any], *,
                      launch_proof: Mapping[str, Any] | None = None) -> Any:
        op, payload = request["op"], request["payload"]
        if op == "loopback.read":
            if payload != {}:
                raise ValueError("loopback.read takes no payload fields")
            return self._backend.loopback_read()
        if op == "loopback.write":
            if set(payload) != {"entries", "expected_post_sha256"}:
                raise ValueError("loopback.write fields are not closed")
            from ._windows_loopback_exemption import validate_entries
            validate_entries(payload["entries"])
            _require_sha(payload["expected_post_sha256"], "expected_post_sha256")
            return self._backend.loopback_write(payload["entries"],
                                                payload["expected_post_sha256"])
        if op == "desktop.create":
            _require_sha(payload.get("birth_binding_sha256"), "birth_binding_sha256")
            return self._backend.desktop_create(payload["birth_binding_sha256"], session,
                                                launch_proof=launch_proof)
        if op == "desktop.launch_create":
            return self._backend.desktop_launch_create(payload, session,
                                                       launch_proof=launch_proof)
        if op == "desktop.settle":
            return self._backend.desktop_settle(str(payload["desktop_id"]),
                                                bool(payload["child_exit_attested"]), session,
                                                launch_proof=launch_proof)
        if op.startswith("wfp."):
            method = op[4:]
            if method in {"create_filter", "delete_filter"}:
                if set(payload) != {"profile_sha256", "action", "rest"}:
                    raise ValueError("wfp filter fields are not closed")
                _require_sha(payload["profile_sha256"], "profile_sha256")
                if payload["profile_sha256"] != self.profile.sha256:
                    raise KeyError("wfp filter profile differs from the broker profile")
                # create_filter only takes the dependency binding (the filter is
                # being born, so there is no prior resource row to pin);
                # delete_filter additionally pins the resource row being removed.
                required = ({"expected_dependency_sha256"} if method == "create_filter"
                            else {"expected_resource_sha256", "expected_dependency_sha256"})
                if not isinstance(payload["rest"], Mapping) \
                        or set(payload["rest"]) != required:
                    raise ValueError("wfp filter dependency bindings are not closed")
                for field in sorted(required):
                    _require_sha(payload["rest"][field], field)
                return getattr(self._backend, method)(self.profile, **payload)
            if method == "preflight_security_descriptors":
                if set(payload) != {"actions"} or not isinstance(payload["actions"], list):
                    raise ValueError("wfp preflight fields are not closed")
                return self._backend.preflight_security_descriptors(payload["actions"])
            if method == "create_sublayer":
                if set(payload) != {"action", "expected_provider_sha256"}:
                    raise ValueError("wfp sublayer creation fields are not closed")
                _require_sha(payload["expected_provider_sha256"], "expected_provider_sha256")
                return self._backend.create_sublayer(payload)
            if method in {"delete_provider", "delete_sublayer"}:
                if set(payload) != {"action", "expected_resource_sha256"}:
                    raise ValueError("wfp mutation fields are not closed")
                _require_sha(payload["expected_resource_sha256"], "expected_resource_sha256")
                return getattr(self._backend, method)(payload)
            if method in {"create_provider", "read_provider", "read_sublayer", "read_filter",
                          "observe_snapshot"}:
                return getattr(self._backend, method)(payload)
            raise ValueError("wfp operation is outside the closed surface")
        raise ValueError("operation is outside the closed broker surface")


def connect_client_session(server: WindowsHostBrokerServer, hello_frame: dict[str, Any],
                           peer_pid: int) -> str:
    """Validate a HELLO frame against the pipe peer and return (ack_bytes, key).

    The verified peer identity is registered for the session key so every
    later mutation is checked against the pipe-authenticated client binding
    stored in the durable admission ledger, not against wire claims.
    """
    hello = _validate_hello(hello_frame)
    server.verify_client(hello, peer_pid)
    server_nonce = new_nonce()
    with server._lock:
        server._session_peer[session_key(hello["client_nonce"], server_nonce)] = {
            "client_pid": hello["client_pid"],
            "client_image": hello["client_image"],
            # Every later privileged effect re-proves this exact birth; the
            # millisecond value is kept only as auxiliary context.
            "creation_filetime_hex": hello["client_creation_filetime_hex"],
            "creation_epoch_ms": hello["client_creation_epoch_ms"],
        }
    ack = {"schema": WIRE_SCHEMA, "type": "ACK", "server_nonce": server_nonce,
           "service_name": server._self["service_name"],
           "service_sid": server._self["service_sid"],
           "pid": server._self["pid"],
           "process_start_epoch_ms": server._self["process_start_epoch_ms"],
           "process_start_filetime_hex": server._self["process_start_filetime_hex"]}
    return encode_frame(ack), session_key(hello["client_nonce"], server_nonce)


# ---------------------------------------------------------------------------
# Production native glue
# ---------------------------------------------------------------------------

class BrokerClientUnverified(Exception):
    """Native client-identity query failed; the server must refuse the peer."""


# ---------------------------------------------------------------------------
# Pre-birth admission barrier: the service-side consumer
# ---------------------------------------------------------------------------

# The fence owner (_windows_bootstrap_service_quiescence plus the pinned
# bootstrap backend) creates four named manual-reset events per installed
# service before StartServiceW and opens admission only after it bound the
# birth-proven service process into its own fence Job.  This side consumes that
# barrier.  The protocol literal, the role list, both right masks and the gate
# object names are taken from the owner module when the barrier is built, never
# restated here: a broker holding a different protocol version, a different
# right split, or gate names its own derivation did not produce refuses to pin
# instead of honouring a barrier nobody agreed on.
ADMISSION_WAIT_OBJECT_0 = 0
ADMISSION_WAIT_TIMEOUT = 258
ADMISSION_WAIT_FAILED = 0xFFFFFFFF
ADMISSION_ERROR_ACCESS_DENIED = 5
# The two EVENT rights as the object manager spells them; the owner pins one of
# them per gate object for the service SID and the other for built-in admins.
ADMISSION_RIGHT_SYNCHRONIZE = 0x00100000
ADMISSION_RIGHT_EVENT_MODIFY_STATE = 0x00000002
# Every wait is bounded and a timeout is a refusal, never a default: the
# barrier stays closed until the owner opens it.
ADMISSION_BIRTH_WAIT_MS = 10_000
ADMISSION_DRAIN_LIMIT_S = 20.0
ADMISSION_DRAIN_POLL_S = 0.1


class BrokerBirthAdmissionBarrier:
    """Honour the fence owner's admission barrier around every broker birth.

    Scope is deliberately narrow and never claims more than it can show:

    * The barrier is closed by default.  This class cannot open admission: the
      pinned DACL gives this process SYNCHRONIZE on ADMIT/CLOSE and
      EVENT_MODIFY_STATE on REPORT/DRAINED, so waiting and asserting is all the
      service SID can do.  A birth needs the owner's ADMIT signal.
    * pin() proves the object it opened is the pinned barrier by capability:
      the service-half open must succeed and the host-half open must be refused
      with ERROR_ACCESS_DENIED.  An impostor object with a permissive DACL fails
      that probe and no birth may then run.
    * begin_birth() waits for ADMIT, re-checks CLOSE before returning, and
      counts the in-flight birth.  freeze_and_drain() refuses new births, waits
      for the count to reach zero, then asserts DRAINED exactly once.
    * None of this is kernel proof of child containment: it is the cooperative
      half of the protocol.  What closes the non-cooperative case is the owner's
      fence Job read (live process ids plus bounded parent-pid ancestry) at stop
      time, and the owner refuses any Job that carries the active-process or
      breakaway limits, so a service that never acknowledges DRAINED ends in a
      refused stop and durable recovery - never in a kernel-terminated process.
      Every native rule involved is documentation-derived and NOT_RUN on a real
      host.
    """

    def __init__(self, api: Any, *, integration: Mapping[str, Any],
                 gate_names: Mapping[str, str], owner: Any = None) -> None:
        """Bind exactly the owner's pinned integration record; never wire data."""
        if owner is None:
            from . import _windows_bootstrap_service_quiescence as owner
        keys = getattr(owner, "ADMISSION_INTEGRATION_KEYS", None)
        roles = getattr(owner, "GATE_ROLES", None)
        service_masks = dict(getattr(owner, "GATE_SERVICE_MASKS", {}))
        host_masks = dict(getattr(owner, "GATE_HOST_MASKS", {}))
        reason = None
        if (not isinstance(integration, Mapping) or keys is None
                or set(integration) != set(keys)):
            reason = "the integration record must carry exactly the owner's pinned fields"
        elif integration["protocol"] != getattr(owner, "ADMISSION_PROTOCOL", None):
            reason = ("the record names protocol " + repr(integration["protocol"])
                      + " while the shipped fence owner speaks "
                      + repr(getattr(owner, "ADMISSION_PROTOCOL", None)))
        elif not isinstance(gate_names, Mapping) or list(gate_names) != list(roles):
            reason = "one gate object name per pinned role, in order"
        elif any(role not in service_masks or role not in host_masks or
                   {service_masks[role], host_masks[role]}
                   != {ADMISSION_RIGHT_SYNCHRONIZE,
                       ADMISSION_RIGHT_EVENT_MODIFY_STATE}
                   for role in roles):
            reason = ("each gate object must grant exactly one of SYNCHRONIZE and "
                      "EVENT_MODIFY_STATE to each side")
        elif (not _SHA.fullmatch(str(integration["plan_sha256"]))
                or gate_names != owner.gate_names(str(integration["plan_sha256"]),
                                                  str(integration["service_name"]))):
            reason = ("the gate object names are not the ones the owner derives from "
                      "this plan digest and service name")
        if reason is not None:
            _fail("HOST_BROKER_ADMISSION_INTEGRATION_INVALID",
                  "the admission barrier is unusable: " + reason)
        self.api = api
        self.owner = owner
        self.integration = dict(integration)
        self.service_name = str(integration["service_name"])
        self.plan_sha256 = str(integration["plan_sha256"])
        self.protocol = str(integration["protocol"])
        self.barrier_flag = str(integration["barrier_flag"])
        self.roles = tuple(roles)
        self.names = {role: str(gate_names[role]) for role in roles}
        self._service_masks = service_masks
        self._host_masks = host_masks
        self.handles: dict[str, Any] = {}
        self.pinned = False
        self.pinning: str | None = None
        self.reported = False
        self.frozen = False
        self.drained_acknowledged = False
        self._tickets: set[int] = set()
        self._next_ticket = 0
        self._lock = threading.RLock()
        self._fence: BaseException | None = None
        # One-shot fence for the DRAINED assert.  The CLOSE watcher inside the
        # service and the service's own stop path can both reach freeze_and_drain
        # at the same instant; without this, SetEvent(DRAINED) could be attempted
        # twice, or attempted again after an attempt whose kernel fate is unknown.
        # None -> not attempted, IN_PROGRESS -> one attempt is live, ONCE / UNKNOWN
        # -> the single attempt is finished and is never repeated.
        self._drain_ack_state: str | None = None
        self._drain_ack_cause: str | None = None
        self._drain_ack_condition = threading.Condition(self._lock)

    def _refuse(self, code: str, message: str) -> None:
        """Refuse and latch: an untrustworthy barrier is never retried."""
        error = WindowsBrokerRefusedError(code, message, safe_retry=False,
                                          stage="pre_dispatch")
        self._fence = self._fence or error
        raise error

    @classmethod
    def for_installed_service(cls, api: Any, integration: Mapping[str, Any], *,
                              identity_api: Any = None) -> "BrokerBirthAdmissionBarrier":
        """Build the consumer for one installed service, re-proving its binPath.

        The owner checks the live SCM launch command before it starts the
        service; this side checks it again, because the declared barrier flag is
        what selects the barrier-aware code path in the pinned binary.  A service
        whose live binPath lacks that flag, or that carries the auto-start
        bootstrap-request flag - which births children before any fence could
        bind - has no admitted birth path, so building the consumer fails closed.
        """
        from . import _windows_bootstrap_service_quiescence as owner
        if not isinstance(integration, Mapping):
            _fail("HOST_BROKER_ADMISSION_INTEGRATION_INVALID",
                  "the admission integration must be the pinned mapping")
        flag = str(integration.get("barrier_flag") or "")
        if not re.fullmatch(getattr(owner, "BARRIER_FLAG_PATTERN", r"(?!)"), flag):
            _fail("HOST_BROKER_ADMISSION_INTEGRATION_INVALID",
                  "the declared barrier flag is not a pinned binPath switch")
        source = identity_api if identity_api is not None else api
        live = str(source.service_config(str(integration["service_name"]))
                    .get("service_command_line", ""))
        delimited = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(flag) + r"(?![A-Za-z0-9_-])")
        if not delimited.search(live):
            _fail("HOST_BROKER_ADMISSION_BARRIER_FLAG_MISSING",
                  "the live SCM launch command of " + str(integration["service_name"])
                  + " does not carry the declared barrier flag, so nothing in the "
                  + "installed start selects the barrier-aware code path")
        forbidden = getattr(owner, "BARRIER_FORBIDDEN_AUTOSTART_FLAG", "")
        if forbidden and forbidden in live:
            _fail("HOST_BROKER_ADMISSION_AUTOSTART_FLAG_PRESENT",
                  "the live launch command carries the auto-start bootstrap-request "
                  "flag, which would birth children before any fence could bind")
        names = owner.gate_names(str(integration["plan_sha256"]),
                                 str(integration["service_name"]))
        return cls(api, integration=integration, gate_names=names, owner=owner)

    def _close_opened(self, opened: Mapping[str, Any]) -> None:
        for handle in opened.values():
            try:
                self.api.close_handle(handle)
            except BaseException:
                pass

    def pin(self) -> None:
        """Open each gate object and prove the pinned right split by capability."""
        if self.pinned:
            _fail("HOST_BROKER_ADMISSION_ALREADY_PINNED",
                  "the admission barrier is pinned already; one pin per process")
        if self._fence is not None:
            raise self._fence
        opened: dict[str, Any] = {}
        for role in self.roles:
            service_waits = self._service_masks[role] == ADMISSION_RIGHT_SYNCHRONIZE
            service_mask = self.api.SYNCHRONIZE if service_waits else self.api.EVENT_MODIFY_STATE
            host_mask = self.api.EVENT_MODIFY_STATE if service_waits else self.api.SYNCHRONIZE
            handle = self.api.open_event(self.names[role], service_mask)
            if not handle:
                self._close_opened(opened)
                self._refuse("HOST_BROKER_ADMISSION_GATE_UNAVAILABLE",
                             "the owner's admission gate " + role + " could not be opened by "
                             "this service SID, so no birth may run behind a barrier "
                             "this process cannot see")
            probe = self.api.open_event(self.names[role], host_mask)
            if probe:
                # A gate this service could also set or reset is not the owner's
                # barrier: the pinned DACL splits the two halves exactly.
                self.api.close_handle(probe)
                self._close_opened(opened)
                self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPINNED",
                             "the admission gate " + role + " also grants the host-side right, "
                             "so its DACL is not the pinned barrier split")
            if self.api.last_error() != ADMISSION_ERROR_ACCESS_DENIED:
                self._close_opened(opened)
                self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPROVEN",
                             "refusing the host right on admission gate " + role + " did not "
                             "answer with the pinned ERROR_ACCESS_DENIED")
            opened[role] = handle
        self.handles = opened
        self.pinned = True
        self.pinning = "PINNED_NAME_OPEN"

    def adopt_handed_handles(self, handles: Mapping[str, Any]) -> None:
        """Adopt the owner's DUPLICATED unnamed-event handles instead of opening names.

        The installed route creates the four gate objects UNNAMED and injects
        each one into THIS process by DuplicateHandle with exactly the one
        event right the role needs (see _windows_bootstrap_service_quiescence:
        gate objects are never addressable by name).  pin() above is the
        historical name-open probe and cannot select those objects; this is the
        receive side the owner's handoff delivers to.  The receiver must have
        already proven the handoff (owner identity, binding derivation and the
        per-handle right split via verify_handed_rights) before the backend
        sees this barrier.
        """
        if self.pinned:
            _fail("HOST_BROKER_ADMISSION_ALREADY_PINNED",
                  "the admission barrier is pinned already; one pin per process")
        if self._fence is not None:
            raise self._fence
        if not isinstance(handles, Mapping) or set(handles) != set(self.roles):
            self._refuse("HOST_BROKER_ADMISSION_HANDOFF_INVALID",
                         "the handed gate handles must carry exactly one handle "
                         "value per pinned role")
        adopted: dict[str, int] = {}
        for role in self.roles:
            value = handles[role]
            if type(value) is not int or not 0 < value <= 0xFFFFFFFFFFFFFFFF:
                self._refuse("HOST_BROKER_ADMISSION_HANDOFF_INVALID",
                             "the handed gate handle for " + role
                             + " is not a bounded handle value")
            adopted[role] = int(value)
        self.handles = adopted
        self.pinned = True
        self.pinning = "OWNER_HANDED_DUPLICATED_HANDLES"

    def verify_handed_rights(self) -> None:
        """Prove the injected handles carry exactly the pinned right split.

        The kernel enforces the granted mask recorded in THIS process' handle
        table, so the only proof available from inside is capability: a role
        the service may wait on must answer a zero-timeout wait as an object
        (signalled or not) and must refuse SetEvent with ERROR_ACCESS_DENIED;
        a role the service may assert must refuse a wait with
        ERROR_ACCESS_DENIED.  A value that is not an event object at all, or
        that grants both halves, refuses the barrier closed and latched.
        """
        if not self.pinned or self.pinning != "OWNER_HANDED_DUPLICATED_HANDLES":
            self._refuse("HOST_BROKER_ADMISSION_NOT_PINNED",
                         "handed-handle rights may only be verified after handed adoption")
        if self.reported or self.frozen:
            self._refuse("HOST_BROKER_ADMISSION_HANDOFF_INVALID",
                         "handed-handle rights were verified after the barrier already acted")
        for role in self.roles:
            service_waits = self._service_masks[role] == ADMISSION_RIGHT_SYNCHRONIZE
            handle = self.handles[role]
            if service_waits:
                result = self.api.wait(handle, 0)
                if result not in (ADMISSION_WAIT_OBJECT_0, ADMISSION_WAIT_TIMEOUT):
                    self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPINNED",
                                 "the handed gate handle " + role
                                 + " did not answer a zero-timeout wait as an event")
                if self.api.set_event(handle):
                    self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPINNED",
                                 "the handed gate handle " + role
                                 + " also answers SetEvent, so it carries the host-side right")
                if self.api.last_error() != ADMISSION_ERROR_ACCESS_DENIED:
                    self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPROVEN",
                                 "refusing SetEvent on handed gate " + role
                                 + " did not answer ERROR_ACCESS_DENIED")
            else:
                if self.api.wait(handle, 0) != ADMISSION_WAIT_FAILED:
                    self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPINNED",
                                 "the handed gate handle " + role
                                 + " answers a wait, so it carries the host-side SYNCHRONIZE half")
                if self.api.last_error() != ADMISSION_ERROR_ACCESS_DENIED:
                    self._refuse("HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPROVEN",
                                 "refusing the wait on handed gate " + role
                                 + " did not answer ERROR_ACCESS_DENIED")

    def report_barrier_arrived(self) -> None:
        """Assert on REPORT exactly once, after pinning and before the first birth."""
        if self._fence is not None:
            raise self._fence
        if not self.pinned:
            self._refuse("HOST_BROKER_ADMISSION_NOT_PINNED",
                         "the barrier must be pinned before it can be asserted on")
        if self.reported:
            return
        if not self.api.set_event(self.handles["report"]):
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_REPORT_UNKNOWN",
                                      cause_code="SetEvent(REPORT)")
        self.reported = True

    def begin_birth(self) -> int:
        """Take the in-flight slot that lets exactly one birth proceed."""
        if self._fence is not None:
            raise self._fence
        if not self.pinned:
            self._refuse("HOST_BROKER_ADMISSION_NOT_PINNED",
                         "no birth may run before the admission gate is pinned")
        with self._lock:
            if self.frozen:
                raise WindowsBrokerRefusedError(
                    "HOST_BROKER_ADMISSION_FROZEN",
                    "admission is closed for this process, so a new child birth is "
                    "refused before any native call", safe_retry=False,
                    stage="pre_dispatch")
        result = self.api.wait(self.handles["admit"], ADMISSION_BIRTH_WAIT_MS)
        if result == ADMISSION_WAIT_FAILED:
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_STATE_UNKNOWN",
                                      cause_code="WaitForSingleObject(ADMIT)")
        if result != ADMISSION_WAIT_OBJECT_0:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_ADMISSION_CLOSED",
                "admission is not open for this service: the owner has not bound its "
                "fence and opened the gate, so no child may be born",
                safe_retry=False, stage="pre_dispatch")
        closed = self.api.wait(self.handles["close"], 0)
        if closed == ADMISSION_WAIT_FAILED:
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_STATE_UNKNOWN",
                                      cause_code="WaitForSingleObject(CLOSE)")
        if closed == ADMISSION_WAIT_OBJECT_0:
            with self._lock:
                self.frozen = True
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_ADMISSION_FROZEN",
                "the owner closed admission between the gate wait and this birth",
                safe_retry=False, stage="pre_dispatch")
        with self._lock:
            # This frozen check and the slot take hold one lock together, and
            # freeze_and_drain latches frozen under that lock before it waits
            # the drain or asserts DRAINED.  A birth whose own gate
            # observations both predate the close therefore cannot issue a
            # ticket after the drain was acknowledged.
            if self.frozen:
                raise WindowsBrokerRefusedError(
                    "HOST_BROKER_ADMISSION_FROZEN",
                    "admission was closed or drained between the gate waits and "
                    "this birth, so no slot may be taken after DRAINED",
                    safe_retry=False, stage="pre_dispatch")
            self._next_ticket += 1
            ticket = self._next_ticket
            self._tickets.add(ticket)
        return ticket

    def end_birth(self, ticket: int) -> None:
        """Release one in-flight slot; an unaccounted ticket is a protocol bug."""
        with self._lock:
            if ticket not in self._tickets:
                raise WindowsBrokerRefusedError(
                    "HOST_BROKER_ADMISSION_TICKET_UNKNOWN",
                    "this birth admission slot was never issued or was already closed",
                    safe_retry=False, stage="pre_dispatch")
            self._tickets.discard(ticket)

    def inflight(self) -> int:
        with self._lock:
            return len(self._tickets)

    def freeze_and_drain(self, *, limit_s: float = ADMISSION_DRAIN_LIMIT_S
                         ) -> dict[str, Any]:
        """Refuse new admission, wait for in-flight births, then ack DRAINED once."""
        if self._fence is not None:
            raise self._fence
        if not self.pinned:
            self._refuse("HOST_BROKER_ADMISSION_NOT_PINNED",
                         "a barrier that was never pinned cannot be drained")
        with self._lock:
            self.frozen = True
        deadline = time.monotonic() + float(limit_s)
        while self.inflight() > 0:
            if time.monotonic() >= deadline:
                # The owner must not arm its kernel limit while a cooperative
                # birth is still in flight, and this process cannot promise a
                # drain it never observed.
                raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_DRAIN_UNKNOWN",
                                          cause_code="inflight still non-zero")
            time.sleep(ADMISSION_DRAIN_POLL_S)
        # WAIT_TIMEOUT (258) is truthy as an int, so the signalled answer has to
        # be compared, never coerced.
        closed = self.api.wait(self.handles["close"], 0)
        if closed == ADMISSION_WAIT_FAILED:
            # A failed probe says nothing about whether the owner closed, and it
            # is not safe to probe again: the answer is ambiguous by construction.
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN",
                                      cause_code="WaitForSingleObject(CLOSE) failed")
        if closed != ADMISSION_WAIT_OBJECT_0:
            self._refuse("HOST_BROKER_ADMISSION_NOT_CLOSED",
                         "the owner never signalled CLOSE on its admission gate, so no "
                         "drain may be acknowledged")
        # Exactly one thread may ever attempt SetEvent(DRAINED) in this process, and
        # an attempt whose answer is unknown is never repeated: a second SetEvent
        # behind an unknown first one could assert a drain the owner never saw, or
        # assert it twice.  Everyone else waits for that one answer and is told the
        # same thing.
        with self._drain_ack_condition:
            while self._drain_ack_state == "IN_PROGRESS":
                self._drain_ack_condition.wait(ADMISSION_DRAIN_POLL_S)
            if self._drain_ack_state == "ONCE":
                return {"drained": True, "inflight": 0, "protocol": self.protocol,
                        "acknowledged": "ALREADY"}
            if self._drain_ack_state == "UNKNOWN":
                raise BrokerEffectUnknown(
                    "HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN",
                    cause_code="prior SetEvent(DRAINED) attempt: "
                               + str(self._drain_ack_cause)
                               + "; not replayed")
            self._drain_ack_state = "IN_PROGRESS"
        try:
            answered = bool(self.api.set_event(self.handles["drained"]))
        except BaseException:
            with self._drain_ack_condition:
                self._drain_ack_state = "UNKNOWN"
                self._drain_ack_cause = "SetEvent(DRAINED) raised"
                self._drain_ack_condition.notify_all()
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN",
                                      cause_code="SetEvent(DRAINED) raised; not replayed")
        if not answered:
            with self._drain_ack_condition:
                self._drain_ack_state = "UNKNOWN"
                self._drain_ack_cause = ("SetEvent(DRAINED) returned FALSE winerror="
                                         + str(self.api.last_error()))
                self._drain_ack_condition.notify_all()
            raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN",
                                      cause_code="SetEvent(DRAINED) refused; not replayed")
        with self._drain_ack_condition:
            self._drain_ack_state = "ONCE"
            self.drained_acknowledged = True
            self._drain_ack_condition.notify_all()
        return {"drained": True, "inflight": 0, "protocol": self.protocol,
                "acknowledged": "ONCE"}


class WindowsNativeBrokerBackend:
    """Real effect implementations inside the broker process.
    Ownership stays with the existing registries: the loopback api keeps its
    opaque-array contract, WFP mutations use CtypesWindowsWfpMutationApi, and
    the desktop pair is owned through the NativeOwnedRegistry in
    _windows_t037_desktop. Anything ambiguous raises BrokerEffectUnknown.
    """

    def __init__(self, profile: HostResourceProfile, *, t037_profile: Any,
                 launch_api: Any, wfp_api: Any = None, loopback_api: Any = None,
                 launch_authority: Any = None):
        self.profile = profile
        self.t037_profile = t037_profile
        self.launch_api = launch_api
        # None is the production default and refuses every birth: a child may
        # only be created from the admitted birth's own restricted token.
        self._launch_authority = launch_authority
        if wfp_api is None:
            from ._windows_t037_wfp import CtypesWindowsWfpMutationApi
            wfp_api = CtypesWindowsWfpMutationApi()
        self._wfp = wfp_api
        self._loopback = loopback_api
        self._lock = threading.RLock()
        self._desktops: dict[str, Any] = {}
        # Latched when a private-desktop create thread could not be accounted
        # for; every later native desktop create in this process then refuses.
        # See _create_private_desktop_on_exited_thread.
        self._desktop_create_fence: Any = None
        # (label, state) pairs of native ownership entries a private-desktop
        # create left this process still holding, when any.
        self._desktop_create_unsettled: tuple = ()
        # None means the pre-birth admission barrier is not wired for this
        # process: the owner-side lifecycle refuses to start an installed service
        # whose pinned profile declares no bound barrier, so an unwired broker is
        # a pre-W30 route rather than an admitted one.  A bound barrier is honoured
        # for every child birth and is never bypassable from the wire.
        self._admission_barrier: Any = None
        # Set when this process was started for a pinned barrier (the installed
        # binPath declares the barrier flag) but binding never succeeded.  Then
        # every birth refuses: an advertised barrier that nobody consumes is the
        # pre-bind window the protocol exists to close.
        self._admission_required = False
    def loopback_read(self) -> list[dict[str, Any]]:
        from ._windows_loopback_exemption import config_bridge
        return config_bridge(self).read()

    def loopback_write(self, entries: list[dict[str, Any]],
                       expected_post_sha256: str) -> dict[str, Any]:
        from ._windows_loopback_exemption import LoopbackApiError, config_bridge, config_sha
        bridge = config_bridge(self)
        try:
            bridge.write(entries)
            post = bridge.read()
        except (LoopbackApiError, ExecutionContractError, BrokerEffectUnknown):
            raise BrokerEffectUnknown("HOST_BROKER_LOOPBACK_EFFECT_UNKNOWN") from None
        except BaseException:
            raise BrokerEffectUnknown("HOST_BROKER_LOOPBACK_EFFECT_UNKNOWN") from None
        if config_sha(post) != expected_post_sha256:
            raise BrokerEffectUnknown("HOST_BROKER_LOOPBACK_POST_MISMATCH")
        return {"post_config_sha256": config_sha(post)}

    # config_bridge(executor) compatibility for the loopback bridge
    software_only = False

    @property
    def _loopback_native_api(self) -> Any:
        if self._loopback is None:
            from ._windows_loopback_exemption import FirewallapiLoopbackApi
            self._loopback = FirewallapiLoopbackApi()
        return self._loopback

    @_loopback_native_api.setter
    def _loopback_native_api(self, value: Any) -> None:
        self._loopback = value

    def preflight_security_descriptors(self, actions: list[Mapping[str, Any]]) -> None:
        from ._windows_t037_wfp import WindowsWfpMutationError
        try:
            self._wfp.preflight_security_descriptors(tuple(actions))
        except (WindowsWfpMutationError, ExecutionContractError) as exc:
            raise BrokerEffectUnknown("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                                      cause_code=getattr(exc, "code", None)) from None

    def observe_snapshot(self, payload: Mapping[str, Any]) -> Any:
        if payload != {}:
            raise ValueError("observe_snapshot takes no fields")
        return self._wfp.observe_snapshot()

    def read_provider(self, payload: Mapping[str, Any]) -> Any:
        return self._wfp.read_provider(str(payload["provider_key"]))

    def read_sublayer(self, payload: Mapping[str, Any]) -> Any:
        return self._wfp.read_sublayer(str(payload["sublayer_key"]))

    def read_filter(self, payload: Mapping[str, Any]) -> Any:
        return self._wfp.read_filter(str(payload["filter_key"]))

    def _attempt(self, code: str, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except BaseException as exc:
            raise BrokerEffectUnknown(code, cause_code=getattr(exc, "code", None)) from None

    def create_provider(self, payload: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.create_provider(action=payload["action"]))

    def create_sublayer(self, payload: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.create_sublayer(
                                 action=payload["action"],
                                 expected_provider_sha256=payload["expected_provider_sha256"]))

    def delete_provider(self, payload: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.delete_provider(
                                 action=payload["action"],
                                 expected_resource_sha256=payload["expected_resource_sha256"]))

    def delete_sublayer(self, payload: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.delete_sublayer(
                                 action=payload["action"],
                                 expected_resource_sha256=payload["expected_resource_sha256"]))

    def create_filter(self, profile: HostResourceProfile, *, profile_sha256: str,
                      action: Mapping[str, Any], rest: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.create_filter(profile=profile, action=action,
                                                             **dict(rest)))

    def delete_filter(self, profile: HostResourceProfile, *, profile_sha256: str,
                      action: Mapping[str, Any], rest: Mapping[str, Any]) -> Any:
        return self._attempt("HOST_BROKER_WFP_EFFECT_UNKNOWN",
                             lambda: self._wfp.delete_filter(profile=profile, action=action,
                                                             **dict(rest)))

    def _validated_birth_proof(self, birth_binding_sha256: Any,
                               launch_proof: Any) -> Mapping[str, Any]:
        """Require the launch authority's independently recomputed birth proof.

        A wire digest plus "same pipe session" is not a birth binding: the
        proof must be the digest the launch authority recomputed from the
        durable birth row for this very request, together with its single-use
        birth sequence.  The desktop record is then owned by exactly that
        birth, and every later desktop operation on the record must present
        the same recomputed proof.
        """
        validate_launch_birth_admission(birth_binding_sha256,
                                        profile_sha256=self.profile.sha256)
        if (not isinstance(launch_proof, Mapping)
                or launch_proof.get("phase") != "LAUNCH"
                or launch_proof.get("resource_kind") != "session0_desktop"
                or not _is_sha(launch_proof.get("intent_record_sha256"))
                or type(launch_proof.get("step_index")) is not int
                or launch_proof["step_index"] < 1):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_UNPROVEN",
                "the desktop create carries no independently recomputed birth "
                "proof from the launch authority",
                safe_retry=False, stage="validation")
        if launch_proof["intent_record_sha256"] != birth_binding_sha256:
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_MISMATCH",
                "the authority's recomputed birth digest differs from the "
                "desktop birth binding",
                safe_retry=False, stage="validation")
        return launch_proof

    @staticmethod
    def _bind_birth_record(record: Mapping[str, Any], launch_proof: Any) -> None:
        if (not isinstance(launch_proof, Mapping)
                or launch_proof.get("phase") != "LAUNCH"
                or launch_proof.get("resource_kind") != "session0_desktop"
                or launch_proof.get("intent_record_sha256") != record["birth_proof_sha256"]
                or launch_proof.get("step_index") != record["birth_sequence"]):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_MISMATCH",
                "the request's authority-verified birth is not the birth that "
                "owns this desktop record; a shared pipe session is not a "
                "birth binding",
                safe_retry=False, stage="validation")
    # Microsoft documents CreateDesktopW as assigning the new desktop to the
    # calling thread, and CloseDesktop as failing while any thread in the
    # calling process is still using that desktop handle.  The broker answers
    # its pipe from the SCM service thread, so creating the pair here would
    # leave that long-lived thread holding the assignment and make the later
    # desktop.settle close unconfirmable - which the ownership layer must then
    # fence UNKNOWN with both handles still held.  The create therefore runs on
    # one dedicated thread that has already exited before this returns.  The
    # owner object and its NativeOwnedRegistry entries are returned unchanged:
    # the registry is the one attached to self.launch_api, so a failed create
    # still leaves its UNKNOWN entries owned by that same registry, and the V1
    # launch path keeps its own same-thread scoped drain.
    DESKTOP_CREATE_JOIN_LIMIT_S = 60.0

    def _create_private_desktop_on_exited_thread(self) -> Any:
        from ._windows_t037_desktop import create_private_session0_desktop
        outcome: dict[str, Any] = {}

        def _worker() -> None:
            try:
                outcome["owner"] = create_private_session0_desktop(
                    self.launch_api, self.t037_profile)
            except BaseException as exc:  # re-raised unchanged on the caller thread
                outcome["error"] = exc

        thread = threading.Thread(target=_worker,
                                  name="w30-broker-private-desktop-create")
        thread.start()
        thread.join(self.DESKTOP_CREATE_JOIN_LIMIT_S)
        if thread.is_alive():
            # The create thread may still be inside a process-global
            # SetProcessWindowStation switch, and no desktop object can be
            # attributed to this broker: the outcome is UNKNOWN, and later
            # native creates are refused instead of stacking more switches.
            error = BrokerEffectUnknown(
                "HOST_BROKER_DESKTOP_CREATE_THREAD_UNJOINED",
                cause_code=self._unsettled_ownership_note("CREATE_THREAD_IN_FLIGHT"))
            with self._lock:
                self._desktop_create_fence = error
            raise error
        if "error" in outcome:
            # The ownership layer either confirmed its closers or fenced the
            # entries UNKNOWN for the life of the process, and it never re-issues
            # a closer for an unconfirmed close.  Entries still unresolved here
            # mean CloseDesktop/CloseWindowStation was never proven, which is an
            # UNKNOWN effect and stays one rather than a clean refusal.
            note = self._unsettled_ownership_note()
            if note is not None:
                raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_CREATE_UNKNOWN",
                                          cause_code=note) from outcome["error"]
            raise outcome["error"]
        owner = outcome.get("owner")
        if owner is None:
            # The worker ended with neither an owner nor an error: nothing may
            # be recorded for a desktop whose existence was never answered.
            raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_CREATE_UNKNOWN",
                                      cause_code="PRIVATE_DESKTOP_CREATE_SILENT")
        return owner

    def _unsettled_ownership_note(self, tag: str = "OWNERSHIP_UNRESOLVED") -> str | None:
        """Name the native entries a failed create left this process holding.

        The registry is attached to the launch adapter, not to the thread that ran
        the create, so this stays readable after that thread exited.  No closer is
        re-issued here: the note only records what is still owned and therefore
        unproven.
        """
        registry = getattr(self.launch_api, "_native_owned_registry", None)
        reader = getattr(registry, "unresolved", None)
        if not callable(reader):
            return None
        try:
            entries = tuple(sorted((entry.label, entry.state) for entry in reader()))
        except BaseException:
            return tag + ":UNREADABLE"
        if not entries:
            return None
        with self._lock:
            self._desktop_create_unsettled = entries
        return tag + ":" + str(len(entries))

    def desktop_create(self, birth_binding_sha256: str,
                       session: Mapping[str, Any], *,
                       launch_proof: Mapping[str, Any] | None = None) -> dict[str, Any]:
        proof = self._validated_birth_proof(birth_binding_sha256, launch_proof)
        desktop_id = new_nonce()
        with self._lock:
            fence = self._desktop_create_fence
        if fence is not None:
            raise fence
        try:
            owner = self._create_private_desktop_on_exited_thread()
        except BrokerEffectUnknown:
            raise
        except ExecutionContractError as exc:
            raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_CREATE_UNKNOWN",
                                      cause_code=getattr(exc, "code", None)) from None
        except BaseException:
            raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_CREATE_UNKNOWN") from None
        record = {"owner": owner, "station_name": owner.station_name,
                  "lp_desktop": owner.lp_desktop,
                  "lp_desktop_sha256": canonical_sha({"station": owner.station_name,
                                                      "desktop": owner.lp_desktop}),
                  "birth_binding_sha256": birth_binding_sha256,
                  "birth_sequence": int(proof["step_index"]),
                  "birth_proof_sha256": str(proof["intent_record_sha256"]),
                  "session": {"client_pid": session["client_pid"],
                              "creation_filetime_hex": session["creation_filetime_hex"],
                              "creation_epoch_ms": session["creation_epoch_ms"]},
                  "state": "OPEN", "child": None}
        with self._lock:
            self._desktops[desktop_id] = record
        return {"desktop_id": desktop_id, "station_name": record["station_name"],
                "lp_desktop": record["lp_desktop"],
                "lp_desktop_sha256": record["lp_desktop_sha256"]}

    def _desktop_record(self, desktop_id: str, session: Mapping[str, Any]) -> dict[str, Any]:
        record = self._desktops.get(desktop_id)
        if record is None:
            raise ExecutionContractError("HOST_BROKER_DESKTOP_UNKNOWN_ID",
                                         "desktop id is unknown to this broker process",
                                         safe_retry=False, stage="validation")
        # The owning session is re-proved by PID plus the raw creation FILETIME:
        # a desktop record must not be drivable by a different daemon process
        # that merely reuses the PID inside the same millisecond.
        if record["session"] != {"client_pid": session["client_pid"],
                                 "creation_filetime_hex": session["creation_filetime_hex"],
                                 "creation_epoch_ms": session["creation_epoch_ms"]}:
            raise ExecutionContractError("HOST_BROKER_DESKTOP_SESSION_MISMATCH",
                                         "desktop record belongs to a different authenticated session",
                                         safe_retry=False, stage="validation")
        return record

    def desktop_launch_create(self, payload: Mapping[str, Any],
                              session: Mapping[str, Any], *,
                              launch_proof: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """AppContainer CreateProcessAsUserW inside the sid_type=1 broker.

        The desktop record must be OPEN and owned by this pipe-authenticated
        session and by the same authority-verified birth that opened the
        record.  Flags are re-pinned server-side; the application must be a
        profile launch image whose current content hash matches.  A definite
        native failure returns the record to OPEN (REFUSED, no effect); any
        ambiguous outcome fences the record UNKNOWN forever.
        """
        if self._admission_barrier is None and self._admission_required:
            raise WindowsBrokerRefusedError(
                "HOST_BROKER_ADMISSION_UNBOUND",
                "this broker was started for a pinned admission barrier it never "
                "bound, so no child may be born: an advertised barrier that nobody "
                "consumes is exactly the pre-bind window the protocol closes",
                safe_retry=False, stage="pre_dispatch")
        validate_launch_flags(payload["creation_flags"])
        validate_launch_token_authority(self._launch_authority)
        image_path = str(payload["application_path"])
        pinned = next((image for image in self.profile.launch_images
                       if ntpath.normcase(image.path) == ntpath.normcase(image_path)), None)
        if pinned is None:
            raise ExecutionContractError("HOST_BROKER_IMAGE_UNPINNED",
                                         "launch application is not a pinned launch image",
                                         safe_retry=False, stage="validation")
        if self._file_sha256(image_path) != pinned.image_sha256:
            raise ExecutionContractError("HOST_BROKER_IMAGE_HASH_MISMATCH",
                                         "launch image content differs from the pinned hash",
                                         safe_retry=False, stage="validation")
        ticket = None
        pulled = self._pull_launch_handoff(payload, session, launch_proof)
        if self._admission_barrier is not None:
            # The pinned admission gate is asked before any state moves: a
            # refusal here is a pre-dispatch refusal that leaves the desktop
            # record OPEN and the birth handoff abandoned, exactly like the other
            # pre-native refusals below.
            try:
                ticket = self._admission_barrier.begin_birth()
            except (WindowsBrokerError, BrokerEffectUnknown):
                self._close_pulled_handles(pulled)
                self._launch_authority.abandon_restricted_token_handoff(launch_proof)
                raise
            except BaseException as exc:
                self._close_pulled_handles(pulled)
                self._launch_authority.abandon_restricted_token_handoff(launch_proof)
                raise BrokerEffectUnknown("HOST_BROKER_ADMISSION_STATE_UNKNOWN",
                                          cause_code=type(exc).__name__) from None
        try:
            with self._lock:
                record = self._desktop_record(str(payload["desktop_id"]), session)
                self._bind_birth_record(record, launch_proof)
                if record["state"] != "OPEN":
                    raise ExecutionContractError("HOST_BROKER_DESKTOP_STATE_INVALID",
                                                 "desktop record is not open for a new child",
                                                 safe_retry=False, stage="validation")
                record["state"] = "LAUNCHING"
        except BaseException:
            # The birth pull already succeeded but no native call will run:
            # the broker closes exactly the handles it pulled and fences the
            # authority's one-shot handoff.  The wire never re-pulls, and the
            # claim ledger refuses a second dispatch for this birth anyway.
            self._close_pulled_handles(pulled)
            self._launch_authority.abandon_restricted_token_handoff(launch_proof)
            self._release_birth_admission(ticket)
            raise
        try:
            return self._native_create_suspended(
                record, image_path, str(payload["command_line"]),
                [str(item) for item in payload["environment"]],
                int(payload["creation_flags"]), pulled,
                str(payload["working_directory"]), launch_proof)
        except BrokerEffectUnknown:
            with self._lock:
                record["state"] = "UNKNOWN"
            raise
        except ExecutionContractError:
            with self._lock:
                record["state"] = "OPEN"
            raise
        except BaseException as exc:
            with self._lock:
                record["state"] = "UNKNOWN"
            raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                      cause_code=type(exc).__name__) from None
        finally:
            self._release_birth_admission(ticket)

    def bind_birth_admission_barrier(self, barrier: Any) -> None:
        """Bind the one pinned barrier this process honours; never from the wire."""
        self._admission_required = True

        if not isinstance(barrier, BrokerBirthAdmissionBarrier):
            _fail("HOST_BROKER_ADMISSION_INTEGRATION_INVALID",
                  "only the broker's own admission barrier object may be bound")
        with self._lock:
            if self._admission_barrier is not None:
                _fail("HOST_BROKER_ADMISSION_ALREADY_PINNED",
                      "this broker process already bound an admission barrier")
            self._admission_barrier = barrier

    def _release_birth_admission(self, ticket: Any) -> None:
        if ticket is None or self._admission_barrier is None:
            return
        self._admission_barrier.end_birth(ticket)

    def require_birth_admission_barrier(self) -> None:
        """Record that this start declared a barrier; unbound then means refuse."""
        with self._lock:
            self._admission_required = True

    def desktop_settle(self, desktop_id: str, child_exit_attested: bool,
                       session: Mapping[str, Any], *,
                       launch_proof: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Close one desktop record, keeping exit-proof states distinct.

        A birth lineage may only read a protected SETTLED as proof that an
        original child handle exited: that state is produced solely from a
        BOUND record whose own process handle showed a real exit code and the
        unchanged birth time, after both original handles closed and the
        native owner settled.  A desktop that never bound a child closes
        under CLOSED_NO_CHILD instead, so an OPEN cleanup can never masquerade
        as an exit DONE in the settlement lineage.  The request must present
        the same authority-verified birth proof that owns the record.
        """
        with self._lock:
            record = self._desktop_record(desktop_id, session)
            self._bind_birth_record(record, launch_proof)
            if record["state"] == "UNKNOWN":
                raise ExecutionContractError(
                    "HOST_BROKER_DESKTOP_RECOVERY_REQUIRED",
                    "this desktop lifecycle entered an ambiguous native state; "
                    "durable state must stay RECOVERY_REQUIRED and automatic recovery is forbidden",
                    safe_retry=False, stage="execution")
            if record["state"] == "SETTLED":
                return {"state": "SETTLED",
                        "exit_proof": "ORIGINAL_CHILD_EXIT_ON_ORIGINAL_HANDLE",
                        "birth_binding_sha256": record["birth_binding_sha256"]}
            if record["state"] == "CLOSED_NO_CHILD":
                return {"state": "CLOSED_NO_CHILD",
                        "exit_proof": "NO_CHILD_EVER_BOUND",
                        "birth_binding_sha256": record["birth_binding_sha256"]}
            bound = record["state"] == "BOUND"
            if record["state"] == "BOUND":
                # The caller's boolean is only the daemon's own local
                # confirmation; it is never accepted as proof.  The broker
                # proves the exit itself on the handle it created.
                if not child_exit_attested:
                    raise ExecutionContractError(
                        "HOST_BROKER_DESKTOP_EXIT_NOT_ATTESTED",
                        "desktop.settle requires the client child-exit attestation",
                        safe_retry=False, stage="validation")
                # The broker proves exit on its own original process handle:
                # same birth, real exit code.  A client attestation alone can
                # never release a live child's desktop.
                child = record["child"]
                try:
                    exit_code = self.launch_api.poll_process(child["process_handle"])
                    birth_now, _exited = self.launch_api.process_times(child["process_handle"])
                except BaseException as exc:
                    record["state"] = "UNKNOWN"
                    raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_SETTLE_UNKNOWN",
                                              cause_code=type(exc).__name__) from None
                if exit_code is None or birth_now != child["birth_filetime_100ns"]:
                    raise ExecutionContractError(
                        "HOST_BROKER_DESKTOP_CHILD_ACTIVE",
                        "the broker cannot independently confirm the bound child's confirmed exit "
                        "on its original handle; desktop and child handles remain owned",
                        safe_retry=False, stage="execution")
                for handle in (child["thread_handle"], child["process_handle"]):
                    try:
                        self.launch_api.close_handle(handle)
                    except BaseException as exc:
                        record["state"] = "UNKNOWN"
                        raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_SETTLE_UNKNOWN",
                                                  cause_code=type(exc).__name__) from None
            elif record["state"] not in {"OPEN"}:
                raise ExecutionContractError("HOST_BROKER_DESKTOP_STATE_INVALID",
                                             "desktop record state cannot settle",
                                             safe_retry=False, stage="execution")
            # OPEN means this broker never bound a child in this record, so
            # there is no child exit to prove and no exit proof to give.  The
            # caller's boolean is deliberately not consulted here: it cannot
            # create an exit proof, and it cannot block the release of objects
            # this broker knows it never handed to a process.  The result is
            # CLOSED_NO_CHILD with NO_CHILD_EVER_BOUND, never SETTLED.
            try:
                record["owner"].settle_owned()
            except BaseException as exc:
                record["state"] = "UNKNOWN"
                raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_SETTLE_UNKNOWN",
                                          cause_code=getattr(exc, "code", None)) from None
            if bound:
                record["state"] = "SETTLED"
                return {"state": "SETTLED",
                        "exit_proof": "ORIGINAL_CHILD_EXIT_ON_ORIGINAL_HANDLE",
                        "birth_binding_sha256": record["birth_binding_sha256"]}
            record["state"] = "CLOSED_NO_CHILD"
            return {"state": "CLOSED_NO_CHILD",
                    "exit_proof": "NO_CHILD_EVER_BOUND",
                    "birth_binding_sha256": record["birth_binding_sha256"]}

    @staticmethod
    def _file_sha256(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                block = handle.read(262_144)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest()

    def _close_pulled_handles(self, pulled: Mapping[str, Any]) -> None:
        """Best-effort close of pull-side handles when no birth will run."""
        api = self.launch_api
        for value in ([int(pulled.get("token") or 0)]
                      + [int(item) for item in pulled.get("stdio") or []]):
            if value <= 0:
                continue
            try:
                api.close_handle(value)
            except BaseException:
                # Pull-side handles are broker-local: an unproven close leaks
                # a handle in this process but leaves no external effect
                # unknown, and the values are never touched or retried here.
                pass

    def _pull_launch_handoff(self, payload: Mapping[str, Any],
                             session: Mapping[str, Any],
                             birth_proof: Mapping[str, Any]) -> dict[str, Any]:
        """Pull this birth's token and stdio out of the authenticated peer.

        The wire integers are only locators.  Each one is resolved in the
        live handle table of the pipe-authenticated ControlDaemon, and this
        broker first re-proves through the handle it just opened that the PID
        still carries the exact creation FILETIME the session authenticated,
        so a recycled PID or a restarted daemon can never have its handles
        pulled under an old birth.  The peer's own live primary token is
        opened here as the restriction source, and every read-back goes to
        the launch authority, which refuses anything that is not this birth's
        exact restricted primary token and inheritable named-pipe stdio and
        records the single attempt whether the verdict passes or not.
        """
        api = self.launch_api
        if (not isinstance(session, Mapping) or type(session.get("client_pid")) is not int
                or not isinstance(session.get("creation_filetime_hex"), str)
                or FILETIME_HEX.fullmatch(session["creation_filetime_hex"]) is None):
            raise ExecutionContractError(
                "HOST_BROKER_BIRTH_HANDOFF_SESSION_UNBOUND",
                "the desktop birth carries no authenticated peer birth to pull from",
                safe_retry=False, stage="validation")
        peer_pid = int(session["client_pid"])
        expected_birth = int(session["creation_filetime_hex"], 16)
        proc: Any = None
        source_token: Any = None
        token: Any = None
        stdio: list[int] = []
        try:
            proc = api.open_process_for_handoff(peer_pid)
            if not proc:
                raise ExecutionContractError(
                    "HOST_BROKER_BIRTH_PEER_UNOPENABLE",
                    "the authenticated peer process could not be opened for a handle pull",
                    safe_retry=False, stage="validation")
            birth_now, exited = api.process_times(proc)
            if birth_now != expected_birth or exited is not None:
                raise ExecutionContractError(
                    "HOST_BROKER_BIRTH_PEER_BIRTH_MISMATCH",
                    "the opened peer PID no longer carries the creation FILETIME this "
                    "session authenticated, so nothing may be pulled from it",
                    safe_retry=False, stage="validation")
            source_token = api.open_process_token_for_query(proc)
            if not source_token:
                raise ExecutionContractError(
                    "HOST_BROKER_BIRTH_PEER_TOKEN_UNREADABLE",
                    "the peer's live primary token could not be opened for the "
                    "restriction comparison",
                    safe_retry=False, stage="validation")
            source_observation = api.read_token_security(source_token)
            token = api.duplicate_handle_from(proc, int(payload["token_handle"]),
                                               inheritable=False)
            if not token:
                raise ExecutionContractError(
                    "HOST_BROKER_BIRTH_TOKEN_HANDLE_UNRESOLVED",
                    "the named token handle does not resolve in the authenticated "
                    "peer's live handle table",
                    safe_retry=False, stage="validation")
            candidate_observation = api.read_token_security(token)
            stdio_observations = []
            for value in payload["stdio_handles"]:
                duplicate = api.duplicate_handle_from(proc, int(value), inheritable=True)
                if not duplicate:
                    raise ExecutionContractError(
                        "HOST_BROKER_BIRTH_STDIO_HANDLE_UNRESOLVED",
                        "a named stdio handle does not resolve in the authenticated "
                        "peer's live handle table",
                        safe_retry=False, stage="validation")
                stdio.append(int(duplicate))
                stdio_observations.append({
                    "object_type": api.handle_object_kind(duplicate),
                    "inheritable": bool(api.handle_is_inheritable(duplicate)),
                    "object_path": api.handle_object_path(duplicate)})
            record = self._launch_authority.admit_restricted_token_handoff(
                birth_proof=birth_proof, session=session, token_handle=int(token),
                stdio_handles=list(stdio), stdio_observations=stdio_observations,
                source_observation=source_observation,
                candidate_observation=candidate_observation)
            return {"token": int(token), "stdio": list(stdio), "record": record}
        except (ExecutionContractError, BrokerEffectUnknown):
            self._close_pulled_handles({"token": token, "stdio": stdio})
            raise
        except BaseException as exc:
            self._close_pulled_handles({"token": token, "stdio": stdio})
            raise BrokerEffectUnknown("HOST_BROKER_BIRTH_HANDOFF_UNKNOWN",
                                      cause_code=type(exc).__name__) from None
        finally:
            for handle in (source_token, proc):
                if handle:
                    try:
                        api.close_handle(handle)
                    except BaseException:
                        pass

    def _native_create_suspended(self, record: dict[str, Any], image_path: str,
                                 command_line: str, environment: list[str],
                                 flags: int, pulled: Mapping[str, Any],
                                 working_directory: str,
                                 launch_proof: Mapping[str, Any]) -> dict[str, Any]:
        """The real CreateProcessAsUserW birth; runs only inside the broker.

        TOKEN PROVENANCE: the child is created from this birth's own
        restricted primary token - pulled by _pull_launch_handoff out of the
        authenticated peer's handle table, read back with this broker's own
        GetTokenInformation queries, and verified by the launch authority as
        exactly the peer's live token with every privilege except
        SeChangeNotifyPrivilege deleted, keeping the same user,
        AuthenticationId, group rows, restricting SID rows and integrity
        label as a distinct primary token object.  This broker's own
        LocalSystem token is never duplicated and never reaches
        CreateProcessAsUserW.  restricted_primary_token hands the verified
        pull over exactly once for this birth proof; a second attempt
        refuses.

        Every native object here is broker-owned: the pulled token and stdio
        duplicates, the security-capabilities SID allocations, and the
        created process/thread handles.  The child handles are duplicated to
        the client once and the broker keeps its originals until
        desktop.settle confirms the child exit.  The pulled token and stdio
        duplicates are always closed here.  The child's inherited parent is
        re-proven to be exactly this broker process before anything binds to
        it.  An ambiguous birth keeps every child handle, fences the record
        UNKNOWN, and is never re-dispatched.
        """
        validate_launch_token_authority(self._launch_authority)
        api = self.launch_api
        C, W, k, a = api.C, api.W, api.k, api.a
        policy = self.profile.windows_isolation
        assert policy is not None
        handoff = self._launch_authority.restricted_primary_token(launch_proof)
        if (int(handoff.get("token_handle") or 0) != int(pulled["token"])
                or [int(item) for item in handoff.get("stdio_handles") or []]
                != [int(item) for item in pulled["stdio"]]):
            raise ExecutionContractError(
                "HOST_BROKER_BIRTH_HANDOFF_MISMATCH",
                "the handed-over verified token and stdio are not the exact pull "
                "this request resolved from the authenticated peer",
                safe_retry=False, stage="execution")
        birth_token_value = int(handoff["token_handle"])
        stdio_values = [int(item) for item in pulled["stdio"]]
        PROCESS_DUP_HANDLE = 0x0040
        DUPLICATE_SAME_ACCESS = 0x0002
        app_sid = C.c_void_p()
        sid_pointers: list[Any] = []
        attribute_owned = False
        child: dict[str, Any] = {}
        try:
            if not a.ConvertStringSidToSidW(policy.appcontainer_sid, C.byref(app_sid)):
                raise ExecutionContractError(
                    "HOST_BROKER_APPCONTAINER_SID_INVALID",
                    "AppContainer SID conversion failed inside the broker",
                    safe_retry=False, stage="execution")

            class SID_AND_ATTRIBUTES(C.Structure):
                _fields_ = [("Sid", C.c_void_p), ("Attributes", W.DWORD)]

            class SECURITY_CAPABILITIES(C.Structure):
                _fields_ = [("AppContainerSid", C.c_void_p),
                            ("Capabilities", C.POINTER(SID_AND_ATTRIBUTES)),
                            ("CapabilityCount", W.DWORD), ("Reserved", W.DWORD)]

            capability_rows = (SID_AND_ATTRIBUTES * max(1, len(policy.capability_sids)))()
            for index, sid_text in enumerate(policy.capability_sids):
                sid_pointer = C.c_void_p()
                if not a.ConvertStringSidToSidW(sid_text, C.byref(sid_pointer)):
                    raise ExecutionContractError(
                        "HOST_BROKER_CAPABILITY_SID_INVALID", "capability SID conversion failed",
                        safe_retry=False, stage="execution")
                sid_pointers.append(sid_pointer)
                capability_rows[index].Sid = sid_pointer.value
                capability_rows[index].Attributes = 0x4  # SE_GROUP_ENABLED
            security_caps = SECURITY_CAPABILITIES(
                app_sid.value, C.cast(capability_rows, C.POINTER(SID_AND_ATTRIBUTES)),
                len(policy.capability_sids), 0)
            handles_array = (W.HANDLE * max(1, len(stdio_values)))(
                *(W.HANDLE(value) for value in stdio_values))
            attr_storage, attribute_pointer = api._attribute_list(security_caps, handles_array)
            attribute_owned = True

            class STARTUPINFOW(C.Structure):
                _fields_ = [("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", C.c_wchar_p),
                            ("lpTitle", W.LPWSTR), ("dwX", W.DWORD), ("dwY", W.DWORD),
                            ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
                            ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD),
                            ("dwFillAttribute", W.DWORD), ("dwFlags", W.DWORD),
                            ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
                            ("lpReserved2", C.POINTER(W.BYTE)), ("hStdInput", W.HANDLE),
                            ("hStdOutput", W.HANDLE), ("hStdError", W.HANDLE)]

            class STARTUPINFOEXW(C.Structure):
                _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", C.c_void_p)]

            class PROCESS_INFORMATION(C.Structure):
                _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE),
                            ("dwProcessId", W.DWORD), ("dwThreadId", W.DWORD)]

            startup = STARTUPINFOEXW()
            startup.StartupInfo.cb = C.sizeof(STARTUPINFOEXW)
            startup.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
            if len(stdio_values) == 3:
                startup.StartupInfo.hStdInput = W.HANDLE(stdio_values[0])
                startup.StartupInfo.hStdOutput = W.HANDLE(stdio_values[1])
                startup.StartupInfo.hStdError = W.HANDLE(stdio_values[2])
            startup.lpAttributeList = attribute_pointer
            startup.StartupInfo.lpDesktop = record["lp_desktop"]
            command_buffer = C.create_unicode_buffer(command_line)
            env_rows = sorted(environment, key=lambda item: item.partition("=")[0].casefold())
            env_buffer = (C.create_unicode_buffer("\0".join(env_rows) + "\0\0")
                          if env_rows else None)
            env_pointer = (C.cast(env_buffer, C.c_void_p) if env_buffer is not None else None)
            process_info = PROCESS_INFORMATION()
            created = a.CreateProcessAsUserW(
                W.HANDLE(birth_token_value), image_path, command_buffer, None, None, 1, flags,
                env_pointer, working_directory, C.byref(startup), C.byref(process_info))
            if not created:
                # The OS reports the process object was not created: definite
                # refusal, no effect, desktop stays OPEN.
                raise ExecutionContractError(
                    "HOST_BROKER_LAUNCH_FAILED",
                    f"CreateProcessAsUserW refused before process creation: {C.get_last_error()}",
                    safe_retry=False, stage="execution")
            child = {"pid": int(process_info.dwProcessId),
                     "thread_id": int(process_info.dwThreadId),
                     "process_handle": process_info.hProcess,
                     "thread_handle": process_info.hThread,
                     "birth_filetime_100ns": None}
            birth, exited = api.process_times(process_info.hProcess)
            if type(birth) is not int or birth <= 0 or exited is not None:
                # A created child with unobservable birth is ambiguous: the
                # broker keeps every handle, fences UNKNOWN, and settles only
                # after a RECOVERY_REQUIRED reconciliation, never a replay.
                child["birth_filetime_100ns"] = birth if type(birth) is int else None
                record["child"] = child
                raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                          cause_code="child-birth-unobservable")
            child["birth_filetime_100ns"] = birth
            parent = api.inherited_parent_pid(process_info.hProcess)
            if type(parent) is not int or parent != api.current_process_id():
                # The broker must be the recorded real father: a child whose
                # inherited parent is not exactly this verified broker process
                # cannot be bound to this birth, and its handles stay owned.
                record["child"] = child
                raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                          cause_code="child-parent-lineage-unproven")
            with self._lock:
                # A child with a proven birth FILETIME and a proven broker
                # parentage is BOUND.  This transition is what lets
                # desktop.settle reach SETTLED at all: only a BOUND record is
                # settled from a real exit code read back on these same
                # original handles, and only that DONE settle gives the birth
                # lineage the exit proof the next birth's supersession needs.
                # A record left at LAUNCHING could never be settled, so the
                # child and desktop handles would stay owned forever.
                record["state"] = "BOUND"
            target = k.OpenProcess(PROCESS_DUP_HANDLE, 0, record["session"]["client_pid"])
            if not target:
                record["child"] = child
                raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                          cause_code=f"OpenProcess(client):{C.get_last_error()}")
            try:
                dup_process, dup_thread = W.HANDLE(), W.HANDLE()
                if not k.DuplicateHandle(k.GetCurrentProcess(), process_info.hProcess, target,
                                         C.byref(dup_process), 0, 0, DUPLICATE_SAME_ACCESS):
                    record["child"] = child
                    raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                              cause_code="duplicate-process-to-client-failed")
                if not k.DuplicateHandle(k.GetCurrentProcess(), process_info.hThread, target,
                                         C.byref(dup_thread), 0, 0, DUPLICATE_SAME_ACCESS):
                    try:
                        k.CloseHandle(dup_process)
                    except BaseException:
                        pass
                    record["child"] = child
                    raise BrokerEffectUnknown("HOST_BROKER_LAUNCH_UNKNOWN",
                                              cause_code="duplicate-thread-to-client-failed")
            finally:
                k.CloseHandle(target)
            record["child"] = child
            for value in stdio_values:
                try:
                    k.CloseHandle(W.HANDLE(value))
                except BaseException:
                    record["stdio_release_unconfirmed"] = True
            try:
                from ._windows_owned_resources import registry_for
                registry = registry_for(api)
                entry = registry.find(api, int(attribute_pointer.value))
                if entry is not None:
                    entry.release_owned(registry.owner)
                    attribute_owned = False
            except BaseException:
                record["attribute_release_unconfirmed"] = True
            return {"pid": child["pid"], "thread_id": child["thread_id"],
                    "birth_filetime_100ns": birth,
                    "process_handle": int(dup_process.value or 0),
                    "thread_handle": int(dup_thread.value or 0)}
        finally:
            for sid_pointer in sid_pointers:
                try:
                    k.LocalFree(sid_pointer)
                except BaseException:
                    record["sid_release_unconfirmed"] = True
            try:
                k.LocalFree(app_sid)
            except BaseException:
                record["sid_release_unconfirmed"] = True
            if attribute_owned:
                try:
                    k.DeleteProcThreadAttributeList(attribute_pointer)
                except BaseException:
                    record["attribute_release_unconfirmed"] = True
            try:
                k.CloseHandle(W.HANDLE(birth_token_value))
            except BaseException:
                record["token_release_unconfirmed"] = True



# (call table key, real DLL export name).  GetNamedPipeClientProcessId is the
# real kernel32 export; a legacy wrong name would raise at
# bind time, and a prototype declared for an unbound key would truncate a
# 64-bit HANDLE, so both directions are checked before any call happens.
NATIVE_EXPORTS: tuple[tuple[str, str, str], ...] = (
    ("kernel32", "GetCurrentProcessId", "GetCurrentProcessId"),
    ("kernel32", "OpenProcess", "OpenProcess"),
    ("kernel32", "GetProcessTimes", "GetProcessTimes"),
    ("kernel32", "QueryFullProcessImageNameW", "QueryFullProcessImageNameW"),
    ("kernel32", "LocalFree", "LocalFree"),
    ("kernel32", "GetFileSize", "GetFileSizeEx"),
    ("kernel32", "CreateFileW", "CreateFileW"),
    ("kernel32", "GetFileAttributesW", "GetFileAttributesW"),
    ("kernel32", "ReadFile", "ReadFile"),
    ("kernel32", "WriteFile", "WriteFile"),
    ("kernel32", "GetCommandLineW", "GetCommandLineW"),
    ("kernel32", "CreateNamedPipeW", "CreateNamedPipeW"),
    ("kernel32", "ConnectNamedPipe", "ConnectNamedPipe"),
    ("kernel32", "DisconnectNamedPipe", "DisconnectNamedPipe"),
    ("kernel32", "GetNamedPipeClientProcessId", "GetNamedPipeClientProcessId"),
    ("kernel32", "GetNamedPipeServerProcessId", "GetNamedPipeServerProcessId"),
    ("kernel32", "ProcessIdToSessionId", "ProcessIdToSessionId"),
    ("kernel32", "SetFileInformationByHandle", "SetFileInformationByHandle"),
    ("kernel32", "DuplicateHandle", "DuplicateHandle"),
    ("kernel32", "GetCurrentProcess", "GetCurrentProcess"),
    ("kernel32", "CloseHandle", "CloseHandle"),
    ("kernel32", "CreateEventW", "CreateEventW"),
    ("kernel32", "WaitForSingleObject", "WaitForSingleObject"),
    ("kernel32", "GetOverlappedResult", "GetOverlappedResult"),
    ("advapi32", "GetSecurityDescriptorControl", "GetSecurityDescriptorControl"),
    ("advapi32", "GetSecurityDescriptorLength", "GetSecurityDescriptorLength"),
    ("kernel32", "CancelIoEx", "CancelIoEx"),
    ("kernel32", "GetFileInformationByHandle", "GetFileInformationByHandle"),
    ("kernel32", "GetFileInformationByHandleEx", "GetFileInformationByHandleEx"),
    ("kernel32", "GetFinalPathNameByHandleW", "GetFinalPathNameByHandleW"),
    ("advapi32", "OpenProcessToken", "OpenProcessToken"),
    ("advapi32", "GetTokenInformation", "GetTokenInformation"),
    ("advapi32", "ConvertSidToStringSidW", "ConvertSidToStringSidW"),
    ("advapi32", "OpenSCManagerW", "OpenSCManagerW"),
    ("advapi32", "OpenServiceW", "OpenServiceW"),
    ("advapi32", "QueryServiceConfigW", "QueryServiceConfigW"),
    ("advapi32", "QueryServiceConfig2W", "QueryServiceConfig2W"),
    ("advapi32", "QueryServiceStatusEx", "QueryServiceStatusEx"),
    ("advapi32", "CloseServiceHandle", "CloseServiceHandle"),
    ("advapi32", "LookupAccountNameW", "LookupAccountNameW"),
    ("advapi32", "GetFileSecurityW", "GetFileSecurityW"),
    ("advapi32", "GetSecurityDescriptorDacl", "GetSecurityDescriptorDacl"),
    ("advapi32", "GetSecurityDescriptorOwner", "GetSecurityDescriptorOwner"),
    ("advapi32", "GetSecurityDescriptorGroup", "GetSecurityDescriptorGroup"),
    ("advapi32", "GetAclInformation", "GetAclInformation"),
    ("advapi32", "GetAce", "GetAce"),
    ("advapi32", "GetSecurityInfo", "GetSecurityInfo"),
    ("advapi32", "GetSecurityDescriptorLength", "GetSecurityDescriptorLength"),
    ("advapi32", "MakeSelfRelativeSD", "MakeSelfRelativeSD"),
    ("advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW",
     "ConvertStringSecurityDescriptorToSecurityDescriptorW"),
)
NATIVE_SIGNATURE_NAMES = tuple(sorted({key for _, key, _ in NATIVE_EXPORTS}))


def _native_table(dlls: Mapping[str, Any]) -> dict[str, Any]:
    """Bind the pinned exports, rejecting missing libraries or conflicting keys."""
    missing = {"kernel32", "advapi32"} - dlls.keys()
    if missing:
        raise ValueError("missing native DLLs: " + ", ".join(sorted(missing)))
    bindings: dict[str, tuple[str, str]] = {}
    for dll_name, key, export_name in NATIVE_EXPORTS:
        binding = (dll_name, export_name)
        if key in bindings and bindings[key] != binding:
            raise ValueError(f"conflicting native export for {key}")
        bindings[key] = binding
    return {key: getattr(dlls[dll_name], export_name)
            for dll_name, key, export_name in NATIVE_EXPORTS}


def configure_broker_native_signatures(fn: Mapping[str, Any]) -> None:
    # Declare every native prototype before any call.  Handles are c_void_p
    # and sizes are c_uint32: an undeclared varargs call truncates a 64-bit
    # HANDLE on Win64.  GetSecurityInfo keeps its eight documented
    # parameters, and the pipe identity query is
    # GetNamedPipeClientProcessId, the real kernel32 export name.
    C = ctypes
    missing = sorted(name for name in NATIVE_SIGNATURE_NAMES if name not in fn)
    if missing:
        _fail("HOST_BROKER_NATIVE_EXPORTS_UNBOUND",
              "native call table is missing: " + ", ".join(missing), refused=False)
    D, H = C.c_uint32, C.c_void_p
    # WCHAR, not c_uint16: ctypes validates the pointed-at element type, so a
    # POINTER(c_uint16) parameter rejects the c_wchar buffers that
    # create_unicode_buffer() hands to QueryFullProcessImageNameW and
    # GetFinalPathNameByHandleW, and a POINTER(c_wchar) parameter rejects a
    # hand-built c_uint16 array.  One element type for both directions is what
    # makes every call in this module convertible.
    W = C.c_wchar
    LPW = C.POINTER(W)
    fn["GetCurrentProcessId"].argtypes, fn["GetCurrentProcessId"].restype = [], D
    fn["OpenProcess"].argtypes, fn["OpenProcess"].restype = [D, C.c_int32, D], H
    ft = (C.c_uint32 * 2)
    fn["GetProcessTimes"].argtypes = [H, C.POINTER(ft), C.POINTER(ft),
                                      C.POINTER(ft), C.POINTER(ft)]
    fn["GetProcessTimes"].restype = C.c_int32
    fn["QueryFullProcessImageNameW"].argtypes = [H, D, LPW, C.POINTER(D)]
    fn["QueryFullProcessImageNameW"].restype = C.c_int32
    fn["OpenProcessToken"].argtypes = [H, D, C.POINTER(H)]
    fn["OpenProcessToken"].restype = C.c_int32
    fn["GetTokenInformation"].argtypes = [H, C.c_int32, C.c_void_p, D, C.POINTER(D)]
    fn["GetTokenInformation"].restype = C.c_int32
    # LPWSTR *: ctypes checks the pointed-at type exactly, and POINTER(
    # POINTER(c_wchar)) is a different class from c_wchar_p here, so it
    # rejects the byref(c_wchar_p()) the SID readers pass.  POINTER(
    # c_wchar_p) is the LPWSTR* mapping that actually converts.
    fn["ConvertSidToStringSidW"].argtypes = [C.c_void_p, C.POINTER(C.c_wchar_p)]
    fn["ConvertSidToStringSidW"].restype = C.c_int32
    fn["LocalFree"].argtypes, fn["LocalFree"].restype = [C.c_void_p], H
    fn["OpenSCManagerW"].argtypes, fn["OpenSCManagerW"].restype = [LPW, LPW, D], H
    fn["OpenServiceW"].argtypes, fn["OpenServiceW"].restype = [H, LPW, D], H
    fn["QueryServiceConfigW"].argtypes = [H, C.c_void_p, D, C.POINTER(D)]
    fn["QueryServiceConfigW"].restype = C.c_int32
    fn["QueryServiceConfig2W"].argtypes = [H, C.c_int32, C.c_void_p, D, C.POINTER(D)]
    fn["QueryServiceConfig2W"].restype = C.c_int32
    # advapi32: BOOL QueryServiceStatusEx(SC_HANDLE, DWORD InfoLevel, LPBYTE
    # lpBuffer, DWORD cbBufSize, LPDWORD pcbBytesNeeded).  Dropping InfoLevel
    # shifts every following argument by one on the stack.
    fn["QueryServiceStatusEx"].argtypes = [H, D, C.c_void_p, D, C.POINTER(D)]
    fn["QueryServiceStatusEx"].restype = C.c_int32
    fn["CloseServiceHandle"].argtypes, fn["CloseServiceHandle"].restype = [H], C.c_int32
    fn["LookupAccountNameW"].argtypes = [LPW, LPW, C.c_void_p, C.POINTER(D),
                                         LPW, C.POINTER(D), C.POINTER(D)]
    fn["LookupAccountNameW"].restype = C.c_int32
    fn["GetFileSize"].argtypes, fn["GetFileSize"].restype = [H, C.POINTER(C.c_int64)], C.c_int32
    fn["CreateFileW"].argtypes = [LPW, D, D, C.c_void_p, D, D, H]
    fn["CreateFileW"].restype = H
    fn["ReadFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), C.c_void_p]
    fn["ReadFile"].restype = C.c_int32
    fn["WriteFile"].argtypes = [H, C.c_void_p, D, C.POINTER(D), C.c_void_p]
    fn["WriteFile"].restype = C.c_int32
    # Declared as a raw pointer, not c_wchar_p: command_line_sha256 and
    # command_line dereference the returned LPWSTR with ctypes.wstring_at.  A
    # c_wchar_p restype would make ctypes convert the pointer to a Python str
    # first, and wstring_at(str) raises TypeError on the call that decides which
    # binPath this process is allowed to act on.
    fn["GetCommandLineW"].argtypes, fn["GetCommandLineW"].restype = [], C.c_void_p
    fn["CreateNamedPipeW"].argtypes = [LPW, D, D, D, D, D, D, C.c_void_p]
    fn["CreateNamedPipeW"].restype = H
    fn["ConnectNamedPipe"].argtypes, fn["ConnectNamedPipe"].restype = [H, C.c_void_p], C.c_int32
    fn["DisconnectNamedPipe"].argtypes, fn["DisconnectNamedPipe"].restype = [H], C.c_int32
    fn["GetNamedPipeClientProcessId"].argtypes = [H, C.POINTER(D)]
    fn["GetNamedPipeClientProcessId"].restype = C.c_int32
    fn["GetNamedPipeServerProcessId"].argtypes = [H, C.POINTER(D)]
    fn["GetNamedPipeServerProcessId"].restype = C.c_int32
    # BOOL ProcessIdToSessionId(DWORD, LPDWORD): the answer is an out-pointer.
    fn["ProcessIdToSessionId"].argtypes = [D, C.POINTER(D)]
    fn["ProcessIdToSessionId"].restype = C.c_int32
    # BOOL SetFileInformationByHandle(HANDLE, FILE_INFO_BY_HANDLE_CLASS, LPVOID,
    # DWORD): class and size must be declared or the disposition struct lands in
    # the wrong argument slot.
    fn["SetFileInformationByHandle"].argtypes = [H, C.c_int32, C.c_void_p, D]
    fn["SetFileInformationByHandle"].restype = C.c_int32
    fn["DuplicateHandle"].argtypes = [H, H, H, C.POINTER(H), D, C.c_int32, D]
    fn["DuplicateHandle"].restype = C.c_int32
    fn["GetCurrentProcess"].argtypes, fn["GetCurrentProcess"].restype = [], H
    fn["CloseHandle"].argtypes, fn["CloseHandle"].restype = [H], C.c_int32
    fn["GetFileSecurityW"].argtypes = [LPW, D, C.c_void_p, D, C.POINTER(D)]
    fn["GetFileSecurityW"].restype = C.c_int32
    fn["GetFileAttributesW"].argtypes, fn["GetFileAttributesW"].restype = [LPW], C.c_uint32
    # GetSecurityInfo takes eight parameters: handle, SE_OBJECT_TYPE, mask,
    # pSidOwner, pSidGroup, pDacl, pSacl, pSecurityDescriptor.
    fn["GetSecurityInfo"].argtypes = [H, C.c_int32, D, C.POINTER(C.c_void_p),
                                      C.POINTER(C.c_void_p), C.POINTER(C.c_void_p),
                                      C.POINTER(C.c_void_p), C.POINTER(C.c_void_p)]
    fn["GetSecurityInfo"].restype = C.c_int32
    fn["GetSecurityDescriptorDacl"].argtypes = [C.c_void_p, C.POINTER(C.c_int32),
                                                C.POINTER(C.c_void_p), C.POINTER(C.c_int32)]
    fn["GetSecurityDescriptorDacl"].restype = C.c_int32
    fn["GetSecurityDescriptorOwner"].argtypes = [C.c_void_p, C.POINTER(C.c_void_p),
                                                 C.POINTER(C.c_int32)]
    fn["GetSecurityDescriptorOwner"].restype = C.c_int32
    fn["GetSecurityDescriptorGroup"].argtypes = [C.c_void_p, C.POINTER(C.c_void_p),
                                                 C.POINTER(C.c_int32)]
    fn["GetSecurityDescriptorGroup"].restype = C.c_int32
    fn["GetAclInformation"].argtypes = [C.c_void_p, C.c_void_p, D, C.c_int32]
    fn["GetAclInformation"].restype = C.c_int32
    fn["GetAce"].argtypes = [C.c_void_p, D, C.POINTER(C.c_void_p)]
    fn["GetAce"].restype = C.c_int32
    fn["GetSecurityDescriptorLength"].argtypes = [C.c_void_p]
    fn["GetSecurityDescriptorLength"].restype = D
    fn["MakeSelfRelativeSD"].argtypes = [C.c_void_p, C.c_void_p, C.POINTER(D)]
    fn["MakeSelfRelativeSD"].restype = C.c_int32
    fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"].argtypes = [
        LPW, D, C.POINTER(C.c_void_p), C.POINTER(D)]
    fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"].restype = C.c_int32
    fn["CreateEventW"].argtypes = [C.c_void_p, C.c_int32, C.c_int32, LPW]
    fn["CreateEventW"].restype = H
    fn["WaitForSingleObject"].argtypes = [H, D]
    fn["WaitForSingleObject"].restype = D
    fn["GetOverlappedResult"].argtypes = [H, C.c_void_p, C.POINTER(D), C.c_int32]
    fn["GetOverlappedResult"].restype = C.c_int32
    fn["GetSecurityDescriptorControl"].argtypes = [C.c_void_p, C.POINTER(C.c_uint16),
                                                   C.POINTER(C.c_int32)]
    fn["GetSecurityDescriptorControl"].restype = C.c_int32
    fn["GetSecurityDescriptorLength"].argtypes = [C.c_void_p]
    fn["GetSecurityDescriptorLength"].restype = C.c_uint32
    fn["CancelIoEx"].argtypes = [H, C.c_void_p]
    fn["CancelIoEx"].restype = C.c_int32
    fn["GetFileInformationByHandle"].argtypes = [H, C.c_void_p]
    fn["GetFileInformationByHandle"].restype = C.c_int32
    # BOOL GetFileInformationByHandleEx(HANDLE, FILE_INFO_BY_HANDLE_CLASS,
    # LPVOID, DWORD): the same four-parameter shape as
    # SetFileInformationByHandle.  The class and size must be declared or a
    # Win64 varargs call truncates the 64-bit HANDLE before the FileIdInfo
    # query ever reaches the kernel.
    fn["GetFileInformationByHandleEx"].argtypes = [H, C.c_int32, C.c_void_p, D]
    fn["GetFileInformationByHandleEx"].restype = C.c_int32
    fn["GetFinalPathNameByHandleW"].argtypes = [H, LPW, D, D]
    fn["GetFinalPathNameByHandleW"].restype = D


class FILETIME(ctypes.Structure):
    # winnt.h FILETIME: 64-bit 100-nanosecond intervals since 1601-01-01.
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    # winbase.h BY_HANDLE_FILE_INFORMATION, member for member.  Defined at
    # module scope because a nested class body cannot see the enclosing class
    # scope, and the pinned offsets are what make (volume, file id) usable as
    # an object identity.
    _fields_ = [("dwFileAttributes", ctypes.c_uint32),
                ("ftCreationTime", FILETIME), ("ftLastAccessTime", FILETIME),
                ("ftLastWriteTime", FILETIME),
                ("dwVolumeSerialNumber", ctypes.c_uint32),
                ("nFileSizeHigh", ctypes.c_uint32), ("nFileSizeLow", ctypes.c_uint32),
                ("nNumberOfLinks", ctypes.c_uint32),
                ("nFileIndexHigh", ctypes.c_uint32), ("nFileIndexLow", ctypes.c_uint32)]


class FILE_ID_INFO(ctypes.Structure):
    # FILE_ID_INFO contains a 64-bit volume serial and a 16-byte FILE_ID_128.
    _fields_ = [("VolumeSerialNumber", ctypes.c_uint64),
                ("FileId", ctypes.c_ubyte * 16)]


# OVERLAPPED blocks, completion events and I/O buffers that a cancelled
# kernel operation may still write into.  Retention is process-level on
# purpose: an instance-held list would be released together with the
# identity-API object once service_main returns, while an unproven in-flight
# write could then land on freed memory that the allocator already handed to
# another object.  The bound is not a retry allowance: when it is reached the
# API refuses, the pipe loop stops serving, and nothing is re-attempted.
_ORPHANED_OVERLAPPED: list = []
_ORPHANED_OVERLAPPED_BOUND = 4096
# The bound is a stop condition, never a retry allowance: once an unproven
# operation CROSSES the bound, that operation is retained FIRST and every
# later overlapped pipe operation refuses closed until the process exits.
# Discarding the crossing object to keep the reserve at its old length would
# free memory a cancelled kernel operation may still write into.
_ORPHAN_FENCED = False
_ORPHAN_LOCK = threading.Lock()

# Pipe instances this process DID create but cannot prove it may safely
# dispose of, because the LocalFree of the security-descriptor block that
# armed the create came back unproven.  The HANDLE value is kept strongly
# referenced and is never closed, never re-created and never handed to a
# serving loop: an ambiguous native result is UNKNOWN, and a second
# CreateNamedPipeW over the pinned FIRST_PIPE_INSTANCE name would be a new
# host effect rather than a repair.  Retention is process-level for the same
# reason as the OVERLAPPED reserve above.
_RETAINED_UNPROVEN_PIPE_HANDLES: list = []


class _TOKEN_ELEVATION(ctypes.Structure):
    # winnt.h TOKEN_ELEVATION: { DWORD TokenIsElevated; }.  TokenElevation is a
    # fixed-size token class, so the read is only meaningful when the kernel
    # reports exactly this extent back; a different extent means some other
    # structure answered.  Module scope for the same reason as FILETIME: a nested
    # class body cannot see the enclosing class scope.
    _fields_ = [("TokenIsElevated", ctypes.c_uint32)]


class CtypesBrokerIdentityApi:
    """Fixed-width ctypes identity queries for both sides of the connection.

    Exposes: current_process_id(), process_identity(pid) ->
    {pid, creation_epoch_ms, image_path, token_user_sid, token_group_sids},
    token_enabled_group_sids + token_group_attributes_read (one trusted
    TOKEN_GROUPS read), token_restricted_sids, token_elevation, session_id,
    lookup_service_sid, service_config, service_sid_type, service_running_pid,
    file_sha256, pipe_client_pid, pipe_server_pid, duplicate_handle_to.
    """

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000
    TOKEN_QUERY = 0x0008
    TOKEN_USER = 1
    TOKEN_GROUPS = 2
    # winnt.h SE_GROUP_* attributes carried on every TOKEN_GROUPS entry.  The
    # two that decide whether a group currently authorizes anything:
    # SE_GROUP_ENABLED (0x00000004) and SE_GROUP_USE_FOR_DENY_ONLY
    # (0x00000010).  A deny-only sid can never be an enabled authorization.
    SE_GROUP_ENABLED = 0x00000004
    SE_GROUP_USE_FOR_DENY_ONLY = 0x00000010

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]

    def __init__(self) -> None:
        if os.name != "nt":
            _fail("HOST_BROKER_WINDOWS_REQUIRED", "broker identity APIs require Windows",
                  refused=False)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        self._kernel = kernel
        # Bound from NATIVE_EXPORTS: real export names only, and every
        # prototype configure_broker_native_signatures declares is present.
        self._fn = _native_table({"kernel32": kernel, "advapi32": advapi})
        self._configure()
        # Handles whose CloseHandle returned FALSE: the ORIGINAL handle object
        # stays retained here (object plus value), together with the kernel
        # error that refused the close, so every consumer can see exactly
        # which releases remain unproven.  Nothing here re-closes a value: a
        # retry could close an unrelated recycled handle.
        self.unknown_close_retained: list[dict[str, Any]] = []
        # String blocks that ConvertSidToStringSidW allocated and LocalFree
        # refused to release: retained by their ORIGINAL address (the pointer
        # object itself kept alive), never re-freed over an unknown heap.
        self.retained_allocations: list[dict[str, Any]] = []

    def _configure(self) -> None:
        configure_broker_native_signatures(self._fn)

    @staticmethod
    def _wide(value: str):
        """NUL-terminated WCHAR buffer for an LPCWSTR parameter.

        create_unicode_buffer yields the same c_wchar element type the declared
        prototypes name, so no call site can hand a mismatched pointer type to a
        prototyped export.
        """
        return ctypes.create_unicode_buffer(value)

    def current_process_id(self) -> int:
        return int(self._fn["GetCurrentProcessId"]())

    def process_identity(self, pid: int) -> dict[str, Any]:
        C = ctypes
        if pid not in (0, -1) and not 0 < pid < 2**32:
            raise BrokerClientUnverified("pid bound")
        handle = self._fn["OpenProcess"](self.PROCESS_QUERY_LIMITED_INFORMATION
                                         | self.SYNCHRONIZE, 0, pid)
        if not handle:
            raise BrokerClientUnverified(f"OpenProcess failed: {C.get_last_error()}")
        try:
            times = [(C.c_uint32 * 2)() for _ in range(4)]
            if not self._fn["GetProcessTimes"](handle, *(C.byref(t) for t in times)):
                raise BrokerClientUnverified("GetProcessTimes failed")
            creation = int.from_bytes(bytes(times[0]), "little")
            if creation < FILETIME_EPOCH_100NS:
                raise BrokerClientUnverified("process creation time is not bounded")
            buffer = C.create_unicode_buffer(32768)
            length = C.c_uint32(len(buffer))
            if not self._fn["QueryFullProcessImageNameW"](handle, 0, buffer, C.byref(length)):
                raise BrokerClientUnverified("QueryFullProcessImageNameW failed")
            image = buffer.value[:length.value]
            session = self.process_session_id(pid)
            token = C.c_void_p()
            if not self._fn["OpenProcessToken"](handle, self.TOKEN_QUERY, C.byref(token)):
                raise BrokerClientUnverified("OpenProcessToken failed")
            token_sid = None
            try:
                size = C.c_uint32(0)
                if self._fn["GetTokenInformation"](token, self.TOKEN_USER, None, 0,
                                                   C.byref(size)):
                    raise BrokerClientUnverified("TOKEN_USER size probe succeeded")
                if not 0 < size.value <= 1024 * 1024:
                    raise BrokerClientUnverified("TOKEN_USER size is not bounded")
                allocated = int(size.value)
                blob = C.create_string_buffer(allocated)
                if not self._fn["GetTokenInformation"](token, self.TOKEN_USER, blob, size,
                                                       C.byref(size)):
                    raise BrokerClientUnverified("GetTokenInformation(TOKEN_USER) failed")
                used = int(size.value)
                # The fill call passed nSize = allocated, so a ReturnLength
                # above it is not a larger structure but a replaced or
                # mismatched answer; every later in-blob pointer and array
                # bound would trust a range beyond this allocation.  The upper
                # bound is pinned to the allocation that actually exists.
                if used > allocated:
                    raise BrokerClientUnverified(
                        f"TOKEN_USER return length {used} exceeds the "
                        f"allocated {allocated} bytes")
                if used < 8:
                    raise BrokerClientUnverified("TOKEN_USER buffer is too short")
                # TOKEN_USER is a SID_AND_ATTRIBUTES whose first field is the SID
                # pointer; the SID body itself is then validated in-blob.
                sid_pointer = int(C.cast(blob, C.POINTER(C.c_void_p)).contents.value or 0)
                if not sid_pointer:
                    raise BrokerClientUnverified("TOKEN_USER has a null SID")
                token_sid = self._sid_in_blob(blob, used, sid_pointer, "TOKEN_USER")
                group_sids, enabled_group_sids = self._token_group_entries(token)
                restricted = self._token_restricted_sids(token)  # never None
                elevation = self._token_elevation(token)  # never assumed
            finally:
                self._close_handle(token)
            return {"pid": pid,
                    # The millisecond form stays for existing admission and log
                    # readers; every birth equality decision uses the raw 100ns
                    # value GetProcessTimes actually returned.
                    "creation_filetime_100ns": creation,
                    "creation_filetime_hex": format(creation, "016x"),
                    "creation_epoch_ms": (creation - FILETIME_EPOCH_100NS) // 10_000,
                    "image_path": image, "token_user_sid": token_sid,
                    # Measured, not inferred: both service processes must answer
                    # Session 0 for the exact PID being attested.
                    "session_id": session,
                    "token_group_sids": group_sids,
                    # One trusted GetTokenInformation(TOKEN_GROUPS) measurement
                    # produced both lists: enabled means the kernel's own entry
                    # carried SE_GROUP_ENABLED and not SE_GROUP_USE_FOR_DENY_ONLY.
                    # token_group_attributes_read is published only after that
                    # full walk succeeded - a truncated, out-of-range or
                    # malformed array raised before this dict was built, so no
                    # consumer can see True attributes over an unproven array.
                    "token_enabled_group_sids": enabled_group_sids,
                    "token_group_attributes_read": True,
                    "token_restricted_sids": list(restricted),
                    "token_restricted_sids_read": True,
                    # Present only when TokenElevation really was read: the value
                    # is a bool the kernel's own DWORD produced, so a missing or
                    # unreadable class can never be read as "not elevated" or as
                    # "elevated" by any consumer.
                    "token_elevation": elevation}
        finally:
            self._close_handle(handle)

    def process_session_id(self, pid: int) -> int:
        """Terminal-services session id of a process, read from the kernel.

        This is the only Windows query that answers whether the running process is
        in the services session.  A failed query is an unknown session, and the
        callers refuse on unknown rather than defaulting to Session 0.
        """
        C = ctypes
        if pid not in (0, -1) and not 0 < pid < 2**32:
            raise BrokerClientUnverified("pid bound")
        value = C.c_uint32(0)
        if not self._fn["ProcessIdToSessionId"](C.c_uint32(pid), C.byref(value)):
            raise BrokerClientUnverified("ProcessIdToSessionId failed: " + str(self.last_error()))
        return int(value.value)

    def last_error(self) -> int:
        """Thread-local error of this api's use_last_error DLL calls.

        A WinDLL has no get_last_error method, and a staticmethod taking self
        would raise TypeError on every failure path, turning a clean refusal
        into an unexpected exception.  With use_last_error=True the value lives
        in the CRT thread-local slot, read through ctypes.get_last_error().
        """
        return ctypes.get_last_error()

    def read_pipe(self, handle: Any, buffer: Any, size: int, read: Any) -> bool:
        # ReadFile through this api's own kernel32 handle: the accept loop then
        # runs against one pinned object graph in production and in software
        # tests, and never reaches for module-level ctypes error state.
        return bool(self._kernel.ReadFile(handle, buffer, size, read, None))

    def write_pipe(self, handle: Any, buffer: Any, size: int, written: Any) -> bool:
        return bool(self._kernel.WriteFile(handle, buffer, size, written, None))

    def _close_handle(self, handle: Any) -> None:
        # The pinned, prototyped table: a fresh WinDLL without argtypes passes a
        # 64-bit HANDLE through default int conversion and truncates it.
        if self._fn["CloseHandle"](handle):
            return
        # A FALSE CloseHandle is not a completed close.  The original handle
        # object is retained (never re-closed, never re-used), the kernel
        # error is recorded, and the caller's answer becomes UNKNOWN unless an
        # exception is already propagating - in that case the retention is
        # recorded without masking the original failure, and nothing retries.
        value = getattr(handle, "value", handle)
        retained = getattr(self, "unknown_close_retained", None)
        if retained is None:
            retained = self.unknown_close_retained = []
        retained.append({
            "label": "handle", "handle": handle,
            "handle_value": int(value or 0),
            "winerror": int(self.last_error()),
            "released": "UNKNOWN", "retried": False})
        if sys.exc_info()[0] is not None:
            return
        raise BrokerEffectUnknown("HOST_BROKER_HANDLE_CLOSE_UNKNOWN",
                                  cause_code="CloseHandle")

    def _retain_failed_local_free(self, label: str, surviving: Any, block: Any) -> None:
        # LocalFree answers NULL on success and the block's own address when
        # the release failed.  A failed release leaves the block allocated on
        # purpose - no path here re-frees a pointer over an unknown heap - and
        # the retained allocation is recorded by its ORIGINAL address, with the
        # pointer object itself kept alive, so the unproven release is at
        # least nameable.  Nothing is retried.
        retained = getattr(self, "retained_allocations", None)
        if retained is None:
            retained = self.retained_allocations = []
        retained.append({
            "label": label, "address": int(surviving or 0), "block": block,
            "released": "UNKNOWN", "retried": False})

    def _local_free_checked(self, label: str, allocation: Any, *,
                            fatal: bool = True) -> None:
        """Release one callee-allocated block and prove the release happened.

        The previous code dropped LocalFree's return value, so a failed release
        looked like a completed one and the identity read was still reported.
        Here a surviving (non-NULL) return retains the ORIGINAL allocation
        address plus the pointer object and turns the caller's answer into
        UNKNOWN with safe_retry=false; the block is never handed to LocalFree a
        second time.  If another exception is already propagating the retention
        is recorded without masking it.  ``fatal=False`` is only for a site
        where raising would mislabel a host effect that already proved to have
        happened - the unproven free is still recorded.
        """
        surviving = self._fn["LocalFree"](allocation)
        if not surviving:
            return
        self._retain_failed_local_free(label, surviving, allocation)
        if not fatal or sys.exc_info()[0] is not None:
            return
        raise BrokerEffectUnknown("HOST_BROKER_LOCAL_FREE_UNKNOWN",
                                  cause_code="LocalFree(%s)" % label)

    # winnt.h TOKEN_INFORMATION_CLASS: TokenUser=1, TokenGroups=2,
    # TokenRestrictedSids=11, TokenElevation=20 (23 is
    # TokenVirtualizationAllowed and 25 TokenVirtualizationEnabled, both a
    # different structure).
    TOKEN_USER = 1
    TOKEN_GROUPS = 2
    TOKEN_RESTRICTED_SIDS = 11
    TOKEN_ELEVATION = 20

    def _sid_array_layout(self, count: int, buffer_size: int, label: str) -> tuple[int, int]:
        """(entry size, first entry offset) for a COUNT_AND_SID_AND_ATTRIBUTES array.

        The count is only trustworthy when the whole array it declares fits in
        the buffer the API actually returned; otherwise the walk would read past
        the blob and hand ConvertSidToStringSidW an arbitrary value.
        """
        C = ctypes
        entry_size = C.sizeof(self._SID_AND_ATTRIBUTES)
        offset = C.sizeof(C.c_uint32)
        # The array is pointer-aligned after the count field.
        align = C.sizeof(C.c_void_p)
        if offset % align:
            offset += align - (offset % align)
        if offset + count * entry_size > buffer_size:
            raise BrokerClientUnverified(
                f"{label} SID array does not fit the returned buffer")
        return entry_size, offset

    def _sid_in_blob(self, blob: Any, used: int, sid_pointer: Any, label: str) -> str:
        """Resolve one SID that GetTokenInformation placed inside the returned blob.

        TOKEN_USER, TOKEN_GROUPS and TOKEN_RESTRICTED_SIDS all keep their SID
        structures in the same buffer the API filled, so a Sid value outside
        [blob, blob + used) is not a token artefact but a truncated or replaced
        blob.  The header is parsed from the blob copy and the complete SID
        length (8 + 4 * SubAuthorityCount) must fit before the pointer is handed
        to ConvertSidToStringSidW, which would otherwise dereference arbitrary
        memory -- the exact failure a POINTER(c_void_p).contents walk produces
        when it dereferences to the SID body and passes its first 8 bytes as a
        pointer.
        """
        C = ctypes
        blob_address = C.addressof(blob)
        pointer = int(sid_pointer or 0)
        if not blob_address <= pointer < blob_address + used:
            raise BrokerClientUnverified(f"{label} SID pointer leaves the returned buffer")
        local = pointer - blob_address
        if local + 8 > used:
            raise BrokerClientUnverified(f"{label} SID header leaves the returned buffer")
        header = bytes(blob[local:local + 8])
        revision, subauthority_count = header[0], header[1]
        if revision != 1 or subauthority_count > 15:
            raise BrokerClientUnverified(f"{label} SID header is not parseable")
        if local + 8 + 4 * subauthority_count > used:
            raise BrokerClientUnverified(f"{label} SID does not fit the returned buffer")
        text = C.c_wchar_p()
        if not self._fn["ConvertSidToStringSidW"](pointer, C.byref(text)):
            raise BrokerClientUnverified(f"ConvertSidToStringSidW({label}) failed")
        try:
            value = str(text.value or "")
        finally:
            surviving = self._fn["LocalFree"](text)
        if surviving:
            # LocalFree answers NULL on success and the block's own address
            # when the release failed.  A failed release leaves the block
            # allocated on purpose -- no code path here releases a pointer a
            # second time over an unknown heap state -- and the identity that
            # needed the text is refused instead of carried on uncertain.
            self._retain_failed_local_free(label, surviving, text)
            raise BrokerClientUnverified(
                f"{label} SID string block survived LocalFree")
        if not value:
            raise BrokerClientUnverified(f"{label} SID did not resolve to text")
        return value

    def _token_sid_array(self, token: Any, info_class: int, label: str) -> list[str]:
        """Read one SID_AND_ATTRIBUTES array (TOKEN_GROUPS / TOKEN_RESTRICTED_SIDS).

        Both classes share the COUNT_AND_SID_AND_ATTRIBUTES layout, so they share
        the walk: same bounds, same in-blob pointer validation, same failure
        semantics.

        Emptiness is only ever reported when the structure really was read: a
        readable count of zero yields [].  A failed, unbounded or unsupported
        query is a verification failure and never an empty list, because an
        unreadable restriction list must not be mistaken for an unconstrained
        token -- that is exactly how a service whose restriction was dropped
        would otherwise keep serving.
        """
        return [sid for sid, _attributes in self._sid_array_entries(token, info_class, label)]

    def _sid_array_entries(self, token: Any, info_class: int,
                           label: str) -> list[tuple[str, int]]:
        """One trusted SID_AND_ATTRIBUTES walk returning (sid, attributes) rows.

        The attributes are read from the same buffer copy the SID pointers were
        validated against, so an entry's kernel-reported SE_GROUP_* bits always
        describe the exact structure GetTokenInformation handed back - never a
        second, possibly different snapshot of the token.
        """
        C = ctypes
        size = C.c_uint32(0)
        if self._fn["GetTokenInformation"](token, info_class, None, 0, C.byref(size)):
            # A size probe that succeeds would report a zero-length structure,
            # which no SID array can be; refuse instead of assuming a size.
            raise BrokerClientUnverified(
                f"GetTokenInformation({label}) size probe unexpectedly succeeded")
        probe_error = int(self.last_error())
        if not 0 < size.value <= 1024 * 1024:
            raise BrokerClientUnverified(
                f"{label} size is not bounded: {probe_error} "
                f"(error {self.ERROR_INVALID_PARAMETER} means the class was not readable)")
        blob = C.create_string_buffer(size.value)
        if not self._fn["GetTokenInformation"](token, info_class, blob, size, C.byref(size)):
            raise BrokerClientUnverified(
                f"GetTokenInformation({label}) failed: {int(self.last_error())}")
        used = int(size.value)
        # Same pin as the TOKEN_USER fill: the return length may never exceed
        # the allocation handed to the call, or the count/array walk below
        # would bound itself against a range this reader never allocated.
        # create_string_buffer(n) has sizeof exactly n.
        if used > C.sizeof(blob):
            raise BrokerClientUnverified(
                f"{label} return length {used} exceeds the "
                f"allocated {C.sizeof(blob)} bytes")
        if used < 4:
            raise BrokerClientUnverified(f"{label} buffer is too short for a count")
        count = int.from_bytes(bytes(blob[:4]), "little")
        if count == 0:
            return []
        if not 0 < count <= 1024:
            raise BrokerClientUnverified(f"{label} count is not bounded")
        entry_size, offset = self._sid_array_layout(count, used, label)
        entries: list[tuple[str, int]] = []
        for index in range(count):
            entry_address = C.addressof(blob) + offset + index * entry_size
            structure = C.cast(C.c_void_p(entry_address),
                               C.POINTER(self._SID_AND_ATTRIBUTES)).contents
            sid_pointer = int(structure.Sid or 0)
            if not sid_pointer:
                raise BrokerClientUnverified(f"{label} entry has a null SID")
            entries.append((self._sid_in_blob(blob, used, sid_pointer, label),
                            int(structure.Attributes)))
        return entries

    def _token_restricted_sids(self, token: Any) -> list[str]:
        """TOKEN_RESTRICTED_SIDS: TokenRestrictedSids is class 11, always readable.

        A RESTRICTED (3) service token answers with the service SID plus the
        SERVICE_SID_INFO write well-known SID; an UNRESTRICTED (1) token answers
        with a readable GroupCount of zero.  Anything else -- an error, an
        unreadable size, a truncated array -- is refused here rather than
        reported as an empty list, so no caller can read a failed query as
        "this token carries no restrictions".
        """
        return self._token_sid_array(token, self.TOKEN_RESTRICTED_SIDS,
                                     "TOKEN_RESTRICTED_SIDS")

    def _token_group_entries(self, token: Any) -> tuple[list[str], list[str]]:
        """TOKEN_GROUPS read once: SIDs plus the kernel's enable/deny attributes.

        A LocalSystem service keeps its per-service SID here.  The single walk
        yields both the full SID list and the enabled subset: an entry counts
        as enabled only when the kernel set SE_GROUP_ENABLED on it and did not
        mark it SE_GROUP_USE_FOR_DENY_ONLY.  An entry missing SE_GROUP_ENABLED
        is present but not currently usable, and a deny-only entry can never
        authorize anything no matter what its other bits claim.  Both lists
        come from the same buffer, so a consumer that compares them is
        comparing one measurement, not two token snapshots.

        TOKEN_GROUPS always exists for a process token, so a query that cannot
        be read is refused; an empty list requires a readable count of zero.
        A truncated, out-of-range or malformed array raises here, and that
        refusal - not a partial answer - is what the caller receives.
        """
        entries = self._sid_array_entries(token, self.TOKEN_GROUPS, "TOKEN_GROUPS")
        sids = [sid for sid, _attributes in entries]
        enabled = [sid for sid, attributes in entries
                   if attributes & self.SE_GROUP_ENABLED
                   and not attributes & self.SE_GROUP_USE_FOR_DENY_ONLY]
        return sids, enabled

    def _token_elevation(self, token: Any) -> bool:
        """TokenElevation (class 20) read through its own fixed-size structure.

        TOKEN_ELEVATION is one DWORD, so the call is issued with exactly
        sizeof(TOKEN_ELEVATION) storage and accepted only when the kernel reports
        that same extent back; a 2-byte or 8-byte answer means a different
        structure was read and is refused.  Only the documented BOOLEAN values 0
        and 1 are accepted: any other non-zero value is not treated as elevated.

        Elevation is measured, never inferred.  A failed query, an unreported
        extent or an out-of-range value raises: the identity read carries no
        token_elevation key at all in that case, so no consumer can mistake an
        unreadable class for either answer.  This observation changes no
        admission decision in this module; it exists so a cross-process receipt
        reader can ask for elevation instead of assuming it.
        """
        C = ctypes
        block = _TOKEN_ELEVATION()
        needed = C.c_uint32(0)
        if not self._fn["GetTokenInformation"](token, self.TOKEN_ELEVATION, C.byref(block),
                                               C.sizeof(block), C.byref(needed)):
            raise BrokerClientUnverified(
                "GetTokenInformation(TOKEN_ELEVATION) failed: %d" % int(self.last_error()))
        used = int(needed.value)
        if used != C.sizeof(_TOKEN_ELEVATION):
            raise BrokerClientUnverified(
                f"TOKEN_ELEVATION extent is not one DWORD: {used}")
        value = int(block.TokenIsElevated)
        if value not in (0, 1):
            raise BrokerClientUnverified(f"TOKEN_ELEVATION is not a 0/1 BOOLEAN: {value}")
        return bool(value)

    def lookup_service_sid(self, service_name: str) -> str:
        C = ctypes
        name = self._wide("NT SERVICE\\" + service_name)
        sid = C.create_string_buffer(68)
        sid_size, domain_size, use = C.c_uint32(68), C.c_uint32(1), C.c_uint32(0)
        domain = C.create_unicode_buffer(1)
        if not self._fn["LookupAccountNameW"](None, name, sid, C.byref(sid_size),
                                              domain, C.byref(domain_size), C.byref(use)):
            error = C.get_last_error()
            if error == 122:
                domain = C.create_unicode_buffer(max(1, domain_size.value))
                sid_size = C.c_uint32(68)
                if not self._fn["LookupAccountNameW"](None, name, sid, C.byref(sid_size),
                                                      domain, C.byref(domain_size),
                                                      C.byref(use)):
                    raise LookupError(f"LookupAccountNameW failed: {C.get_last_error()}")
            else:
                raise LookupError(f"LookupAccountNameW failed: {error}")
        text = C.c_wchar_p()
        if not self._fn["ConvertSidToStringSidW"](sid, C.byref(text)):
            raise LookupError("ConvertSidToStringSidW failed")
        try:
            value = str(text.value or "")
        finally:
            surviving = self._fn["LocalFree"](text)
        if surviving:
            self._retain_failed_local_free("service SID", surviving, text)
            raise LookupError("service SID string block survived LocalFree")
        return value

    def _service_descriptor(self, service: Any) -> Any:
        """READ_CONTROL read of the service object's own security descriptor.

        The descriptor is allocated by the callee, so it is released with
        LocalFree on every path: a failed GetSecurityInfo must not leak the
        block it may already have handed back, and the caller may not use the
        value before the documented ERROR_SUCCESS check.
        """
        C = ctypes
        descriptor = C.c_void_p()
        status = int(self._fn["GetSecurityInfo"](service, self.SE_SERVICE,
                                                 self.OWNER_GROUP_DACL_QUERY,
                                                 None, None, None, None,
                                                 C.byref(descriptor)))
        if status != 0:
            if descriptor:
                # fatal=False: the status code is the proven failure and must
                # reach the caller, so the unproven free is retained and
                # recorded rather than raised over it.  Either way this path
                # returns no descriptor and nothing retries the free.
                self._local_free_checked("service descriptor", descriptor, fatal=False)
            raise LookupError("GetSecurityInfo(SE_SERVICE) failed: %d" % status)
        if not descriptor:
            raise LookupError("GetSecurityInfo returned no service descriptor")
        return descriptor

    def _scm_connection(self) -> Any:
        """Open the SCM database once per identity api and retain the handle.

        Every identity read needs the database handle, so opening and closing it
        per call re-creates the same object thousands of times over a service
        lifetime without ever holding the thing the pins were taken against.
        One handle is opened with SC_MANAGER_CONNECT (the only right the query
        needs), reused for every OpenServiceW, and closed by close().
        """
        cached = getattr(self, "_scm", None)
        if cached is None:
            cached = self._fn["OpenSCManagerW"](None, None, NATIVE_SC_MANAGER_RIGHTS)
            if not cached:
                raise LookupError("OpenSCManagerW failed")
            self._scm = cached
        return cached

    def close(self) -> None:
        """Release the SCM handle this api retained; idempotent."""
        cached = getattr(self, "_scm", None)
        if cached is not None:
            self._scm = None
            self._fn["CloseServiceHandle"](cached)

    def _open_service(self, service_name: str, access: int) -> Any:
        service = self._fn["OpenServiceW"](self._scm_connection(), self._wide(service_name),
                                          access)
        if not service:
            raise LookupError("OpenServiceW failed for right %d" % access)
        return service

    def service_config(self, service_name: str) -> dict[str, Any]:
        C = ctypes
        service = self._open_service(service_name, SERVICE_QUERY_CONFIG)
        try:
            buffer = C.create_string_buffer(MAX_SCM_CONFIG_BUFFER)
            needed = C.c_uint32(0)
            if not self._fn["QueryServiceConfigW"](service, buffer, len(buffer),
                                                   C.byref(needed)):
                raise LookupError("QueryServiceConfigW failed: Win32 error %d" % self.last_error())

            config = QUERY_SERVICE_CONFIGW.from_buffer_copy(buffer, 0)
            dependencies = []
            if config.lpDependencies:
                # pcbBytesNeeded may remain zero on success; then the supplied
                # allocation is the hard bound for every pointer read.
                used = int(needed.value) or len(buffer)
                base = C.addressof(buffer)
                offset = int(config.lpDependencies) - base
                if (used > len(buffer) or used < C.sizeof(QUERY_SERVICE_CONFIGW)
                        or offset < C.sizeof(QUERY_SERVICE_CONFIGW) or offset % 2
                        or offset + 2 > used):
                    raise LookupError("service dependencies pointer is outside the query buffer")
                raw = bytes(buffer[offset:used])
                start = 0
                terminated = False
                for index in range(0, len(raw) - 1, 2):
                    if raw[index:index + 2] == b"\0\0":
                        if index == start:
                            terminated = True
                            break
                        try:
                            dependencies.append(raw[start:index].decode("utf-16-le", "strict"))
                        except UnicodeDecodeError as error:
                            raise LookupError("invalid service dependency UTF-16") from error
                        start = index + 2
                if not terminated:
                    raise LookupError("unterminated service dependencies")
            command_line = str(config.lpBinaryPathName or "")
            parsed_image = parse_service_binary_path(command_line)
            return {"service_type": int(config.dwServiceType),
                    "start_type": int(config.dwStartType),
                    "error_control": int(config.dwErrorControl),
                    "service_command_line": command_line,
                    "service_command_line_sha256": hashlib.sha256(
                        command_line.encode("utf-8")).hexdigest(),
                    "image_path": parsed_image or "",
                    "start_name": str(config.lpServiceStartName or ""),
                    "display_name": str(config.lpDisplayName or ""),
                    "dependencies": dependencies,
                    "load_order_group": str(config.lpLoadOrderGroup or ""),
                    "tag_id": int(config.dwTagId)}
        finally:
            self._fn["CloseServiceHandle"](service)

    def service_sid_type(self, service_name: str) -> int:
        """SCM sid_type via QUERY_SERVICE_SID_INFO (0/1/3 = none/unrestricted/restricted)."""
        C = ctypes
        service = self._open_service(service_name, SERVICE_QUERY_CONFIG)
        try:
            buffer = C.create_string_buffer(64)
            needed = C.c_uint32(0)
            if not self._fn["QueryServiceConfig2W"](service,
                                                    SERVICE_CONFIG_SERVICE_SID_INFO,
                                                    buffer, len(buffer), C.byref(needed)):
                raise LookupError("QueryServiceConfig2W(SID_INFO) failed")
            return int(int.from_bytes(bytes(buffer[:4]), "little"))
        finally:
            self._fn["CloseServiceHandle"](service)

    def service_running_pid(self, service_name: str) -> int:
        C = ctypes
        service = self._open_service(service_name, SERVICE_QUERY_STATUS)
        try:
            status = C.create_string_buffer(SERVICE_STATUS_PROCESS_SIZE)
            needed = C.c_uint32(0)
            if not self._fn["QueryServiceStatusEx"](service, SC_STATUS_PROCESS_INFO,
                                                    status, len(status), C.byref(needed)):
                raise LookupError("QueryServiceStatusEx failed")
            if int(needed.value) != SERVICE_STATUS_PROCESS_SIZE:
                raise LookupError("SERVICE_STATUS_PROCESS size is not the fixed layout")
            # dwCurrentState is at offset 4 and dwProcessId at 28, so reading [4:8]
            # returns the state (4 while running) as if it were a PID.  The state is
            # checked too: a service that is not RUNNING has no authoritative process
            # identity for a pipe peer to be bound to.
            state, pid = _service_status_process(bytes(status))
            if state != SERVICE_RUNNING:
                raise LookupError("service is not running: state %d" % state)
            if not 0 < pid < 2 ** 32:
                raise LookupError("SERVICE_STATUS_PROCESS dwProcessId is unusable")
            return pid
        finally:
            self._fn["CloseServiceHandle"](service)

    # SE_OBJECT_TYPE (accctrl.h).  The value names the KIND of object the handle
    # refers to, and the documented numbering is UNKNOWN=0, FILE=1, SERVICE=2,
    # PRINTER=3, REGISTRY_KEY=4, LMSHARE=5, KERNEL=6.  A named pipe is a FILE
    # object: the named-pipe security documentation reads its DACL with
    # GetSecurityInfo and wireguard-tools' src/ipc-uapi-windows.h passes
    # SE_FILE_OBJECT for exactly its named-pipe handle.  OpenServiceW hands back
    # a SERVICE object.  The previous (6, 5) pair asked the kernel-object and
    # LANSHARE parsers about a pipe and a service respectively, which is only
    # incidentally successful, so the digest could describe the wrong object.
    SE_FILE_OBJECT = 1
    SE_SERVICE = 2
    # SECURITY_DESCRIPTOR control bits (winnt.h).
    SE_SELF_RELATIVE = 0x00008000
    SECURITY_SACL_PRESENT = 0x00000010
    # SECURITY_INFORMATION for a read: OWNER(0x1) | GROUP(0x2) | DACL(0x4).  The
    # high bits are PROTECTED/UNPROTECTED_DACL flags, which are set-request
    # modifiers, never query bits.
    OWNER_GROUP_DACL_QUERY = 0x00000001 | 0x00000002 | 0x00000004
    # GetFileSecurity answers a size probe only after failing the NULL-buffer
    # call with this code; any other failure is a refusal to read, not a hint.
    ERROR_INSUFFICIENT_BUFFER = 122
    # A self-relative owner/group/DACL descriptor for one install-owned object is
    # a few hundred bytes.  This ceiling bounds the allocation the kernel can
    # induce through a size value it just returned.
    FILE_SECURITY_MAX_BYTES = 131_072
    # A durable ledger DACL may carry inherited ACEs for many principals, so the
    # ACL reader keeps its own (still finite) allocation ceiling.
    ACL_QUERY_MAX_BYTES = 1_048_576

    def _command_line_text(self) -> str:
        """The launch command of this process as a pointer read, never a guess.

        GetCommandLineW answers a pointer into this process' own command-line
        block.  A null answer means the question could not be answered at all, so
        it is reported as unknown rather than read as an empty command line that
        would simply look like a missing switch.
        """
        address = self._fn["GetCommandLineW"]()
        if not isinstance(address, int) or not address:
            raise BrokerEffectUnknown("HOST_BROKER_COMMAND_LINE_UNAVAILABLE",
                                      cause_code="GetCommandLineW")
        return str(ctypes.wstring_at(address))

    def command_line_sha256(self) -> str:
        return hashlib.sha256(self._command_line_text().encode("utf-8")).hexdigest()

    def command_line(self) -> str:
        """This process' own launch command, straight from its own image block.

        The barrier decision is made from what the SCM actually started this
        process with, never from a config string another start could have used.
        """
        return self._command_line_text()

    _FILETIME = FILETIME
    _BY_HANDLE_FILE_INFORMATION = BY_HANDLE_FILE_INFORMATION
    _FILE_ID_INFO = FILE_ID_INFO
    # winbase.h FILE_INFO_BY_HANDLE_CLASS: FileIdInfo.  The only class that
    # names the object by its full 64-bit volume serial and full 128-bit
    # file id; the legacy GetFileInformationByHandle index pair truncates
    # NTFS 128-bit ids and the volume serial to 32 bits, so distinct objects
    # can collide in the truncated identity (Bug 12).
    FILE_INFO_FILE_ID_INFO = 18

    def identity_from_handle(self, handle: Any) -> tuple[int, int, int, str]:
        """(volume serial, file id, attributes, resolved final path).

        The identity is read from the object the handle already denotes, not
        from whatever the path happens to resolve to now.  A reparse point is
        refused rather than followed, so a symlink or junction cannot stand in
        for the pinned OperationStore or the claim ledger.

        The object numbers are FILE_ID_INFO numbers: GetFileInformationByHandleEx
        with class FileIdInfo (18) returns the full 64-bit volume serial and
        the full 128-bit file id little-endian.  When that export is bound, a
        failed FileIdInfo read is a hard LookupError carrying the kernel error:
        there is no fallback to the truncated 32-bit serial / 64-bit index
        pair, because a truncated identity can name two distinct objects.  The
        legacy GetFileInformationByHandle read is still taken for the
        attributes the reparse check needs, and only a call table that does
        not carry the Ex key at all (a synthetic offline fixture) uses the
        legacy identity numbers.
        """
        C = ctypes
        info = self._BY_HANDLE_FILE_INFORMATION()
        if not self._fn["GetFileInformationByHandle"](handle, C.byref(info)):
            raise LookupError(f"GetFileInformationByHandle failed: {self.last_error()}")
        attributes = int(info.dwFileAttributes)
        if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise LookupError("path resolves to a reparse point")
        fn_ex = self._fn.get("GetFileInformationByHandleEx")
        if fn_ex is not None:
            file_id_info = self._FILE_ID_INFO()
            # The class and size are plain ints: the declared argtypes convert
            # them for the real DLL, and an offline stand-in can read them
            # directly.  byref() hands the kernel the 24-byte struct itself.
            if not fn_ex(
                    handle, self.FILE_INFO_FILE_ID_INFO,
                    C.byref(file_id_info), C.sizeof(file_id_info)):
                raise LookupError("GetFileInformationByHandleEx(FileIdInfo) failed: "
                                  + str(self.last_error()))
            volume_serial = int(file_id_info.VolumeSerialNumber)
            file_id = int.from_bytes(bytes(file_id_info.FileId), "little")
        else:
            # Legacy identity numbers only for a call table without the Ex
            # key: production _native_table() binds every NATIVE_EXPORTS
            # entry and configure_broker_native_signatures refuses a table
            # that lacks it, so this branch exists for offline fixtures.
            volume_serial = int(info.dwVolumeSerialNumber)
            file_id = int((int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow))
        buffer = C.create_unicode_buffer(4096)
        length = int(self._fn["GetFinalPathNameByHandleW"](handle, buffer, 4096, 0))
        if not 0 < length < 4096:
            raise LookupError("final path could not be resolved")
        return (volume_serial, file_id, attributes, buffer.value)

    def open_pinned_handle(self, path: str) -> tuple[Any, tuple[int, int, int, str]]:
        """Open the share-checked, delete-denying pin for one durable object.

        Two properties must hold together, per [MS-FSA] 2.1.5.1.2.2, and the
        call is built so that they do:

        * GrantedAccess contains a share-checked class (PINNED_PIN_ACCESS).  An
          attribute-only handle is skipped by the sharing algorithm in both
          directions, so it would be admitted beside any earlier handle while
          also refusing nothing afterwards - it would look like a pin and be
          worth nothing.  Asking for read data makes the pin visible to the
          check, which is what makes the next point real.
        * dwShareMode is PINNED_FILE_SHARE, deliberately without
          FILE_SHARE_DELETE, so any later open that requests DELETE - which is
          what rename and unlink need - is refused while this handle is open.
          The pinned path therefore cannot be re-pointed at another file, and a
          swap-then-swap-back race cannot slip between an ACL read and a use.

        The same rule cuts the other way: this open is itself refused while any
        other live open on that object was granted DELETE without sharing
        DELETE.  That refusal is the proof this pin requires and must not be
        bought back by adding FILE_SHARE_DELETE, which would remove the
        anti-replace property.  A caller that must cross such a handle uses
        open_metadata_bridge_handle first: the bridge keeps the object alive,
        the DELETE-granted handle is closed by its own owner, and the bridge
        handle is then compared with this handle by verify_bridge_continuity, so
        a path re-pointing in the gap is a mismatch rather than a silent
        adoption.

        The identity comes from this handle.  The caller must keep the handle
        open for as long as it treats the path as an authority.
        """
        C = ctypes
        self._ancestor_chain_is_plain(path)
        handle = self._fn["CreateFileW"](self._wide(path), PINNED_PIN_ACCESS, PINNED_FILE_SHARE,
                                        None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
        if not handle or handle == C.c_void_p(-1).value:
            raise LookupError("CreateFileW(share-checked access, no-delete share) failed: "
                              + str(self.last_error()))
        try:
            return handle, self.identity_from_handle(handle)
        except BaseException:
            self._close_handle(handle)
            raise

    def open_metadata_bridge_handle(self, path: str) -> tuple[Any, tuple[int, int, int, str]]:
        """Take the share-exempt bridge that keeps one object alive.

        METADATA_BRIDGE_ACCESS grants no data/execute/delete class, so the
        sharing algorithm neither checks this open against anything nor lets
        this open refuse anything: it is admitted beside a retained DELETE
        handle and it does not obstruct the pin that follows.  It is NOT a pin
        and never a security claim - its whole value is that the object it
        names stays alive (and keeps its volume+file id) while the caller
        closes another owner's DELETE-granted handle and re-acquires the object
        under PINNED_PIN_ACCESS.  The caller must then pass the returned
        handle to verify_bridge_continuity while it is still open, and close it
        itself.
        """
        C = ctypes
        self._ancestor_chain_is_plain(path)
        handle = self._fn["CreateFileW"](self._wide(path), METADATA_BRIDGE_ACCESS,
                                         FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                         None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
        if not handle or handle == C.c_void_p(-1).value:
            raise LookupError("CreateFileW(metadata bridge) failed: " + str(self.last_error()))
        try:
            return handle, self.identity_from_handle(handle)
        except BaseException:
            self._close_handle(handle)
            raise

    def verify_bridge_continuity(self, bridge_handle: Any, pinned_handle: Any) -> tuple:
        """Compare a live bridge with the share-checked pin of the same object.

        Both identities are read from handles, never from the path, so a
        rename/replace that happened between closing the DELETE-granted create
        handle and taking the pin by path shows up here as a difference in
        volume serial, file id, attributes or final path.  Any difference is a
        hard refusal: the caller must stop as UNKNOWN and must not write.
        """
        bridge = self.identity_from_handle(bridge_handle)
        pinned = self.identity_from_handle(pinned_handle)
        if bridge != pinned:
            raise LookupError("pinned object differs from the retained metadata bridge")
        return pinned

    def _ancestor_chain_is_plain(self, path: str) -> None:
        """
        Refuse a pinned object whose directory chain runs through a reparse point.

        CreateFileW follows reparse points, so a junction above the leaf makes the
        pinned text name an object whose descriptor and file id nobody pinned.
        Win32 has no open-relative-to-parent, so every ancestor prefix is probed
        with GetFileAttributesW, which reports the reparse attribute instead of
        following it, and a failed probe is refused rather than read as clean.
        This is defence in depth beside the retained delete-denying handle and the
        pinned descriptors: the scan itself leaves a window, which is exactly why
        the ledger and store DACLs must refuse write access to every principal
        other than the broker (see verify_ledger_acl).
        """
        drive = (len(path) >= 3 and path[1] == ":" and path[0].isalpha()
                 and path[2] in "/\\")
        root = path[:3] if drive else path[:1]
        separator = "\\" if drive or "\\" in path else "/"
        parts = [part for part in re.split(r"[/\\]", path[3:] if drive else path[1:]) if part]
        current = root
        for part in parts[:-1]:
            current = current.rstrip("/\\") + separator + part
            attributes = int(self._fn["GetFileAttributesW"](self._wide(current)))
            if attributes == INVALID_FILE_ATTRIBUTES:
                raise LookupError("GetFileAttributesW(" + current + ") failed: " + str(self.last_error()))
            if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                raise LookupError("pinned path ancestor " + current + " is a reparse point")

    def close_pinned_handle(self, handle: Any) -> None:
        """Close a retained pin, reporting a failed close instead of dropping it.

        A false from CloseHandle leaves the disposition of that handle value
        unknown: pretending success would let a teardown claim the durable object
        was released, and a blind retry could close an unrelated handle the OS has
        already re-used.  The caller keeps ownership and reports UNKNOWN.
        """
        if not self._fn["CloseHandle"](handle):
            raise LookupError("CloseHandle failed: " + str(self.last_error()))

    def file_identity(self, path: str) -> tuple[int, int, int, str]:
        """One-shot by-path probe with the same sharing as the retained handle."""
        handle, identity = self.open_pinned_handle(path)
        self._close_handle(handle)
        return identity

    class _FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_int32)]

    # winbase.h FILE_INFO_BY_HANDLE_CLASS: FileDispositionInfo.
    FILE_INFO_FILE_DISPOSITION = 2

    def open_delete_retained_handle(self, path: str) -> tuple[Any, tuple[int, int, int, str]]:
        """Open an existing object with DELETE retained and sharing only READ.

        Only an audited teardown uses this.  While the handle is open no other
        principal can delete, rename or write that directory entry, so the
        identity read from this handle cannot drift away from the object the
        delete is marked on.  That is the property a close-then-unlink-by-path
        sequence cannot provide.
        """
        C = ctypes
        self._ancestor_chain_is_plain(path)
        handle = self._fn["CreateFileW"](self._wide(path), DELETE_RIGHT | READ_ATTRIBUTES,
                                         FILE_SHARE_READ, None, OPEN_EXISTING,
                                         FILE_FLAG_BACKUP_SEMANTICS, None)
        if not handle or handle == C.c_void_p(-1).value:
            raise LookupError("CreateFileW(DELETE, read-share only) failed: "
                              + str(self.last_error()))
        try:
            return handle, self.identity_from_handle(handle)
        except BaseException:
            try:
                self.close_pinned_handle(handle)
            except BaseException:
                pass
            raise

    def mark_disposition_delete(self, handle: Any, *, delete: bool = True) -> None:
        """Mark the handle's object for removal when the last handle closes.

        The request names an object the caller already holds, never a pathname, and
        delete=False clears an earlier mark.  Either outcome is a kernel result this
        caller must inspect: an unverified teardown stays UNKNOWN.
        """
        C = ctypes
        info = self._FILE_DISPOSITION_INFO()
        info.DeleteFile = 1 if delete else 0
        if not self._fn["SetFileInformationByHandle"](
                handle, C.c_int32(self.FILE_INFO_FILE_DISPOSITION),
                C.byref(info), C.c_uint32(C.sizeof(info))):
            raise LookupError("SetFileInformationByHandle(FileDispositionInfo) failed: "
                              + str(self.last_error()))

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [("AceCount", ctypes.c_uint32), ("AclBytesInUse", ctypes.c_uint32),
                    ("AclBytesFree", ctypes.c_uint32)]

    def _file_security_block(self, path: str, *, max_bytes: int | None = None):
        """Read one file security descriptor into an allocation this caller owns.

        GetFileSecurityW is a two-call API, and each call answers for itself:
        the NULL-buffer probe must fail with ERROR_INSUFFICIENT_BUFFER (or
        succeed) before its size is believed, an unbounded or zero size never
        reaches create_string_buffer, and the fill call must both succeed and
        report a length that fits inside the allocation that probe produced.  The
        previous code allocated whatever the probe named, ignored whether either
        call succeeded, and hashed/parsed up to the second returned length even
        when that length exceeded the buffer actually held, which turns a
        truncated or inconsistent descriptor into a digest or an ACE list that
        merely looks like a measurement.  The verified length and its buffer are
        returned together so no later step can widen them.
        """
        C = ctypes
        limit = int(self.FILE_SECURITY_MAX_BYTES if max_bytes is None else max_bytes)
        wanted = C.c_uint32(0)
        probe = self._fn["GetFileSecurityW"](self._wide(path), self.OWNER_GROUP_DACL_QUERY,
                                             None, 0, C.byref(wanted))
        if not probe and int(self.last_error()) != self.ERROR_INSUFFICIENT_BUFFER:
            raise LookupError("GetFileSecurityW size probe failed: " + str(self.last_error()))
        if not 20 <= int(wanted.value) <= limit:
            raise LookupError("security descriptor size probe is unbounded")
        allocated = int(wanted.value)
        buffer = C.create_string_buffer(allocated)
        written = C.c_uint32(0)
        if not self._fn["GetFileSecurityW"](self._wide(path), self.OWNER_GROUP_DACL_QUERY,
                                            buffer, allocated, C.byref(written)):
            raise LookupError(f"GetFileSecurityW failed: {self.last_error()}")
        used = int(written.value)
        if not 20 <= used <= allocated:
            raise LookupError("GetFileSecurityW reported a descriptor length outside the "
                              "buffer it was given")
        return buffer, used

    def security_acl(self, path: str) -> dict[str, Any]:
        """Owner plus the DACL ACEs of a pinned durable object.

        GetAce hands back a pointer into the ACL; the ACCESS_ALLOWED_ACE layout
        is header (type, flags, size) at offset 0, AccessMask at 4 and the SID
        at offset 8.  The ACE count comes from GetAclInformation, and every SID
        is rendered with ConvertSidToStringSidW so the caller can decide which
        principals may write.
        """
        C = ctypes
        buffer, _size = self._file_security_block(path, max_bytes=self.ACL_QUERY_MAX_BYTES)
        return self._acl_from_descriptor(C.cast(buffer, C.c_void_p))

    def _acl_from_descriptor(self, descriptor: Any) -> dict[str, Any]:
        """Owner, group and ordered DACL ACEs of a security descriptor."""
        C = ctypes
        owner, owner_defaulted = C.c_void_p(), C.c_int32(0)
        if not self._fn["GetSecurityDescriptorOwner"](descriptor, C.byref(owner),
                                                      C.byref(owner_defaulted)):
            raise LookupError(f"GetSecurityDescriptorOwner failed: {self.last_error()}")
        group, group_defaulted = C.c_void_p(), C.c_int32(0)
        if not self._fn["GetSecurityDescriptorGroup"](descriptor, C.byref(group),
                                                     C.byref(group_defaulted)):
            raise LookupError(f"GetSecurityDescriptorGroup failed: {self.last_error()}")
        present, defaulted = C.c_int32(0), C.c_int32(0)
        dacl = C.c_void_p()
        if not self._fn["GetSecurityDescriptorDacl"](descriptor, C.byref(present),
                                                     C.byref(dacl), C.byref(defaulted)):
            raise LookupError(f"GetSecurityDescriptorDacl failed: {self.last_error()}")
        info = self._ACL_SIZE_INFORMATION()
        aces: list[tuple[int, int, int, str]] = []
        if present.value and dacl:
            if not self._fn["GetAclInformation"](dacl, C.byref(info), C.sizeof(info), 2):
                raise LookupError(f"GetAclInformation failed: {self.last_error()}")
            if not 0 <= info.AceCount <= 4096:
                raise LookupError("ACE count is unbounded")
            for index in range(int(info.AceCount)):
                entry = C.c_void_p()
                if not self._fn["GetAce"](dacl, index, C.byref(entry)):
                    raise LookupError(f"GetAce failed: {self.last_error()}")
                if not entry:
                    raise LookupError("GetAce returned a null ACE")
                # ctypes c_void_p has no arithmetic, so the ACE offsets are
                # taken from the integer address; ACCESS_ALLOWED_ACE is
                # [type:1][flags:1][size:2][AccessMask:4][Sid:*].
                base = int(entry.value or 0)
                header = C.cast(C.c_void_p(base), C.POINTER(C.c_uint8))
                ace_type, flags = int(header[0]), int(header[1])
                size = int(header[2]) | (int(header[3]) << 8)
                if not 4 <= size <= 65_536:
                    raise LookupError("ACE size is unbounded")
                mask = int.from_bytes(C.string_at(base + 4, 4), "little")
                sid = C.c_void_p(base + 8)
                text = C.c_wchar_p()
                if not self._fn["ConvertSidToStringSidW"](sid, C.byref(text)):
                    raise LookupError(f"ConvertSidToStringSidW failed: {self.last_error()}")
                try:
                    rendered = str(text.value or "")
                finally:
                    surviving = self._fn["LocalFree"](text)
                if surviving:
                    self._retain_failed_local_free("ACE SID", surviving, text)
                    raise LookupError("ACE SID string block survived LocalFree")
                aces.append((ace_type, mask, flags, rendered))
        return {"owner": self._sid_text(owner), "group": self._sid_text(group),
                "dacl_present": bool(present.value), "aces": aces}

    def _sid_text(self, sid: Any) -> str:
        C = ctypes
        if not sid:
            return ""
        text = C.c_wchar_p()
        if not self._fn["ConvertSidToStringSidW"](sid, C.byref(text)):
            raise LookupError(f"ConvertSidToStringSidW failed: {self.last_error()}")
        try:
            value = str(text.value or "")
        finally:
            surviving = self._fn["LocalFree"](text)
        if surviving:
            self._retain_failed_local_free("SID", surviving, text)
            raise LookupError("SID string block survived LocalFree")
        return value

    def is_container(self, path: str) -> bool:
        """True only when the native attribute read reports a directory.

        The ledger-directory ACE gate may accept OBJECT_INHERIT|CONTAINER_INHERIT
        only for an object this process proved is a container, because that is the
        ACE the approved install uses to push the closed policy onto the claim
        ledger, its binding and the transient SQLite journal.  A failed
        GetFileAttributesW raises instead of returning False, so an unreadable
        object is reported as unproven rather than quietly read as a plain file
        whose inheritable ACEs would then be refused (or, worse, accepted on the
        wrong object).
        """
        attributes = int(self._fn["GetFileAttributesW"](self._wide(path)))
        if attributes == INVALID_FILE_ATTRIBUTES:
            raise LookupError("GetFileAttributesW(" + path + ") failed: "
                              + str(self.last_error()))
        return bool(attributes & FILE_ATTRIBUTE_DIRECTORY)

    def file_security_sha256(self, path: str) -> str:
        buffer, used = self._file_security_block(path)
        return canonical_security_descriptor_sha256(bytes(buffer[:used]))

    def _self_relative_sha256(self, descriptor: Any) -> str:
        """Canonical digest of a security descriptor returned by GetSecurityInfo.

        The profile pins are produced by
        _windows_t037_native.canonical_security_descriptor_sha256 over a
        self-relative revision-1 descriptor, so the digest has to be taken over
        self-relative bytes.  Security functions other than MakeAbsoluteSD hand
        back a self-relative descriptor, and MakeSelfRelativeSD only accepts an
        absolute one, so the format is read from the descriptor itself with
        GetSecurityDescriptorControl: a self-relative block is hashed at its own
        GetSecurityDescriptorLength, and only an absolute descriptor is
        converted.  Hashing whichever layout happens to be present, or converting
        a self-relative block, is what makes one real object hash to three
        different values across components.
        """
        C = ctypes
        control = C.c_uint16(0)
        sacl_present = C.c_int32(0)
        if not self._fn["GetSecurityDescriptorControl"](descriptor, C.byref(control),
                                                        C.byref(sacl_present)):
            raise LookupError("GetSecurityDescriptorControl failed: "
                              + str(self.last_error()))
        if int(control.value) & self.SECURITY_SACL_PRESENT:
            raise LookupError("a SACL was reported although none was requested")
        if int(control.value) & self.SE_SELF_RELATIVE:
            length = int(self._fn["GetSecurityDescriptorLength"](descriptor))
            if not 20 <= length <= 131_072:
                raise LookupError("self-relative descriptor size is unbounded")
            block = (C.c_char * length).from_address(int(descriptor.value))
            return canonical_security_descriptor_sha256(bytes(block))
        needed = C.c_uint32(0)
        self._fn["MakeSelfRelativeSD"](descriptor, None, C.byref(needed))
        if not 20 <= int(needed.value) <= 131_072:
            raise LookupError("self-relative descriptor size is unbounded")
        buffer = C.create_string_buffer(int(needed.value))
        if not self._fn["MakeSelfRelativeSD"](descriptor, buffer, C.byref(needed)):
            raise LookupError("MakeSelfRelativeSD failed: " + str(self.last_error()))
        return canonical_security_descriptor_sha256(bytes(buffer[:needed.value]))

    def pipe_security_sha256(self, handle: Any) -> str:
        C = ctypes
        descriptor = C.c_void_p()
        # ERROR_SUCCESS is 0; the descriptor is allocated by the callee and
        # released with LocalFree below.
        # A named pipe handle is a FILE object for the security APIs (see the
        # SE_OBJECT_TYPE constants); SE_KERNEL_OBJECT would ask the wrong
        # parser about the handle.
        status = int(self._fn["GetSecurityInfo"](handle, self.SE_FILE_OBJECT,
                                                 self.OWNER_GROUP_DACL_QUERY, None, None,
                                                 None, None, C.byref(descriptor)))
        if status != 0:
            if descriptor:
                # The status code explains the refusal; the retained free is
                # recorded without replacing it.
                self._local_free_checked("pipe descriptor", descriptor, fatal=False)
            raise LookupError(f"GetSecurityInfo failed: {status}")
        if not descriptor:
            raise LookupError("GetSecurityInfo returned no descriptor")
        try:
            return self._self_relative_sha256(descriptor)
        finally:
            self._local_free_checked("pipe descriptor", descriptor)


    def service_security_sha256(self, service_name: str) -> str:
        """Canonical digest of the service object's own security descriptor.

        The handle is opened with READ_CONTROL only: that is the exact right
        Bootstrap grants the main ControlDaemon SID on the companion service
        (READ_CONTROL | SERVICE_QUERY_CONFIG | SERVICE_QUERY_STATUS = 0x20005),
        so verifying the pin never needs a mutating right.
        """
        service = self._open_service(service_name, READ_CONTROL_RIGHT)
        try:
            descriptor = self._service_descriptor(service)
            try:
                return self._self_relative_sha256(descriptor)
            finally:
                self._local_free_checked("service descriptor", descriptor)
        finally:
            self._fn["CloseServiceHandle"](service)

    def service_security_acl(self, service_name: str) -> dict[str, Any]:
        """Owner plus DACL ACEs of the service object, read with READ_CONTROL."""
        service = self._open_service(service_name, READ_CONTROL_RIGHT)
        try:
            descriptor = self._service_descriptor(service)
            try:
                return self._acl_from_descriptor(descriptor)
            finally:
                self._local_free_checked("service descriptor", descriptor)
        finally:
            self._fn["CloseServiceHandle"](service)

    def pipe_client_pid(self, handle: Any) -> int:
        C = ctypes
        pid = C.c_uint32(0)
        if not self._fn["GetNamedPipeClientProcessId"](handle, C.byref(pid)):
            raise LookupError(f"GetNamedPipeClientProcessId failed: {C.get_last_error()}")
        return int(pid.value)

    def pipe_server_pid(self, handle: Any) -> int:
        """GetNamedPipeServerProcessId: the transport-proven server side PID."""
        C = ctypes
        pid = C.c_uint32(0)
        if not self._fn["GetNamedPipeServerProcessId"](handle, C.byref(pid)):
            raise LookupError(f"GetNamedPipeServerProcessId failed: {C.get_last_error()}")
        return int(pid.value)

    PIPE_ACCEPT_WAIT_MS = 250
    PIPE_IO_WAIT_MS = 30_000
    # Bound for proving that a cancelled overlapped operation really
    # stopped before its event, OVERLAPPED block and buffer are released.
    CANCEL_CONFIRM_WAIT_MS = 2_000
    ERROR_IO_PENDING = 997
    ERROR_INVALID_PARAMETER = 87
    ERROR_PIPE_CONNECTED = 535
    ERROR_BROKEN_PIPE = 109
    ERROR_NO_DATA = 232
    ERROR_OPERATION_ABORTED = 995
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 258

    class _OVERLAPPED(ctypes.Structure):
        # winbase.h OVERLAPPED; the union is the Offset/OffsetHigh pair.
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32),
                    ("hEvent", ctypes.c_void_p)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", ctypes.c_uint32), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", ctypes.c_int32)]

    def create_pipe(self, pipe_name: str, sddl: str) -> Any:
        """Create the pinned pipe as the first, local-only instance.

        dwOpenMode carries duplex, FILE_FLAG_OVERLAPPED and
        FILE_FLAG_FIRST_PIPE_INSTANCE (the instance guard is an open-mode flag),
        dwPipeMode carries only PIPE_REJECT_REMOTE_CLIENTS, so every later
        connect/read/write can be cancelled when the SCM asks the service to
        stop while a second instance of the pinned name still fails, and the
        converted descriptor is released as soon as CreateNamedPipeW has
        consumed it.

        The release is verified, and an unproven release is NOT survivable here:
        the create call may already have produced the pinned first instance, so
        the only fail-closed answer is to retain that created HANDLE (never
        closed, never re-created, never served on) and end the attempt as
        UNKNOWN with safe_retry=false.  Returning the pipe and continuing to
        serve would let an unproven native bookkeeping result disappear behind
        a working-looking broker session.
        """
        C = ctypes
        security, sd_length = C.c_void_p(), C.c_uint32(0)
        if not self._fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"](
                self._wide(sddl), 1, C.byref(security), C.byref(sd_length)) or not security:
            raise WindowsBrokerError(
                "HOST_BROKER_PIPE_SDDL_FAILED", "pinned pipe SDDL could not be converted",
                safe_retry=False, stage="execution")
        if getattr(self, "_pipe_create_fenced", False):
            # A previous create on this API object ended with an unproven
            # descriptor release and a retained instance.  Retrying would be a
            # second host effect over the pinned name, so the lane is closed.
            raise WindowsBrokerError(
                "HOST_BROKER_PIPE_SSDL_FREE_UNKNOWN",
                "this process already created a pinned pipe instance whose SSDL "
                "release it could not prove; that instance is retained and no "
                "second create is attempted",
                safe_retry=False, stage="execution",
                details={"retained_handles": len(_RETAINED_UNPROVEN_PIPE_HANDLES),
                         "created_again": False, "retried": False})
        attributes = self._SECURITY_ATTRIBUTES(C.sizeof(self._SECURITY_ATTRIBUTES), security, 0)
        free_unproven = False
        try:
            handle = self._fn["CreateNamedPipeW"](self._wide(pipe_name), PIPE_ACCESS_FLAGS,
                                                  PIPE_PIPE_FLAGS, 1, 65_536, 65_536, 120_000,
                                                  C.byref(attributes))
        finally:
            # The free is attempted exactly once and its answer is read.  A
            # surviving (non-NULL) return retains the ORIGINAL block address
            # plus the pointer object and marks the bookkeeping UNKNOWN; the
            # block is never handed to LocalFree a second time.  Whether a
            # created pipe instance may be kept is decided below, where the
            # create's own outcome is known.
            surviving = self._fn["LocalFree"](security)
            if surviving:
                self._retain_failed_local_free("pipe SSDL descriptor", surviving, security)
                free_unproven = True
        created = bool(handle) and handle != C.c_void_p(-1).value
        if free_unproven and created:
            # Both halves are known: an instance EXISTS, and its arming
            # descriptor's release is unproven.  The instance is parked.
            with _ORPHAN_LOCK:
                _RETAINED_UNPROVEN_PIPE_HANDLES.append(
                    {"pipe_name": pipe_name, "handle": handle, "released": "UNKNOWN",
                     "closed": False, "served": False, "created_again": False})
            self._pipe_create_fenced = True
            raise WindowsBrokerError(
                "HOST_BROKER_PIPE_SSDL_FREE_UNKNOWN",
                "the pinned pipe instance was created but the release of its "
                "converted SSDL descriptor is unproven, so this process neither "
                "serves on nor closes that instance and reports the outcome as "
                "UNKNOWN with no retry",
                safe_retry=False, stage="execution",
                details={"instance_retained": True, "closed": False,
                         "served": False, "created_again": False,
                         "ssdl_block_released": "UNKNOWN"})
        if not created:
            # The invalid return is a direct observation, so the absence of the
            # instance is definite -- but an unproven free is still recorded on
            # the refusal instead of being dropped.
            details = ({"ssdl_block_released": "UNKNOWN"} if free_unproven else None)
            raise WindowsBrokerError(
                "HOST_BROKER_PIPE_CREATE_FAILED",
                "pinned named pipe could not be created as the first local-only instance",
                safe_retry=False, stage="execution",
                **({"details": details} if details else {}))
        return handle

    def open_pipe(self, pipe_name: str) -> Any:
        """Open the broker pipe with the overlapped flag the I/O calls use."""
        handle = self._fn["CreateFileW"](self._wide(pipe_name), 0xC0000000, 0, None, 3,
                                         PIPE_CLIENT_FLAGS, None)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise ConnectionError("broker pipe could not be opened")
        return handle

    def close_pipe(self, handle: Any) -> None:
        self._assert_pipe_not_orphaned(handle)
        self._close_handle(handle)

    def _pipe_has_orphan(self, handle: Any) -> bool:
        value = getattr(handle, "value", handle)
        with _ORPHAN_LOCK:
            return any(getattr(saved, "value", saved) == value
                       for _pair, _buffers, saved in _ORPHANED_OVERLAPPED)

    def _assert_pipe_not_orphaned(self, handle: Any) -> None:
        if self._pipe_has_orphan(handle):
            if _ORPHAN_FENCED:
                raise WindowsBrokerError(
                    "HOST_BROKER_PIPE_ORPHAN_OVERFLOW", "the retained pipe is fenced after orphan overflow",
                    safe_retry=False, stage="execution")
            raise WindowsBrokerError(
                "HOST_BROKER_PIPE_IO_UNKNOWN",
                "the pipe has unconfirmed overlapped I/O; its handle is retained and cannot be reused or closed",
                safe_retry=False, stage="execution",
                details={"execution_state": "UNKNOWN", "host_change_state": "RECOVERY_REQUIRED"})

    def _new_overlapped(self):
        with _ORPHAN_LOCK:
            # Once the reserve has overflowed with an unproven operation, the
            # crossing OVERLAPPED/buffers are still retained but no new
            # overlapped I/O may be submitted: the bound is a stop condition,
            # not a retry allowance.
            if _ORPHAN_FENCED:
                raise WindowsBrokerError(
                    "HOST_BROKER_PIPE_ORPHAN_OVERFLOW",
                    "the overlapped orphan reserve overflowed while an unproven "
                    "operation is still retained; later pipe I/O refuses closed",
                    safe_retry=False, stage="execution")
            event = self._fn["CreateEventW"](None, 1, 0, None)
        if not event:
            return None
        return self._OVERLAPPED(0, 0, 0, 0, event), event

    def _wait_event(self, event: Any, timeout_ms: int) -> bool:
        return int(self._fn["WaitForSingleObject"](event, timeout_ms)) == self.WAIT_OBJECT_0

    def _orphaned_overlapped(self) -> list:
        """Objects a pending kernel operation may still write into.

        CancelIoEx is asynchronous.  Until the operation is provably finished,
        Windows keeps writing to the OVERLAPPED block, the completion event and
        the I/O buffer, so closing or freeing them is a write into released
        memory.  They are therefore kept in the module-level
        _ORPHANED_OVERLAPPED list — a strong reference that outlives this API
        object, so the buffer stays valid even after service_main releases the
        identity API — until the process exits.  Leaking a bounded number of
        them is the fail-closed choice; the bound is enforced, not a retry
        allowance.
        """
        return _ORPHANED_OVERLAPPED

    def _overlapped_finished(self, handle: Any, pair) -> bool:
        """True only when the cancelled operation is proven no longer in flight."""
        C = ctypes
        _overlapped, event = pair
        if not self._wait_event(event, self.CANCEL_CONFIRM_WAIT_MS):
            return False
        used = C.c_uint32(0)
        if self._fn["GetOverlappedResult"](handle, C.byref(_overlapped), C.byref(used), 0):
            return True
        return self.last_error() in (self.ERROR_OPERATION_ABORTED,
                                     self.ERROR_PIPE_CONNECTED, self.ERROR_BROKEN_PIPE,
                                     self.ERROR_NO_DATA)

    def _release_overlapped(self, handle: Any, pair, buffers: tuple, finished: bool) -> None:
        global _ORPHAN_FENCED
        _overlapped, event = pair
        if finished:
            # A completed operation still has to prove its event closed: a
            # FALSE CloseHandle retains the original event object in the
            # unproven-close set and raises instead of pretending release.
            self._close_handle(event)
            return
        with _ORPHAN_LOCK:
            # The operation that crosses the bound is still live: retain it
            # FIRST, then fence every later overlapped operation.  Dropping
            # the crossing pair to keep the reserve at its old length would
            # free memory a cancelled kernel operation may still write into.
            # The live HANDLE object is retained, not its str(): the receipt
            # transport learned this the same way -- a pending operation can
            # still complete against the handle, and the retained reference is
            # what keeps the caller from treating the instance as releasable
            # (serve abandons the instance instead of closing it).
            _ORPHANED_OVERLAPPED.append((pair, buffers, handle))
            if len(_ORPHANED_OVERLAPPED) > _ORPHANED_OVERLAPPED_BOUND:
                _ORPHAN_FENCED = True
                raise WindowsBrokerError(
                    "HOST_BROKER_PIPE_ORPHAN_OVERFLOW",
                    "the bounded overlapped orphan reserve is full; the "
                    "crossing operation is retained and the pipe stops "
                    "serving rather than retrying cancelled I/O",
                    safe_retry=False, stage="execution")

    def pipe_accept(self, handle: Any, timeout_ms: int = PIPE_ACCEPT_WAIT_MS) -> str:
        """CONNECTED, TIMEOUT (stop is re-checked), FAILED, or UNKNOWN.

        UNKNOWN means the cancelled accept never proved its own end: the
        OVERLAPPED, event and handle are retained and the CALLER must abandon
        the instance (no second accept, no close behind a possibly-live
        operation, no replay).  A client that won the cancel race returns
        CONNECTED, so a real connection is never dropped and mistaken for a
        quiet poll timeout.
        """
        self._assert_pipe_not_orphaned(handle)
        C = ctypes
        pair = self._new_overlapped()
        if pair is None:
            return "FAILED"
        overlapped, event = pair
        # If the native call itself raises, it may already have submitted I/O:
        # the OVERLAPPED and its event stay retained unless the answer proves
        # completion or proves nothing was submitted.
        finished = False
        try:
            connected = self._fn["ConnectNamedPipe"](handle, C.byref(overlapped))
            error = self.last_error()
            if connected or error == self.ERROR_PIPE_CONNECTED:
                finished = True
                return "CONNECTED"
            if error != self.ERROR_IO_PENDING:
                finished = True
                return "FAILED"
            wait_result = int(self._fn["WaitForSingleObject"](event, timeout_ms))
            if wait_result != self.WAIT_OBJECT_0:
                # Nothing arrived inside the poll window: cancel so the pending
                # connect cannot outlive an SCM stop request.  Cancel only THIS
                # operation: CancelIoEx(handle, None) would also cancel any
                # other operation on this handle that this path never tracked.
                self._fn["CancelIoEx"](handle, C.byref(overlapped))
                outcome = self._cancelled_connect_result(handle, pair)
                if wait_result != 258:  # WAIT_TIMEOUT
                    finished = outcome in ("CONNECTED", "ABORTED")
                    return "UNKNOWN"
                if outcome == "CONNECTED":
                    # The client completed the connect during the cancel race:
                    # a connection exists NOW and must be served, not silently
                    # re-accepted.
                    finished = True
                    return "CONNECTED"
                if outcome == "ABORTED":
                    finished = True
                    return "TIMEOUT"
                finished = False
                return "UNKNOWN"
            used = C.c_uint32(0)
            if self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(used), 0):
                finished = True
                return "CONNECTED"
            error = self.last_error()
            if error == self.ERROR_PIPE_CONNECTED:
                finished = True
                return "CONNECTED"
            if error == self.ERROR_OPERATION_ABORTED:
                finished = True
                return "TIMEOUT"
            self._fn["CancelIoEx"](handle, C.byref(overlapped))
            outcome = self._cancelled_connect_result(handle, pair)
            if outcome == "CONNECTED":
                finished = True
                return "CONNECTED"
            if outcome == "ABORTED":
                finished = True
                return "FAILED"
            finished = False
            return "UNKNOWN"
        finally:
            self._release_overlapped(handle, pair, (), finished)

    def _cancelled_connect_result(self, handle: Any, pair) -> str:
        """Classify one cancelled ConnectNamedPipe exactly once.

        CONNECTED  the operation completed despite the cancel (the client won
                   the race, or had already connected): a connection exists;
        ABORTED    the cancel provably won (ERROR_OPERATION_ABORTED) or the
                   client left (ERROR_BROKEN_PIPE / ERROR_NO_DATA);
        UNKNOWN    the completion event never confirmed within the bound, or
                   the failure answer names none of the proven outcomes.  The
                   caller retains the OVERLAPPED, event and handle and must
                   not re-accept, close, or retry cancelled I/O.
        """
        C = ctypes
        _overlapped, event = pair
        if not self._wait_event(event, self.CANCEL_CONFIRM_WAIT_MS):
            return "UNKNOWN"
        used = C.c_uint32(0)
        if self._fn["GetOverlappedResult"](handle, C.byref(_overlapped), C.byref(used), 0):
            return "CONNECTED"
        error = self.last_error()
        if error == self.ERROR_PIPE_CONNECTED:
            return "CONNECTED"
        if error in (self.ERROR_OPERATION_ABORTED, self.ERROR_BROKEN_PIPE,
                     self.ERROR_NO_DATA):
            return "ABORTED"
        return "UNKNOWN"

    def pipe_read(self, handle: Any, size: int, timeout_ms: int = PIPE_IO_WAIT_MS):
        """bytes, b"" for a clean end of stream, or None on transport failure."""
        self._assert_pipe_not_orphaned(handle)
        C = ctypes
        if size <= 0:
            return b""
        pair = self._new_overlapped()
        if pair is None:
            return None
        overlapped, event = pair
        buffer = C.create_string_buffer(size)
        read = C.c_uint32(0)
        # ReadFile may already have queued the kernel write into buffer and
        # OVERLAPPED even if the call itself does not return cleanly: nothing
        # is treated as finished until an answer proves completion or proves
        # no submit.
        finished = False
        try:
            started = self._fn["ReadFile"](handle, buffer, size, C.byref(read),
                                           C.byref(overlapped))
            if not started:
                error = self.last_error()
                if error in (self.ERROR_BROKEN_PIPE, self.ERROR_NO_DATA):
                    finished = True
                    return b""
                if error != self.ERROR_IO_PENDING:
                    finished = True
                    return None
                if not self._wait_event(event, timeout_ms):
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                    return None
            else:
                finished = True
            if not self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(read), 0):
                error = self.last_error()
                if error in (self.ERROR_BROKEN_PIPE, self.ERROR_NO_DATA):
                    finished = True
                    return b""
                if error == self.ERROR_OPERATION_ABORTED:
                    # A cancelled read proves nothing about the stream: it is a
                    # transport failure, never a clean end of stream.
                    finished = True
                    return None
                if not finished:
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                return None
            finished = True
            return bytes(buffer[:read.value])
        finally:
            self._release_overlapped(handle, pair, (buffer, read), finished)

    def pipe_write(self, handle: Any, data: bytes, timeout_ms: int = PIPE_IO_WAIT_MS) -> bool:
        self._assert_pipe_not_orphaned(handle)
        C = ctypes
        payload = bytes(data)
        if not payload:
            return True
        pair = self._new_overlapped()
        if pair is None:
            return False
        overlapped, event = pair
        buffer = C.create_string_buffer(payload, len(payload))
        written = C.c_uint32(0)
        finished = False
        try:
            started = self._fn["WriteFile"](handle, buffer, len(payload), C.byref(written),
                                            C.byref(overlapped))
            if not started:
                error = self.last_error()
                if error != self.ERROR_IO_PENDING:
                    finished = True
                    return False
                if not self._wait_event(event, timeout_ms):
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                    return False
            else:
                finished = True
            if not self._fn["GetOverlappedResult"](handle, C.byref(overlapped),
                                                   C.byref(written), 0):
                if not finished:
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                return False
            finished = True
            return int(written.value) == len(payload)
        finally:
            self._release_overlapped(handle, pair, (buffer, written), finished)

    def duplicate_handle_to(self, target_pid: int, handle: int) -> int:
        """Duplicate this process's handle into the target process, same access."""
        C = ctypes
        if type(target_pid) is not int or not 0 < target_pid < 2**32:
            raise LookupError("duplicate target pid is not bounded")
        if type(handle) is not int or handle <= 0:
            raise LookupError("duplicate source handle is not bounded")
        target = self._fn["OpenProcess"](0x0040, 0, target_pid)  # PROCESS_DUP_HANDLE
        if not target:
            raise LookupError(f"OpenProcess(PROCESS_DUP_HANDLE) failed: {C.get_last_error()}")
        try:
            source = C.c_void_p(handle)
            duplicated = C.c_void_p(0)
            if not self._fn["DuplicateHandle"](self._fn["GetCurrentProcess"](), source, target,
                                               C.byref(duplicated), 0, 0, 0x0002):
                raise LookupError(f"DuplicateHandle failed: {C.get_last_error()}")
            value = int(duplicated.value or 0)
            if value <= 0:
                raise LookupError("DuplicateHandle returned a null handle")
            return value
        finally:
            self._fn["CloseHandle"](target)
    def file_sha256(self, path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                block = handle.read(262_144)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest()


class WindowsPipeBrokerTransport:
    """Byte-accurate named-pipe transport; one in-flight request per session."""

    def __init__(self, pipe_name: str, identity_api: CtypesBrokerIdentityApi):
        if not pipe_name.casefold().startswith("\\\\.\\pipe\\"):
            _fail("HOST_BROKER_PIPE_NAME_INVALID", "pipe name is not a local named pipe")
        self._pipe_name = pipe_name
        self._api = identity_api
        self._handle: Any = None
        self._peer_pid: int | None = None

    def peer_pid(self) -> int:
        """The live pipe server PID, re-read from the kernel on every call.

        GetNamedPipeServerProcessId answers from the kernel pipe object, not
        from any peer claim, so a fake server that merely names the real SCM
        PID in its ACK cannot pass this check with a different process on the
        other end of the pipe.  The value is never served from a connect-time
        cache: _reverify_server_peer re-queries this retained handle before
        every request, so the cached PID can never mask the pipe's peer being
        replaced (the receipt transport applies the same rule).
        """
        if self._handle is None:
            raise ConnectionError("broker pipe session is not open")
        pid = self._api.pipe_server_pid(self._handle)
        if type(pid) is not int or not 0 < pid < 2**32:
            raise ConnectionError("broker pipe server PID could not be proven")
        self._peer_pid = pid
        return pid

    def request(self, frame: bytes) -> bytes:
        api = self._api
        if self._handle is None:
            handle = api.open_pipe(self._pipe_name)
            self._handle = handle
            try:
                self._peer_pid = api.pipe_server_pid(handle)
            except BaseException:
                self.close()
                raise ConnectionError("broker pipe server PID could not be proven")
        if not api.pipe_write(self._handle, bytes(frame), api.PIPE_IO_WAIT_MS):
            raise ConnectionError("broker pipe write incomplete")
        collected = bytearray()
        while True:
            chunk = api.pipe_read(self._handle, 65_536, api.PIPE_IO_WAIT_MS)
            if chunk is None:
                raise ConnectionError("broker pipe read failed")
            if not chunk:
                break
            collected += chunk
            try:
                decode_frames(bytes(collected))
                break
            except WindowsBrokerError:
                if len(collected) > 8 * MAX_FRAME_BYTES:
                    raise ConnectionError("broker pipe response exceeds the bound")
        return bytes(collected)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        self._peer_pid = None
        if handle is not None:
            # Same prototyped table as every other handle operation: closing via
            # an unprototyped WinDLL would truncate a 64-bit HANDLE.
            self._api.close_pipe(handle)


class SoftwareBrokerTransport:
    """Test transport: complete wire codec against a live server session.

    The two directions are proven separately in production, so the stand-in
    carries them separately as well: server_pid stands in for
    GetNamedPipeServerProcessId as the client sees it, client_pid stands in
    for GetNamedPipeClientProcessId as the server sees it.
    """

    def __init__(self, server: WindowsHostBrokerServer, server_pid: int, client_pid: int):
        self._server = server
        self._server_pid = server_pid
        self._peer_pid = client_pid
        self._key: str | None = None

    def peer_pid(self) -> int:
        return self._server_pid

    def request(self, frame: bytes) -> bytes:
        message = _decode_one(bytes(frame), 0)[0]
        if self._key is None:
            if message.get("type") != "HELLO":
                raise ConnectionError("session must begin with HELLO")
            ack, self._key = connect_client_session(self._server, message, self._peer_pid)
            return ack
        responses = self._server.handle_frames([message], self._key)
        return b"".join(encode_frame(response) for response in responses)

    def close(self) -> None:
        # A production pipe close ends the connection, so the stand-in must end
        # the server session it created as well.
        self._server.revoke_session(self._key)
        self._key = None


def host_broker_client_for_profile(profile: Any) -> WindowsHostBrokerClient | None:
    """Return the process-wide broker client when the profile pins a broker.

    None is only valid when the profile pins no broker. A pinned identity
    without an installed client fails closed: the winsta route may never
    silently fall back to in-process privileged desktop creation.
    """
    with _CLIENT_SCOPE_LOCK:
        client = _CLIENT_SCOPE.get("client")
    if type(profile) is not HostResourceProfile:
        try:
            profile = profile.host_resource_profile
        except AttributeError:
            return None
    policy = profile.windows_isolation
    if policy is None or policy.broker is None:
        return None
    if client is None:
        _fail("HOST_BROKER_CLIENT_NOT_INSTALLED",
              "profile pins a companion broker but no client was installed by bootstrap",
              refused=False)
    if client.profile.sha256 != profile.sha256:
        _fail("HOST_BROKER_CLIENT_PROFILE_MISMATCH",
              "installed broker client differs from the requested profile", refused=False)
    return client


_CLIENT_SCOPE = {"client": None}
_CLIENT_SCOPE_LOCK = threading.RLock()


def install_host_broker_client(client: WindowsHostBrokerClient | None) -> None:
    """Install (or clear) the process-wide client used by managed routes."""
    if client is not None and not isinstance(client, WindowsHostBrokerClient):
        _fail("HOST_BROKER_CLIENT_REQUIRED", "installed client must be the broker client type")
    with _CLIENT_SCOPE_LOCK:
        _CLIENT_SCOPE["client"] = client


# ---------------------------------------------------------------------------
# Service entry point (import path used by the SCM companion service)
# ---------------------------------------------------------------------------

def _token_group_sids(measured: Mapping[str, Any]) -> list[str]:
    return [str(item).casefold() for item in measured.get("token_group_sids", [])]


def _require_usable_group_sid(measured: Mapping[str, Any], sid: str, *,
                              attrs_code: str, unusable_code: str, who: str,
                              refused: bool = True) -> None:
    """The pinned service SID must be a group the kernel itself marks usable.

    Presence in TOKEN_GROUPS is not the end of the story: an entry without
    SE_GROUP_ENABLED is disabled, and an entry with SE_GROUP_USE_FOR_DENY_ONLY
    is used only to deny access.  Neither can carry the per-service SID grant
    this identity binding depends on, so a token that merely names the pinned
    SID is refused instead of being read as an authenticated peer.  The answer
    comes from the same GetTokenInformation(TOKEN_GROUPS) measurement that
    produced ``token_enabled_group_sids``; if that measurement did not report
    its attributes, or names an enabled SID that is absent from the group
    array, the membership claim is unknown and is refused rather than guessed.
    """
    if measured.get("token_group_attributes_read") is not True:
        _fail(attrs_code,
              "the " + who + " TOKEN_GROUPS query did not report SE_GROUP "
              "attributes, so no group entry can be shown to be an enabled, "
              "non-deny-only SID", refused=refused)
    groups = _token_group_sids(measured)
    enabled = [str(item).casefold() for item in measured.get("token_enabled_group_sids", [])]
    if any(item not in groups for item in enabled):
        _fail(attrs_code,
              "the " + who + " enabled-group list names a SID absent from the "
              "TOKEN_GROUPS array, so the two measurements cannot both be true",
              refused=refused)
    if str(sid).casefold() not in enabled:
        _fail(unusable_code,
              "the " + who + " TOKEN_GROUPS entry for the pinned service SID is "
              "not SE_GROUP_ENABLED without SE_GROUP_USE_FOR_DENY_ONLY, so it is "
              "a disabled or deny-only group and cannot authenticate the service",
              refused=refused)


def verify_broker_self_identity(*, api: Any, identity: Any, measured: Mapping[str, Any],
                                config_path: str, daemon_sid: str) -> None:
    """Prove this process really is the pinned broker service before serving.

    The pinned per-service SID is verified where Windows records it for a
    sid_type=UNRESTRICTED (1) service: TOKEN_GROUPS.  TokenUser of a
    LocalSystem service is S-1-5-18 and is checked separately, so the service
    SID is never mistaken for TokenUser, and TokenUser alone is never treated
    as proof -- that would let any other LocalSystem service run the broker's
    role.  The pin itself must also not be S-1-5-18, or the group check would
    collapse into the TokenUser check.
    """
    if ntpath.normcase(identity.service_sid) == LOCAL_SYSTEM_SID.casefold():
        _fail("HOST_BROKER_SELF_SCM_MISMATCH",
              "the pinned broker service SID must not be LocalSystem", refused=False)
    if ntpath.normcase(measured["image_path"]) != ntpath.normcase(identity.binary_path):
        _fail("HOST_BROKER_SELF_IMAGE_MISMATCH",
              "running image differs from the pinned broker binary", refused=False)
    _require_session_zero(measured, code="HOST_BROKER_SELF_SESSION_UNPROVEN",
                          mismatch_code="HOST_BROKER_SELF_SESSION_MISMATCH",
                          what="broker", refused=False)
    if measured["token_user_sid"].casefold() != LOCAL_SYSTEM_SID.casefold():
        _fail("HOST_BROKER_SELF_TOKEN_USER_MISMATCH",
              "running service TokenUser is not LocalSystem (S-1-5-18)", refused=False)
    groups = _token_group_sids(measured)
    if identity.service_sid.casefold() not in groups:
        _fail("HOST_BROKER_SELF_SID_GROUP_MISSING",
              "the running token does not carry the pinned per-service broker SID among "
              "its TOKEN_GROUPS entries", refused=False)
    _require_usable_group_sid(measured, identity.service_sid,
                              attrs_code="HOST_BROKER_SELF_SID_GROUP_ATTRS_UNREADABLE",
                              unusable_code="HOST_BROKER_SELF_SID_GROUP_NOT_ENABLED",
                              who="running broker", refused=False)
    if api.file_sha256(identity.binary_path) != identity.binary_sha256:
        _fail("HOST_BROKER_SELF_BINARY_HASH_MISMATCH",
              "broker binary content differs from the pinned hash", refused=False)
    if api.command_line_sha256() != identity.command_line_sha256:
        _fail("HOST_BROKER_SELF_COMMAND_LINE_MISMATCH",
              "service command line differs from the pinned command line", refused=False)
    if (api.file_security_sha256(str(config_path))
            != identity.config_security_descriptor_sha256):
        _fail("HOST_BROKER_SELF_CONFIG_DESCRIPTOR_MISMATCH",
              "broker config security descriptor differs from the pin", refused=False)
    if api.lookup_service_sid(identity.service_name) != identity.service_sid:
        _fail("HOST_BROKER_SELF_SCM_MISMATCH",
              "live SCM service SID differs from the pinned broker SID", refused=False)
    if api.service_sid_type(identity.service_name) != SERVICE_SID_TYPE_UNRESTRICTED:
        _fail("HOST_BROKER_SELF_SCM_MISMATCH",
              "live SCM broker sid_type is not UNRESTRICTED (1)", refused=False)
    # The runtime token must agree with the pinned sid_type.  A token that does
    # expose a restricted-SID structure and fills it is a RESTRICTED service
    # token, so the config was changed (or this is not the broker) and the
    # token/group picture no longer matches what was approved.
    # The runtime token must agree with the pinned sid_type.  UNRESTRICTED (1)
    # still has a readable restricted-SID structure, and it must be provably
    # empty; a non-empty list means this is a RESTRICTED token, and a missing
    # measurement means the query never succeeded.
    if "token_restricted_sids" not in measured:
        _fail("HOST_BROKER_SELF_RESTRICTED_SID_UNREADABLE",
              "the broker TOKEN_RESTRICTED_SIDS query did not return a readable "
              "structure", refused=False)
    if list(measured["token_restricted_sids"]):
        _fail("HOST_BROKER_SELF_RESTRICTED_SID_MISMATCH",
              "the running broker token carries restricted SIDs although its pinned "
              "sid_type is UNRESTRICTED (1)", refused=False)

    # Same service-object pin the client checks: the broker refuses to serve when
    # its own SCM object no longer carries the pinned descriptor, or has gained a
    # principal able to change its binary or argv.
    reader = getattr(api, "service_security_sha256", None)
    if reader is None:
        _fail("HOST_BROKER_SELF_SERVICE_DESCRIPTOR_UNVERIFIED",
              "the identity API cannot read the broker service security descriptor",
              refused=False)
    if reader(identity.service_name) != identity.service_security_descriptor_sha256:
        _fail("HOST_BROKER_SELF_SERVICE_DESCRIPTOR_MISMATCH",
              "broker service security descriptor differs from the pinned digest",
              refused=False)
    acl_reader = getattr(api, "service_security_acl", None)
    if acl_reader is None:
        _fail("HOST_BROKER_SELF_SERVICE_DESCRIPTOR_UNVERIFIED",
              "the identity API cannot read the broker service DACL", refused=False)
    verify_service_acl(acl_reader(identity.service_name),
                       service_sid=identity.service_sid, peer_sid=daemon_sid,
                       code_prefix="HOST_BROKER_SELF_SERVICE")
    config = api.service_config(identity.service_name)
    if (str(config.get("service_command_line_sha256", "")) != identity.command_line_sha256
            or ntpath.normcase(str(config.get("image_path", "")))
            != ntpath.normcase(identity.binary_path)
            or str(config.get("start_name", "")).casefold() != "localsystem"):
        _fail("HOST_BROKER_SELF_SCM_MISMATCH",
              "SCM full command line digest, parsed image path, or logon account "
              "differs from the pins", refused=False)
    # The digest pin alone would accept a command line that dropped -B/-I or
    # added an argument, so the argv shape is verified as well.
    validate_broker_service_command_line(
        str(config.get("service_command_line", "")), config_path=str(config_path),
        binary_path=identity.binary_path)


def _startup_admission_for_broker(identity_api: Any, *, identity: Any, server: Any,
                                  backend: Any, native: Any = None,
                                  owner_publication: Any = None) -> Any:
    """Build and start this broker's receive side of the startup fence.

    Returns None only when this process' own launch command carries no barrier
    switch.  A launch command that does carry it is bound to a receiver before a
    single request is served: an advertised barrier that nobody consumes is the
    exact pre-bind window this protocol exists to close, so the switch also marks
    the barrier required, which makes every birth refuse until it is bound.

    ``native`` replaces the receiver's kernel surface for offline tests only.
    """
    from . import _windows_service_admission as receiver
    line = identity_api.command_line()
    if receiver.flag_token(receiver.BARRIER_FLAG).search(line) is None:
        return None
    if receiver.flag_token(receiver.FORBIDDEN_AUTOSTART_FLAG).search(line) is not None:
        _fail("HOST_BROKER_ADMISSION_AUTOSTART_FLAG_PRESENT",
              "this start carries both the barrier switch and the auto-start "
              "bootstrap-request switch, which would birth children before any "
              "fence could bind", refused=True)
    # This publication was read from the exact broker configuration whose CORE
    # digest the loaded profile pins.  The pipe frame cannot choose its owner:
    # both services authenticate the same pinned installer PID, full creation
    # time and executable measurements before accepting the handoff.
    owner_pin = receiver.owner_pin_from_receipt_channel(owner_publication)
    from . import _windows_bootstrap_service_quiescence as owner
    admission_native = native if native is not None else receiver.WindowsAdmissionNative()
    gate_api = receiver.AdmissionGateApi(admission_native)

    def build(record: Mapping[str, Any]) -> Any:
        # The barrier re-validates protocol, the role/right split and the gate
        # name derivation on its own: this and the receiver's checks are
        # independent, and neither one trusts the other's copy of the contract.
        # Handing the barrier to the effect backend happens here, i.e. only after
        # the receiver proved the frame, the peer and the handed handles: the
        # backend never sees a barrier that was not adopted from a proven handoff.
        barrier = BrokerBirthAdmissionBarrier(
            gate_api, integration={**record, "service_role": "companion",
                                   "primary_service_name": str(server.profile.windows_isolation.service_name),
                                   "bootstrap_request_path": None,
                                   "bootstrap_request_sha256": None},
            gate_names=owner.gate_names(str(record["plan_sha256"]),
                                       str(record["service_name"])))
        backend.bind_birth_admission_barrier(barrier)
        return barrier

    # The switch in this process' own launch command marks the barrier required
    # first: until the receiver has adopted one, every birth refuses with
    # HOST_BROKER_ADMISSION_UNBOUND rather than running unfenced.
    backend.require_birth_admission_barrier()

    admission = receiver.WindowsServiceStartupAdmission(
        native=admission_native, service_name=str(identity.service_name),
        service_sid=str(identity.service_sid), barrier_builder=build,
        owner_pin=owner_pin)
    server.bind_startup_admission(admission)
    admission.start()
    return admission


def service_main_for(config_path: str, *, admission_native: Any = None
                     ) -> tuple[str, Callable[[Any], None]]:
    """Return (service_name, service_main) after validating the pinned config.

    Exact SCM argv (what the host bootstrap companion installs):
    "<pinned python>" -B -I -m comsol_mcp._windows_t037_privileged_broker
    "<config_path>" --windows-scm-admission-barrier.  The barrier switch is part
    of the pinned command line: a broker-enabled plan refuses to materialize
    without it, and verify_broker_self_identity re-checks exactly this argv shape
    against the SCM read-back before one request is served.  -I removes
    PYTHONPATH and user-site injection from the
    interpreter's search path and -B stops .pyc files being written; both are
    verified in the SCM command line.  They do NOT fix the code that runs: an
    existing readable __pycache__ or package tree stays importable, and the
    pinned image digest hashes python.exe rather than the broker's modules or
    their dependencies.  Import-time provenance has to come from the install
    bootstrap's hold/ACL/hash over the protected install tree; this process
    reads no such proof back, so no code-provenance claim is made here
    (reported blocker).  The returned service_main re-verifies live SCM/process
    identity against profile.windows_isolation.broker inside the running
    service before it serves a single request, and marks the SCM runtime
    running only after that check passes.
    """
    document, _raw_sha = load_broker_config(config_path)
    from ._windows_t037 import WindowsT037ProfileV2, load_trusted_profile
    for field in ("store_path", "state_directory"):
        if ntpath.normcase(document[field]) == ntpath.normcase(str(config_path)):
            _fail("HOST_BROKER_CONFIG_INVALID",
                  "store and broker state paths must be distinct from the config file",
                  refused=False)
    wrapper = load_trusted_profile(document["profile_path"])
    if (type(wrapper) is not WindowsT037ProfileV2
            or wrapper.source_sha256 != document["profile_document_sha256"]):
        _fail("HOST_BROKER_PROFILE_DOCUMENT_MISMATCH",
              "loaded profile document differs from the broker config pin", refused=False)
    profile, identity = _profile_with_identity(wrapper.host_resource_profile)
    if ntpath.normcase(str(config_path)) != ntpath.normcase(identity.config_path):
        _fail("HOST_BROKER_CONFIG_PATH_MISMATCH",
              "broker config path differs from the pinned identity", refused=False)
    if config_core_sha256(document) != identity.config_sha256:
        _fail("HOST_BROKER_CONFIG_CORE_MISMATCH",
              "broker config core digest differs from the profile-pinned config_sha256",
              refused=False)

    def service_main(runtime: Any) -> None:
        api = CtypesBrokerIdentityApi()
        own_pid = api.current_process_id()
        me = api.process_identity(own_pid)
        verify_broker_self_identity(api=api, identity=identity, measured=me,
                                    config_path=str(config_path),
                                    daemon_sid=policy_service_sid(profile))

        # Ledger and store durability depends on who may write them, not only on
        # a pinned descriptor digest: the broker verifies the DACL semantics
        # against these pinned principals and refuses if they do not hold.
        writer_policy = {"allowed_writers": (LOCAL_SYSTEM_SID, identity.service_sid),
                         "forbidden_writers": (policy_service_sid(profile),)}
        store_writers = {"allowed_writers": (LOCAL_SYSTEM_SID, policy_service_sid(profile)),
                         "forbidden_writers": (identity.service_sid,)}
        authority = OperationStoreAdmissionAuthority(
            profile, store_path=document["store_path"],
            store_security_descriptor_sha256=document["store_security_descriptor_sha256"],
            allowed_writer_sids=store_writers["allowed_writers"],
            forbidden_writer_sids=store_writers["forbidden_writers"],
            identity_api=api)
        # No provisioning here: the ledger is created once by the install
        # bootstrap (BrokerEffectClaimJournal.provision).  A missing or
        # replaced ledger refuses this service start instead of resuming
        # from an empty claim table.
        journal = BrokerEffectClaimJournal(
            state_directory=document["state_directory"],
            state_directory_security_descriptor_sha256=document[
                "state_directory_security_descriptor_sha256"],
            identity_api=api, profile_sha256=profile.sha256,
            allowed_writer_sids=writer_policy["allowed_writers"],
            forbidden_writer_sids=writer_policy["forbidden_writers"])
        # A desktop birth runs only against the daemon's own committed
        # per-birth admission, read back from the pinned read-only
        # OperationStore by this broker, with this broker's live claim
        # journal as the settlement proof.  That same object is the one
        # point where the birth's restricted token and stdio handoff is
        # verified and handed to the native create exactly once, so it is
        # given to the backend and the server as one authority: a wire
        # claim can never substitute another.
        from ._windows_t037_broker_birth import OperationStoreLaunchAdmissionAuthority
        launch_authority = OperationStoreLaunchAdmissionAuthority(
            profile, store_path=document["store_path"],
            store_security_descriptor_sha256=document["store_security_descriptor_sha256"],
            allowed_writer_sids=store_writers["allowed_writers"],
            forbidden_writer_sids=store_writers["forbidden_writers"],
            identity_api=api, settlement_journal=journal)
        from ._windows_t037 import _Win32LaunchApi
        backend = WindowsNativeBrokerBackend(profile, t037_profile=wrapper,
                                             launch_api=_Win32LaunchApi(),
                                             launch_authority=launch_authority)
        server = WindowsHostBrokerServer(
            profile, backend=backend, identity_api=api,
            launch_authority=launch_authority,
            authority=authority, journal=journal,
            verified_self={"service_name": identity.service_name,
                           "service_sid": identity.service_sid, "pid": own_pid,
                           "process_start_epoch_ms": me["creation_epoch_ms"],
                           "process_start_filetime_hex": me["creation_filetime_hex"]})
        pipe = WindowsBrokerPipeServer(server, api, identity.pipe_name,
                                       identity.pipe_security_descriptor_sha256)
        runtime.mark_running()
        # The startup fence is entered only after the SCM was told this service is
        # running, and only for a launch command that really carries the pinned
        # barrier switch.  Until the owner proves this process and asserts ADMIT,
        # every mutation op is refused and every birth refuses (the barrier is
        # marked required the moment the switch is seen).
        admission = _startup_admission_for_broker(
            api, identity=identity, server=server, backend=backend,
            native=admission_native, owner_publication=document.get("receipt_channel"))
        try:
            # The runtime exposes stop_requested as a property: pass a
            # callable, never its current value, or the accept loop would
            # call a bool and the service dies at startup.
            pipe.serve(stop_check=lambda: bool(runtime.stop_requested))
        finally:
            server.stop()
            if admission is not None:
                # The accept loop has returned, so a host effect that was already
                # running when the owner closed has been settled and journalled;
                # only the barrier's own birth slots are left to wait for.  A drain
                # that cannot be proven stays recorded as refused or UNKNOWN and is
                # never retried.
                try:
                    server.note_startup_admission_drain(admission.ack_drain())
                except BaseException as exc:
                    server.note_startup_admission_drain(
                        {"drained": False, "safe_retry": False,
                         "code": str(getattr(exc, "code", type(exc).__name__))})
            # Releasing the retained store/ledger handles is the end of the
            # authority: any later lookup fails closed instead of trusting a
            # path that is no longer protected from delete or rename.
            authority.close()
            launch_authority.close()
            journal.close()

    return identity.service_name, service_main


def main(argv: list[str] | None = None) -> int:
    """SCM service entry: one positional config path, plus the optional barrier switch.

    --windows-scm-admission-barrier is a bare switch: it selects code already inside
    the pinned image, so it carries no value and is accepted at most once.  The
    receive side re-reads this launch command from the process itself
    (GetCommandLineW) before it trusts it; parsing it here only keeps the pinned
    binPath parseable, and every other argument still has to be exactly the one
    config path.
    """
    from . import _windows_service_admission as receiver
    arguments = list(argv if argv is not None else sys.argv[1:])
    switch = receiver.BARRIER_FLAG
    positional = [item for item in arguments if item != switch]
    if len(positional) != 1 or arguments.count(switch) > 1:
        _fail("HOST_BROKER_USAGE",
              "usage: -m comsol_mcp._windows_t037_privileged_broker ["
              + switch + "] <config_path>")
    from ._windows_t037_broker import WindowsScmServiceBroker
    service_name, service_main = service_main_for(positional[0])
    WindowsScmServiceBroker(service_name, service_main).run()
    return 0


class WindowsBrokerPipeServer:
    """Single-instance named pipe accept loop with pinned descriptor check.

    Every native call the loop makes is cancellable and bounded by a timeout,
    so an SCM stop request is honored: the connect wait returns on its poll
    window, and any pending read/write is cancelled instead of blocking the
    service thread until the SCM kills it.
    """

    ACCEPT_WAIT_MS = 250
    IO_WAIT_MS = 30_000

    def __init__(self, server: WindowsHostBrokerServer, native_api: "CtypesBrokerIdentityApi",
                 pipe_name: str, pipe_sha256_pin: str):
        self._server = server
        self._native = native_api
        self._pipe_name = pipe_name
        self._pin = _require_sha(pipe_sha256_pin, "pipe_security_descriptor_sha256")
        self._handle: Any = None
        # Recorded evidence when a DisconnectNamedPipe outcome could not be
        # proven.  The accept loop refuses to reuse a pipe instance whose
        # disconnect is unknown, and the value stays readable for teardown
        # reporting instead of being swallowed.
        self.disconnect_unknown: dict[str, Any] | None = None
        # An accept whose cancellation never confirmed: the kernel operation may
        # still be live against this instance, so the handle is retained (never
        # closed, never re-accepted) and the service ends non-clean.
        self.accept_unknown: dict[str, Any] | None = None
        # The pipe's kernel-reported client PID moved (or could not be re-read)
        # between HELLO and a later request: no further frame is dispatched and
        # the service ends non-clean.
        self.peer_drift_unknown: dict[str, Any] | None = None

    def serve(self, *, stop_check: Callable[[], bool]) -> None:
        if not callable(stop_check):
            # An SCM runtime exposes stop_requested as a property; passing its
            # value instead of a callable must be a loud startup failure, not a
            # TypeError from inside the accept loop.
            _fail("HOST_BROKER_STOP_CHECK_INVALID",
                  "the stop check must be a callable, not the current stop state",
                  refused=False)
        api = self._native
        handle = api.create_pipe(self._pipe_name, broker_pipe_sddl(self._server.profile))
        self._handle = handle
        if api.pipe_security_sha256(handle) != self._pin:
            api.close_pipe(handle)
            self._handle = None
            _fail("HOST_BROKER_PIPE_DESCRIPTOR_MISMATCH",
                  "created pipe security descriptor differs from the pin", refused=False)
        try:
            while not stop_check():
                state = api.pipe_accept(handle, self.ACCEPT_WAIT_MS)
                if state == "UNKNOWN":
                    # The cancelled accept never proved its own end: the
                    # OVERLAPPED, event and buffers stay retained by the native
                    # seam, and this process will not close a handle a live
                    # kernel operation may still write through.  The instance
                    # is abandoned -- no second accept, no close, no retry --
                    # and the service exits non-clean below.
                    self.accept_unknown = {"stage": "accept", "retained_handle": True}
                    break
                if state == "FAILED":
                    break
                if state == "CONNECTED":
                    self._connection(handle)
                    if self.accept_unknown is not None:
                        break
                    if self.disconnect_unknown is not None:
                        # Unknown disconnect: the instance is never handed
                        # another ConnectNamedPipe.  Teardown closes only the
                        # handle value this process still owns; no disconnect
                        # is re-attempted against the unknown state.
                        break
                    if self.peer_drift_unknown is not None:
                        break
        finally:
            if api._pipe_has_orphan(handle):
                self.accept_unknown = {"stage": "io", "retained_handle": True}
            if self.accept_unknown is None:
                if self.disconnect_unknown is None:
                    api._fn["DisconnectNamedPipe"](handle)
                api.close_pipe(handle)
                self._handle = None
        # An unconfirmed accept cancellation, a client-PID drift on the
        # retained instance, or an unproven disconnect all end the service
        # NON-CLEAN.  Returning normally here would let service_main present
        # an apparently clean exit over an IPC state this process could not
        # prove.  One answer per condition, no second disconnect, no second
        # accept, no replay.
        for record, code in ((self.accept_unknown, "HOST_BROKER_PIPE_ACCEPT_UNKNOWN"),
                             (self.peer_drift_unknown, "HOST_BROKER_PIPE_PEER_DRIFT"),
                             (self.disconnect_unknown,
                              "HOST_BROKER_PIPE_DISCONNECT_UNKNOWN")):
            if record is not None:
                raise WindowsBrokerError(
                    code,
                    "the broker pipe session ended in an indeterminate state; the "
                    "outcome must be reported as UNKNOWN with no replay, the handle "
                    "disposition above is final, and no second disconnect or accept "
                    "is attempted",
                    safe_retry=False, stage="execution",
                    details={**dict(record), "execution_state": "UNKNOWN",
                             "host_change_state": "RECOVERY_REQUIRED", "replayed": False})

    def _read_exact(self, handle: Any, size: int) -> bytes | None:
        """Read exactly size bytes: byte-mode pipes short-read by design.

        A frame is allowed up to MAX_FRAME_BYTES while the pipe buffer is
        65536, so a single ReadFile returning fewer bytes is normal and must
        never be read as a complete message.  A None chunk stays a transport
        failure (the read timed out or was cancelled), never a short success.
        """
        collected = bytearray()
        while len(collected) < size:
            chunk = self._native.pipe_read(handle, size - len(collected), self.IO_WAIT_MS)
            if chunk is None:
                return None
            if not chunk:
                return None
            collected += chunk
        return bytes(collected)

    def _read_frame(self, handle: Any) -> dict[str, Any] | None:
        header = self._read_exact(handle, 4)
        if header is None:
            return None
        size = int.from_bytes(header, "big")
        if not 0 < size <= MAX_FRAME_BYTES:
            return {}
        body = self._read_exact(handle, size)
        if body is None or len(body) != size:
            return {}
        return _decode_one(header + body, 0)[0]

    def _write(self, handle: Any, data: bytes) -> bool:
        return self._native.pipe_write(handle, data, self.IO_WAIT_MS)

    def _connection(self, handle: Any) -> None:
        """Serve one client connection, always ending with a disconnect.

        Every early exit (bad HELLO, unreadable client PID, failed
        authentication, failed ACK write) happens before any request frame was
        dispatched, so no host effect can be in flight; what must not be left
        behind is the connection itself, because the next ConnectNamedPipe on
        this instance would otherwise wait on the same stale client.  The
        disconnect is therefore in a finally block, and nothing is retried.
        """
        key: str | None = None
        try:
            hello = self._read_frame(handle)
            if not isinstance(hello, dict) or hello.get("type") != "HELLO":
                return
            try:
                peer_pid = int(self._native.pipe_client_pid(handle))
            except BaseException:
                return
            try:
                ack, key = connect_client_session(self._server, hello, peer_pid)
            except BaseException:
                return
            if not self._write(handle, ack):
                return
            while True:
                message = self._read_frame(handle)
                if message is None:
                    break
                if not message:
                    break
                if message.get("type") == "BYE":
                    break
                # Per-request transport identity, mirroring the client's live
                # GetNamedPipeServerProcessId rule: the kernel-reported client
                # PID of THIS retained instance is re-read before every
                # dispatch.  handle_frames re-verifies the cached peer's
                # process identity, but a pipe whose own client end moved is
                # refused here without dispatching anything, the session is
                # revoked in the finally, and the service exits non-clean.
                try:
                    live_client = int(self._native.pipe_client_pid(handle))
                except BaseException as exc:
                    self.peer_drift_unknown = {
                        "stage": "pipe_client_pid", "cause": type(exc).__name__}
                    break
                if live_client != peer_pid:
                    self.peer_drift_unknown = {"stage": "pipe_client_pid",
                                               "bound": peer_pid, "live": live_client}
                    break
                responses = self._server.handle_frames([message], key)
                if not self._write(handle, b"".join(encode_frame(response)
                                                    for response in responses)):
                    break
        finally:
            # The session ends with the connection: the key is revoked whether the
            # loop broke on EOF, a malformed frame, a failed write or BYE, so a
            # later reconnect can never inherit this peer binding or its replay
            # memo.  Durable effect claims stay in the claim ledger.
            self._server.revoke_session(key)
            if self._native._pipe_has_orphan(handle):
                self.accept_unknown = {"stage": "io", "retained_handle": True}
            elif not self._native._fn["DisconnectNamedPipe"](handle):
                self.disconnect_unknown = {
                    "stage": "connection",
                    "winerror": int(self._native.last_error()),
                }

if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ALL_OPS", "BROKER_SEQUENCE_SCHEMAS", "BrokerClientUnverified", "BrokerEffectClaimJournal",
    "CONFIG_SCHEMA", "CtypesBrokerIdentityApi", "LaunchAdmissionAuthority",
    "OperationStoreAdmissionAuthority",
    "FILETIME_EPOCH_100NS", "LOCAL_SYSTEM_SID", "MUTATION_OPS",
    "PIPE_PINNED_MODE", "PIPE_REJECT_REMOTE_CLIENTS", "QUERY_SERVICE_CONFIGW",
    "READ_OPS", "SoftwareBrokerTransport",
    "WindowsBrokerEffectUnknownError", "WindowsBrokerError", "WindowsBrokerRefusedError",
    "WindowsHostBrokerClient", "WindowsHostBrokerServer", "WindowsNativeBrokerBackend",
    "WindowsPipeBrokerTransport", "WindowsWfpBrokerMutationApi", "WindowsBrokerLaunchApi",
    "WindowsBrokerLoopbackApi", "BrokerEffectUnknown", "broker_pipe_sddl",
    "BrokerEffectUnknown", "FILE_SHARE_DELETE", "NATIVE_EXPORTS",
    "NATIVE_SIGNATURE_NAMES", "PINNED_FILE_SHARE", "READ_ATTRIBUTES",
    "canonical_sha", "CONFIG_CLOSED_FIELDS", "CONFIG_CORE_FIELDS", "config_core_sha256",
    "CONFIG_OPTIONAL_FIELDS", "CONFIG_REQUIRED_FIELDS", "config_field_set_ok",
    "connect_client_session",
    "filetime_to_hex", "open_delete_retained_handle", "open_metadata_bridge_handle",
    "verify_bridge_continuity",
    "split_service_command_line", "validate_broker_service_command_line",
    "LAUNCH_BIRTH_SCHEMA", "launch_birth_admission_sha256",
    "validate_launch_birth_admission", "LEDGER_WRITE_RIGHTS",
    "verify_ledger_acl", "verify_service_acl", "policy_service_sid",
    "configure_broker_native_signatures", "decode_frames", "effect_resource_sha",
    "encode_frame", "PIPE_ACCESS_FLAGS", "PIPE_CLIENT_FLAGS", "PIPE_PIPE_FLAGS",
    "host_broker_client_for_profile", "install_host_broker_client", "load_broker_config",
    "main", "parse_service_binary_path", "request_token", "service_main_for", "verify_broker_self_identity", "session_key",
    "validate_launch_flags", "wfp_action_profile_bound",
    "WindowsBrokerPipeServer",
]
