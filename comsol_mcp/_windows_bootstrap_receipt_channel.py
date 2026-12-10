"""Authenticated, replay-resistant transfer of Bootstrap companion effect receipts
to the SID3 ControlDaemon service process.

This is the cross-process half of the W30 companion receipt linkage.  The genuine
APPLY/RESTORE effect receipts stay minted only by the original in-process
Bootstrap owner (_windows_bootstrap_companion_receipts); this module defines how
the owner's sealed receipt DOCUMENT (never authority by itself) may be
transferred to the exact ControlDaemon service process that the same install
session created, and everything that daemon must prove before it records the
transfer.

What a daemon-side acceptance proves (and nothing more):

1. Peer provenance from the OS, never from claims.  The pipe transport reports
   the real peer PID (GetNamedPipeServerProcessId / GetNamedPipeClientProcessId
   on production).  The full-precision 100ns creation FILETIME, image path,
   image content hash plus image security-descriptor digest, TokenUser,
   TOKEN_GROUPS, TOKEN_RESTRICTED_SIDS, TokenElevation and the terminal-services
   session id of that exact PID are re-read live at HELLO and re-proven before
   the transfer is committed.  A caller-supplied PID, a self-reported identity,
   or a millisecond birth never substitutes.
2. Both ends bind the same immutable install pins.  The client authenticates the
   daemon as the pinned primary service: live SCM running PID equal to the
   transport peer, live LookupAccountNameW SID equal to the intent's pinned
   primary_service_sid, live sid_type RESTRICTED (3), the enabled service SID
   in TOKEN_GROUPS, the service and write-restricted SIDs in the restricted
   half, TokenUser S-1-5-18, Session 0 and full birth equality. The daemon
   authenticates the client as the exact trusted original Bootstrap PID/birth
   and pinned TokenUser. An interactive actor additionally needs a measured
   elevated token and enabled Administrators group. A pinned LocalSystem actor
   may run in Session 0, as permitted by Bootstrap. Both need an unrestricted
   actor token and the pinned installer image/content/descriptor. Birth ordering
   is also checked but is never treated as proof of the original instance.
3. Effect authority with signing at mint and verification at read.  The receipt
   body stays exactly as the owner minted it (digest unchanged); the signature
   is a separate Ed25519 seal over a domain-separated digest of
   (schema, receipt_sha256, intent_sha256, primary_plan_sha256), produced and
   verified through the pinned cryptography==50.0.1 hazmat Ed25519 primitives
   (requirements-windows-cp312.txt); no hand-written curve or signature code
   exists in this repository.  The private
   half is minted per install session and lives only inside the owning Bootstrap
   process; the daemon verifies against the public key carried by its
   TrustedChannelAuthority, which must be consistent with the profile-pinned
   broker identity.  A body digest alone is tamper evidence only; the signature
   proves the sealed document came from the holder of the install-session
   authority, and the authenticated channel binds that holder to one specific
   process.  A self-minted authority is mechanism only: it carries no trusted
   provenance until the materialization integration pins its verification key,
   and no minted key or acceptance record substitutes for the original installer
   effect in any other lane.
4. Replay and loss discipline.  Every TRANSFER binds the live session's two
   256-bit nonces through its request digest and token, so captured bytes do not
   replay onto a new session.  Each receipt_sha256 is accepted at most once per
   sink; a RESTORE must chain to an APPLY this sink already accepted; a second
   transfer of the same session is refused.  A transport failure at or after the
   TRANSFER leaves both sides in an explicit UNKNOWN with no automatic retry:
   the sink keeps its committed record and reports the undelivered result, the
   client fence refuses further transfers, and any later resubmission of the
   same receipt is refused as a replay.

5. Refusal classification.  A refused transfer is UNKNOWN with safe_retry=false:
   malformed frames, failed signatures or plan pins, identity drift, replay, and
   missing APPLY state.  Durable pairing is wired through dependency injection:
   a production sink (require_durable_ledger=True) must receive the independent
   durable CompanionReceiptLedger from _windows_bootstrap_receipt_store, and the
   anti-replay / APPLY-chaining decision then runs against that pinned object:
   check() before the commit and commit() for the durable append, so replay and
   RESTORE-without-APPLY stay refused across daemon restarts.  Every refusal,
   channel-side or ledger-side, still reports transfer_state=UNKNOWN: the channel
   cannot prove the owner heard the refusal, and an ambiguous durable commit
   stays UNKNOWN too.  The owner-side client treats every such outcome as
   RECOVERY_REQUIRED and never retries the transfer automatically.

Trust pin source (honest state): the daemon's TrustedChannelAuthority needs the
Bootstrap actor SID, the installer image content/descriptor digests, the
install-session verification key and the receipt-channel pipe name/DACL.  Today's
profile/config chain pins none of those.  Until the owning units land the
integration recorded in the W30 report (materialization emits the keypair and
pins the verification key plus the channel fields into the broker config CORE,
which the trusted profile already digest-pins; the Bootstrap owner holds the
private half from provisioning to transfer), a production sink cannot be
constructed, the original fail-closed gates stay in force, and nothing executed
by this module's tests is native Windows acceptance: all evidence is
SOFTWARE_ONLY against fake-native identity and transport fixtures.

The production Windows named-pipe transport now exists as ctypes code (nt-only):
WindowsReceiptChannelNative plus WindowsReceiptPipeClientTransport and
WindowsReceiptPipeServerTransport create the pinned DACL with
FILE_FLAG_FIRST_PIPE_INSTANCE and PIPE_REJECT_REMOTE_CLIENTS, read the kernel
DACL back and require it to equal the pinned descriptor in canonical form,
prove the peer PID through GetNamedPipeClientProcessId /
GetNamedPipeServerProcessId, keep I/O frame-bounded, and close each connection
exactly once; a failed or ambiguous close is UNKNOWN forever and never
repeated.  It has never been executed against a real Windows host from this
workspace: every test touching it is SOFTWARE_ONLY against a fake-native seam,
and the Session-0 / SID3 provenance gate stays the sink's own self-measurement
plus the client-side daemon verification.

Durable pairing scope: the broker configuration requires the original installer
TokenUser to be SYSTEM, and the receipt-store plan can admit that exact trusted
actor. SYSTEM can rewrite both local objects in the same privilege domain, so
the ledger and witness are not independent evidence against SYSTEM or an
administrator. Their restricted-daemon protection is separately checked from
the SID3 token, DACLs and actual handle grants. This prototype remains unwired
from production configuration and lifecycle entrypoints; native Windows
behavior has not been verified here.

This channel delegates no privileged operation: the sink accepts exactly one
closed TRANSFER frame kind per session, performs no SCM, filesystem or network
effect, and an accepted record is an audit entry only.
"""
from __future__ import annotations

import dataclasses
import ctypes
import hashlib
import json
import ntpath
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ._execution_contract import ExecutionContractError

CHANNEL_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-channel/1"
SIGN_SCHEMA = "comsol-mcp.windows-bootstrap-companion-receipt-signature/1"
AUTHORITY_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-channel-authority/1"
RECORD_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-transfer-record/1"
MAX_CHANNEL_FRAME_BYTES = 262_144
_SHA = re.compile(r"\A[0-9a-f]{64}\Z")
_NONCE = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")
_FILETIME_HEX = re.compile(r"\A[0-9a-f]{16}\Z")
_SID = re.compile(r"\AS-[0-9-]+[0-9]\Z")
FILETIME_EPOCH_100NS = 116_444_736_000_000_000
LOCAL_SYSTEM_SID = "s-1-5-18"
WRITE_RESTRICTED_SID = "s-1-5-33"
ADMINISTRATORS_SID = "s-1-5-32-544"
SESSION_ZERO = 0
SERVICE_SID_TYPE_RESTRICTED = 3


class ReceiptChannelError(ExecutionContractError):
    """Closed channel refusal; safe_retry mirrors the broker's unknown-effect rule."""

    def __init__(self, code: str, message: str, *, safe_retry: bool = False):
        super().__init__(code, message, safe_retry=safe_retry, stage="execution")


def _fail(code: str, message: str, *, safe_retry: bool = False) -> None:
    raise ReceiptChannelError(code, message, safe_retry=safe_retry)


def canonical_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _require_sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", what + " must be a lowercase SHA-256 digest")
    return value


def _require_nonce(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _NONCE.fullmatch(value):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", what + " must be a 43-character urlsafe nonce")
    return value


def _require_sid(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SID.fullmatch(value.upper()) or len(value) > 256:
        _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID", what + " must be a well-formed SID string")
    return value.casefold()


def _require_filetime_hex(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _FILETIME_HEX.fullmatch(value):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID",
              what + " must be a raw 100ns creation FILETIME in 16 lowercase hex digits")
    return value


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def session_key(client_nonce: str, server_nonce: str) -> str:
    return hashlib.sha256(("brc1|" + client_nonce + "|" + server_nonce).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Ed25519 via the pinned cryptography distribution (cryptography==50.0.1 in
# requirements-windows-cp312.txt).  No hand-written curve arithmetic or
# signature code lives in this repository: signing and verification use the
# mature hazmat primitives, and every verification failure -- malformed key,
# malformed signature, or bad signature -- reduces to a False the callers must
# treat as a refusal.
# ---------------------------------------------------------------------------


def ed25519_public_key_of(private_key) -> bytes:
    if not isinstance(private_key, Ed25519PrivateKey):
        _fail("RECEIPT_CHANNEL_ED25519_INVALID", "expected a cryptography Ed25519 private key")
    return private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def ed25519_verify(public_key: bytes, signature: bytes, message: bytes) -> bool:
    """Strict verify through cryptography; any decode or math failure is False."""
    if not isinstance(public_key, bytes) or len(public_key) != 32:
        return False
    if not isinstance(signature, bytes) or len(signature) != 64:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def transfer_sign_message(*, receipt_sha256: str, intent_sha256: str,
                          primary_plan_sha256: str) -> bytes:
    return canonical_sha256({"schema": SIGN_SCHEMA, "receipt_sha256": receipt_sha256,
                             "intent_sha256": intent_sha256,
                             "primary_plan_sha256": primary_plan_sha256}).encode("utf-8")


# ---------------------------------------------------------------------------
# Install-session authority
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ReceiptSigningAuthority:
    """The private install-session half; it never leaves the owning process.

    The authority holds only the live cryptography key OBJECT: no raw seed or
    encoded private bytes are retained anywhere in this object, so it cannot be
    serialized or logged.  A self-minted authority is mechanism, not trust: it
    counts as an install-session binding only once the materialization
    integration pins its public key into the profile-pinned config CORE.
    """

    private_key: Ed25519PrivateKey
    public_key: bytes
    public_key_sha256: str

    def sign(self, message: bytes) -> bytes:
        return self.private_key.sign(message)


def new_receipt_signing_authority() -> ReceiptSigningAuthority:
    private = Ed25519PrivateKey.generate()
    public = ed25519_public_key_of(private)
    return ReceiptSigningAuthority(private, public, hashlib.sha256(public).hexdigest())


@dataclasses.dataclass(frozen=True)
class TrustedChannelAuthority:
    """Everything the daemon must already trust before it can accept a transfer.

    Every value comes from the daemon's trusted context (the trusted profile
    load and, once the owning-unit integration lands, the pinned broker config
    core), never from the transfer itself.  Construction refuses an unsafe DACL
    or a missing channel pipe name.  The verification key is bound to the
    profile-pinned broker identity by construction of the integration: the key
    digest and the broker SID both sit inside the config core that the profile
    digest-pins, so a key cannot be swapped without breaking the profile pin.

    The installer PID and raw birth time must be measured from the original
    Bootstrap owner and authenticated into that same trusted context before
    the daemon accepts a transfer. Merely copying peer-supplied values into
    this object would not establish provenance. This module provides no
    production materialization of those pins.
    """

    pipe_name: str
    actor_user_sid: str
    installer_image_path: str
    installer_image_sha256: str
    installer_image_security_sha256: str
    installer_pid: int
    installer_birth_filetime_hex: str
    verification_key_hex: str
    primary_service_name: str
    primary_service_sid: str
    broker_service_name: str
    broker_service_sid: str
    broker_binary_path: str
    broker_binary_sha256: str
    broker_service_security_sha256: str
    expected_intent_sha256: "str | None" = None
    expected_plan_sha256: "str | None" = None
    schema: str = AUTHORITY_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != AUTHORITY_SCHEMA:
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID", "closed channel authority schema required")
        if (not isinstance(self.pipe_name, str) or not self.pipe_name.startswith("\\\\.\\pipe\\")
                or len(self.pipe_name) > 256 or any(ord(c) < 32 for c in self.pipe_name)):
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID",
                  "the channel pipe name is not a local named pipe")
        for field in ("actor_user_sid", "primary_service_sid", "broker_service_sid"):
            # Store the normalized form: every comparison against a measured token
            # uses the casefolded SID the sink/daemon reads back, and a pin that only
            # differed in case would otherwise silently never match.
            object.__setattr__(self, field, _require_sid(getattr(self, field), field))
        if self.primary_service_sid == self.broker_service_sid:
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID",
                  "the SID3 primary service and the SID1 broker must be distinct principals")
        for field in ("installer_image_sha256", "installer_image_security_sha256",
                      "broker_binary_sha256", "broker_service_security_sha256"):
            _require_sha(getattr(self, field), field)
        if type(self.installer_pid) is not int or not 0 < self.installer_pid <= 0xFFFFFFFF:
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID", "the original installer PID must be a positive DWORD")
        _require_filetime_hex(self.installer_birth_filetime_hex, "installer_birth_filetime_hex")
        key = self.verification_key_hex
        if (not isinstance(key, str) or len(key) != 64
                or any(c not in "0123456789abcdef" for c in key)):
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID",
                  "the install-session verification key must be 32 raw hex-encoded bytes")
        for field in ("installer_image_path", "primary_service_name", "broker_service_name",
                      "broker_binary_path"):
            if not isinstance(getattr(self, field), str) or not getattr(self, field):
                _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID", field + " is required")
        for field in ("expected_intent_sha256", "expected_plan_sha256"):
            value = getattr(self, field)
            if value is not None:
                _require_sha(value, field)
        verify_pipe_dacl(build_pipe_sddl(self), self)

    def verification_key(self) -> bytes:
        return bytes.fromhex(self.verification_key_hex)


def build_pipe_sddl(authority: TrustedChannelAuthority) -> str:
    """The only accepted receipt-pipe DACL: SYSTEM, the pinned actor, SID3 self.

    FILE_FLAG_FIRST_PIPE_INSTANCE and PIPE_REJECT_REMOTE_CLIENTS belong to the
    transport creation flags (the same pinned shape as the broker pipe), not to
    the descriptor.  The actor entry is what makes the DACL work with the
    elevated user's real token; the primary service SID entry covers the
    daemon's own SID3 token and SY covers LocalSystem. Use the already-mapped
    file-object masks, rather than GENERIC_* bits whose representation may be
    changed by the kernel when it attaches the descriptor to a named pipe.
    0x0012019f is FILE_GENERIC_READ | FILE_GENERIC_WRITE; 0x001f01ff is
    FILE_ALL_ACCESS. The single first-instance pipe is separately enforced.
    """
    actor_ace = ("" if authority.actor_user_sid == LOCAL_SYSTEM_SID
                 else "(A;;0x0012019f;;;" + authority.actor_user_sid.upper() + ")")
    return ("D:P(A;;0x001f01ff;;;SY)" + actor_ace
            + "(A;;0x0012019f;;;" + authority.primary_service_sid.upper() + ")")


def verify_pipe_dacl(sddl: str, authority: TrustedChannelAuthority) -> None:
    if sddl != build_pipe_sddl(authority):
        _fail("RECEIPT_CHANNEL_DACL_INVALID",
              "the receipt pipe DACL must grant exactly SYSTEM, the pinned actor and "
              "the SID3 primary service SID, protected and nothing else")


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

HELLO_FIELDS = {"schema", "type", "client_nonce", "client_pid", "client_creation_epoch_ms",
                "client_creation_filetime_hex", "client_image"}
ACK_FIELDS = {"schema", "type", "server_nonce", "service_name", "service_sid", "pid",
              "process_start_epoch_ms", "process_start_filetime_hex"}
TRANSFER_FIELDS = {"schema", "type", "request_id", "phase", "intent_sha256",
                   "primary_plan_sha256", "receipt_sha256", "source_apply_receipt_sha256",
                   "document", "signature", "request_sha256", "token"}
RESULT_FIELDS = {"schema", "type", "request_id", "status", "code", "safe_retry",
                 "transfer_state", "record"}


def encode_frame(message: Mapping[str, Any]) -> bytes:
    frame = json.dumps(message, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(frame) > MAX_CHANNEL_FRAME_BYTES:
        _fail("RECEIPT_CHANNEL_FRAME_TOO_LARGE", "wire frame exceeds the bounded size")
    return len(frame).to_bytes(4, "big") + frame


def _strict_object(pairs: list) -> dict:
    document: dict = {}
    for key, value in pairs:
        if key in document:
            _fail("RECEIPT_CHANNEL_FRAME_INVALID", "duplicate JSON key in a closed frame")
        document[key] = value
    return document


def _strict_constant(_text: str) -> float:
    _fail("RECEIPT_CHANNEL_FRAME_INVALID", "a non-finite JSON constant is not accepted")


def _strict_float(text: str) -> float:
    value = float(text)
    if value != value or value in (float("inf"), float("-inf")):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "a non-finite JSON number is not accepted")
    return value


def _decode_one(data: bytes, offset: int) -> tuple:
    if offset + 4 > len(data):
        _fail("RECEIPT_CHANNEL_FRAME_TRUNCATED", "frame length prefix is truncated")
    size = int.from_bytes(data[offset:offset + 4], "big")
    if not 0 < size <= MAX_CHANNEL_FRAME_BYTES or offset + 4 + size > len(data):
        _fail("RECEIPT_CHANNEL_FRAME_TRUNCATED", "frame body is missing or exceeds the bound")
    try:
        message = json.loads(data[offset + 4:offset + 4 + size].decode("utf-8"),
                             object_pairs_hook=_strict_object, parse_constant=_strict_constant,
                             parse_float=_strict_float)
    except ReceiptChannelError:
        raise
    except (UnicodeDecodeError, ValueError):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "frame body is not strict closed JSON")
    if not isinstance(message, dict):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "frame body is not an object")
    if message.get("schema") != CHANNEL_SCHEMA:
        _fail("RECEIPT_CHANNEL_FRAME_INVALID",
              "frame schema differs from the pinned channel schema")
    return message, offset + 4 + size


def _validate_hello(message: Mapping[str, Any]) -> dict:
    if set(message) != HELLO_FIELDS or message["type"] != "HELLO":
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "HELLO fields are not closed")
    pid, birth_ms = message["client_pid"], message["client_creation_epoch_ms"]
    birth_hex = _require_filetime_hex(message["client_creation_filetime_hex"],
                                      "client_creation_filetime_hex")
    if (type(pid) is not int or not 0 < pid < 2**32
            or type(birth_ms) is not int or not 0 < birth_ms <= 2**53 - 1
            or birth_ms != (int(birth_hex, 16) - FILETIME_EPOCH_100NS) // 10_000
            or not isinstance(message["client_image"], str)
            or not 0 < len(message["client_image"]) <= 32768):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID",
              "HELLO process claims are malformed or the two birth forms disagree")
    return {"client_nonce": _require_nonce(message["client_nonce"], "client_nonce"),
            "client_pid": pid, "client_creation_epoch_ms": birth_ms,
            "client_creation_filetime_hex": birth_hex, "client_image": message["client_image"]}


def _validate_ack(message: Mapping[str, Any]) -> dict:
    if set(message) != ACK_FIELDS or message["type"] != "ACK":
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "ACK fields are not closed")
    pid, birth_ms = message["pid"], message["process_start_epoch_ms"]
    birth_hex = _require_filetime_hex(message["process_start_filetime_hex"],
                                      "process_start_filetime_hex")
    if (type(pid) is not int or not 0 < pid < 2**32
            or type(birth_ms) is not int or not 0 < birth_ms <= 2**53 - 1
            or birth_ms != (int(birth_hex, 16) - FILETIME_EPOCH_100NS) // 10_000
            or not isinstance(message["service_name"], str)
            or not isinstance(message["service_sid"], str)):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID",
              "ACK process or service claims are malformed or the two birth forms disagree")
    return {"server_nonce": _require_nonce(message["server_nonce"], "server_nonce"),
            "service_name": message["service_name"], "service_sid": message["service_sid"],
            "pid": pid, "process_start_epoch_ms": birth_ms,
            "process_start_filetime_hex": birth_hex}


def _transfer_request_sha(message: Mapping[str, Any]) -> str:
    return canonical_sha256({"type": "TRANSFER", "phase": message["phase"],
                             "intent_sha256": message["intent_sha256"],
                             "primary_plan_sha256": message["primary_plan_sha256"],
                             "receipt_sha256": message["receipt_sha256"],
                             "source_apply_receipt_sha256": message["source_apply_receipt_sha256"],
                             "document": message["document"], "signature": message["signature"]})


def _validate_transfer(message: Mapping[str, Any]) -> dict:
    if set(message) != TRANSFER_FIELDS or message["type"] != "TRANSFER":
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "TRANSFER fields are not closed")
    if message["phase"] not in ("APPLY", "RESTORE"):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "phase must be APPLY or RESTORE")
    for field in ("intent_sha256", "primary_plan_sha256", "receipt_sha256"):
        _require_sha(message[field], field)
    source = message["source_apply_receipt_sha256"]
    if source is not None:
        _require_sha(source, "source_apply_receipt_sha256")
    if not isinstance(message["document"], dict):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "the transfer document must be an object")
    signature = message["signature"]
    if (not isinstance(signature, str) or len(signature) != 128
            or any(c not in "0123456789abcdef" for c in signature)):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "the receipt signature must be 64 raw hex bytes")
    _require_sha(message["request_sha256"], "request_sha256")
    if _require_sha(message["request_sha256"], "request_sha256") != _transfer_request_sha(message):
        _fail("RECEIPT_CHANNEL_REQUEST_SHA_MISMATCH",
              "request_sha256 does not recompute from the transfer document it carries")
    return {"request_id": _require_nonce(message["request_id"], "request_id"),
            "phase": message["phase"], "intent_sha256": message["intent_sha256"],
            "primary_plan_sha256": message["primary_plan_sha256"],
            "receipt_sha256": message["receipt_sha256"],
            "source_apply_receipt_sha256": source, "document": message["document"],
            "signature": signature, "request_sha256": message["request_sha256"],
            "token": _require_sha(message["token"], "token")}


def transfer_token(*, key: str, request_id: str, request_sha256: str,
                   client_nonce: str, server_nonce: str) -> str:
    return hashlib.sha256("|".join((key, request_id, request_sha256,
                                    client_nonce, server_nonce)).encode("utf-8")).hexdigest()


def _validate_result(message: Mapping[str, Any]) -> dict:
    if (not isinstance(message, Mapping) or set(message) != RESULT_FIELDS
            or message["schema"] != CHANNEL_SCHEMA or message["type"] != "RESULT"):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT fields are not closed")
    if message["status"] not in ("ACCEPTED", "REFUSED"):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT status is outside the closed set")
    code = message["code"]
    if code is not None and (not isinstance(code, str)
                             or not re.fullmatch(r"[A-Z0-9_]{1,64}", code)):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT code is malformed")
    if type(message["safe_retry"]) is not bool:
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT safe_retry must be a boolean")
    if message["transfer_state"] not in ("COMPLETED", "UNKNOWN"):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT transfer_state is outside the closed set")
    record = message["record"]
    if record is not None and not isinstance(record, dict):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT record must be an object or null")
    if message["safe_retry"] is not False:
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "RESULT can never authorize an automatic retry")
    if message["status"] == "ACCEPTED":
        if code is not None or message["transfer_state"] != "COMPLETED" or record is None:
            _fail("RECEIPT_CHANNEL_FRAME_INVALID", "accepted RESULT is not a completed record")
    elif code is None or message["transfer_state"] != "UNKNOWN" or record is not None:
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "refused RESULT has inconsistent fields")
    return {"request_id": _require_nonce(message["request_id"], "request_id"),
            "status": message["status"], "code": code, "safe_retry": message["safe_retry"],
            "transfer_state": message["transfer_state"], "record": record}


def _result(request_id: str, status: str, *, code, safe_retry: bool,
            transfer_state: str, record) -> dict:
    return {"schema": CHANNEL_SCHEMA, "type": "RESULT", "request_id": request_id,
            "status": status, "code": code, "safe_retry": safe_retry,
            "transfer_state": transfer_state, "record": record}


# ---------------------------------------------------------------------------
# Identity helpers shared by both sides
# ---------------------------------------------------------------------------


def _proven_birth(observed: Mapping[str, Any]) -> str:
    hex_value = observed.get("creation_filetime_hex")
    if not isinstance(hex_value, str) or not _FILETIME_HEX.fullmatch(hex_value):
        _fail("RECEIPT_CHANNEL_BIRTH_UNPROVEN",
              "the queried peer carries no raw 100ns creation FILETIME at full precision")
    hundred_ns = observed.get("creation_filetime_100ns")
    if type(hundred_ns) is not int or format(hundred_ns, "016x") != hex_value:
        _fail("RECEIPT_CHANNEL_BIRTH_UNPROVEN",
              "the queried peer's two creation FILETIME forms disagree")
    epoch_ms = observed.get("creation_epoch_ms")
    if type(epoch_ms) is not int or epoch_ms != (hundred_ns - FILETIME_EPOCH_100NS) // 10_000:
        _fail("RECEIPT_CHANNEL_BIRTH_UNPROVEN",
              "the queried peer's millisecond birth does not match its raw FILETIME")
    return hex_value


def _group_sids(observed: Mapping[str, Any]) -> list:
    groups = observed.get("token_group_sids")
    if not isinstance(groups, list) or any(not isinstance(item, str) for item in groups):
        _fail("RECEIPT_CHANNEL_TOKEN_UNREADABLE", "TOKEN_GROUPS were not a string list")
    return [item.casefold() for item in groups]


def _enabled_group_sids(observed: Mapping[str, Any]) -> list:
    groups = _group_sids(observed)
    enabled = observed.get("token_enabled_group_sids")
    if (observed.get("token_group_attributes_read") is not True
            or not isinstance(enabled, list)
            or any(not isinstance(item, str) for item in enabled)):
        _fail("RECEIPT_CHANNEL_TOKEN_UNREADABLE",
              "TOKEN_GROUPS enable/deny-only attributes were not measured")
    normalized = [item.casefold() for item in enabled]
    if not set(normalized).issubset(set(groups)):
        _fail("RECEIPT_CHANNEL_TOKEN_UNREADABLE",
              "enabled token groups are inconsistent with the measured TOKEN_GROUPS")
    return normalized


def _restricted_sids(observed: Mapping[str, Any]) -> list:
    restricted = observed.get("token_restricted_sids")
    if (not isinstance(restricted, list) or any(not isinstance(item, str) for item in restricted)
            or observed.get("token_restricted_sids_read") is not True):
        _fail("RECEIPT_CHANNEL_TOKEN_UNREADABLE",
              "TOKEN_RESTRICTED_SIDS was not read; an unreadable list is not proof of no restrictions")
    return [item.casefold() for item in restricted]


def _proven_elevation(observed: Mapping[str, Any]) -> bool:
    elevation = observed.get("token_elevation")
    if type(elevation) is not bool:
        _fail("RECEIPT_CHANNEL_TOKEN_UNREADABLE",
              "TokenElevation was not measured; elevation is never assumed")
    return elevation


def _proven_session(observed: Mapping[str, Any]) -> int:
    session = observed.get("session_id")
    if type(session) is not int:
        _fail("RECEIPT_CHANNEL_SESSION_UNPROVEN",
              "the queried peer carries no measured terminal-services session id")
    return session


# ---------------------------------------------------------------------------
# Bootstrap-side client
# ---------------------------------------------------------------------------


class BootstrapReceiptTransferClient:
    """One authenticated transfer session from the owning Bootstrap process.

    The client is bound to one minted CompanionReceipt object: document, digest
    and signature are read from that owner-held instance, never from a
    caller-supplied dict.  The session authenticates the daemon side before any
    receipt byte leaves this process, and any transport loss at or after the
    TRANSFER poisons this client: the outcome is UNKNOWN, no retry is automatic,
    and the caller must reconcile against the daemon audit rather than resend.
    The original receipt is reserved before opening, so another client in the
    same installer process cannot evade that fence. The sink still needs its own
    durable anti-replay authority across daemon restarts.
    """

    def __init__(self, *, installer: Any, receipt: Any, signing: Any,
                 transport_factory: Callable[[], Any], identity_api: Any,
                 expected_primary_binary_path: "str | None" = None):
        from ._windows_bootstrap_companion_receipts import (
            APPLY_SCHEMA, RESTORE_SCHEMA, CompanionReceipt, ReceiptSigningAuthority)
        if (type(receipt) is not CompanionReceipt or receipt._installer is not installer
                or (receipt is not getattr(installer, "_apply_receipt", None)
                    and receipt is not getattr(installer, "_restore_receipt", None))):
            _fail("RECEIPT_CHANNEL_FOREIGN_RECEIPT",
                  "the client transfers only the receipt minted by this installer owner")
        if (type(signing) is not ReceiptSigningAuthority
                or getattr(installer, "_receipt_signing", None) is not signing):
            _fail("RECEIPT_CHANNEL_AUTHORITY_MISSING",
                  "transfer requires this original installer's signing authority provisioned at mint")
        if not callable(transport_factory) or identity_api is None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_REQUIRED",
                  "transport_factory and identity_api are required")
        self._apply_schema, self._restore_schema = APPLY_SCHEMA, RESTORE_SCHEMA
        self.intent, self.plan = installer.intent, installer.plan
        self.receipt, self.signing = receipt, signing
        self._transport_factory = transport_factory
        self._identity = identity_api
        expected_binary = self.plan.argv[0] if self.plan.argv else None
        if (not isinstance(expected_binary, str) or not expected_binary
                or ntpath.normcase(self.intent.binary_path) != ntpath.normcase(expected_binary)
                or (expected_primary_binary_path is not None
                    and ntpath.normcase(expected_primary_binary_path) != ntpath.normcase(expected_binary))):
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon and companion executable must be the one in the approved plans")
        self._expected_binary = expected_binary
        self._transport = None
        self._key = None
        self._nonces = None
        self._server_pid = None
        self._server_birth_hex = None
        self._transferred = False
        self._unknown = False
        self._outcome = None
        self._fence = None
        self._close_unconfirmed = []
        self._close_unknown = None

    def open(self) -> None:
        if self._fence is not None or self._unknown:
            # Any session fault on this channel is RECOVERY_REQUIRED, never a retry:
            # either the transfer outcome is unknown, or the peer provenance (PID,
            # creation time, image, token) or the transport itself failed while the
            # session was live. A fresh client for this same original receipt
            # cannot clear the owner-side reservation; recovery must reconcile
            # against independently durable authority, never replay here.
            _fail(self._fence or "RECEIPT_CHANNEL_TRANSFER_UNKNOWN",
                  "this receipt-transfer client is fenced as RECOVERY_REQUIRED after "
                  + (self._fence or "RECEIPT_CHANNEL_TRANSFER_UNKNOWN")
                  + "; no automatic retry is allowed and the outcome must be reconciled "
                  "against the daemon audit")
        if self._transport is not None:
            _fail("RECEIPT_CHANNEL_SESSION_ACTIVE", "close() before opening a new session")
        if self._close_unknown is not None or self._close_unconfirmed:
            _fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                  "a prior channel transport close ended unknown; no new session may start "
                  "over unproven pipe handles")
        if not self.receipt._claim_transfer_once():
            self._unknown = True
            self._fence = "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT"
            self._outcome = "RECOVERY_REQUIRED"
            _fail(self._fence, "this original receipt already had a channel opening attempt; "
                  "a fresh client cannot automatically replay it")
        try:
            transport = self._transport_factory()
        except BaseException as exc:
            self._unknown = True
            self._fence = "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED"
            self._outcome = "RECOVERY_REQUIRED"
            raise ReceiptChannelError(
                self._fence, "the receipt pipe could not be opened with a known outcome",
                safe_retry=False) from exc
        try:
            claims = self._own_claims()
            client_nonce = new_nonce()
            hello = {"schema": CHANNEL_SCHEMA, "type": "HELLO", "client_nonce": client_nonce,
                     "client_pid": claims["pid"],
                     "client_creation_epoch_ms": claims["creation_epoch_ms"],
                     "client_creation_filetime_hex": claims["creation_filetime_hex"],
                     "client_image": claims["image_path"]}
            ack = _validate_ack(self._exchange(transport, encode_frame(hello)))
            peer_pid = self._transport_peer_pid(transport)
            self._verify_daemon(ack, peer_pid)
        except BaseException as exc:
            close_error = self._close_once(transport)
            if close_error is not None:
                self._close_unknown = close_error
            # Frames (at least HELLO) may already have crossed: the session outcome
            # is unproven, so this client is fenced and every later attempt needs a
            # deliberate new session by an operator who has read the daemon audit.
            self._fence = "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED"
            self._outcome = "RECOVERY_REQUIRED"
            if isinstance(exc, ExecutionContractError):
                raise
            raise ReceiptChannelError(
                self._fence, "the receipt-pipe handshake ended with an unknown outcome",
                safe_retry=False) from exc
        self._transport = transport
        self._key = session_key(client_nonce, ack["server_nonce"])
        self._nonces = (client_nonce, ack["server_nonce"])
        self._server_pid = peer_pid
        self._server_birth_hex = ack["process_start_filetime_hex"]

    def close(self) -> None:
        if self._close_unknown is not None:
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                "the earlier receipt-pipe close is unresolved and is never repeated",
                safe_retry=False) from self._close_unknown
        transport, self._transport = self._transport, None
        self._key, self._nonces = None, None
        close_error = self._close_once(transport)
        if close_error is not None:
            self._close_unknown = close_error
            self._unknown = True
            self._fence = "RECEIPT_CHANNEL_CLOSE_UNKNOWN"
            self._outcome = "RECOVERY_REQUIRED"
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                "the channel transport close failed; the close is unknown, the handle is "
                "retained, and no further session may start from this client", safe_retry=False)

    def _close_once(self, transport):
        if transport is None:
            return None
        try:
            transport.close()
        except BaseException as exc:
            self._close_unconfirmed.append(transport)
            return exc
        return None

    def _own_claims(self) -> dict:
        api = self._identity
        claims = api.process_identity(api.current_process_id())
        birth_hex = _proven_birth(claims)
        if (not isinstance(claims.get("image_path"), str) or not claims["image_path"]
                or type(claims.get("pid")) is not int or not 0 < claims["pid"] < 2**32):
            _fail("RECEIPT_CHANNEL_CLIENT_IDENTITY_INVALID", "own process identity is incomplete")
        return {"pid": claims["pid"], "image_path": claims["image_path"],
                "creation_epoch_ms": claims["creation_epoch_ms"],
                "creation_filetime_hex": birth_hex}

    @staticmethod
    def _transport_peer_pid(transport) -> int:
        try:
            peer_pid = transport.peer_pid()
        except BaseException as exc:
            raise ReceiptChannelError("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                      "the transport could not report the real pipe server PID",
                                      safe_retry=False) from exc
        if type(peer_pid) is not int or not 0 < peer_pid < 2**32:
            _fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN", "the transport peer PID is not a real PID")
        return peer_pid

    @staticmethod
    def _exchange(transport, frame: bytes) -> dict:
        message, _ = _decode_one(transport.request(frame), 0)
        return message

    def _verify_daemon(self, ack: dict, peer_pid: int) -> None:
        intent, plan = self.intent, self.plan
        if (ack["service_name"] != plan.service_name
                or ack["service_sid"].casefold() != intent.primary_service_sid.casefold()):
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the pipe server names a service outside this install session")
        api = self._identity
        if api.service_running_pid(plan.service_name) != peer_pid or ack["pid"] != peer_pid:
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the SCM-running PID and the transport-authenticated PID must be one process")
        if api.lookup_service_sid(plan.service_name).casefold() != intent.primary_service_sid.casefold():
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the live primary service SID differs from the pinned primary_service_sid")
        if api.service_sid_type(plan.service_name) != SERVICE_SID_TYPE_RESTRICTED:
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the ControlDaemon service must be live RESTRICTED (sid_type 3)")
        try:
            observed = api.process_identity(peer_pid)
        except BaseException as exc:
            raise ReceiptChannelError("RECEIPT_CHANNEL_DAEMON_LIVENESS_UNKNOWN",
                                      "the daemon peer process could not be queried",
                                      safe_retry=False) from exc
        if _proven_birth(observed) != ack["process_start_filetime_hex"]:
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon peer birth differs from its authenticated ACK claim")
        if _proven_session(observed) != SESSION_ZERO:
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon peer is not measured in the services session (0)")
        if str(observed.get("token_user_sid", "")).casefold() != LOCAL_SYSTEM_SID:
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon peer TokenUser is not LocalSystem")
        if intent.primary_service_sid.casefold() not in _enabled_group_sids(observed):
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon peer does not carry the enabled primary service SID")
        restricted = _restricted_sids(observed)
        if (intent.primary_service_sid.casefold() not in restricted
                or WRITE_RESTRICTED_SID not in restricted):
            _fail("RECEIPT_CHANNEL_DAEMON_NOT_RESTRICTED",
                  "the daemon peer token lacks the pinned primary or write-restricted SID")
        if (self._expected_binary is not None
                and ntpath.normcase(str(observed.get("image_path")))
                != ntpath.normcase(self._expected_binary)):
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon peer image differs from the pinned primary service binary")
        try:
            image_sha = api.file_sha256(self._expected_binary)
            image_sd = api.file_security_sha256(self._expected_binary)
        except BaseException as exc:
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                "the daemon executable content or security descriptor could not be measured",
                safe_retry=False) from exc
        if (image_sha != intent.binary_sha256 or image_sd != intent.binary_security_sha256):
            _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                  "the daemon executable content or security descriptor differs from the approved pin")

    def build_transfer(self) -> dict:
        document = self.receipt.document()
        if document.get("receipt_sha256") != self.receipt.receipt_sha256:
            _fail("RECEIPT_CHANNEL_RECEIPT_DRIFT",
                  "the owner receipt document no longer binds its digest")
        if document["schema"] == self._apply_schema:
            phase = "APPLY"
        elif document["schema"] == self._restore_schema:
            phase = "RESTORE"
        else:
            _fail("RECEIPT_CHANNEL_PHASE_MISMATCH", "unknown receipt schema")
        signed_message = transfer_sign_message(
            receipt_sha256=self.receipt.receipt_sha256,
            intent_sha256=self.intent.sha256,
            primary_plan_sha256=self.plan.sha256)
        signature = self.receipt.signature
        if (type(signature) is not bytes
                or not ed25519_verify(self.signing.public_key, signature, signed_message)):
            _fail("RECEIPT_CHANNEL_SIGNATURE_INVALID",
                  "the original mint-time receipt signature is missing or no longer verifies")
        message = {"schema": CHANNEL_SCHEMA, "type": "TRANSFER", "request_id": new_nonce(),
                   "phase": phase, "intent_sha256": self.intent.sha256,
                   "primary_plan_sha256": self.plan.sha256,
                   "receipt_sha256": self.receipt.receipt_sha256,
                   "source_apply_receipt_sha256": document.get("source_apply_receipt_sha256"),
                   "document": document, "signature": signature.hex(),
                   "request_sha256": "0" * 64, "token": "0" * 64}
        message["request_sha256"] = _transfer_request_sha(message)
        return message

    def _verify_accepted_record(self, record: dict, message: dict) -> None:
        """Bind the accepted audit record to this exact authenticated transfer."""
        api = self._identity
        own_pid = api.current_process_id()
        own = api.process_identity(own_pid)
        peer = api.process_identity(self._server_pid)
        own_birth = _proven_birth(own)
        peer_birth = _proven_birth(peer)
        self._verify_daemon({"service_name": self.plan.service_name,
                             "service_sid": self.intent.primary_service_sid,
                             "pid": self._server_pid,
                             "process_start_filetime_hex": self._server_birth_hex}, self._server_pid)
        if (own.get("pid") != own_pid or peer.get("pid") != self._server_pid
                or peer_birth != self._server_birth_hex
                or not isinstance(own.get("token_user_sid"), str)
                or not own["token_user_sid"] or not isinstance(own.get("image_path"), str)
                or not isinstance(peer.get("image_path"), str)):
            _fail("RECEIPT_CHANNEL_RESPONSE_UNBOUND", "RESULT peer identity is no longer proven")
        expected = {
            "schema": RECORD_SCHEMA, "phase": message["phase"],
            "receipt_sha256": message["receipt_sha256"],
            "receipt_schema": message["document"]["schema"],
            "source_apply_receipt_sha256": message["source_apply_receipt_sha256"],
            "intent_sha256": self.intent.sha256, "primary_plan_sha256": self.plan.sha256,
            "primary_service_name": self.plan.service_name,
            "primary_service_sid": self.intent.primary_service_sid.casefold(),
            "broker_service_name": self.intent.service_name,
            "broker_service_sid": self.intent.service_sid.casefold(),
            "owner_pid": own_pid, "owner_birth_filetime_hex": own_birth,
            "owner_image": own["image_path"],
            "owner_token_user_sid": own["token_user_sid"].casefold(),
            "daemon_pid": self._server_pid, "daemon_birth_filetime_hex": peer_birth,
            "daemon_image": peer["image_path"],
            "verification_key_sha256": hashlib.sha256(self.signing.public_key).hexdigest(),
            "session_binding_sha256": hashlib.sha256(self._key.encode("utf-8")).hexdigest(),
        }
        if (set(record) != set(expected) | {"record_sha256"}
                or any(record.get(key) != value for key, value in expected.items())
                or record.get("record_sha256") != canonical_sha256(expected)):
            _fail("RECEIPT_CHANNEL_RESPONSE_UNBOUND",
                  "the accepted RESULT does not bind the original receipt and live peers")

    def transfer(self) -> dict:
        if self._transport is None:
            _fail("RECEIPT_CHANNEL_SESSION_INACTIVE", "open() an authenticated session first")
        if self._transferred or self._unknown:
            _fail("RECEIPT_CHANNEL_ONE_SHOT",
                  "this session already carried one transfer; a further attempt is refused "
                  "and an ambiguous outcome must be reconciled, never replayed")
        message = self.build_transfer()
        client_nonce, server_nonce = self._nonces or ("", "")
        message["token"] = transfer_token(key=self._key or "", request_id=message["request_id"],
                                          request_sha256=message["request_sha256"],
                                          client_nonce=client_nonce, server_nonce=server_nonce)
        transport = self._transport
        try:
            peer_pid = self._transport_peer_pid(transport)
            if peer_pid != self._server_pid:
                _fail("RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH",
                      "the receipt-pipe server PID changed before transfer")
            self._verify_daemon({"service_name": self.plan.service_name,
                                 "service_sid": self.intent.primary_service_sid,
                                 "pid": self._server_pid,
                                 "process_start_filetime_hex": self._server_birth_hex}, peer_pid)
            answer = self._exchange(transport, encode_frame(message))
            result = _validate_result(answer)
            if result["request_id"] != message["request_id"]:
                _fail("RECEIPT_CHANNEL_RESPONSE_UNBOUND", "RESULT does not bind this request")
            if result["status"] == "ACCEPTED":
                self._verify_accepted_record(result["record"], message)
        except BaseException as exc:
            # The TRANSFER may already have reached and been committed by the
            # daemon: the outcome is unknown by construction, this client is
            # poisoned, and no resend happens here.
            self._transferred, self._unknown = True, True
            self._outcome = "UNKNOWN"
            self._fence = "RECEIPT_CHANNEL_TRANSFER_UNKNOWN"
            self._transport = None
            self._key, self._nonces = None, None
            self._close_unconfirmed.append(transport)
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_TRANSFER_UNKNOWN",
                "the transfer outcome is unknown: the daemon may have committed it; this "
                "client refuses every further attempt and the outcome must stay UNKNOWN "
                "against the daemon audit", safe_retry=False) from exc
        self._transferred = True
        if result["status"] == "REFUSED":
            self._unknown = True
            self._fence = result["code"] or "RECEIPT_CHANNEL_TRANSFER_UNKNOWN"
            self._outcome = "RECOVERY_REQUIRED"
            raise ReceiptChannelError(result["code"] or "RECEIPT_CHANNEL_REFUSED",
                                      "the daemon refused the receipt transfer; the daemon "
                                      "decides transfer_state and always answers "
                                      "safe_retry=false", safe_retry=result["safe_retry"])
        self._outcome = "ACCEPTED"
        return result["record"] or {}

    def pending_state(self) -> str:
        if self._outcome:
            return self._outcome
        if self._unknown or self._fence is not None:
            return "RECOVERY_REQUIRED"
        return "NOT_SENT"


# ---------------------------------------------------------------------------
# Daemon-side sink
# ---------------------------------------------------------------------------


class BootstrapReceiptSink:
    """The SID3 daemon's one-lane receipt sink: validate, bind, record once.

    Constructing a sink requires the daemon's TrustedChannelAuthority; without
    the install-session verification key the sink cannot exist, so the original
    fail-closed posture survives integration gaps.  Every decision reads the OS:
    the transport-reported peer PID is re-queried at HELLO and again before the
    record is committed.  The sink performs no SCM or filesystem effect and
    delegates no privileges; an accepted record is an audit entry.  A production
    sink additionally receives the independent durable receipt ledger by
    dependency injection (CompanionReceiptLedger from
    _windows_bootstrap_receipt_store, constructed there against its own pinned
    ReceiptStorePlan and native object seam): the anti-replay and APPLY-chaining
    decision is that ledger's check(), and the append is its commit(), so the
    durable APPLY/RESTORE pairing decisions survive daemon restarts.  The sink
    itself still performs no I/O of its own; the append happens inside the
    injected component.  With require_durable_ledger=True a missing ledger is a
    construction refusal, never a silent in-memory fallback.
    """

    def __init__(self, *, authority, identity_api, pipe_sddl: "str | None" = None,
                 ledger: Any = None, require_durable_ledger: bool = False):
        if authority is None or identity_api is None:
            _fail("RECEIPT_CHANNEL_AUTHORITY_MISSING",
                  "a production sink requires the trusted channel authority and an identity API; "
                  "without the install-session verification key this daemon stays fail closed")
        if require_durable_ledger and ledger is None:
            _fail("RECEIPT_CHANNEL_DURABLE_LEDGER_REQUIRED",
                  "this sink is constructed in production mode and must receive the independent "
                  "durable receipt ledger; an in-memory sink cannot prove what a prior daemon "
                  "instance committed, so a missing ledger stays a refusal")
        if ledger is not None and not (callable(getattr(ledger, "check", None))
                                       and callable(getattr(ledger, "commit", None))):
            _fail("RECEIPT_CHANNEL_DURABLE_LEDGER_INVALID",
                  "the injected durable ledger must expose check(transfer) and "
                  "commit(transfer, record_body) with the CompanionReceiptLedger shape")
        self._ledger = ledger
        from ._windows_bootstrap_companion_receipts import APPLY_SCHEMA, RESTORE_SCHEMA
        self._apply_schema, self._restore_schema = APPLY_SCHEMA, RESTORE_SCHEMA
        verify_pipe_dacl(pipe_sddl or build_pipe_sddl(authority), authority)
        self.authority = authority
        self._identity = identity_api
        self._self_measured = self._measure_self()
        self.consumed: dict = {}
        self.accepted_apply: dict = {}
        self.pending_unknown: list = []
        self.records: list = []
        self.refusals: list = []
        self.aborted_sessions: list = []

    def _abort(self, code: str) -> None:
        """Audit a session that never reached the ACK; the outcome stays UNKNOWN."""
        self.aborted_sessions.append({"code": code, "transfer_state": "UNKNOWN"})

    def _measure_self(self) -> dict:
        api = self._identity
        pid = api.current_process_id()
        row = api.process_identity(pid)
        birth_hex = _proven_birth(row)
        if _proven_session(row) != SESSION_ZERO:
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_INVALID",
                  "the receipt sink must run in the services session as the SID3 service")
        if str(row.get("token_user_sid", "")).casefold() != LOCAL_SYSTEM_SID:
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_INVALID", "the sink process TokenUser is not LocalSystem")
        groups = _group_sids(row)
        enabled_groups = _enabled_group_sids(row)
        if self.authority.primary_service_sid.casefold() not in enabled_groups:
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_INVALID",
                  "this process token does not carry the enabled primary service SID")
        restricted = _restricted_sids(row)
        if (self.authority.primary_service_sid.casefold() not in restricted
                or WRITE_RESTRICTED_SID not in restricted):
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_INVALID",
                  "the restricted token lacks the pinned primary or write-restricted SID")
        if (not isinstance(row.get("image_path"), str) or not row["image_path"]
                or type(row.get("creation_epoch_ms")) is not int
                or type(row.get("creation_filetime_100ns")) is not int):
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_INVALID", "the sink self identity is incomplete")
        return {"pid": pid, "birth_hex": birth_hex, "epoch_ms": row["creation_epoch_ms"],
                "image": row["image_path"], "birth_100ns": row["creation_filetime_100ns"],
                "groups": tuple(sorted(groups)), "enabled_groups": tuple(sorted(enabled_groups)),
                "restricted": tuple(sorted(restricted))}

    def _verify_self_still_bound(self) -> None:
        try:
            measured = self._measure_self()
        except ExecutionContractError:
            raise
        except BaseException as exc:
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_SELF_IDENTITY_UNKNOWN",
                "the daemon process identity could not be remeasured", safe_retry=False) from exc
        if measured != self._self_measured:
            _fail("RECEIPT_CHANNEL_SELF_IDENTITY_UNKNOWN",
                  "the daemon PID, birth, image or token groups drifted during receipt transfer")

    def serve_session(self, transport) -> dict:
        """Serve exactly one HELLO+TRANSFER session; returns the RESULT frame."""
        hello_frame, _ = _decode_one(transport.read_frame(), 0)
        hello = _validate_hello(hello_frame)
        peer_pid = None
        try:
            peer_pid = transport.peer_pid()
        except BaseException as exc:
            self._abort("RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
            raise ReceiptChannelError("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                      "the transport could not report the real pipe client PID",
                                      safe_retry=False) from exc
        if type(peer_pid) is not int or not 0 < peer_pid < 2**32:
            self._abort("RECEIPT_CHANNEL_PEER_PID_UNKNOWN")
            _fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN", "the transport peer PID is not a real PID")
        if hello["client_pid"] != peer_pid:
            self._abort("RECEIPT_CHANNEL_PEER_PID_MISMATCH")
            _fail("RECEIPT_CHANNEL_PEER_PID_MISMATCH",
                  "the HELLO PID differs from the transport-authenticated PID; a caller-supplied "
                  "PID is never accepted")
        # Both sides' provenance is decided before any ACK: a peer whose PID, birth,
        # image or token cannot be measured or does not match the pinned Bootstrap
        # actor gets no reply at all.  The session is recorded as aborted, and the
        # owner-side client turns that into RECOVERY_REQUIRED (UNKNOWN, no retry).
        try:
            self._verify_self_still_bound()
            peer = self._measure_peer(peer_pid)
            self._bind_actor(peer, hello)
        except ExecutionContractError as exc:
            self._abort(getattr(exc, "code", None) or "RECEIPT_CHANNEL_PEER_UNVERIFIED")
            raise
        except BaseException:
            self._abort("RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN")
            raise
        server_nonce = new_nonce()
        self_measured = self._self_measured
        ack = {"schema": CHANNEL_SCHEMA, "type": "ACK", "server_nonce": server_nonce,
               "service_name": self.authority.primary_service_name,
               "service_sid": self.authority.primary_service_sid,
               "pid": self_measured["pid"],
               "process_start_epoch_ms": self_measured["epoch_ms"],
               "process_start_filetime_hex": self_measured["birth_hex"]}
        transport.write_frame(encode_frame(ack))
        key = session_key(hello["client_nonce"], server_nonce)
        frame, _ = _decode_one(transport.read_frame(), 0)
        if not isinstance(frame.get("request_id"), str) or not _NONCE.fullmatch(frame["request_id"]):
            _fail("RECEIPT_CHANNEL_FRAME_INVALID", "TRANSFER request_id is malformed")
        request_id = frame["request_id"]
        try:
            transfer = self._evaluate(hello, peer, key, server_nonce, frame)
        except ExecutionContractError as exc:
            code = getattr(exc, "code", None)
            self.refusals.append({"request_id": request_id, "code": code,
                                  "transfer_state": "UNKNOWN"})
            refusal = _result(request_id, "REFUSED", code=code or "RECEIPT_CHANNEL_REFUSED",
                              safe_retry=False, transfer_state="UNKNOWN", record=None)
            transport.write_frame(encode_frame(refusal))
            return refusal
        except BaseException:
            # A fault inside the sink can have happened on either side of the commit;
            # nothing here may be presented as a clean NOT_APPLIED refusal.
            self.aborted_sessions.append({"request_id": request_id,
                                          "code": "RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN"})
            refusal = _result(request_id, "REFUSED", code="RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN",
                              safe_retry=False, transfer_state="UNKNOWN", record=None)
            try:
                transport.write_frame(encode_frame(refusal))
            except BaseException:
                pass
            return refusal
        try:
            record = self._record(transfer, peer, key)
        except BaseException as exc:
            # The ledger state of this receipt is now unknown: the audit entry is
            # reported as pending and no RESULT claims an outcome.
            self.pending_unknown.append({"receipt_sha256": transfer["receipt_sha256"],
                                         "record_sha256": None})
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_RECORD_UNKNOWN",
                "the receipt ledger entry is unknown: the sink cannot prove whether the "
                "commit landed, so the transfer stays UNKNOWN with no retry",
                safe_retry=False) from exc
        try:
            transport.write_frame(encode_frame(_result(
                transfer["request_id"], "ACCEPTED", code=None, safe_retry=False,
                transfer_state="COMPLETED", record=record)))
        except BaseException as exc:
            self.pending_unknown.append({"receipt_sha256": transfer["receipt_sha256"],
                                         "record_sha256": record["record_sha256"]})
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_RESULT_DELIVERY_UNKNOWN",
                "the acceptance is committed locally but its RESULT never reached the owner; "
                "the transfer stays UNKNOWN for both sides with no replay",
                safe_retry=False) from exc
        return {"schema": CHANNEL_SCHEMA, "type": "RESULT", "request_id": transfer["request_id"],
                "status": "ACCEPTED", "code": None, "safe_retry": False,
                "transfer_state": "COMPLETED", "record": record}

    def _evaluate(self, hello: dict, peer: dict, key: str, server_nonce: str,
                  frame: dict) -> dict:
        transfer = _validate_transfer(frame)
        if transfer["token"] != transfer_token(key=key, request_id=transfer["request_id"],
                                              request_sha256=transfer["request_sha256"],
                                              client_nonce=hello["client_nonce"],
                                              server_nonce=server_nonce):
            _fail("RECEIPT_CHANNEL_SESSION_BINDING_MISMATCH",
                  "the TRANSFER token does not bind this authenticated session; captured wire "
                  "bytes never replay onto a new session")
        # Re-prove the owner before committing: an owner that died or drifted
        # between HELLO and TRANSFER can never have its receipt recorded.
        peer_now = self._measure_peer(peer["pid"])
        if (peer_now["birth_hex"] != peer["birth_hex"]
                or ntpath.normcase(peer_now["image"]) != ntpath.normcase(peer["image"])
                or peer_now["token_user"] != peer["token_user"]
                or peer_now["session"] != peer["session"]
                or peer_now["elevation"] != peer["elevation"]
                or set(peer_now["groups"]) != set(peer["groups"])
                or set(peer_now["enabled_groups"]) != set(peer["enabled_groups"])
                or set(peer_now["restricted"]) != set(peer["restricted"])):
            _fail("RECEIPT_CHANNEL_PEER_LIVENESS_UNKNOWN",
                  "the Bootstrap owner birth, image or token drifted mid-session; nothing is recorded",
                  safe_retry=False)
        self._bind_actor(peer_now, hello)  # re-read executable content and security pins too
        self._check_pins(transfer)
        self._verify_signature(transfer)
        self._check_ledger(transfer)
        self._verify_self_still_bound()
        return transfer

    def _measure_peer(self, peer_pid: int) -> dict:
        try:
            observed = self._identity.process_identity(peer_pid)
        except BaseException as exc:
            raise ReceiptChannelError(
                "RECEIPT_CHANNEL_PEER_LIVENESS_UNKNOWN",
                "the pipe peer process cannot be queried (it may have died); the receipt is "
                "not recorded and no retry is implied", safe_retry=False) from exc
        birth_hex = _proven_birth(observed)
        session = _proven_session(observed)
        image = observed.get("image_path")
        if not isinstance(image, str) or not image:
            _fail("RECEIPT_CHANNEL_PEER_IDENTITY_INVALID", "the pipe peer image path is missing")
        if type(observed.get("creation_filetime_100ns")) is not int:
            _fail("RECEIPT_CHANNEL_BIRTH_UNPROVEN", "raw creation FILETIME missing")
        return {"pid": peer_pid, "birth_hex": birth_hex,
                "birth_100ns": observed["creation_filetime_100ns"], "image": image,
                "session": session, "token_user": str(observed.get("token_user_sid", "")).casefold(),
                "groups": _group_sids(observed), "enabled_groups": _enabled_group_sids(observed),
                "restricted": _restricted_sids(observed),
                "elevation": _proven_elevation(observed)}

    def _bind_actor(self, peer: dict, hello: dict) -> None:
        authority = self.authority
        if hello["client_creation_filetime_hex"] != peer["birth_hex"]:
            _fail("RECEIPT_CHANNEL_BIRTH_MISMATCH",
                  "the HELLO birth claim differs from the live full-precision birth of the "
                  "transport-authenticated PID")
        if ntpath.normcase(hello["client_image"]) != ntpath.normcase(peer["image"]):
            _fail("RECEIPT_CHANNEL_IMAGE_MISMATCH",
                  "the HELLO image claim differs from QueryFullProcessImageNameW on the peer PID")
        if peer["token_user"] != authority.actor_user_sid:
            _fail("RECEIPT_CHANNEL_ACTOR_MISMATCH",
                  "the pipe peer TokenUser is not the pinned Bootstrap actor")
        if authority.actor_user_sid != LOCAL_SYSTEM_SID:
            if peer["session"] == SESSION_ZERO:
                _fail("RECEIPT_CHANNEL_ACTOR_SESSION_INVALID",
                      "a non-SYSTEM Bootstrap actor must be in an interactive session")
            if not peer["elevation"]:
                _fail("RECEIPT_CHANNEL_ACTOR_NOT_ELEVATED",
                      "TokenElevation was measured false; the installer requires the elevated token")
            if ADMINISTRATORS_SID not in peer["enabled_groups"]:
                _fail("RECEIPT_CHANNEL_ACTOR_GROUPS_MISSING",
                      "the peer token lacks the enabled Administrators alias")
        if peer["restricted"]:
            _fail("RECEIPT_CHANNEL_ACTOR_TOKEN_RESTRICTED",
                  "the Bootstrap actor token carries restricted SIDs and is refused")
        if ntpath.normcase(peer["image"]) != ntpath.normcase(authority.installer_image_path):
            _fail("RECEIPT_CHANNEL_IMAGE_MISMATCH",
                  "the peer image path differs from the pinned installer image path")
        try:
            image_sha = self._identity.file_sha256(authority.installer_image_path)
            image_sd = self._identity.file_security_sha256(authority.installer_image_path)
        except BaseException as exc:
            raise ReceiptChannelError("RECEIPT_CHANNEL_IMAGE_QUERY_UNKNOWN",
                                      "the installer image pins could not be re-read",
                                      safe_retry=False) from exc
        if image_sha != authority.installer_image_sha256:
            _fail("RECEIPT_CHANNEL_IMAGE_HASH_MISMATCH",
                  "the installer image content differs from the pinned digest")
        if image_sd != authority.installer_image_security_sha256:
            _fail("RECEIPT_CHANNEL_IMAGE_SECURITY_MISMATCH",
                  "the installer image security descriptor differs from the pinned digest")
        # Birth ordering is necessary but cannot identify the original owner:
        # another process with the same actor and image may also predate the
        # daemon. The exact owner instance must come from the trusted authority.
        if not peer["birth_100ns"] < self._self_measured["birth_100ns"]:
            _fail("RECEIPT_CHANNEL_BIRTH_ORDER_INVALID",
                  "the authenticated owner was not born before this daemon process, so it is "
                  "not the install-session actor")
        if (peer["pid"] != authority.installer_pid
                or peer["birth_hex"] != authority.installer_birth_filetime_hex):
            _fail("RECEIPT_CHANNEL_ORIGINAL_OWNER_MISMATCH",
                  "the authenticated peer is not the trusted original Bootstrap process instance")

    def _check_pins(self, transfer: dict) -> None:
        authority = self.authority
        document = transfer["document"]
        if transfer["intent_sha256"] != document.get("intent_sha256"):
            _fail("RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH",
                  "the envelope intent differs from the document")
        if transfer["primary_plan_sha256"] != document.get("primary_plan_sha256"):
            _fail("RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH",
                  "the envelope plan differs from the document")
        if transfer["receipt_sha256"] != document.get("receipt_sha256"):
            _fail("RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH",
                  "the envelope digest differs from the document")
        if authority.expected_intent_sha256 is not None and transfer[
                "intent_sha256"] != authority.expected_intent_sha256:
            _fail("RECEIPT_CHANNEL_PLAN_PIN_MISMATCH",
                  "the transfer intent differs from the pinned install session")
        if authority.expected_plan_sha256 is not None and transfer[
                "primary_plan_sha256"] != authority.expected_plan_sha256:
            _fail("RECEIPT_CHANNEL_PLAN_PIN_MISMATCH",
                  "the transfer plan differs from the pinned install session")
        from . import _windows_scm_broker_sid as leaf
        leaf.validate_companion_receipt_document(
            document,
            broker_service_name=authority.broker_service_name,
            broker_service_sid=authority.broker_service_sid,
            broker_binary_path=authority.broker_binary_path,
            broker_binary_sha256=authority.broker_binary_sha256,
            broker_service_security_sha256=authority.broker_service_security_sha256,
            primary_service_name=authority.primary_service_name,
            primary_service_sid=authority.primary_service_sid)
        if document["schema"] == self._apply_schema:
            phase = "APPLY"
        elif document["schema"] == self._restore_schema:
            phase = "RESTORE"
        else:
            _fail("RECEIPT_CHANNEL_PHASE_MISMATCH", "unknown receipt schema")
        if transfer["phase"] != phase:
            _fail("RECEIPT_CHANNEL_PHASE_MISMATCH", "the transfer phase differs from the receipt schema")
        if (phase == "RESTORE" and transfer["source_apply_receipt_sha256"]
                != document.get("source_apply_receipt_sha256")):
            _fail("RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH",
                  "the envelope APPLY link differs from the RESTORE document")

    def _verify_signature(self, transfer: dict) -> None:
        message = transfer_sign_message(receipt_sha256=transfer["receipt_sha256"],
                                        intent_sha256=transfer["intent_sha256"],
                                        primary_plan_sha256=transfer["primary_plan_sha256"])
        if not ed25519_verify(self.authority.verification_key(),
                              bytes.fromhex(transfer["signature"]), message):
            _fail("RECEIPT_CHANNEL_SIGNATURE_INVALID",
                  "the receipt signature does not verify under the install-session verification "
                  "key; a body digest alone is never authority")

    def _check_ledger(self, transfer: dict) -> None:
        receipt_sha = transfer["receipt_sha256"]
        if self._ledger is not None:
            # With the durable ledger injected it is the pairing authority: it re-reads
            # its pinned chain for every decision, so replay and RESTORE-without-APPLY
            # refuse identically inside one process and after every restart.  A ledger
            # refusal (ReceiptStoreError, an ExecutionContractError) keeps the sink's
            # clean REFUSED/UNKNOWN classification and authorizes no retry.
            self._ledger.check(transfer)
            return
        if receipt_sha in self.consumed:
            _fail("RECEIPT_CHANNEL_RECEIPT_REPLAY",
                  "this receipt was already accepted once; a second presentation is refused "
                  "and stays refused, with no automatic retry")
        if transfer["phase"] == "RESTORE":
            if self.accepted_apply.get(transfer["intent_sha256"]) != transfer[
                    "source_apply_receipt_sha256"]:
                _fail("RECEIPT_CHANNEL_RESTORE_WITHOUT_APPLY",
                      "a RESTORE must chain to the APPLY this sink accepted for this intent")

    def _record(self, transfer: dict, peer: dict, key: str) -> dict:
        authority = self.authority
        body = {"schema": RECORD_SCHEMA, "phase": transfer["phase"],
                "receipt_sha256": transfer["receipt_sha256"],
                "receipt_schema": transfer["document"]["schema"],
                "source_apply_receipt_sha256": transfer["source_apply_receipt_sha256"],
                "intent_sha256": transfer["intent_sha256"],
                "primary_plan_sha256": transfer["primary_plan_sha256"],
                "primary_service_name": authority.primary_service_name,
                "primary_service_sid": authority.primary_service_sid,
                "broker_service_name": authority.broker_service_name,
                "broker_service_sid": authority.broker_service_sid,
                "owner_pid": peer["pid"], "owner_birth_filetime_hex": peer["birth_hex"],
                "owner_image": peer["image"], "owner_token_user_sid": peer["token_user"],
                "daemon_pid": self._self_measured["pid"],
                "daemon_birth_filetime_hex": self._self_measured["birth_hex"],
                "daemon_image": self._self_measured["image"],
                "verification_key_sha256": hashlib.sha256(authority.verification_key()).hexdigest(),
                "session_binding_sha256": hashlib.sha256(key.encode("utf-8")).hexdigest()}
        record = {**body, "record_sha256": canonical_sha256(body)}
        if self._ledger is not None:
            # One durable decision: the ledger re-runs the pairing check, binds every
            # record field against its authority and plan, appends, and returns the
            # verified entry.  Any commit ambiguity raises before this mirror moves, so
            # the in-session view never claims an unproven commit.
            # The ledger validates the closed record including its digest;
            # passing only the unhashed body cannot establish that binding.
            committed = self._ledger.commit(transfer, dict(record))
            if not isinstance(committed, dict) or committed != record:
                _fail("RECEIPT_CHANNEL_DURABLE_LEDGER_MISMATCH",
                      "the durable ledger returned a record that differs from the bound sink "+
                      "record; nothing here is reported as accepted")
            record = committed
        self.consumed[transfer["receipt_sha256"]] = record
        if transfer["phase"] == "APPLY":
            self.accepted_apply[transfer["intent_sha256"]] = transfer["receipt_sha256"]
        self.records.append(record)
        return record

# ---------------------------------------------------------------------------
# Production Windows named-pipe transport (ctypes, nt only)
#
# Every Win32 export below is documented on learn.microsoft.com and is bound
# with explicit argtypes/restype before first use, exactly as the T037 broker
# transport does, so a 64-bit HANDLE can never be truncated by a default int
# restype.  This section is transport only: it moves length-prefixed frames,
# reports kernel peer PIDs, and holds/closes exactly one connection.  It makes
# no trust decision -- authentication stays in BootstrapReceiptSink /
# BootstrapReceiptTransferClient, and the Session-0 / SID3 provenance gate
# remains the sink's own self-measurement.
#
# Honest state: nothing in this section has run against a real Windows host
# from this workspace.  Offline tests inject a fake-native seam with exactly
# this method surface (create_pipe, canonical_sddl, pipe_security_sddl,
# open_pipe, connect_pipe, read_pipe, write_pipe, pipe_client_pid,
# pipe_server_pid, close_pipe); a fake-native PASS is mechanism evidence and
# never native Windows acceptance.
#
# The seam additionally carries the optional persistent server-accept surface
# (begin_connect, accept_connect, flush_pipe, rearm_connect, cancel_connect,
# connect_is_unsettled).  A fake-native seam that omits it supports only the
# one-shot connect_pipe route, and the adapter refuses to build a gap-free
# listener on that route.
# ---------------------------------------------------------------------------

# CreateNamedPipeW dwOpenMode: PIPE_ACCESS_DUPLEX, FILE_FLAG_OVERLAPPED and
# FILE_FLAG_FIRST_PIPE_INSTANCE. Duplex already grants FILE_GENERIC_READ and
# FILE_GENERIC_WRITE, both including READ_CONTROL for descriptor readback.
# READ_CONTROL itself is not a documented dwOpenMode flag and must not be ORed
# into this parameter.
_RECEIPT_PIPE_OPEN_MODE = 0x00000003 | 0x40000000 | 0x00080000
# CreateNamedPipeW dwPipeMode (parameter 3): PIPE_TYPE_BYTE, PIPE_READMODE_BYTE
# and PIPE_WAIT are the zero bits; PIPE_REJECT_REMOTE_CLIENTS keeps the pipe
# local.  Session-0 is not a pipe flag: it is proven by the sink's own token
# and session self-measurement, exactly as for every other daemon gate.
_RECEIPT_PIPE_MODE = 0x00000008
# CreateFileW (client side): GENERIC_READ | GENERIC_WRITE, OPEN_EXISTING, and
# the same FILE_FLAG_OVERLAPPED the I/O calls require.
_RECEIPT_PIPE_CLIENT_ACCESS = 0xC0000000
_RECEIPT_PIPE_CLIENT_SHARE = 0
_RECEIPT_PIPE_CLIENT_DISPOSITION = 3
_RECEIPT_PIPE_CLIENT_FLAGS = 0x40000000
_DACL_SECURITY_INFORMATION = 0x00000004
_SDDL_REVISION_1 = 1
_RECEIPT_ERROR_IO_PENDING = 997
_RECEIPT_ERROR_PIPE_CONNECTED = 535
_RECEIPT_ERROR_BROKEN_PIPE = 109
_RECEIPT_ERROR_NO_DATA = 232
_RECEIPT_ERROR_FILE_NOT_FOUND = 2
_RECEIPT_ERROR_PIPE_BUSY = 231
_RECEIPT_ERROR_OPERATION_ABORTED = 995
_RECEIPT_WAIT_OBJECT_0 = 0
_RECEIPT_WAIT_TIMEOUT = 258
RECEIPT_PIPE_ACCEPT_WAIT_MS = 120_000
RECEIPT_PIPE_IO_WAIT_MS = 30_000
RECEIPT_PIPE_CANCEL_CONFIRM_WAIT_MS = 2_000
RECEIPT_PIPE_OPEN_WAIT_S = 2.0
RECEIPT_PIPE_OPEN_RETRY_INTERVAL_S = 0.025
# CancelIoEx is asynchronous: until the cancelled operation is provably
# finished, Windows may still write into the OVERLAPPED block, its event and
# the I/O buffer, so those objects are kept strongly referenced until process
# exit instead of being freed under a possibly-live kernel operation.  The
# bound is a stop condition, never a retry allowance.
_RECEIPT_ORPHANED_OVERLAPPED: list = []
_RECEIPT_ORPHANED_OVERLAPPED_BOUND = 16
_RECEIPT_ORPHAN_FENCED = False
_RECEIPT_ORPHAN_LOCK = threading.Lock()
# A failed native release cannot be retried or treated as proof of release.
# Keep the original allocation/handle identity until process exit.
_RECEIPT_UNPROVEN_NATIVE_ALLOCATIONS: list = []


def _receipt_pipe_handle_is_invalid(handle: Any) -> bool:
    return handle is None or handle in (0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF)


def _receipt_transport_fail(code: str, message: str, cause: BaseException | None = None):
    error = ReceiptChannelError(code, message, safe_retry=False)
    if cause is not None:
        raise error from cause
    raise error


class WindowsReceiptChannelNative:
    """The real Windows side of the receipt-pipe seam: documented exports only.

    Constructing this object on any non-Windows host refuses closed
    (RECEIPT_CHANNEL_WINDOWS_REQUIRED): the production transport cannot be
    half-present.  The transport adapters call this object through its methods
    only, so an offline test injects a fake-native seam with the same surface.
    """

    class _OVERLAPPED(ctypes.Structure):
        # winbase.h OVERLAPPED.
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32),
                    ("hEvent", ctypes.c_void_p)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", ctypes.c_uint32), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", ctypes.c_int32)]

    def __init__(self) -> None:
        if os.name != "nt":
            _fail("RECEIPT_CHANNEL_WINDOWS_REQUIRED",
                  "the production receipt-pipe transport is Windows-only; offline routes "
                  "must inject the fake-native seam instead")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        C = ctypes
        void_p, ptr = C.c_void_p, C.POINTER
        self._fn = {}
        self.unproven_native_allocations = _RECEIPT_UNPROVEN_NATIVE_ALLOCATIONS
        # One outstanding persistent-accept connect per pipe instance: while an
        # operation is addressable here its OVERLAPPED and event stay strongly
        # referenced, so the kernel can never write into freed memory.
        self._connects: dict = {}
        prototyped = {
            "CancelIoEx": (kernel, [void_p, ptr(self._OVERLAPPED)], C.c_int32),
            "CloseHandle": (kernel, [void_p], C.c_int32),
            "ConnectNamedPipe": (kernel, [void_p, ptr(self._OVERLAPPED)], C.c_int32),
            "ConvertSecurityDescriptorToStringSecurityDescriptorW":
                (advapi, [void_p, C.c_uint32, C.c_uint32,
                          ptr(C.c_wchar_p), ptr(C.c_uint32)], C.c_int32),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW":
                (advapi, [C.c_wchar_p, C.c_uint32, ptr(void_p), ptr(C.c_uint32)], C.c_int32),
            "CreateEventW": (kernel, [void_p, C.c_int32, C.c_int32, C.c_wchar_p], void_p),
            "CreateFileW": (kernel, [C.c_wchar_p, C.c_uint32, C.c_uint32,
                                     ptr(self._SECURITY_ATTRIBUTES), C.c_uint32, C.c_uint32,
                                     void_p], void_p),
            "CreateNamedPipeW": (kernel, [C.c_wchar_p, C.c_uint32, C.c_uint32, C.c_uint32,
                                          C.c_uint32, C.c_uint32, C.c_uint32,
                                          ptr(self._SECURITY_ATTRIBUTES)], void_p),
            # Synchronous per-instance disconnect: the server end of the SAME
            # pipe instance drops its client so one ConnectNamedPipe can be
            # re-armed on that instance without destroying it.
            "DisconnectNamedPipe": (kernel, [void_p], C.c_int32),
            # The documented peer-read proof: on the server end of a named pipe
            # this synchronous call does not return until the client has read all
            # buffered data, and it takes no timeout of its own.
            "FlushFileBuffers": (kernel, [void_p], C.c_int32),
            "GetSecurityInfo": (advapi, [void_p, C.c_uint32, C.c_uint32,
                                           ptr(void_p), ptr(void_p), ptr(void_p),
                                           ptr(void_p), ptr(void_p)], C.c_uint32),
            "GetNamedPipeClientProcessId": (kernel, [void_p, ptr(C.c_uint32)], C.c_int32),
            "GetNamedPipeServerProcessId": (kernel, [void_p, ptr(C.c_uint32)], C.c_int32),
            "GetOverlappedResult": (kernel, [void_p, ptr(self._OVERLAPPED), ptr(C.c_uint32),
                                             C.c_int32], C.c_int32),
            "LocalFree": (kernel, [void_p], void_p),
            "ReadFile": (kernel, [void_p, void_p, C.c_uint32, ptr(C.c_uint32),
                                  ptr(self._OVERLAPPED)], C.c_int32),
            "WaitForSingleObject": (kernel, [void_p, C.c_uint32], C.c_uint32),
            "WriteFile": (kernel, [void_p, void_p, C.c_uint32, ptr(C.c_uint32),
                                   ptr(self._OVERLAPPED)], C.c_int32),
        }
        for name, (module, argtypes, restype) in prototyped.items():
            fn = getattr(module, name)
            fn.argtypes = argtypes
            fn.restype = restype
            self._fn[name] = fn

    @staticmethod
    def _last_error() -> int:
        return ctypes.get_last_error()

    @staticmethod
    def _wide(value: str):
        return ctypes.create_unicode_buffer(value)

    def _new_overlapped(self):
        with _RECEIPT_ORPHAN_LOCK:
            if _RECEIPT_ORPHAN_FENCED:
                _receipt_transport_fail(
                    "RECEIPT_CHANNEL_PIPE_ORPHAN_OVERFLOW",
                    "receipt I/O is fenced after an unproven overlapped operation")
            event = self._fn["CreateEventW"](None, 1, 0, None)
        if _receipt_pipe_handle_is_invalid(event):
            return None
        return self._OVERLAPPED(0, 0, 0, 0, event), event

    def _wait_event(self, event: Any, timeout_ms: int) -> bool:
        return int(self._fn["WaitForSingleObject"](event, timeout_ms)) == _RECEIPT_WAIT_OBJECT_0

    def _overlapped_finished(self, handle: Any, pair) -> bool:
        """True only when the cancelled operation is proven no longer in flight."""
        C = ctypes
        _overlapped, event = pair
        if not self._wait_event(event, RECEIPT_PIPE_CANCEL_CONFIRM_WAIT_MS):
            return False
        used = C.c_uint32(0)
        if self._fn["GetOverlappedResult"](handle, C.byref(_overlapped), C.byref(used), 0):
            return True
        return self._last_error() in (_RECEIPT_ERROR_OPERATION_ABORTED,
                                      _RECEIPT_ERROR_PIPE_CONNECTED,
                                      _RECEIPT_ERROR_BROKEN_PIPE, _RECEIPT_ERROR_NO_DATA)

    def _cancelled_connect_result(self, handle: Any, pair) -> tuple[str, bool]:
        """Classify completion after cancel; an arriving client can win the race."""
        C = ctypes
        overlapped, event = pair
        if not self._wait_event(event, RECEIPT_PIPE_CANCEL_CONFIRM_WAIT_MS):
            return "FAILED", False
        used = C.c_uint32(0)
        if self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(used), 0):
            return "CONNECTED", True
        error = self._last_error()
        if error == _RECEIPT_ERROR_OPERATION_ABORTED:
            return "TIMEOUT", True
        if error in (_RECEIPT_ERROR_BROKEN_PIPE, _RECEIPT_ERROR_NO_DATA):
            return "FAILED", True
        return "FAILED", False

    def _release_overlapped(self, handle: Any, pair, buffers: tuple, finished: bool) -> None:
        global _RECEIPT_ORPHAN_FENCED
        _overlapped, event = pair
        if finished:
            try:
                closed = self._fn["CloseHandle"](event)
            except Exception as exc:
                self.unproven_native_allocations.append(("overlapped_event", event))
                _receipt_transport_fail("RECEIPT_CHANNEL_EVENT_CLOSE_UNKNOWN",
                                        "the overlapped event close is unproven", exc)
            if not closed:
                self.unproven_native_allocations.append(("overlapped_event", event))
                _receipt_transport_fail("RECEIPT_CHANNEL_EVENT_CLOSE_UNKNOWN",
                                        "the overlapped event close is unproven")
            return
        with _RECEIPT_ORPHAN_LOCK:
            # The operation that crosses the bound is still live. Preserve it
            # before fencing all future operations; never discard that buffer.
            _RECEIPT_ORPHANED_OVERLAPPED.append((pair, buffers, handle))
            if len(_RECEIPT_ORPHANED_OVERLAPPED) > _RECEIPT_ORPHANED_OVERLAPPED_BOUND:
                _RECEIPT_ORPHAN_FENCED = True
                _receipt_transport_fail(
                    "RECEIPT_CHANNEL_PIPE_ORPHAN_OVERFLOW",
                    "the overlapped orphan reserve is full; receipt I/O is fenced")

    def _local_free(self, allocation: Any) -> None:
        """Release once, retaining the original identity on any ambiguous outcome."""
        try:
            remaining = self._fn["LocalFree"](allocation)
        except Exception as exc:
            self.unproven_native_allocations.append(("local_allocation", allocation))
            _receipt_transport_fail("RECEIPT_CHANNEL_LOCAL_FREE_UNKNOWN",
                                    "a native descriptor release is unproven", exc)
        if remaining:
            self.unproven_native_allocations.append(("local_allocation", allocation))
            _receipt_transport_fail("RECEIPT_CHANNEL_LOCAL_FREE_UNKNOWN",
                                    "a native descriptor release is unproven")

    def _convert_sddl(self, sddl: str):
        C = ctypes
        security, sd_size = C.c_void_p(), C.c_uint32(0)
        try:
            ok = self._fn["ConvertStringSecurityDescriptorToSecurityDescriptorW"](
                sddl, _SDDL_REVISION_1, C.byref(security), C.byref(sd_size))
        except Exception as exc:
            if security:
                self.unproven_native_allocations.append(("partial_descriptor", security))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                    "the pinned pipe SDDL conversion is unproven", exc)
        if not ok or not security:
            if security:
                self.unproven_native_allocations.append(("partial_descriptor", security))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                    "the pinned pipe SDDL could not be converted",
                                    OSError(f"last error {self._last_error()}"))
        if not 0 < sd_size.value <= 1024 * 1024:
            self._local_free(security)
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                    "the converted descriptor size is not bounded")
        return security

    def _sd_to_sddl(self, security: Any) -> str:
        C = ctypes
        text, text_size = C.c_wchar_p(), C.c_uint32(0)
        try:
            ok = self._fn["ConvertSecurityDescriptorToStringSecurityDescriptorW"](
                security, _SDDL_REVISION_1, _DACL_SECURITY_INFORMATION,
                C.byref(text), C.byref(text_size))
        except Exception as exc:
            if text:
                self.unproven_native_allocations.append(("partial_sddl", text))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                    "rendering a security descriptor is unproven", exc)
        if not ok or not text:
            if text:
                self.unproven_native_allocations.append(("partial_sddl", text))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                    "a security descriptor could not be rendered back to SDDL",
                                    OSError(f"last error {self._last_error()}"))
        try:
            # The API reports the allocated buffer length in WCHARs, including
            # space for a terminator (there may be more than one trailing NUL).
            # Do not dereference an unbounded or inconsistent reported length.
            if not 0 < text_size.value <= 1024 * 1024:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                        "the rendered SDDL size is not bounded")
            try:
                rendered = C.wstring_at(text, text_size.value)
            except Exception as exc:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                        "the bounded rendered SDDL could not be read", exc)
            terminator = rendered.find("\x00")
            if terminator <= 0:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SDDL_FAILED",
                                        "the rendered SDDL is empty or not terminated")
            return rendered[:terminator]
        finally:
            self._local_free(C.cast(text, C.c_void_p))

    def canonical_sddl(self, sddl: str) -> str:
        """The pinned SDDL as the kernel itself would render it (readback basis)."""
        security = self._convert_sddl(sddl)
        try:
            return self._sd_to_sddl(security)
        finally:
            self._local_free(security)

    def create_pipe(self, pipe_name: str, sddl: str) -> Any:
        """Create the pinned receipt pipe as the first, local-only instance."""
        C = ctypes
        security = self._convert_sddl(sddl)
        attributes = self._SECURITY_ATTRIBUTES(C.sizeof(self._SECURITY_ATTRIBUTES), security, 0)
        handle = None
        try:
            handle = self._fn["CreateNamedPipeW"](self._wide(pipe_name),
                                                  _RECEIPT_PIPE_OPEN_MODE, _RECEIPT_PIPE_MODE,
                                                  1, 65_536, 65_536, 120_000, C.byref(attributes))
        finally:
            try:
                self._local_free(security)
            except ReceiptChannelError:
                if not _receipt_pipe_handle_is_invalid(handle):
                    self.unproven_native_allocations.append(("pipe_handle", handle))
                raise
        if _receipt_pipe_handle_is_invalid(handle):
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_CREATE_FAILED",
                                    "the receipt pipe could not be created as the first "
                                    "local-only instance with the pinned DACL",
                                    OSError(f"last error {self._last_error()}"))
        return handle

    def pipe_security_sddl(self, handle: Any) -> str:
        """GetSecurityInfo(SE_FILE_OBJECT, DACL) for the retained pipe handle."""
        C = ctypes
        descriptor = C.c_void_p()
        try:
            status = self._fn["GetSecurityInfo"](
                handle, 1, _DACL_SECURITY_INFORMATION, None, None, None, None,
                C.byref(descriptor))  # SE_FILE_OBJECT, ERROR_SUCCESS == 0
        except Exception as exc:
            if descriptor:
                self.unproven_native_allocations.append(("partial_pipe_descriptor", descriptor))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SECURITY_UNKNOWN",
                                    "the receipt pipe descriptor query is unproven", exc)
        if status != 0 or not descriptor:
            if descriptor:
                self.unproven_native_allocations.append(("partial_pipe_descriptor", descriptor))
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_SECURITY_UNKNOWN",
                                    "GetSecurityInfo could not prove the receipt pipe DACL",
                                    OSError(f"security status {status}"))
        try:
            return self._sd_to_sddl(descriptor)
        finally:
            self._local_free(descriptor)

    def open_pipe(self, pipe_name: str) -> Any:
        """Wait briefly for an available instance, before any frame is sent.

        Only documented no-handle outcomes are retried. Once a handle exists,
        peer authentication and all transfer/UNKNOWN fences remain unchanged.
        """
        deadline = time.monotonic() + RECEIPT_PIPE_OPEN_WAIT_S
        while True:
            handle = self._fn["CreateFileW"](self._wide(pipe_name), _RECEIPT_PIPE_CLIENT_ACCESS,
                                             _RECEIPT_PIPE_CLIENT_SHARE, None,
                                             _RECEIPT_PIPE_CLIENT_DISPOSITION,
                                             _RECEIPT_PIPE_CLIENT_FLAGS, None)
            if not _receipt_pipe_handle_is_invalid(handle):
                return handle
            error = self._last_error()
            remaining = deadline - time.monotonic()
            if error not in (_RECEIPT_ERROR_FILE_NOT_FOUND, _RECEIPT_ERROR_PIPE_BUSY) or remaining <= 0:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_OPEN_UNKNOWN",
                                        "the receipt pipe could not be opened with a known outcome",
                                        OSError(f"last error {error}"))
            time.sleep(min(RECEIPT_PIPE_OPEN_RETRY_INTERVAL_S, remaining))

    def connect_pipe(self, handle: Any, timeout_ms: int = RECEIPT_PIPE_ACCEPT_WAIT_MS) -> str:
        """CONNECTED, TIMEOUT (stop is re-checked), or FAILED; never a guess."""
        C = ctypes
        pair = self._new_overlapped()
        if pair is None:
            return "FAILED"
        overlapped, event = pair
        # If the native call itself raises, it may already have submitted I/O.
        # Retain its storage unless the result proves completion or no submit.
        finished = False
        try:
            connected = self._fn["ConnectNamedPipe"](handle, C.byref(overlapped))
            error = self._last_error()
            if connected or error == _RECEIPT_ERROR_PIPE_CONNECTED:
                finished = True
                return "CONNECTED"
            if error != _RECEIPT_ERROR_IO_PENDING:
                finished = True
                return "FAILED"
            wait_result = int(self._fn["WaitForSingleObject"](event, timeout_ms))
            if wait_result != _RECEIPT_WAIT_OBJECT_0:
                self._fn["CancelIoEx"](handle, C.byref(overlapped))
                outcome, finished = self._cancelled_connect_result(handle, pair)
                # A failed wait is not evidence of an idle timeout even if the
                # subsequent cancellation was settled successfully.
                return outcome if wait_result == _RECEIPT_WAIT_TIMEOUT else "FAILED"
            used = C.c_uint32(0)
            if self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(used), 0):
                finished = True
                return "CONNECTED"
            error = self._last_error()
            if error == _RECEIPT_ERROR_PIPE_CONNECTED:
                finished = True
                return "CONNECTED"
            if error == _RECEIPT_ERROR_OPERATION_ABORTED:
                finished = True
                return "FAILED"  # this call did not request that cancellation
            self._fn["CancelIoEx"](handle, C.byref(overlapped))
            finished = self._overlapped_finished(handle, pair)
            return "FAILED"
        finally:
            self._release_overlapped(handle, pair, (), finished)

    # ----------------------------------------------------------------------
    # Persistent server-accept: ONE outstanding ConnectNamedPipe that successive
    # bounded idle polls re-enter.
    #
    # connect_pipe() above is one-shot: whatever its bounded wait answers, that
    # OVERLAPPED is finished and the pipe instance is spent, so a lane built
    # only on it must cancel and release the pipe between idle rounds.  That
    # cancel/close/re-create window is exactly where the owner's single APPLY
    # finds no pipe.  The methods below keep one connect outstanding across
    # polls: an idle wait re-enters the SAME OVERLAPPED/event/pipe, and only a
    # requested shutdown cancels it, exactly once.
    #
    # The token vocabulary is explicit; no answer here is a bare bool:
    #   PENDING    an operation was submitted and stays addressable (it may
    #              already have completed, or completed before this call armed
    #              it; the next accept_connect answers it)
    #   CONNECTED  one local client is connected
    #   STOPPED    a bounded wait ended with that same operation still
    #              outstanding, or a requested cancellation settled proving that
    #              no client ever connected (cancel_connect only)
    #   SETTLED    the peer is proved to have read everything this server wrote
    #   FAILED     a known submit failure left nothing in flight
    #   UNKNOWN    the outcome cannot be proven: the operation, its OVERLAPPED
    #              and its event are retained, and only a shutdown cancel --
    #              never an automatic replay -- may touch them again
    # ----------------------------------------------------------------------

    def _settle_connect(self, handle: Any, record: dict) -> None:
        """Drop one provably finished connect and release its event once."""
        self._connects.pop(handle, None)
        self._release_overlapped(handle, record["pair"], (), True)

    def _retain_connect(self, handle: Any, record: dict) -> None:
        """Keep an unsettled connect addressable, orphaning its storage once."""
        self._connects[handle] = record
        if not record["orphaned"]:
            record["orphaned"] = True
            self._release_overlapped(handle, record["pair"], (), False)

    def connect_is_unsettled(self, handle: Any) -> bool:
        """True while a receipt connect for this handle may still be in flight.

        A pipe handle with an unsettled connect is never closed: CloseHandle
        under a possibly-live overlapped operation has no defined outcome, so the
        handle is retained until process exit instead.
        """
        return handle in self._connects

    def connect_is_immediate(self, handle: Any) -> bool:
        """True while the outstanding connect is a completed connection, not a wait.

        The documented ERROR_PIPE_CONNECTED answer means the client connected
        BEFORE ConnectNamedPipe armed it, so the connection is good, nothing is in
        flight, and the event will never be signaled.  This seam keeps that
        connection addressable so the next accept_connect answers CONNECTED rather
        than burning the poll bound on an event no kernel operation signals, but a
        caller must not read it as an idle pending listener: the instance is
        already occupied by a client that has not been served yet.
        """
        record = self._connects.get(handle)
        return bool(record is not None and record.get("immediate"))

    def begin_connect(self, handle: Any) -> str:
        """Arm ONE outstanding ConnectNamedPipe on this pipe instance.

        PENDING | FAILED | UNKNOWN.  Asking again while an operation is
        addressable answers about that SAME operation: a second ConnectNamedPipe
        is never submitted for one instance.  A client that connected before this
        call armed the connect is kept as the outstanding operation, so the racing
        owner is never cancelled away in that gap.
        """
        C = ctypes
        if handle in self._connects:
            return "PENDING"
        pair = self._new_overlapped()
        if pair is None:
            return "UNKNOWN"
        record = {"pair": pair, "orphaned": False}
        # "immediate" marks the documented case where a client connected BEFORE
        # ConnectNamedPipe was called: the connection is good, but no overlapped
        # operation is pending and the event is never signaled, so it must never
        # be waited on or asked for an overlapped result that does not exist.
        record["immediate"] = False
        # "cancelled" records that a cancellation of THIS operation has already
        # been requested, so a second CancelIoEx is never issued for it.
        record["cancelled"] = False
        overlapped, _event = pair
        try:
            connected = self._fn["ConnectNamedPipe"](handle, C.byref(overlapped))
        except BaseException:
            # The native call may already have submitted I/O before this
            # interpreter saw the failure: retain it, and let only a shutdown
            # cancel settle it.
            self._retain_connect(handle, record)
            return "UNKNOWN"
        error = self._last_error()
        if connected or error == _RECEIPT_ERROR_PIPE_CONNECTED:
            # ERROR_PIPE_CONNECTED is that racing client.  The record is kept
            # addressable as THE outstanding connect, flagged immediate so the
            # next accept_connect answers CONNECTED instead of waiting on an event
            # that no kernel operation will ever signal.
            record["immediate"] = True
            self._connects[handle] = record
            return "PENDING"
        if error == _RECEIPT_ERROR_IO_PENDING:
            self._connects[handle] = record
            return "PENDING"
        self._settle_connect(handle, record)
        return "FAILED"

    def accept_connect(self, handle: Any, timeout_ms: int) -> str:
        """Bounded poll of the SAME outstanding connect: CONNECTED | STOPPED | UNKNOWN.

        This call never cancels, never closes and never re-submits: a wait that
        merely elapsed answers STOPPED while the identical operation stays
        outstanding, so the next poll re-enters it.  Any unprovable answer
        retains the operation for the shutdown cancel only.
        """
        C = ctypes
        record = self._connects.get(handle)
        if record is None:
            # Nothing is outstanding, and arming a connect here would be an
            # automatic re-arm: the caller must begin_connect deliberately.
            return "UNKNOWN"
        overlapped, event = record["pair"]
        if record["immediate"]:
            # No wait and no GetOverlappedResult: this connection was proven by
            # the arming call itself.  Waiting on the unsignaled event would burn
            # the whole poll bound and then answer as if the round had been idle.
            self._settle_connect(handle, record)
            return "CONNECTED"
        try:
            wait_result = int(self._fn["WaitForSingleObject"](event, timeout_ms))
        except BaseException:
            self._retain_connect(handle, record)
            return "UNKNOWN"
        if wait_result != _RECEIPT_WAIT_OBJECT_0:
            # WAIT_TIMEOUT is the only non-completion answer that keeps this same
            # operation in flight; WAIT_FAILED or an abandoned wait is not a fact
            # about an idle round and must never be reported as one.
            if wait_result == _RECEIPT_WAIT_TIMEOUT:
                return "STOPPED"
            self._retain_connect(handle, record)
            return "UNKNOWN"
        used = C.c_uint32(0)
        try:
            done = self._fn["GetOverlappedResult"](handle, C.byref(overlapped),
                                                   C.byref(used), 0)
        except BaseException:
            self._retain_connect(handle, record)
            return "UNKNOWN"
        if done:
            self._settle_connect(handle, record)
            return "CONNECTED"
        if self._last_error() == _RECEIPT_ERROR_PIPE_CONNECTED:
            self._settle_connect(handle, record)
            return "CONNECTED"
        # ERROR_OPERATION_ABORTED is possible here only if something outside this
        # seam cancelled the handle.  That is not an idle round and not a failure
        # this caller may retry, so it is retained as UNKNOWN.
        self._retain_connect(handle, record)
        return "UNKNOWN"

    def flush_pipe(self, handle: Any) -> str:
        """FlushFileBuffers, used as the documented peer-read proof.

        On the server end of a named pipe it does not return until the client has
        read all buffered data, so SETTLED proves the peer consumed what this
        server wrote.  A FALSE return is UNKNOWN rather than a pass: its status
        only says the call failed, and a client that vanished before reading
        cannot be told apart from one that read everything, so no delivery may be
        inferred from it.  The call takes no timeout: a caller that needs a bound
        must enforce it from another thread and treat an unfinished wait as
        unsettled, because a synchronous call is then still in flight on the pipe.
        """
        try:
            flushed = self._fn["FlushFileBuffers"](handle)
        except BaseException:
            return "UNKNOWN"
        return "SETTLED" if flushed else "UNKNOWN"

    def rearm_connect(self, handle: Any) -> str:
        """Return the SAME instance to a pending connect after one settled session.

        PENDING | UNKNOWN.  Exactly one DisconnectNamedPipe followed, only after a
        proven success, by one ConnectNamedPipe -- no create and no close between
        them.  A FALSE from DisconnectNamedPipe always answers UNKNOWN here: the
        documented statuses do not prove that the previous client is gone, and
        ConnectNamedPipe itself returns ERROR_NO_DATA or ERROR_PIPE_CONNECTED for
        an instance that was never disconnected, so rearming on any FALSE could
        hand the next session to the previous client.  Disconnecting also discards
        unread data and forces the client end closed, so the caller must first
        prove the peer read what was written (see flush_pipe); this method never
        performs that proof itself.  An unsettled connect is never rearmed.
        """
        if handle in self._connects:
            return "UNKNOWN"
        try:
            disconnected = self._fn["DisconnectNamedPipe"](handle)
        except BaseException:
            return "UNKNOWN"
        if not disconnected:
            return "UNKNOWN"
        return self.begin_connect(handle)

    def cancel_connect(self, handle: Any) -> str:
        """Cancel the outstanding connect for a requested shutdown, exactly once.

        STOPPED | CONNECTED | UNKNOWN.  STOPPED proves the cancellation settled
        with no client ever connecting.  CONNECTED keeps the opposite race visible:
        a client completed the connect before the cancellation settled, so one
        local client stands connected and unserved.  UNKNOWN means the cancellation
        or its completion is unproven; the operation, its OVERLAPPED and the pipe
        handle are retained and are never touched again.
        """
        C = ctypes
        record = self._connects.get(handle)
        if record is None:
            # This seam cannot speak about a connect it does not hold, and it
            # never submits one merely in order to cancel it.
            return "UNKNOWN"
        if record["immediate"]:
            # nothing was ever pending for this connection, so there is nothing
            # to cancel: one client simply stands connected and unserved
            self._settle_connect(handle, record)
            return "CONNECTED"
        if record["cancelled"]:
            # a cancellation of this operation was already requested; repeating
            # CancelIoEx could address a kernel operation this seam no longer
            # understands, so only the retained UNKNOWN answer is repeated
            return "UNKNOWN"
        overlapped, event = record["pair"]
        record["cancelled"] = True
        try:
            self._fn["CancelIoEx"](handle, C.byref(overlapped))
        except BaseException:
            self._retain_connect(handle, record)
            return "UNKNOWN"
        # CancelIoEx is asynchronous and its return value proves nothing about the
        # operation; the completion answer below is the only evidence.  Its own
        # wait failure answers UNKNOWN (settled False), never a timeout.
        outcome, settled = self._cancelled_connect_result(handle, record["pair"])
        if not settled:
            self._retain_connect(handle, record)
            return "UNKNOWN"
        if outcome == "CONNECTED":
            self._settle_connect(handle, record)
            return "CONNECTED"
        if outcome == "TIMEOUT":
            self._settle_connect(handle, record)
            return "STOPPED"
        self._settle_connect(handle, record)
        return "UNKNOWN"

    def read_pipe(self, handle: Any, size: int,
                  timeout_ms: int = RECEIPT_PIPE_IO_WAIT_MS):
        """bytes, b"" for a clean end of stream, or None on transport failure."""
        C = ctypes
        if size <= 0:
            return b""
        pair = self._new_overlapped()
        if pair is None:
            return None
        overlapped, event = pair
        buffer = C.create_string_buffer(size)
        read = C.c_uint32(0)
        finished = False
        try:
            started = self._fn["ReadFile"](handle, buffer, size, C.byref(read), C.byref(overlapped))
            if not started:
                error = self._last_error()
                if error in (_RECEIPT_ERROR_BROKEN_PIPE, _RECEIPT_ERROR_NO_DATA):
                    finished = True
                    return b""
                if error != _RECEIPT_ERROR_IO_PENDING:
                    finished = True
                    return None
                if not self._wait_event(event, timeout_ms):
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                    return None
            else:
                finished = True
            if not self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(read), 0):
                error = self._last_error()
                if error in (_RECEIPT_ERROR_BROKEN_PIPE, _RECEIPT_ERROR_NO_DATA):
                    finished = True
                    return b""
                if error == _RECEIPT_ERROR_OPERATION_ABORTED:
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

    def write_pipe(self, handle: Any, data: bytes,
                   timeout_ms: int = RECEIPT_PIPE_IO_WAIT_MS) -> bool:
        payload = bytes(data)
        if not payload:
            return True
        C = ctypes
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
                error = self._last_error()
                if error != _RECEIPT_ERROR_IO_PENDING:
                    finished = True
                    return False
                if not self._wait_event(event, timeout_ms):
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                    return False
            else:
                finished = True
            if not self._fn["GetOverlappedResult"](handle, C.byref(overlapped), C.byref(written),
                                                   0):
                if not finished:
                    self._fn["CancelIoEx"](handle, C.byref(overlapped))
                    finished = self._overlapped_finished(handle, pair)
                return False
            finished = True
            return int(written.value) == len(payload)
        finally:
            self._release_overlapped(handle, pair, (buffer, written), finished)

    def pipe_client_pid(self, handle: Any) -> int:
        """GetNamedPipeClientProcessId: the kernel-proven client side PID."""
        C = ctypes
        pid = C.c_uint32(0)
        if not self._fn["GetNamedPipeClientProcessId"](handle, C.byref(pid)):
            raise OSError(f"GetNamedPipeClientProcessId failed: {self._last_error()}")
        return int(pid.value)

    def pipe_server_pid(self, handle: Any) -> int:
        """GetNamedPipeServerProcessId: the kernel-proven server side PID."""
        C = ctypes
        pid = C.c_uint32(0)
        if not self._fn["GetNamedPipeServerProcessId"](handle, C.byref(pid)):
            raise OSError(f"GetNamedPipeServerProcessId failed: {self._last_error()}")
        return int(pid.value)

    def close_pipe(self, handle: Any) -> None:
        if not self._fn["CloseHandle"](handle):
            raise OSError(f"CloseHandle failed: {self._last_error()}")



class WindowsReceiptPipeServerTransport:
    """Server side of one receipt session on the pinned local pipe name.

    The transport holds its pipe instance HANDLE independently: the sink never
    touches a HANDLE, and close() runs exactly once against it.  open() creates
    the pinned DACL (from the authority, verified by construction) with
    FILE_FLAG_FIRST_PIPE_INSTANCE and PIPE_REJECT_REMOTE_CLIENTS, then reads
    the DACL back from the kernel object and requires it to equal the canonical
    rendering of the pinned SDDL -- the pipe that exists must be the pipe the
    authority pinned, not a same-named shadow.  GetNamedPipeServerProcessId
    must name this process, so the instance is provably hosted here.  accept()
    completes one ConnectNamedPipe.  In the default gap-free mode open() also
    arms ONE outstanding ConnectNamedPipe on that same instance and accept()
    only ever re-enters the bounded wait on that outstanding operation: an idle
    round answers STOPPED with nothing cancelled, no handle closed and no
    connect re-submitted, so a lane that polls never removes the pipe the owner
    is about to connect to.  end_session() returns the SAME instance to a
    pending connect after a served session, and cancel_pending() is the one
    shutdown cancellation.  With persistent_accept=False the transport keeps its
    historical one-shot accept(), where any answer spends the instance and the
    gap-free surface refuses to run.  peer_pid() then answers
    GetNamedPipeClientProcessId from the kernel pipe object, never from a HELLO
    claim.  read_frame()/write_frame() move exactly one 4-byte-length-prefixed
    frame at a time and refuse anything outside the pinned frame bound.  A
    close that fails is UNKNOWN forever: the HANDLE is retained, the close is
    never repeated, and no new session may start over it.

    Gap-free covers idle rounds only, and session reuse is conditional.  From the
    moment accept() proves a connection until end_session() re-arms, this one
    instance is busy with the live session, so no other client can connect and
    listen_proved() answers False for that window.  end_session() also refuses to
    disconnect at all until the RESULT this sink wrote is proved read:
    DisconnectNamedPipe forces the client's end closed and discards any unread
    data in the pipe, so a completed write_frame() is no delivery acknowledgment,
    and disconnecting after it could destroy the only RESULT the accepted record
    ever had.  The documented proof is FlushFileBuffers on the server end, which
    does not return until the client has read all buffered data; without it the
    session stays unsettled, the instance is not re-armed, and nothing here may
    claim a receipt can land at any instant.  The claim is narrower: no idle poll
    ever leaves the pinned name with no pending instance.

    Session-0 and the SID3 service identity are not transport facts: they are
    proven by BootstrapReceiptSink._measure_self (and re-proven mid-session),
    while the client side independently verifies the live daemon.
    """

    def __init__(self, *, authority: Any, native: Any, identity_api: Any,
                 persistent_accept: bool = True):
        if authority is None or native is None or identity_api is None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_REQUIRED",
                  "the native receipt pipe server transport needs the trusted authority, "
                  "the native seam and the identity API")
        self._authority, self._native, self._identity = authority, native, identity_api
        self._persistent_accept = bool(persistent_accept)
        self._handle: Any = None
        self._connected = False
        self._accept_unknown = False
        self._open_unknown = False
        self._io_unknown = False
        self._closed = False
        self._close_unknown: BaseException | None = None
        self._close_unconfirmed_handles: list = []
        # Persistent server-accept state: ONE outstanding connect on the held
        # instance, plus the terminal answers that must never be replayed.
        self._pending_connect = False
        self._listen_fence: Any = None
        self._cancel_state: str | None = None
        self._unserved_connect = False
        # The arming call proved a client that connected BEFORE it was armed
        # (ERROR_PIPE_CONNECTED): the instance is occupied by an unserved client,
        # not waiting for one, and nothing may report it as a free listener.
        self._client_arrived = False
        # Session settle state: the written RESULT is released for re-arm only
        # once the peer is proved to have read it.
        self._session_unsettled: Any = None
        self._flush_in_flight = False
        # the ONE settle answer for the session now being served; end_session()
        # consumes it and never runs a settle of its own
        self._read_proven: bool | None = None
        # the settle call is synchronous, so its worker is kept while it may
        # still be running against this handle
        self._settle_worker: Any = None

    def _retain_failed_close(self, handle: Any, error: BaseException) -> None:
        self._close_unknown = error
        self._close_unconfirmed_handles.append(handle)
        _RECEIPT_UNPROVEN_NATIVE_ALLOCATIONS.append(("pipe_handle", handle))

    def open(self) -> None:
        if self._close_unknown is not None:
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "the earlier receipt-pipe close is unresolved and is "
                                    "never repeated", self._close_unknown)
        if self._open_unknown:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a prior receipt pipe creation or identity check ended UNKNOWN")
        if self._handle is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE", "the receipt pipe instance is already open")
        if self._closed:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this one-connection transport is closed; a new session constructs a new "
                  "transport, and durable replay decisions stay with the ledger")
        pinned = build_pipe_sddl(self._authority)
        try:
            handle = self._native.create_pipe(self._authority.pipe_name, pinned)
        except BaseException as exc:
            self._open_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_CREATE_FAILED",
                                    "the receipt pipe could not be created as the first "+
                                    "local-only instance with the pinned DACL", exc)
        try:
            try:
                readback = self._native.pipe_security_sddl(handle)
                canonical = self._native.canonical_sddl(pinned)
            except BaseException as exc:
                raise ReceiptChannelError(
                    "RECEIPT_CHANNEL_PIPE_SECURITY_UNKNOWN",
                    "the receipt pipe DACL could not be read back from the kernel object",
                    safe_retry=False) from exc
            if readback != canonical:
                raise ReceiptChannelError(
                    "RECEIPT_CHANNEL_PIPE_DACL_READBACK_MISMATCH",
                    "the pipe DACL the kernel reports differs from the pinned descriptor "
                    "in canonical form", safe_retry=False)
            try:
                host_pid = self._native.pipe_server_pid(handle)
            except BaseException as exc:
                raise ReceiptChannelError(
                    "RECEIPT_CHANNEL_PIPE_HOST_PID_UNKNOWN",
                    "GetNamedPipeServerProcessId failed on the receipt pipe",
                    safe_retry=False) from exc
            own_pid = self._identity.current_process_id()
            if (type(host_pid) is not int or not 0 < host_pid < 2 ** 32
                    or host_pid != own_pid):
                raise ReceiptChannelError(
                    "RECEIPT_CHANNEL_PIPE_HOST_UNBOUND",
                    "the receipt pipe instance is not proven to be hosted by this daemon "
                    "process", safe_retry=False)
        except BaseException:
            self._open_unknown = True
            close_error = self._close_handle(handle)
            if close_error is not None:
                self._retain_failed_close(handle, close_error)
            raise
        self._handle = handle

        if self._persistent_accept:
            # The pinned instance listens from the moment it is proven: no
            # caller round trip sits between creation and the first outstanding
            # connect, which is the gap where the owner's single APPLY would
            # otherwise meet no pipe at all.
            answer = self._arm_listener()
            if answer != "PENDING":
                self._open_unknown = True
                self._handle = None
                if answer == "UNKNOWN":
                    error = ReceiptChannelError(
                        "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN",
                        "the receipt pipe was created, but its first connect could not be "
                        "armed with a proven outcome; the instance is retained rather than "
                        "closed, because CloseHandle under a possibly-live operation has no "
                        "defined outcome, and it is never armed again", safe_retry=False)
                    self._retain_failed_close(handle, error)
                    raise error
                close_error = self._close_handle(handle)
                if close_error is not None:
                    self._retain_failed_close(handle, close_error)
                _receipt_transport_fail(
                    "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN",
                    "the receipt pipe was created but no provably idle connect could be "
                    "armed on it, so the lane would face a name with no pending instance")

    def _arm_listener(self) -> str:
        """Put ONE outstanding connect on the held instance: PENDING | FAILED | UNKNOWN.

        Asking again while one is already outstanding answers about that SAME
        operation, so no path here can stack a second ConnectNamedPipe on one
        pipe instance.
        """
        if self._pending_connect:
            return "PENDING"
        try:
            answer = self._native.begin_connect(self._handle)
        except BaseException as exc:
            self._fence_listen(exc)
            return "UNKNOWN"
        if answer == "PENDING":
            self._pending_connect = True
            # PENDING covers two different facts and the seam is the only witness
            # of which: an operation genuinely in flight, or a connection that was
            # already completed when the arm call ran.
            self._client_arrived = self._native_immediate_pending()
            return "PENDING"
        self._fence_listen(answer)
        return answer if answer == "FAILED" else "UNKNOWN"

    def _fence_listen(self, cause: Any) -> None:
        """Refuse any further listening on this instance, recording why once."""
        self._pending_connect = False
        self._listen_fence = cause

    def _native_connect_unsettled(self) -> bool:
        """Ask the seam whether a connect for this handle may still be in flight."""
        probe = getattr(self._native, "connect_is_unsettled", None)
        return bool(callable(probe) and self._handle is not None and probe(self._handle))

    def _native_immediate_pending(self) -> bool:
        """Ask the seam whether its outstanding connect is already a connection."""
        probe = getattr(self._native, "connect_is_immediate", None)
        return bool(callable(probe) and self._handle is not None and probe(self._handle))

    def client_arrived(self) -> bool:
        """True while the held instance is occupied by a client not yet accepted.

        This is the distinct status behind the arming race: the seam's
        ConnectNamedPipe answered ERROR_PIPE_CONNECTED, so the owner (or anyone
        else local) already stands connected on the pinned instance.  It is not an
        idle listener and must never be counted as one.  The connection is kept,
        not replayed: the next accept() answers it with no further
        ConnectNamedPipe, no wait and no cancellation, and this flag clears when
        that answer is given.  A client that arrives after a poll merely elapsed
        is not visible here -- only the next poll proves it -- so this probe is
        evidence of arrival, never a bound on how long one waited.
        """
        # The recorded fact is kept rather than re-derived from the instance state:
        # a refused or unproven close does not erase that a client connected and
        # was never served.
        return bool(self._client_arrived)

    def listen_proved(self) -> bool:
        """True only while this instance is open with one connect outstanding.

        This is a live answer, never a latch that a pending instance once
        existed: the lane re-reads it every round precisely because an instance
        that is connected, cancelled, busy with a session or unsettled is not
        waiting for the owner's one APPLY.

        The answer is about ANSWERABILITY, not idleness: it stays True while the
        seam holds the pinned instance addressable for the next accept(), which
        includes the ERROR_PIPE_CONNECTED case where a client already stands
        connected.  That case is deliberately not reported as False, because the
        lane gates every round on this proof and a False there would fence the
        lane before accept() could serve the owner who is already connected --
        losing exactly the single APPLY this lane exists to catch.  Read
        client_arrived() for whether the instance is waiting rather than occupied.
        """
        return (self._persistent_accept and self._handle is not None
                and not self._closed and self._close_unknown is None
                and not self._connected and self._listen_fence is None
                and self._cancel_state is None and self._pending_connect)

    def accept(self, timeout_ms: int = RECEIPT_PIPE_ACCEPT_WAIT_MS):
        if self._persistent_accept:
            return self._accept_persistent(timeout_ms)
        if self._handle is None or self._closed or self._connected:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "accept() needs one open, not-yet-connected receipt pipe instance")
        if self._pending_connect or self._native_connect_unsettled():
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a persistent connect is already outstanding on this instance, so the "
                  "one-shot accept() would submit a second ConnectNamedPipe")
        if self._accept_unknown:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a prior accept() on this pipe instance ended UNKNOWN; the instance is "+
                  "never reused for another connect attempt")
        try:
            connected = self._native.connect_pipe(self._handle, timeout_ms)
        except BaseException as exc:
            self._accept_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN",
                                    "the receipt pipe connect query failed; the outcome "+
                                    "is UNKNOWN", exc)
        if connected == "TIMEOUT":
            # This instance is one-shot even when cancellation proves that no
            # client connected.  The caller must close it before listening on a
            # fresh instance; an unknown cancellation never reaches this branch.
            self._accept_unknown = True
            return False
        if connected != "CONNECTED":
            self._accept_unknown = True
            _receipt_transport_fail(
                "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN",
                "the receipt pipe never proved one local client connection; the outcome "
                "is UNKNOWN and no automatic retry exists")
        self._connected = True
        return True

    def _accept_persistent(self, timeout_ms: Any) -> str:
        """Re-enter the bounded wait on the SAME outstanding connect.

        CONNECTED when one local client is connected; STOPPED when the wait ended
        with that identical operation still outstanding -- nothing cancelled, no
        handle closed, no connect re-submitted; UNKNOWN when the outcome is not
        provable, which fences this listener and leaves the operation for the
        shutdown cancellation only.
        """
        if self._handle is None or self._closed or self._close_unknown is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "accept() needs one open receipt pipe instance")
        if type(timeout_ms) is not int or not 0 < timeout_ms <= RECEIPT_PIPE_ACCEPT_WAIT_MS:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "the persistent accept wait must be a bounded positive number of "
                  "milliseconds inside the pinned accept bound")
        if self._connected:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a client is already connected on this receipt pipe instance; "
                  "end_session() is what returns it to a pending connect")
        if self._io_unknown:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a session on this receipt pipe instance ended with an UNKNOWN frame "
                  "outcome, so no further connection is accepted here")
        if self._session_unsettled is not None or self._flush_in_flight:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "the last session on this instance was never settled, so this instance "
                  "is never armed for another connection")
        if self._listen_fence is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a prior persistent-listen answer on this pipe instance was not "
                  "provable; it is never armed again")
        if not self._pending_connect:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this receipt pipe instance holds no outstanding connect to poll")
        try:
            answer = self._native.accept_connect(self._handle, timeout_ms)
        except BaseException as exc:
            self._fence_listen(exc)
            return "UNKNOWN"
        if answer == "CONNECTED":
            self._pending_connect = False
            self._connected = True
            # the arrived client is now the served session; it is no longer an
            # unserved arrival, and the session itself is what occupies the
            # instance from here
            self._client_arrived = False
            return "CONNECTED"
        if answer == "STOPPED":
            # The same operation stays outstanding: the next round re-enters it
            # with no cancellation, no close and no re-creation.
            return "STOPPED"
        self._fence_listen(answer)
        return "UNKNOWN"

    def _flush_witness(self, wait_ms: int) -> str:
        """Bounded wait for the documented proof that the peer read what we wrote.

        FlushFileBuffers has no timeout of its own, so the bound is enforced from
        outside.  A wait that ends first leaves a synchronous call in flight on
        this handle, which makes the instance undisconnectable AND uncloseable
        until that call answers; the unfinished wait is never retried.
        """
        answers: list = []

        def run() -> None:
            try:
                answers.append(self._native.flush_pipe(self._handle))
            except BaseException as exc:  # a seam that raises gives no answer
                answers.append(exc)

        # the worker is kept referenced while it may still be inside the
        # synchronous call: forgetting it here would lose a live operation on
        # this handle without releasing anything
        self._settle_worker = threading.Thread(target=run, name="receipt-session-settle",
                                               daemon=True)
        self._settle_worker.start()
        self._settle_worker.join(max(1, int(wait_ms)) / 1000.0)
        if self._settle_worker.is_alive():
            self._flush_in_flight = True
            return "RUNNING"
        self._settle_worker = None
        if not answers:
            return "UNKNOWN"
        answer = answers[0]
        if isinstance(answer, str):
            return answer
        self._fence_listen(answer)
        return "UNKNOWN"

    def result_read_proven(self, *, settle_wait_ms: int = RECEIPT_PIPE_IO_WAIT_MS) -> bool:
        """True only when THIS session's written frames are proved read by the peer.

        This is the single place the settle witness is taken, and it answers while
        the session instance is still connected.  FlushFileBuffers on the server end
        of a named pipe does not return until the client has read all buffered data,
        so a successful return proves the RESULT left this pipe into the peer's
        hands, and neither DisconnectNamedPipe nor CloseHandle can then destroy an
        unread receipt.  A FALSE return, or a wait that ended inside settle_wait_ms,
        proves nothing and answers False.  The witness is never taken twice: a
        repeat call reports the recorded answer, and end_session() consumes it
        without settling again.  The bound is enforced from outside because
        FlushFileBuffers has no timeout of its own, so an unfinished wait leaves that
        synchronous call in flight and this handle uncloseable.

        The close of the client's own end is not demanded here: what protects the
        receipt is that the peer consumed the buffered bytes, and refusing a re-arm
        only because the owner has not closed yet would end a completed session in
        UNKNOWN.  The channel's frozen protocol carries no post-RESULT frame, so this
        method can never claim a cryptographic acknowledgment either.
        """
        if not self._persistent_accept:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this transport was built one-shot and has no session settle surface")
        if self._handle is None or self._closed or self._close_unknown is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "result_read_proven() answers one live receipt session")
        if not self._connected:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "no receipt session is live on this instance, so there is no RESULT "
                  "delivery to prove; the witness is taken before end_session()")
        if self._io_unknown:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "the session ended with an UNKNOWN frame outcome, so its delivery can "
                  "never be proved")
        if self._session_unsettled is not None or self._flush_in_flight:
            # this session was already refused its settle, once; the witness that
            # failed or timed out is never taken a second time
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this session already had its one settle witness and it did not prove "
                  "delivery; no second witness is attempted")
        if self._read_proven is not None:
            return self._read_proven  # the one witness already answered
        if (type(settle_wait_ms) is not int
                or not 0 < settle_wait_ms <= RECEIPT_PIPE_IO_WAIT_MS):
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "the settle wait must be a bounded positive number of milliseconds "
                  "inside the pinned I/O bound")
        witness = self._flush_witness(settle_wait_ms)
        self._read_proven = witness == "SETTLED"
        if not self._read_proven:
            self._session_unsettled = witness
            self._fence_listen(witness)
        return self._read_proven

    def end_session(self) -> None:
        """Return the SAME instance to a pending connect, but settled first.

        DisconnectNamedPipe forces the client end closed and discards unread pipe
        data, so this call runs only on the read proof that result_read_proven() took
        for this session: it never performs a settle of its own, because a second
        witness would be a second attempt at an effect whose outcome is unknown.
        Without a proven read nothing is disconnected and nothing is re-armed, and
        because that delivery stays unproven the handle is never released either: the
        instance is left exactly as the session ended it, so the owner can still read
        its RESULT.  The re-arm after a proven settle likewise refuses any failed
        DisconnectNamedPipe, since no documented status of that failure proves the
        previous client is gone and the next session must not meet it.
        """
        if not self._persistent_accept:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this transport was built one-shot and has no session re-arm surface")
        if self._handle is None or self._closed or self._close_unknown is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "end_session() needs one open receipt pipe instance")
        if not self._connected:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "end_session() ends one accepted receipt session; this instance has no "
                  "live connection to release")
        if self._io_unknown:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "the session ended with an UNKNOWN frame outcome, so this instance is "
                  "never returned to a pending connect")
        if self._cancel_state is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "this instance was already settled for shutdown and is never re-armed")
        if self._read_proven is not True:
            # end_session never settles: either no witness was taken for this
            # session, or its single witness failed, and a failed witness is never
            # retried.  Nothing is disconnected and nothing is re-armed.
            if self._session_unsettled is None:
                self._session_unsettled = "UNASKED"
                self._fence_listen("UNASKED")
            _fail("RECEIPT_CHANNEL_SESSION_UNSETTLED",
                  "this session RESULT was never proved read by the peer, so "
                  "DisconnectNamedPipe is not attempted (it would discard unread data) and "
                  "the listener is not re-armed; the delivery stays UNKNOWN and is never "
                  "replayed")
        if self._session_unsettled is not None or self._flush_in_flight:
            # a refusal above already answered this session: a further call on an
            # instance that can no longer settle is a state error, and no second
            # witness is ever taken
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "a prior session on this instance was never settled; it is never retried")
        try:
            answer = self._native.rearm_connect(self._handle)
        except BaseException as exc:
            self._connected = False
            self._fence_listen(exc)
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_REARM_UNKNOWN",
                                    "the receipt pipe instance could not be returned to a "
                                    "pending connect; the outcome is UNKNOWN and no further "
                                    "attempt is made", exc)
        self._connected = False
        if answer != "PENDING":
            self._fence_listen(answer)
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_REARM_UNKNOWN",
                                    "the receipt pipe instance did not prove a new pending "
                                    "connect on the SAME instance, so it is never re-armed")
        self._pending_connect = True
        # the re-arm itself can already meet a client (DisconnectNamedPipe then
        # ConnectNamedPipe is not atomic): record the arrival rather than claiming
        # a freshly idle listener
        self._client_arrived = self._native_immediate_pending()
        # a fresh session answers its own single witness
        self._read_proven = None

    def cancel_pending(self) -> str:
        """Settle the listening state for shutdown: STOPPED | CONNECTED | UNKNOWN.

        The cancellation is requested at most once and a later call only repeats
        the recorded answer.  STOPPED proves that no client stands connected and
        that the instance is safe to release.  CONNECTED keeps the opposite race
        visible: one local client connected that this transport never served,
        which is a lost single-shot APPLY and must never be reported as a clean
        stop.  UNKNOWN means the cancellation, its completion, or an in-flight
        session settle is unproven, so the operation and the pipe handle are
        retained and never touched again.  Only STOPPED lets close() release the
        instance: after CONNECTED or UNKNOWN, close() refuses and retains the
        handle, because an unserved client or an unsettled RESULT may still hold
        unread data that a release would destroy.
        """
        if self._close_unknown is not None:
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "the earlier receipt-pipe close is unresolved and is "
                                    "never repeated", self._close_unknown)
        if self._cancel_state is not None:
            return self._cancel_state
        if self._flush_in_flight or self._session_unsettled is not None:
            self._cancel_state = "UNKNOWN"
            return "UNKNOWN"
        if self._closed or self._handle is None:
            return "STOPPED"
        if self._connected:
            self._unserved_connect = True
            self._cancel_state = "CONNECTED"
            return "CONNECTED"
        if not self._pending_connect and not self._native_connect_unsettled():
            self._cancel_state = "STOPPED"
            return "STOPPED"
        try:
            answer = self._native.cancel_connect(self._handle)
        except BaseException as exc:
            self._pending_connect = False
            self._cancel_state = "UNKNOWN"
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_CANCEL_UNKNOWN",
                                    "the receipt pipe cancellation is unproven; the operation "
                                    "and the pipe handle are retained and are never touched "
                                    "again", exc)
        self._pending_connect = False
        if answer in ("STOPPED", "CONNECTED"):
            self._cancel_state = answer
            if answer == "CONNECTED":
                self._unserved_connect = True
            return answer
        self._cancel_state = "UNKNOWN"
        return "UNKNOWN"

    def peer_pid(self) -> int:
        if self._handle is None or not self._connected or self._closed or self._io_unknown:
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "the receipt pipe connection is not live, so no client "
                                    "PID can be reported")
        try:
            peer = self._native.pipe_client_pid(self._handle)
        except BaseException as exc:
            self._io_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "GetNamedPipeClientProcessId failed on the receipt pipe",
                                    exc)
        if type(peer) is not int or not 0 < peer < 2 ** 32:
            self._io_unknown = True
            _fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN", "the transport peer PID is not a real PID")
        return peer

    def read_frame(self) -> bytes:
        if self._handle is None or not self._connected or self._closed or self._io_unknown:
            _receipt_transport_fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                                    "the receipt pipe connection is not live for a frame read")
        try:
            prefix = self._read_exactly(4)
            size = int.from_bytes(prefix, "big")
            if not 0 < size <= MAX_CHANNEL_FRAME_BYTES:
                _fail("RECEIPT_CHANNEL_PIPE_FRAME_TOO_LARGE",
                      "the inbound receipt frame declares a size outside the pinned bound; the "
                      "bytes were never read past the prefix and no retry is authorized")
            return prefix + self._read_exactly(size)
        except BaseException:
            self._io_unknown = True
            raise

    def write_frame(self, frame: bytes) -> None:
        if self._handle is None or not self._connected or self._closed or self._io_unknown:
            _receipt_transport_fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                                    "the receipt pipe connection is not live for a frame write")
        if self._persistent_accept and self._read_proven is not None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                  "no frame may be written after this session's read witness; "
                  "the witness cannot prove delivery of later writes")
        _require_outbound_frame(frame)
        try:
            written = self._native.write_pipe(self._handle, frame, RECEIPT_PIPE_IO_WAIT_MS)
        except BaseException as exc:
            self._io_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN",
                                    "the receipt pipe write query failed; the outcome is "+
                                    "UNKNOWN and the transport must not be reused", exc)
        if not written:
            self._io_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN",
                                    "the receipt pipe write is incomplete or failed: the "
                                    "outcome is UNKNOWN and the transport must not be reused")

    def _read_exactly(self, count: int) -> bytes:
        collected = bytearray()
        while len(collected) < count:
            try:
                chunk = self._native.read_pipe(self._handle, count - len(collected),
                                               RECEIPT_PIPE_IO_WAIT_MS)
            except BaseException as exc:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_READ_UNKNOWN",
                                        "the receipt pipe read query failed mid-frame", exc)
            if not chunk:
                _receipt_transport_fail(
                    "RECEIPT_CHANNEL_PIPE_READ_UNKNOWN",
                    "the receipt pipe ended or failed mid-frame: the frame state is UNKNOWN "
                    "and no retry is authorized")
            collected += chunk
        return bytes(collected)

    def _close_handle(self, handle: Any):
        try:
            self._native.close_pipe(handle)
            return None
        except BaseException as exc:
            return exc

    def close(self) -> None:
        if self._close_unknown is not None:
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "the receipt-pipe close is unresolved and is never "
                                    "repeated", self._close_unknown)
        if self._closed or self._handle is None:
            self._closed = True
            return
        if ((self._persistent_accept and self._connected)
                or self._pending_connect or self._native_connect_unsettled()
                or self._flush_in_flight or self._session_unsettled is not None
                or self._unserved_connect or self._client_arrived):
            # A live persistent session must first be settled and disconnected;
            # closing directly could discard an unread RESULT. An armed connect,
            # a connect whose outcome was never proven, a
            # synchronous settle that has not returned, a session whose RESULT
            # delivery was never proved, and a client that connected but was
            # never served all mean this HANDLE cannot be released with a known
            # outcome: CloseHandle under a possibly-live operation is undefined,
            # and releasing an instance that may still hold unread data would
            # destroy the only RESULT an accepted record ever had.  Nothing is
            # closed and nothing is retried: the HANDLE is retained forever.
            error = ReceiptChannelError(
                "RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                "the receipt pipe instance still holds an operation, an unserved "
                "connection or an unsettled session that this process cannot prove "
                "finished, so CloseHandle is not attempted and the handle is retained",
                safe_retry=False)
            self._retain_failed_close(self._handle, error)
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "the receipt pipe instance still holds an outstanding "
                                    "or unsettled operation; the close is UNKNOWN, is never "
                                    "attempted, and the handle is retained", error)
        handle, self._handle = self._handle, None
        self._connected = False
        error = self._close_handle(handle)
        if error is not None:
            # The HANDLE state is unknown: it may or may not still hold the
            # connection.  It is retained (never passed to a second close), and
            # this transport can never serve again.
            self._retain_failed_close(handle, error)
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "CloseHandle on the receipt pipe failed; the close is "
                                    "UNKNOWN and the transport is fenced", error)
        self._closed = True


class WindowsReceiptPipeClientTransport:
    """Client side of one receipt session, for BootstrapReceiptTransferClient.

    The first request() opens the pinned local pipe name (CreateFileW with
    OPEN_EXISTING and the overlapped flag) and immediately proves the server
    end with GetNamedPipeServerProcessId; the HELLO bytes never leave this
    process before that query succeeds.  request() writes exactly one complete
    length-prefixed frame and reads back exactly one frame, bounded by the same
    pinned size limit.  Any incomplete write, mid-frame failure or unprovable
    peer is a closed UNKNOWN with safe_retry=false -- the owner-side client
    fences the session as RECOVERY_REQUIRED on top of that.  close() runs
    exactly once; a failed close is retained and never repeated.
    """

    def __init__(self, *, pipe_name: str, native: Any):
        if (not isinstance(pipe_name, str) or not pipe_name.startswith("\\\\.\\pipe\\")
                or len(pipe_name) > 256 or any(ord(c) < 32 for c in pipe_name)):
            _fail("RECEIPT_CHANNEL_AUTHORITY_INVALID",
                  "the channel pipe name is not a local named pipe")
        if native is None:
            _fail("RECEIPT_CHANNEL_TRANSPORT_REQUIRED",
                  "the native receipt pipe client transport needs the native seam")
        self._pipe_name, self._native = pipe_name, native
        self._handle: Any = None
        self._server_pid: int | None = None
        self._closed = False
        self._session_unknown = False
        self._close_unknown: BaseException | None = None
        self._close_unconfirmed_handles: list = []

    def _retain_failed_close(self, handle: Any, error: BaseException) -> None:
        self._close_unknown = error
        self._close_unconfirmed_handles.append(handle)
        _RECEIPT_UNPROVEN_NATIVE_ALLOCATIONS.append(("pipe_handle", handle))

    def _connect(self) -> None:
        try:
            handle = self._native.open_pipe(self._pipe_name)
        except BaseException as exc:
            self._session_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_OPEN_UNKNOWN",
                                    "the receipt pipe could not be opened with a known "+
                                    "outcome", exc)
        try:
            server_pid = self._native.pipe_server_pid(handle)
        except BaseException:
            self._session_unknown = True
            # The open may already have consumed a pipe instance: close, but the
            # connection outcome stays UNKNOWN either way.
            try:
                self._native.close_pipe(handle)
            except BaseException as exc:
                self._retain_failed_close(handle, exc)
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "the receipt pipe opened but its server end PID is "
                                    "unproven; the session must not start")
        if type(server_pid) is not int or not 0 < server_pid < 2 ** 32:
            self._session_unknown = True
            try:
                self._native.close_pipe(handle)
            except BaseException as exc:
                self._retain_failed_close(handle, exc)
            _fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                  "GetNamedPipeServerProcessId returned no real PID")
        self._handle, self._server_pid = handle, server_pid

    def peer_pid(self) -> int:
        if (self._server_pid is None or self._handle is None or self._closed
                or self._session_unknown or self._close_unknown is not None):
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "no receipt pipe connection is open, so no server PID "
                                    "has been proven")
        try:
            observed = self._native.pipe_server_pid(self._handle)
        except BaseException as exc:
            self._session_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "the current pipe server PID could not be rechecked", exc)
        if (type(observed) is not int or not 0 < observed < 2 ** 32
                or observed != self._server_pid):
            self._session_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PEER_PID_UNKNOWN",
                                    "the current pipe server PID differs from the original peer")
        return observed

    def request(self, frame: bytes) -> bytes:
        if self._closed or self._close_unknown is not None or self._session_unknown:
            _receipt_transport_fail("RECEIPT_CHANNEL_TRANSPORT_STATE",
                                    "this one-connection receipt transport is closed; a new "
                                    "session needs a deliberate new client and transport")
        _require_outbound_frame(frame)
        if self._handle is None:
            self._connect()
        try:
            written = self._native.write_pipe(self._handle, frame, RECEIPT_PIPE_IO_WAIT_MS)
        except BaseException as exc:
            self._session_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN",
                                    "the receipt pipe write query failed; the frame may or "+
                                    "may not have reached the daemon, which is UNKNOWN with "+
                                    "no automatic retry", exc)
        if not written:
            self._session_unknown = True
            _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_WRITE_UNKNOWN",
                                    "the receipt pipe write is incomplete or failed: the "
                                    "frame may or may not have reached the daemon, which is "
                                    "UNKNOWN with no automatic retry")
        try:
            prefix = self._read_exactly(4)
            size = int.from_bytes(prefix, "big")
            if not 0 < size <= MAX_CHANNEL_FRAME_BYTES:
                _fail("RECEIPT_CHANNEL_PIPE_FRAME_TOO_LARGE",
                      "the daemon response declares a size outside the pinned bound")
            return prefix + self._read_exactly(size)
        except BaseException:
            self._session_unknown = True
            raise

    def _read_exactly(self, count: int) -> bytes:
        collected = bytearray()
        while len(collected) < count:
            try:
                chunk = self._native.read_pipe(self._handle, count - len(collected),
                                               RECEIPT_PIPE_IO_WAIT_MS)
            except BaseException as exc:
                _receipt_transport_fail("RECEIPT_CHANNEL_PIPE_READ_UNKNOWN",
                                        "the receipt pipe read query failed mid-frame", exc)
            if not chunk:
                _receipt_transport_fail(
                    "RECEIPT_CHANNEL_PIPE_READ_UNKNOWN",
                    "the receipt pipe ended or failed mid-frame: the frame state is UNKNOWN "
                    "and no retry is authorized")
            collected += chunk
        return bytes(collected)

    def close(self) -> None:
        if self._close_unknown is not None:
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "the receipt-pipe close is unresolved and is never "
                                    "repeated", self._close_unknown)
        if self._closed or self._handle is None:
            self._closed = True
            return
        handle, self._handle = self._handle, None
        self._server_pid = None
        try:
            self._native.close_pipe(handle)
        except BaseException as exc:
            self._retain_failed_close(handle, exc)
            _receipt_transport_fail("RECEIPT_CHANNEL_CLOSE_UNKNOWN",
                                    "CloseHandle on the client receipt pipe failed; the "
                                    "close is UNKNOWN and never repeated", exc)
        self._closed = True


def _require_outbound_frame(frame: Any) -> None:
    """A written frame must be one self-consistent length-prefixed bounded body."""
    if (not isinstance(frame, (bytes, bytearray)) or len(frame) < 4):
        _fail("RECEIPT_CHANNEL_FRAME_INVALID", "a written receipt frame must carry its length prefix")
    size = int.from_bytes(bytes(frame[:4]), "big")
    if not 0 < size <= MAX_CHANNEL_FRAME_BYTES or len(frame) != 4 + size:
        _fail("RECEIPT_CHANNEL_FRAME_INVALID",
              "the written receipt frame length prefix does not match its bounded body")


