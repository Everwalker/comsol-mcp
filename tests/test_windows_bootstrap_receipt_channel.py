"""Offline end-to-end contracts for the Bootstrap->SID3 receipt transfer channel.

SOFTWARE_ONLY fake-native evidence: a scripted process/service/file table and an
in-memory framed pipe stand in for the named pipe, GetNamedPipeServerProcessId /
GetNamedPipeClientProcessId, GetProcessTimes, QueryFullProcessImageNameW, the
token queries and the SCM queries. Nothing here is native Windows acceptance and
no host SDK call happens. What is proven is that the production decision logic
accepts exactly one authenticated, install-session-signed original-owner receipt,
binds it to the measured peers and pins, and refuses tampering, owner death,
wrong or missing peers, connection loss and replay with UNKNOWN preserved and no
automatic retry.

Runnable without pytest:
    python -B -W error -m tests.test_windows_bootstrap_receipt_channel
"""
from __future__ import annotations

import dataclasses
import hashlib
import queue
import ntpath
import sys
import threading
import types

try:  # offline no-pytest runs: the imported fixture modules need decorators only
    import pytest  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - offline driver path
    class _ImportStub:
        def __getattr__(self, name):
            return self

        def __call__(self, *args, **kwargs):
            if len(args) == 1 and not kwargs and callable(args[0]):
                return args[0]
            return lambda fn: fn

    _stub = types.ModuleType("pytest")
    _stub.__getattr__ = lambda name: _ImportStub()
    sys.modules["pytest"] = _stub

from comsol_mcp import _windows_bootstrap_companion_receipts as rcpts
from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from comsol_mcp import _windows_bootstrap_receipt_store as st
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_broker_sid as leaf
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_bootstrap_companion_receipts import fresh_companion_retention
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID
from tests.test_windows_host_bootstrap_companion import environment, owner_of

# SOFTWARE_ONLY synthetic identities; none is an observed host principal.
ACTOR_SID = "S-1-5-21-1-2-3-1001"
ADMINISTRATORS = "S-1-5-32-544"
AUTH_USERS = "S-1-5-11"
LOCAL_SYSTEM = "S-1-5-18"
CLIENT_PID, DAEMON_PID = 4004, 7007
DAEMON_BIRTH = 133_000_000_000_000_000
OWNER_BIRTH = DAEMON_BIRTH - 6_000_000_000  # 600 s before the daemon process
INSTALLER_IMAGE = PREFIX + r"\tools\bootstrap-installer.exe"
DAEMON_IMAGE = PREFIX + r"\python312\tools\python.exe"
INSTALLER_SHA = "a1" * 32
INSTALLER_SD = "b2" * 32
PIPE_NAME = r"\\.\pipe\comsol-mcp-w30-receipt-fixture"
READ_ONLY_IDENTITY_CALLS = {"current_process_id", "process_identity", "lookup_service_sid",
                            "service_sid_type", "service_running_pid", "file_sha256",
                            "file_security_sha256"}
_CLOSED = object()


def proc_row(pid, birth_100ns, image, token_user, groups, restricted, session_id, elevation):
    """One full-precision process identity row, exactly as the native API returns it."""
    return {"pid": pid, "creation_filetime_100ns": birth_100ns,
            "creation_filetime_hex": format(birth_100ns, "016x"),
            "creation_epoch_ms": (birth_100ns - ch.FILETIME_EPOCH_100NS) // 10_000,
            "image_path": image, "token_user_sid": token_user,
            "token_group_sids": list(groups), "token_enabled_group_sids": list(groups),
            "token_group_attributes_read": True, "token_restricted_sids": list(restricted),
            "token_restricted_sids_read": True, "session_id": session_id,
            "token_elevation": elevation}


class Machine:
    """The fake machine both processes query; every query is recorded."""

    def __init__(self):
        self.rows, self.services, self.files, self.calls = {}, {}, {}, []

    def api(self, self_pid):
        return IdentityApi(self, self_pid)


class IdentityApi:
    """Read-only identity surface with the same call shape as the native API."""

    def __init__(self, machine, self_pid):
        self.machine, self.self_pid = machine, self_pid

    def current_process_id(self):
        self.machine.calls.append("current_process_id")
        return self.self_pid

    def process_identity(self, pid):
        self.machine.calls.append("process_identity")
        if pid not in self.machine.rows:
            raise OSError("SOFTWARE_ONLY OpenProcess failed for a pid that is gone")
        return dict(self.machine.rows[pid])

    def lookup_service_sid(self, name):
        self.machine.calls.append("lookup_service_sid")
        return self.machine.services[name]["sid"]

    def service_sid_type(self, name):
        self.machine.calls.append("service_sid_type")
        return self.machine.services[name]["sid_type"]

    def service_running_pid(self, name):
        self.machine.calls.append("service_running_pid")
        return self.machine.services[name]["running_pid"]

    def file_sha256(self, path):
        self.machine.calls.append("file_sha256")
        if self.machine.files.get(path) is None:
            raise OSError("SOFTWARE_ONLY image content query failed")
        return self.machine.files[path]["sha256"]

    def file_security_sha256(self, path):
        self.machine.calls.append("file_security_sha256")
        if self.machine.files.get(path) is None:
            raise OSError("SOFTWARE_ONLY descriptor query failed")
        return self.machine.files[path]["security_sha256"]


class _Hook:
    """Runs between server-side frame reads, so faults land mid-session."""

    def __init__(self, fn):
        self.fn = fn


class FakePipe:
    """One framed local pipe: both ends plus injectable peer-PID and write faults."""

    def __init__(self, *, client_pid=CLIENT_PID, server_pid=DAEMON_PID, client_peer_pid=None,
                 server_peer_pid=None, fail_server_write=False, server_write_budget=None):
        self.to_server, self.to_client = queue.Queue(), queue.Queue()
        self.client_pid, self.server_pid = client_pid, server_pid
        self.client_peer_pid = server_pid if client_peer_pid is None else client_peer_pid
        self.server_peer_pid = client_pid if server_peer_pid is None else server_peer_pid
        self.fail_server_write = fail_server_write
        self.server_write_budget = server_write_budget
        self.closed = False
        self.server_finished = False
        self.client_frames = []
        self.client = _ClientEnd(self)
        self.server = _ServerEnd(self)

    def close(self):
        if not self.closed:
            self.closed = True
            self.to_server.put(_CLOSED)
            self.to_client.put(_CLOSED)

    def take(self, box, timeout=20):
        item = box.get(timeout=timeout)
        if item is _CLOSED:
            raise ConnectionError("SOFTWARE_ONLY fake pipe closed")
        return item

    def await_response(self, timeout=20):
        remaining = timeout
        while True:
            try:
                return self.take(self.to_client, 0.05)
            except queue.Empty:
                if self.server_finished:
                    raise ConnectionError("SOFTWARE_ONLY pipe server ended without a response")
                remaining -= 0.05
                if remaining <= 0:
                    raise TimeoutError("SOFTWARE_ONLY pipe response timed out")


class _ClientEnd:
    def __init__(self, pipe):
        self.pipe = pipe

    def peer_pid(self):
        if self.pipe.client_peer_pid == "raise":
            raise OSError("SOFTWARE_ONLY GetNamedPipeServerProcessId failed")
        return self.pipe.client_peer_pid

    def request(self, frame):
        self.pipe.client_frames.append(frame)
        self.pipe.to_server.put(frame)
        return self.pipe.await_response()

    def close(self):
        self.pipe.close()


class _ServerEnd:
    def __init__(self, pipe):
        self.pipe = pipe

    def peer_pid(self):
        if self.pipe.server_peer_pid == "raise":
            raise OSError("SOFTWARE_ONLY GetNamedPipeClientProcessId failed")
        return self.pipe.server_peer_pid

    def read_frame(self):
        while True:
            item = self.pipe.take(self.pipe.to_server)
            if isinstance(item, _Hook):
                item.fn()
                continue
            return item

    def write_frame(self, data):
        if self.pipe.server_write_budget is not None:
            if self.pipe.server_write_budget <= 0:
                raise ConnectionError("SOFTWARE_ONLY pipe write failed after the commit")
            self.pipe.server_write_budget -= 1
        if self.pipe.fail_server_write:
            raise ConnectionError("SOFTWARE_ONLY pipe write failed after the commit")
        self.pipe.to_client.put(data)


def decode(data):
    message, _offset = ch._decode_one(data, 0)
    return message


def reseal(message):
    """Recompute the envelope digest the production codec re-checks."""
    message = dict(message)
    message["request_sha256"] = ch._transfer_request_sha(message)
    return message


def raises(action, code):
    try:
        action()
    except (ExecutionContractError, b.BootstrapError) as exc:
        assert exc.code == code, (exc.code, code, str(exc))
        return exc
    raise AssertionError("expected a fail-closed refusal " + code)


def hello_with(env, nonce, **changes):
    """A HELLO whose claims come from a live row, with named fields overridden."""
    pid = changes.get("pid", CLIENT_PID)
    row = env.machine.rows[pid]
    claims = {"schema": ch.CHANNEL_SCHEMA, "type": "HELLO", "client_nonce": nonce, "client_pid": pid,
              "client_creation_epoch_ms": row["creation_epoch_ms"],
              "client_creation_filetime_hex": row["creation_filetime_hex"],
              "client_image": row["image_path"]}
    claims.update({key: value for key, value in changes.items() if key != "pid"})
    if "client_creation_filetime_hex" in changes:
        claims["client_creation_epoch_ms"] = (int(changes["client_creation_filetime_hex"], 16)
                                              - ch.FILETIME_EPOCH_100NS) // 10_000
    return ch.encode_frame(claims)


def is_hex64(value):
    return type(value) is str and len(value) == 64 and all(
        c in "0123456789abcdef" for c in value)


def raw(body):
    """One length-prefixed frame written by hand, bypassing encode_frame."""
    return len(body).to_bytes(4, "big") + body


class Env:
    """One install session: prepared owner, provisioned authority, live daemon sink."""

    def __init__(self, *, provision=True, expected_binary=DAEMON_IMAGE, ledger=None,
                 require_durable_ledger=False, **authority_changes):
        self._retention = fresh_companion_retention()
        self._retention.__enter__()
        self.plan, self.backend = environment()
        self.installer, self.intent = owner_of(self.plan, self.backend)
        self.signing = rcpts.mint_receipt_signing_authority() if provision else None
        if provision:
            rcpts.provision_receipt_signing_authority(self.installer, self.signing)
        self.installer.prepare()
        self.machine = Machine()
        self.machine.rows[CLIENT_PID] = proc_row(
            CLIENT_PID, OWNER_BIRTH, INSTALLER_IMAGE, ACTOR_SID,
            [ACTOR_SID, ADMINISTRATORS, AUTH_USERS], [], 1, True)
        self.machine.rows[DAEMON_PID] = proc_row(
            DAEMON_PID, DAEMON_BIRTH, DAEMON_IMAGE, LOCAL_SYSTEM, [LOCAL_SYSTEM, SERVICE_SID],
            [SERVICE_SID, "S-1-5-33"], 0, False)
        self.machine.services[self.plan.service_name] = {"sid": SERVICE_SID, "sid_type": 3,
                                                         "running_pid": DAEMON_PID}
        self.machine.files[INSTALLER_IMAGE] = {"sha256": INSTALLER_SHA,
                                               "security_sha256": INSTALLER_SD}
        self.machine.files[DAEMON_IMAGE] = {"sha256": self.intent.binary_sha256,
                                            "security_sha256": self.intent.binary_security_sha256}
        self.expected_binary = expected_binary
        pins = {"pipe_name": PIPE_NAME, "actor_user_sid": ACTOR_SID,
                "installer_image_path": INSTALLER_IMAGE, "installer_image_sha256": INSTALLER_SHA,
                "installer_image_security_sha256": INSTALLER_SD,
                "installer_pid": CLIENT_PID,
                "installer_birth_filetime_hex": format(OWNER_BIRTH, "016x"),
                "verification_key_hex": (self.signing.public_key.hex() if provision else "11" * 32),
                "primary_service_name": self.plan.service_name, "primary_service_sid": SERVICE_SID,
                "broker_service_name": self.intent.service_name,
                "broker_service_sid": self.intent.service_sid,
                "broker_binary_path": self.intent.binary_path,
                "broker_binary_sha256": self.intent.binary_sha256,
                "broker_service_security_sha256": self.intent.service_security_sha256,
                "expected_intent_sha256": self.intent.sha256,
                "expected_plan_sha256": self.plan.sha256}
        pins.update(authority_changes)
        self.authority = ch.TrustedChannelAuthority(**pins)
        self.ledger = ledger
        self.sink = ch.BootstrapReceiptSink(authority=self.authority,
                                            identity_api=self.machine.api(DAEMON_PID),
                                            ledger=ledger,
                                            require_durable_ledger=require_durable_ledger)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._retention.__exit__(*exc)

    def applied(self):
        self.installer.apply()
        return self.installer._apply_receipt

    def restored(self):
        self.installer.restore()
        return self.installer._restore_receipt

    def client(self, receipt, pipe=None):
        return ch.BootstrapReceiptTransferClient(
            installer=self.installer, receipt=receipt, signing=self.signing,
            transport_factory=(lambda: pipe.client) if pipe is not None else (lambda: None),
            identity_api=self.machine.api(CLIENT_PID),
            expected_primary_binary_path=self.expected_binary)

    def hello(self, nonce, *, pid=CLIENT_PID, image=None, filetime_hex=None):
        row = self.machine.rows[pid]
        filetime = filetime_hex or row["creation_filetime_hex"]
        return ch.encode_frame({
            "schema": ch.CHANNEL_SCHEMA, "type": "HELLO", "client_nonce": nonce, "client_pid": pid,
            "client_creation_epoch_ms": (int(filetime, 16) - ch.FILETIME_EPOCH_100NS) // 10_000,
            "client_creation_filetime_hex": filetime,
            "client_image": image or row["image_path"]})

    def run(self, receipt, *, open_only=False, sink=None, **pipe_kwargs):
        """One live client session against the live sink; nothing is stubbed in between."""
        pipe = FakePipe(**pipe_kwargs)
        client = self.client(receipt, pipe)
        holder = {}

        def serve():
            try:
                holder["sink_result"] = (sink or self.sink).serve_session(pipe.server)
            except BaseException as exc:
                holder["sink_error"] = exc
            finally:
                pipe.server_finished = True

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            client.open()
            if not open_only:
                holder["record"] = client.transfer()
        except BaseException as exc:
            holder["client_error"] = exc
        thread.join(30)
        holder["stuck"] = thread.is_alive()
        return pipe, client, holder

    def scripted(self, client, *, tamper=None, client_nonce=None, hello_frame=None, hooks=(),
                 raw_transfer=None, sink=None, **pipe_kwargs):
        """Drive the sink with production-built frames; no client process involved."""
        nonce = client_nonce or ch.new_nonce()
        pipe = FakePipe(**pipe_kwargs)
        pipe.to_server.put(hello_frame or self.hello(nonce))
        for hook in hooks:
            pipe.to_server.put(_Hook(hook))
        holder = {}

        def build_and_send():
            ack = decode(pipe.take(pipe.to_client, 5))
            if raw_transfer is not None:
                pipe.to_server.put(raw_transfer)
                return
            message = client.build_transfer()
            if tamper:
                message = tamper(message)
            key = ch.session_key(nonce, ack["server_nonce"])
            message["token"] = ch.transfer_token(
                key=key, request_id=message["request_id"],
                request_sha256=message["request_sha256"], client_nonce=nonce,
                server_nonce=ack["server_nonce"])
            holder["message"] = message
            pipe.to_server.put(ch.encode_frame(message))

        pipe.to_server.put(_Hook(build_and_send))
        result = (sink or self.sink).serve_session(pipe.server)
        return pipe, holder, result


class DurableLedger:
    """SOFTWARE_ONLY stand-in for the store's CompanionReceiptLedger seam.

    Exposes exactly check(transfer) and commit(transfer, record_body), makes the
    same durable pairing decisions against an in-memory durable chain (the real
    CompanionReceiptLedger re-reads its pinned object for every decision, so the
    chain here stands in for that object), re-binds every record field against
    the authority pins like the store's _validate_record, and fences forever on
    an injected commit ambiguity -- no repair, no replay, no in-process retry.
    It writes nothing to disk and is not native Windows acceptance.
    """

    def __init__(self, authority, *, ambiguous_commit=False):
        self.authority = authority
        self.entries, self.checked, self.committed, self.commit_bodies = [], [], [], []
        self.ambiguous_commit = ambiguous_commit
        self.fence = None

    def _guard(self):
        if self.fence is not None:
            raise ch.ReceiptChannelError(
                "RECEIPT_LEDGER_RECOVERY_REQUIRED", "the ledger is fenced after " + self.fence)

    def _envelope(self, transfer):
        if not isinstance(transfer, dict) or set(transfer) != set(st.TRANSFER_FIELDS):
            raise ch.ReceiptChannelError("RECEIPT_LEDGER_ENVELOPE_INVALID",
                                         "the transfer envelope fields are not closed")
        return transfer

    def _pairing(self, envelope):
        consumed = {entry["receipt_sha256"] for entry in self.entries}
        apply_by_intent = {entry["intent_sha256"]: entry["receipt_sha256"]
                           for entry in self.entries if entry["phase"] == "APPLY"}
        restored = {entry["intent_sha256"] for entry in self.entries
                    if entry["phase"] == "RESTORE"}
        if envelope["receipt_sha256"] in consumed:
            raise ch.ReceiptChannelError(
                "RECEIPT_LEDGER_RECEIPT_REPLAY",
                "this receipt is durably consumed in the pinned ledger; a second "
                "presentation stays refused across every restart, with no automatic retry")
        if envelope["phase"] == "APPLY":
            if envelope["intent_sha256"] in apply_by_intent:
                raise ch.ReceiptChannelError(
                    "RECEIPT_LEDGER_INTENT_APPLY_REPLAY",
                    "an APPLY for this intent is already durable in the pinned ledger")
        else:
            if envelope["intent_sha256"] in restored:
                raise ch.ReceiptChannelError(
                    "RECEIPT_LEDGER_RESTORE_REPLAY",
                    "a RESTORE for this intent is already durable in the pinned ledger")
            if apply_by_intent.get(envelope["intent_sha256"]) != envelope[
                    "source_apply_receipt_sha256"]:
                raise ch.ReceiptChannelError(
                    "RECEIPT_LEDGER_RESTORE_WITHOUT_APPLY",
                    "a RESTORE must chain to the APPLY this ledger durably accepted "
                    "for this intent; a missing APPLY is never fabricated")

    def check(self, transfer):
        self._guard()
        envelope = self._envelope(transfer)
        self.checked.append(envelope["receipt_sha256"])
        self._pairing(envelope)
        return {"ledger_valid": True, "entry_count": len(self.entries)}

    def commit(self, transfer, record_body):
        self._guard()
        envelope = self._envelope(transfer)
        if set(record_body) != set(st.RECORD_FIELDS) | {"record_sha256"}:
            self.fence = "RECEIPT_LEDGER_RECORD_INVALID"
            raise ch.ReceiptChannelError("RECEIPT_LEDGER_RECORD_INVALID",
                                         "the sink record fields are not closed")
        authority = self.authority
        if (record_body["schema"] != ch.RECORD_SCHEMA
                or record_body["owner_pid"] != authority.installer_pid
                or record_body["owner_birth_filetime_hex"]
                != authority.installer_birth_filetime_hex
                or record_body["owner_token_user_sid"] != authority.actor_user_sid
                or ntpath.normcase(record_body["owner_image"])
                != ntpath.normcase(authority.installer_image_path)
                or record_body["primary_service_name"] != authority.primary_service_name
                or record_body["primary_service_sid"] != authority.primary_service_sid
                or record_body["broker_service_name"] != authority.broker_service_name
                or record_body["broker_service_sid"] != authority.broker_service_sid
                or record_body["verification_key_sha256"] != hashlib.sha256(
                    authority.verification_key()).hexdigest()):
            self.fence = "RECEIPT_LEDGER_RECORD_INVALID"
            raise ch.ReceiptChannelError(
                "RECEIPT_LEDGER_RECORD_INVALID",
                "the record does not re-bind the trusted authority pins")
        body = {key: value for key, value in record_body.items() if key != "record_sha256"}
        if record_body["record_sha256"] != ch.canonical_sha256(body):
            self.fence = "RECEIPT_LEDGER_RECORD_INVALID"
            raise ch.ReceiptChannelError("RECEIPT_LEDGER_RECORD_INVALID",
                                         "the record digest does not recompute")
        self._pairing(envelope)
        if self.ambiguous_commit:
            self.fence = "RECEIPT_LEDGER_APPEND_UNKNOWN"
            raise ch.ReceiptChannelError(
                "RECEIPT_LEDGER_APPEND_UNKNOWN",
                "the append outcome is unknown: the entry may or may not have landed; "
                "the ledger is fenced and reconciliation must re-read the object after restart")
        self.committed.append(envelope["receipt_sha256"])
        self.commit_bodies.append(dict(record_body))
        self.entries.append({"phase": envelope["phase"],
                             "receipt_sha256": envelope["receipt_sha256"],
                             "intent_sha256": envelope["intent_sha256"],
                             "source_apply_receipt_sha256": envelope["source_apply_receipt_sha256"],
                             "record_sha256": record_body["record_sha256"]})
        return dict(record_body)


def durable_sink(env, ledger):
    """One fresh daemon sink (restart stand-in) sharing the durable ledger."""
    return ch.BootstrapReceiptSink(authority=env.authority,
                                   identity_api=env.machine.api(DAEMON_PID), ledger=ledger)

SPOOF_PID = 8888


def test_apply_transfer_binds_owner_daemon_plan_and_profile_exactly():
    with Env() as env:
        receipt = env.applied()
        assert type(receipt.signature) is bytes and len(receipt.signature) == 64
        pipe, client, holder = env.run(receipt)
        assert holder.get("stuck") is False
        assert "client_error" not in holder, holder.get("client_error")
        assert "sink_error" not in holder, holder.get("sink_error")
        assert client.pending_state() == "ACCEPTED"
        assert holder["sink_result"]["status"] == "ACCEPTED"
        assert holder["sink_result"]["transfer_state"] == "COMPLETED"
        record = holder["record"]
        assert record["phase"] == "APPLY" and record["receipt_schema"] == rcpts.APPLY_SCHEMA
        assert record["receipt_sha256"] == receipt.receipt_sha256
        assert record["intent_sha256"] == env.intent.sha256
        assert record["primary_plan_sha256"] == env.plan.sha256
        assert record["primary_service_sid"] == SERVICE_SID.casefold()
        assert record["broker_service_sid"] == env.intent.service_sid.casefold()
        assert record["primary_service_name"] == env.plan.service_name
        assert record["broker_service_name"] == env.intent.service_name
        owner, daemon = env.machine.rows[CLIENT_PID], env.machine.rows[DAEMON_PID]
        assert record["owner_pid"] == CLIENT_PID
        assert record["owner_birth_filetime_hex"] == owner["creation_filetime_hex"]
        assert record["owner_image"] == INSTALLER_IMAGE
        assert record["owner_token_user_sid"] == ACTOR_SID.casefold()
        assert record["daemon_pid"] == DAEMON_PID
        assert record["daemon_birth_filetime_hex"] == daemon["creation_filetime_hex"]
        assert record["daemon_image"] == DAEMON_IMAGE
        assert record["verification_key_sha256"] == hashlib.sha256(
            env.signing.public_key).hexdigest()
        assert is_hex64(record["session_binding_sha256"])
        assert ch.canonical_sha256(
            {k: v for k, v in record.items() if k != "record_sha256"}) == record["record_sha256"]
        assert list(env.sink.consumed) == [receipt.receipt_sha256]
        assert env.sink.accepted_apply[env.intent.sha256] == receipt.receipt_sha256
        assert env.sink.pending_unknown == []
        wire = decode(pipe.client_frames[1])
        assert wire["signature"] == receipt.signature.hex()
        assert wire["document"]["receipt_sha256"] == receipt.receipt_sha256
        assert ch.ed25519_verify(
            env.signing.public_key, receipt.signature, ch.transfer_sign_message(
                receipt_sha256=receipt.receipt_sha256, intent_sha256=env.intent.sha256,
                primary_plan_sha256=env.plan.sha256)) is True
        # an accepted channel record never unlocks the document-only daemon gate
        raises(lambda: leaf.verify_bootstrap_companion_receipt(receipt.document()),
               "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN")


def test_restore_transfer_chains_to_the_apply_this_sink_accepted():
    with Env() as env:
        applied = env.applied()
        _pipe, _client, first = env.run(applied)
        assert "record" in first, first.get("client_error")
        restore = env.restored()
        _pipe2, client2, holder = env.run(restore)
        assert "client_error" not in holder, holder.get("client_error")
        record = holder["record"]
        assert record["phase"] == "RESTORE"
        assert record["receipt_schema"] == rcpts.RESTORE_SCHEMA
        assert record["source_apply_receipt_sha256"] == applied.receipt_sha256
        assert sorted(env.sink.consumed) == sorted(
            [applied.receipt_sha256, restore.receipt_sha256])
        assert client2.pending_state() == "ACCEPTED"


def test_restore_without_an_accepted_apply_is_refused_and_records_nothing():
    with Env() as env:
        env.applied()
        restore = env.restored()
        _pipe, client, holder = env.run(restore)
        exc = holder["client_error"]
        assert isinstance(exc, ch.ReceiptChannelError)
        assert exc.code == "RECEIPT_CHANNEL_RESTORE_WITHOUT_APPLY" and exc.safe_retry is False
        assert holder["sink_result"]["transfer_state"] == "UNKNOWN"
        assert client.pending_state() == "RECOVERY_REQUIRED"
        assert env.sink.consumed == {} and env.sink.records == []


def tamper_document(message):
    forged = dict(message["document"])
    forged["created_resource_sha256"] = "0a" * 32
    return reseal({**message, "document": forged})


def tamper_structure(message):
    forged = dict(message["document"])
    forged["created_sid_type"] = 0
    return reseal({**message, "document": forged})


def test_tampered_receipt_document_is_refused_as_tampering():
    with Env() as env:
        receipt = env.applied()
        _pipe, _holder, result = env.scripted(env.client(receipt), tamper=tamper_document)
        assert result["status"] == "REFUSED"
        assert result["code"] == "SCM_BROKER_RECEIPT_TAMPERED"
        assert result["transfer_state"] == "UNKNOWN"
        assert result["safe_retry"] is False
        assert env.sink.consumed == {}
        # A malformed transferred document also fences the original session.
        _pipe, _holder, result = env.scripted(env.client(receipt), tamper=tamper_structure)
        assert result["code"] == "SCM_BROKER_RECEIPT_DOCUMENT_INVALID"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False


def test_signature_from_a_foreign_or_absent_authority_is_refused():
    for kind in ("foreign_key", "zero_signature", "seal_over_other_digests",
                 "truncated_seal"):
        with Env() as env:
            receipt = env.applied()
            other = rcpts.mint_receipt_signing_authority()

            def forged(message, kind=kind, env=env, other=other):
                message = dict(message)
                triple = ch.transfer_sign_message(
                    receipt_sha256=message["receipt_sha256"],
                    intent_sha256=message["intent_sha256"],
                    primary_plan_sha256=message["primary_plan_sha256"])
                if kind == "foreign_key":
                    message["signature"] = other.sign(triple).hex()
                elif kind == "seal_over_other_digests":
                    message["signature"] = env.signing.sign(ch.transfer_sign_message(
                        receipt_sha256="0d" * 32, intent_sha256=message["intent_sha256"],
                        primary_plan_sha256=message["primary_plan_sha256"])).hex()
                elif kind == "truncated_seal":
                    message["signature"] = receipt.signature.hex()[:120] + "0" * 8
                else:
                    message["signature"] = "00" * 64
                return reseal(message)

            _pipe, _holder, result = env.scripted(env.client(receipt), tamper=forged)
            assert result["code"] == "RECEIPT_CHANNEL_SIGNATURE_INVALID", (kind, result["code"])
            assert result["transfer_state"] == "UNKNOWN", (kind, result)
            assert result["safe_retry"] is False, kind
            assert env.sink.consumed == {}


def test_envelope_and_document_must_agree_and_the_digest_must_recompute():
    def wrong_envelope_intent(message):
        message = dict(message)
        message["intent_sha256"] = "0f" * 32
        return reseal(message)

    def broken_request_digest(message):
        message = dict(message)
        message["request_sha256"] = "00" * 32
        return message

    def envelope_only_receipt(message):
        message = dict(message)
        message["receipt_sha256"] = "0c" * 32
        return reseal(message)

    with Env() as env:
        receipt = env.applied()
        _pipe, _holder, result = env.scripted(env.client(receipt), tamper=wrong_envelope_intent)
        assert result["code"] == "RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        _pipe, _holder, result = env.scripted(env.client(receipt), tamper=broken_request_digest)
        assert result["code"] == "RECEIPT_CHANNEL_REQUEST_SHA_MISMATCH"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        _pipe, _holder, result = env.scripted(env.client(receipt), tamper=envelope_only_receipt)
        assert result["code"] == "RECEIPT_CHANNEL_ENVELOPE_BIND_MISMATCH"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        # an unattributable frame cannot even be answered: the session aborts and the
        # owner-side client fences RECOVERY_REQUIRED, never a clean refusal
        raises(lambda: env.scripted(
            env.client(receipt),
            raw_transfer=ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "type": "NOPE"})),
            "RECEIPT_CHANNEL_FRAME_INVALID")
        assert env.sink.consumed == {}


def test_profile_and_install_plan_pins_are_enforced():
    cases = (("broker service SID", {"broker_service_sid": "S-1-5-80-4-4-4-4"},
              "SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH"),
             ("broker binary digest", {"broker_binary_sha256": "cc" * 32},
              "SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH"),
             ("companion descriptor pin", {"broker_service_security_sha256": "dd" * 32},
              "SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH"),
             ("install plan pin", {"expected_plan_sha256": "ee" * 32},
              "RECEIPT_CHANNEL_PLAN_PIN_MISMATCH"),
             ("install intent pin", {"expected_intent_sha256": "ff" * 32},
              "RECEIPT_CHANNEL_PLAN_PIN_MISMATCH"))
    for _label, changes, code in cases:
        with Env(**changes) as env:
            receipt = env.applied()
            _pipe, _holder, result = env.scripted(env.client(receipt))
            assert result["status"] == "REFUSED" and result["code"] == code, (_label, result)
            assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
            assert env.sink.consumed == {}


def test_forged_peer_pid_claim_is_refused():
    with Env() as env:
        receipt = env.applied()
        nonce = ch.new_nonce()
        # the session aborts before the ACK: a caller-supplied PID never gets a reply
        raises(lambda: env.scripted(
            env.client(receipt), client_nonce=nonce,
            hello_frame=hello_with(env, nonce, client_pid=9999)),
            "RECEIPT_CHANNEL_PEER_PID_MISMATCH")
        assert env.sink.consumed == {}
        assert [row["code"] for row in env.sink.aborted_sessions] == [
            "RECEIPT_CHANNEL_PEER_PID_MISMATCH"]
        assert env.sink.aborted_sessions[0]["transfer_state"] == "UNKNOWN"


def test_missing_peer_pid_report_aborts_both_sides_without_a_record():
    with Env() as env:
        receipt = env.applied()
        _pipe, _client, holder = env.run(receipt, server_peer_pid="raise")
        assert holder["sink_error"].code == "RECEIPT_CHANNEL_PEER_PID_UNKNOWN"
        assert env.sink.consumed == {} and env.sink.records == []
    with Env() as env:
        receipt = env.applied()
        _pipe, _client, holder = env.run(receipt, client_peer_pid="raise")
        assert holder["client_error"].code == "RECEIPT_CHANNEL_PEER_PID_UNKNOWN"
        assert env.sink.consumed == {}


def test_client_sends_no_receipt_bytes_to_an_unauthenticated_daemon():
    cases = (
        ("service sid_type is not RESTRICTED",
         lambda env: env.machine.services[env.plan.service_name].update(sid_type=2),
         "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"),
        ("service token carries no restricted SIDs",
         lambda env: env.machine.rows[DAEMON_PID].update(token_restricted_sids=[]),
         "RECEIPT_CHANNEL_DAEMON_NOT_RESTRICTED"),
        ("restricted SIDs omit the pinned primary service SID",
         lambda env: env.machine.rows[DAEMON_PID].update(token_restricted_sids=["S-1-5-21-9-9-9-1001"]),
         "RECEIPT_CHANNEL_DAEMON_NOT_RESTRICTED"),
        ("restricted SIDs omit the write-restricted SID",
         lambda env: env.machine.rows[DAEMON_PID].update(token_restricted_sids=[SERVICE_SID]),
         "RECEIPT_CHANNEL_DAEMON_NOT_RESTRICTED"),
        ("SCM running PID differs from the pipe peer",
         lambda env: env.machine.services[env.plan.service_name].update(running_pid=5150),
         "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"),
        ("live service SID differs from the pinned SID",
         lambda env: env.machine.services[env.plan.service_name].update(sid=env.intent.service_sid),
         "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"),
        ("daemon TokenUser is not LocalSystem",
         lambda env: env.machine.rows[DAEMON_PID].update(token_user_sid=ACTOR_SID.casefold()),
         "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"),
        ("daemon image differs from the pinned primary binary",
         lambda env: env.machine.rows[DAEMON_PID].update(image_path=PREFIX + r"\tools\other.exe"),
         "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"))
    for label, mutate, code in cases:
        with Env() as env:
            receipt = env.applied()
            mutate(env)
            pipe, client, holder = env.run(receipt, open_only=True)
            sink_code = getattr(holder.get("sink_error"), "code", None)
            if sink_code in {"RECEIPT_CHANNEL_SELF_IDENTITY_INVALID",
                             "RECEIPT_CHANNEL_SELF_IDENTITY_UNKNOWN"}:
                # The sink may detect its own changed token/image before it
                # sends an ACK, so the client sees an unknown handshake.
                assert holder["client_error"].code == "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED", label
            else:
                assert holder["client_error"].code == code, (label, holder["client_error"])
            assert holder["client_error"].safe_retry is False, label
            assert len(pipe.client_frames) == 1, label
            assert decode(pipe.client_frames[0])["type"] == "HELLO"
            assert env.sink.consumed == {}
            # no receipt byte left the process, yet the session outcome is unproven:
            # the client fences itself RECOVERY_REQUIRED and never reopens on its own
            assert client.pending_state() == "RECOVERY_REQUIRED", label
            fence = raises(client.open, "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED")
            assert fence.safe_retry is False, label


def test_client_checks_both_required_restricted_sids_independently():
    for restricted in ([], ["S-1-5-21-9-9-9-1001"], [SERVICE_SID], ["S-1-5-33"]):
        with Env() as env:
            receipt = env.applied()
            client = env.client(receipt)
            env.machine.rows[DAEMON_PID]["token_restricted_sids"] = restricted
            ack = {"service_name": env.plan.service_name, "service_sid": env.intent.primary_service_sid,
                   "pid": DAEMON_PID, "process_start_filetime_hex": format(DAEMON_BIRTH, "016x")}
            exc = raises(lambda: client._verify_daemon(ack, DAEMON_PID),
                         "RECEIPT_CHANNEL_DAEMON_NOT_RESTRICTED")
            assert exc.safe_retry is False


def test_sink_requires_primary_sid_in_its_restricted_token_half():
    with Env() as env:
        env.machine.rows[DAEMON_PID]["token_restricted_sids"] = ["S-1-5-21-9-9-9-1001"]
        raises(lambda: ch.BootstrapReceiptSink(authority=env.authority,
                                               identity_api=env.machine.api(DAEMON_PID)),
               "RECEIPT_CHANNEL_SELF_IDENTITY_INVALID")


def test_sink_requires_write_restricted_sid_in_its_token():
    with Env() as env:
        env.machine.rows[DAEMON_PID]["token_restricted_sids"] = [SERVICE_SID]
        raises(lambda: ch.BootstrapReceiptSink(authority=env.authority,
                                               identity_api=env.machine.api(DAEMON_PID)),
               "RECEIPT_CHANNEL_SELF_IDENTITY_INVALID")


def test_sink_rechecks_its_restricted_token_before_recording_receipt():
    for kind in ("restricted", "groups", "birth", "image"):
        with Env() as env:
            receipt = env.applied()

            def drift():
                row = env.machine.rows[DAEMON_PID]
                if kind == "restricted":
                    row["token_restricted_sids"] = []
                elif kind == "groups":
                    row["token_group_sids"] = list(row["token_group_sids"]) + [AUTH_USERS]
                elif kind == "birth":
                    row.update(proc_row(DAEMON_PID, DAEMON_BIRTH + 10_000, DAEMON_IMAGE,
                                        LOCAL_SYSTEM, [LOCAL_SYSTEM, SERVICE_SID],
                                        [SERVICE_SID, "S-1-5-33"], 0, False))
                else:
                    row["image_path"] = PREFIX + r"\tools\other-daemon.exe"

            _pipe, _holder, result = env.scripted(env.client(receipt), hooks=(drift,))
            assert result["status"] == "REFUSED", kind
            assert result["safe_retry"] is False and result["transfer_state"] == "UNKNOWN", kind
            assert env.sink.consumed == {}, kind


def test_actor_identity_that_differs_from_the_pinned_bootstrap_owner_is_refused():
    mutations = (("TokenUser is not the pinned actor",
                  lambda row: row.update(token_user_sid="S-1-5-21-9-9-9-1001"),
                  "RECEIPT_CHANNEL_ACTOR_MISMATCH"),
                 ("TokenElevation measured false",
                  lambda row: row.update(token_elevation=False),
                  "RECEIPT_CHANNEL_ACTOR_NOT_ELEVATED"),
                 ("TokenElevation not measured",
                  lambda row: row.pop("token_elevation"),
                  "RECEIPT_CHANNEL_TOKEN_UNREADABLE"),
                 ("owner runs in the services session",
                  lambda row: row.update(session_id=0),
                  "RECEIPT_CHANNEL_ACTOR_SESSION_INVALID"),
                 ("owner token carries restricted SIDs",
                  lambda row: row.update(token_restricted_sids=["S-1-5-21-1-2-3-512"]),
                  "RECEIPT_CHANNEL_ACTOR_TOKEN_RESTRICTED"),
                 ("owner groups lack enabled Administrators",
                  lambda row: row.update(token_group_sids=[AUTH_USERS], token_enabled_group_sids=[AUTH_USERS]),
                  "RECEIPT_CHANNEL_ACTOR_GROUPS_MISSING"))
    for label, mutate, code in mutations:
        with Env() as env:
            receipt = env.applied()
            mutate(env.machine.rows[CLIENT_PID])
            # the sink never acknowledges an unbound peer, so the session aborts pre-ACK
            raises(lambda: env.scripted(env.client(receipt)), code)
            assert env.sink.consumed == {}
            assert env.sink.aborted_sessions[-1]["code"] == code, label
            assert env.sink.aborted_sessions[-1]["transfer_state"] == "UNKNOWN", label


def test_owner_token_user_does_not_need_to_be_a_token_group():
    """TokenUser and TokenGroups are separate Windows token information classes."""
    with Env() as env:
        receipt = env.applied()
        env.machine.rows[CLIENT_PID]["token_group_sids"] = [ADMINISTRATORS, AUTH_USERS]
        env.machine.rows[CLIENT_PID]["token_enabled_group_sids"] = [ADMINISTRATORS, AUTH_USERS]
        _pipe, _holder, result = env.scripted(env.client(receipt))
        assert result["status"] == "ACCEPTED"


def test_exact_original_local_system_bootstrap_owner_can_transfer_in_session_zero():
    with Env(actor_user_sid=LOCAL_SYSTEM) as env:
        receipt = env.applied()
        row = env.machine.rows[CLIENT_PID]
        row.update(token_user_sid=LOCAL_SYSTEM, token_group_sids=[], token_enabled_group_sids=[],
                   session_id=0, token_elevation=False)
        _pipe, _holder, result = env.scripted(env.client(receipt))
        assert result["status"] == "ACCEPTED"
        assert result["record"]["owner_pid"] == CLIENT_PID
        assert result["record"]["owner_birth_filetime_hex"] == format(OWNER_BIRTH, "016x")
        assert ch.build_pipe_sddl(env.authority) == (
            "D:P(A;;0x001f01ff;;;SY)(A;;0x0012019f;;;" + SERVICE_SID.upper() + ")")


def test_local_system_lookalike_or_restricted_owner_is_refused():
    with Env(actor_user_sid=LOCAL_SYSTEM) as env:
        receipt = env.applied()
        env.machine.rows[SPOOF_PID] = proc_row(
            SPOOF_PID, OWNER_BIRTH - 10_000, INSTALLER_IMAGE, LOCAL_SYSTEM, [], [], 0, False)
        nonce = ch.new_nonce()
        raises(lambda: env.scripted(
            env.client(receipt), client_nonce=nonce, server_peer_pid=SPOOF_PID,
            hello_frame=hello_with(env, nonce, pid=SPOOF_PID)),
            "RECEIPT_CHANNEL_ORIGINAL_OWNER_MISMATCH")
        assert env.sink.consumed == {}
    with Env(actor_user_sid=LOCAL_SYSTEM) as env:
        receipt = env.applied()
        env.machine.rows[CLIENT_PID].update(
            token_user_sid=LOCAL_SYSTEM, token_group_sids=[], token_enabled_group_sids=[],
            token_restricted_sids=[SERVICE_SID], session_id=0, token_elevation=False)
        raises(lambda: env.scripted(env.client(receipt)), "RECEIPT_CHANNEL_ACTOR_TOKEN_RESTRICTED")
        assert env.sink.consumed == {}


def test_actor_administrators_sid_must_be_enabled_and_measured():
    for enabled in ([], None):
        with Env() as env:
            receipt = env.applied()
            row = env.machine.rows[CLIENT_PID]
            if enabled is None:
                row.pop("token_enabled_group_sids")
                expected = "RECEIPT_CHANNEL_TOKEN_UNREADABLE"
            else:
                row["token_enabled_group_sids"] = enabled
                expected = "RECEIPT_CHANNEL_ACTOR_GROUPS_MISSING"
            raises(lambda: env.scripted(env.client(receipt)), expected)
            assert env.sink.consumed == {}


def test_live_peer_that_is_not_the_pinned_actor_is_refused():
    with Env() as env:
        receipt = env.applied()
        env.machine.rows[SPOOF_PID] = proc_row(
            SPOOF_PID, OWNER_BIRTH, INSTALLER_IMAGE, "S-1-5-21-9-9-9-1002",
            ["S-1-5-21-9-9-9-1002", ADMINISTRATORS], [], 1, True)
        nonce = ch.new_nonce()
        raises(lambda: env.scripted(
            env.client(receipt), client_nonce=nonce, server_peer_pid=SPOOF_PID,
            hello_frame=hello_with(env, nonce, pid=SPOOF_PID)),
            "RECEIPT_CHANNEL_ACTOR_MISMATCH")
        assert env.sink.consumed == {}
        assert env.sink.aborted_sessions[-1]["code"] == "RECEIPT_CHANNEL_ACTOR_MISMATCH"


def test_same_image_older_process_is_not_the_original_bootstrap_owner():
    """A signed receipt does not make every earlier same-user process its owner.

    The synthetic peer has the same image, token, elevation and session as
    the original installer and predates the daemon, but is a distinct OS
    process.  The signed transfer is a valid original receipt presented by
    that peer; peer authentication must bind the actual original PID/birth.
    """
    for pid, birth in ((SPOOF_PID, OWNER_BIRTH),
                       (CLIENT_PID, OWNER_BIRTH - 10_000),
                       (SPOOF_PID, OWNER_BIRTH - 10_000)):
        with Env() as env:
            receipt = env.applied()
            env.machine.rows[pid] = proc_row(
                pid, birth, INSTALLER_IMAGE, ACTOR_SID,
                [ACTOR_SID, ADMINISTRATORS, AUTH_USERS], [], 1, True)
            nonce = ch.new_nonce()
            exc = raises(lambda: env.scripted(
                env.client(receipt), client_nonce=nonce, server_peer_pid=pid,
                hello_frame=hello_with(env, nonce, pid=pid)),
                "RECEIPT_CHANNEL_ORIGINAL_OWNER_MISMATCH")
            assert exc.safe_retry is False
            assert env.sink.consumed == {}


def test_installer_image_and_descriptor_pins_are_re_read_and_enforced():
    with Env() as env:
        receipt = env.applied()
        nonce = ch.new_nonce()
        raises(lambda: env.scripted(
            env.client(receipt), client_nonce=nonce,
            hello_frame=hello_with(env, nonce, client_image=PREFIX + r"\tools\lookalike.exe")),
            "RECEIPT_CHANNEL_IMAGE_MISMATCH")
    with Env() as env:
        receipt = env.applied()
        env.machine.rows[CLIENT_PID].update(image_path=PREFIX + r"\tools\lookalike.exe")
        raises(lambda: env.scripted(env.client(receipt)), "RECEIPT_CHANNEL_IMAGE_MISMATCH")
    with Env() as env:
        receipt = env.applied()
        env.machine.files[INSTALLER_IMAGE]["sha256"] = "cc" * 32
        raises(lambda: env.scripted(env.client(receipt)), "RECEIPT_CHANNEL_IMAGE_HASH_MISMATCH")
    with Env() as env:
        receipt = env.applied()
        env.machine.files[INSTALLER_IMAGE]["security_sha256"] = "dd" * 32
        raises(lambda: env.scripted(env.client(receipt)),
               "RECEIPT_CHANNEL_IMAGE_SECURITY_MISMATCH")
    with Env() as env:
        receipt = env.applied()
        env.machine.files[INSTALLER_IMAGE] = None
        raises(lambda: env.scripted(env.client(receipt)),
               "RECEIPT_CHANNEL_IMAGE_QUERY_UNKNOWN")
        assert env.sink.consumed == {}
        assert env.sink.aborted_sessions[-1]["code"] == "RECEIPT_CHANNEL_IMAGE_QUERY_UNKNOWN"


@pytest.mark.parametrize("field", ["sha256", "security_sha256"])
def test_owner_refuses_a_daemon_with_a_drifted_executable_pin(field):
    with Env() as env:
        receipt = env.applied()
        env.machine.files[DAEMON_IMAGE][field] = "00" * 32
        client = env.client(receipt)
        ack = {"service_name": env.plan.service_name,
               "service_sid": env.intent.primary_service_sid,
               "pid": DAEMON_PID,
               "process_start_filetime_hex": format(DAEMON_BIRTH, "016x")}
        with pytest.raises(ch.ReceiptChannelError) as caught:
            client._verify_daemon(ack, DAEMON_PID)
        assert caught.value.code == "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"
        assert caught.value.safe_retry is False


def test_daemon_image_drift_after_handshake_fences_before_the_transfer_frame():
    with Env() as env:
        receipt = env.applied()
        pipe = FakePipe()
        client = env.client(receipt, pipe)
        # This fixture models an already-authenticated HELLO to isolate the
        # second identity measurement immediately before TRANSFER.
        client._transport = pipe.client
        client._server_pid = DAEMON_PID
        client._server_birth_hex = format(DAEMON_BIRTH, "016x")
        client._key = "a" * 64
        client._nonces = (ch.new_nonce(), ch.new_nonce())
        env.machine.files[DAEMON_IMAGE]["sha256"] = "00" * 32
        with pytest.raises(ch.ReceiptChannelError) as caught:
            client.transfer()
        assert caught.value.code == "RECEIPT_CHANNEL_TRANSFER_UNKNOWN"
        assert caught.value.safe_retry is False and client.pending_state() == "UNKNOWN"
        assert pipe.client_frames == []


def test_birth_claims_and_install_order_are_proven_not_claimed():
    with Env() as env:
        receipt = env.applied()
        nonce = ch.new_nonce()
        later = format(DAEMON_BIRTH + 1, "016x")
        raises(lambda: env.scripted(
            env.client(receipt), client_nonce=nonce,
            hello_frame=hello_with(env, nonce, client_creation_filetime_hex=later)),
            "RECEIPT_CHANNEL_BIRTH_MISMATCH")
    with Env() as env:
        receipt = env.applied()
        later = DAEMON_BIRTH + 10_000_000  # born after this daemon process
        row = env.machine.rows[CLIENT_PID]
        row.update(creation_filetime_100ns=later,
                   creation_filetime_hex=format(later, "016x"),
                   creation_epoch_ms=(later - ch.FILETIME_EPOCH_100NS) // 10_000)
        raises(lambda: env.scripted(env.client(receipt)), "RECEIPT_CHANNEL_BIRTH_ORDER_INVALID")
        assert env.sink.consumed == {}
        assert env.sink.aborted_sessions[-1]["code"] == "RECEIPT_CHANNEL_BIRTH_ORDER_INVALID"


def test_owner_that_dies_mid_session_records_nothing_and_stays_unknown():
    with Env() as env:
        receipt = env.applied()
        _pipe, _holder, result = env.scripted(
            env.client(receipt), hooks=(lambda: env.machine.rows.pop(CLIENT_PID),))
        assert result["code"] == "RECEIPT_CHANNEL_PEER_LIVENESS_UNKNOWN"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert env.sink.consumed == {} and env.sink.records == []


def test_ambiguous_native_remeasurement_after_the_ack_stays_unknown():
    with Env() as env:
        receipt = env.applied()

        def blur_birth():
            # the second, pre-commit identity read can no longer prove the birth at
            # full 100ns precision: an unproven native fact is never a clean refusal
            env.machine.rows[CLIENT_PID]["creation_filetime_hex"] = "not-a-filetime"

        _pipe, _holder, result = env.scripted(env.client(receipt), hooks=(blur_birth,))
        assert result["code"] == "RECEIPT_CHANNEL_BIRTH_UNPROVEN"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert env.sink.consumed == {} and env.sink.refusals[-1]["transfer_state"] == "UNKNOWN"


@pytest.mark.parametrize("drift", ["user", "elevation", "session", "groups", "restricted",
                                   "image_hash", "image_acl"])
def test_owner_token_and_image_pins_are_rechecked_before_commit(drift):
    with Env() as env:
        receipt = env.applied()

        def change_owner():
            row = env.machine.rows[CLIENT_PID]
            if drift == "user":
                row["token_user_sid"] = "S-1-5-21-9-9-9-1001"
            elif drift == "elevation":
                row["token_elevation"] = False
            elif drift == "session":
                row["session_id"] = 0
            elif drift == "groups":
                row["token_group_sids"] = list(row["token_group_sids"]) + ["S-1-5-32-546"]
            elif drift == "restricted":
                row["token_restricted_sids"] = [SERVICE_SID]
            elif drift == "image_hash":
                env.machine.files[INSTALLER_IMAGE]["sha256"] = "cc" * 32
            else:
                env.machine.files[INSTALLER_IMAGE]["security_sha256"] = "dd" * 32

        _pipe, _holder, result = env.scripted(env.client(receipt), hooks=(change_owner,))
        assert result["status"] == "REFUSED"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert env.sink.consumed == {} and env.sink.records == []


def test_unclassified_fault_inside_the_sink_never_becomes_a_clean_refusal():
    class _FaultySink(ch.BootstrapReceiptSink):
        def _check_pins(self, transfer):
            raise RuntimeError("SOFTWARE_ONLY injected internal sink fault")

    with Env() as env:
        receipt = env.applied()
        faulty = _FaultySink(authority=env.authority, identity_api=env.machine.api(DAEMON_PID))
        env.sink = faulty
        _pipe, _holder, result = env.scripted(env.client(receipt))
        assert result["status"] == "REFUSED"
        assert result["code"] == "RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert faulty.consumed == {} and faulty.records == []
        assert faulty.aborted_sessions[-1]["code"] == "RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN"
        # the owner side cannot treat a silent sink fault as retryable either
        _pipe2, client2, holder2 = env.run(receipt)
        assert holder2["client_error"].code == "RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN"
        assert holder2["sink_result"]["transfer_state"] == "UNKNOWN"
        assert client2.pending_state() == "RECOVERY_REQUIRED"
        fence = raises(client2.open, "RECEIPT_CHANNEL_SINK_FAULT_UNKNOWN")
        assert fence.safe_retry is False


def test_connection_loss_after_the_commit_keeps_both_sides_unknown_without_retry():
    with Env() as env:
        receipt = env.applied()
        # the ACK goes through; the pipe breaks exactly when the daemon answers the
        # committed TRANSFER, which is the only moment the outcome is genuinely unknown
        _pipe, client, holder = env.run(receipt, server_write_budget=1)
        assert holder["client_error"].code == "RECEIPT_CHANNEL_TRANSFER_UNKNOWN"
        assert holder["client_error"].safe_retry is False
        assert holder["sink_error"].code == "RECEIPT_CHANNEL_RESULT_DELIVERY_UNKNOWN"
        assert client.pending_state() == "UNKNOWN"
        assert list(env.sink.consumed) == [receipt.receipt_sha256]
        assert [row["receipt_sha256"] for row in env.sink.pending_unknown] == [
            receipt.receipt_sha256]
        refused = raises(client.open, "RECEIPT_CHANNEL_TRANSFER_UNKNOWN")
        assert refused.safe_retry is False
        # A new honest client refuses before opening another pipe. Independently,
        # a scripted sender that bypasses that owner-side guard is refused by
        # the still-running sink's replay ledger.
        client2 = env.client(receipt)
        assert raises(client2.open, "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT").safe_retry is False
        _pipe2, _holder2, result2 = env.scripted(env.client(receipt))
        assert result2["code"] == "RECEIPT_CHANNEL_RECEIPT_REPLAY"
        assert result2["transfer_state"] == "UNKNOWN"
        assert client2.pending_state() == "RECOVERY_REQUIRED"
        assert raises(client2.open, "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT").safe_retry is False
        assert list(env.sink.consumed) == [receipt.receipt_sha256]


@pytest.mark.parametrize("fault", ["missing_fields", "wrong_schema", "unknown_as_success",
                                   "retryable_success", "missing_record", "wrong_receipt",
                                   "record_digest", "wrong_request"])
def test_bad_result_after_commit_fences_client_without_replay(fault):
    with Env() as env:
        receipt = env.applied()
        pipe = FakePipe()
        original_request = pipe.client.request

        def corrupt_result(frame):
            response = original_request(frame)
            if decode(frame)["type"] != "TRANSFER":
                return response
            result = decode(response)
            if fault == "missing_fields":
                result = {"schema": ch.CHANNEL_SCHEMA, "type": "RESULT"}
            elif fault == "wrong_schema":
                result["schema"] = "other"
            elif fault == "unknown_as_success":
                result["transfer_state"] = "UNKNOWN"
            elif fault == "retryable_success":
                result["safe_retry"] = True
            elif fault == "missing_record":
                result["record"] = None
            elif fault == "wrong_request":
                result["request_id"] = ch.new_nonce()
            else:
                result["record"] = dict(result["record"])
                result["record"]["receipt_sha256"] = "00" * 32
                if fault == "wrong_receipt":
                    body = {key: value for key, value in result["record"].items()
                            if key != "record_sha256"}
                    result["record"]["record_sha256"] = ch.canonical_sha256(body)
            return ch.encode_frame(result)

        pipe.client.request = corrupt_result
        client = env.client(receipt, pipe)
        holder = {}

        def serve():
            try:
                holder["result"] = env.sink.serve_session(pipe.server)
            except BaseException as exc:
                holder["error"] = exc
            finally:
                pipe.server_finished = True

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client.open()
        with pytest.raises(ch.ReceiptChannelError) as refused:
            client.transfer()
        thread.join(30)
        assert not thread.is_alive()
        assert refused.value.safe_retry is False
        assert client.pending_state() in {"UNKNOWN", "RECOVERY_REQUIRED"}
        assert list(env.sink.consumed) == [receipt.receipt_sha256]
        assert len(pipe.client_frames) == 2
        with pytest.raises(ch.ReceiptChannelError):
            client.transfer()
        with pytest.raises(ch.ReceiptChannelError):
            client.open()
        assert len(pipe.client_frames) == 2


def test_transport_factory_failure_fences_client_without_retry():
    with Env() as env:
        receipt = env.applied()
        client = env.client(receipt)
        calls = []

        def unavailable():
            calls.append("open")
            raise OSError("pipe open outcome unknown")

        client._transport_factory = unavailable
        with pytest.raises(ch.ReceiptChannelError) as refused:
            client.open()
        assert refused.value.safe_retry is False
        assert client.pending_state() == "RECOVERY_REQUIRED"
        with pytest.raises(ch.ReceiptChannelError):
            client.open()
        assert calls == ["open"]


def test_fresh_client_cannot_retry_receipt_after_unknown_pipe_open():
    with Env() as env:
        receipt = env.applied()
        first = env.client(receipt)
        second = env.client(receipt)
        calls = []

        def unavailable():
            calls.append("open")
            raise OSError("pipe open outcome unknown")

        first._transport_factory = unavailable
        second._transport_factory = unavailable
        raises(first.open, "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED")
        refused = raises(second.open, "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT")
        assert refused.safe_retry is False
        assert calls == ["open"]


def test_concurrent_fresh_clients_claim_one_original_receipt_once():
    with Env() as env:
        receipt = env.applied()
        clients = [env.client(receipt), env.client(receipt)]
        start = threading.Barrier(3)
        attempts, results = [], []

        def unavailable():
            attempts.append("open")
            raise OSError("pipe open outcome unknown")

        def run(client):
            client._transport_factory = unavailable
            start.wait(timeout=5)
            try:
                client.open()
            except ch.ReceiptChannelError as exc:
                results.append((exc.code, exc.safe_retry))

        threads = [threading.Thread(target=run, args=(client,)) for client in clients]
        for thread in threads:
            thread.start()
        start.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
        assert attempts == ["open"]
        assert set(results) == {("RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED", False),
                                ("RECEIPT_CHANNEL_RECEIPT_ONE_SHOT", False)}


def test_transport_hello_failure_is_unknown_and_cannot_reopen():
    with Env() as env:
        receipt = env.applied()
        pipe = FakePipe()
        client = env.client(receipt, pipe)
        calls = []

        def broken_request(_frame):
            calls.append("hello")
            raise OSError("pipe hello outcome unknown")

        pipe.client.request = broken_request
        with pytest.raises(ch.ReceiptChannelError) as refused:
            client.open()
        assert refused.value.safe_retry is False
        assert client.pending_state() == "RECOVERY_REQUIRED"
        with pytest.raises(ch.ReceiptChannelError):
            client.open()
        assert calls == ["hello"]


def test_close_unknown_after_commit_fences_and_never_recloses():
    with Env() as env:
        receipt = env.applied()
        pipe, client, holder = env.run(receipt)
        assert "record" in holder
        calls = []

        def failed_close():
            calls.append("close")
            raise OSError("pipe close outcome unknown")

        pipe.client.close = failed_close
        with pytest.raises(ch.ReceiptChannelError) as refused:
            client.close()
        assert refused.value.safe_retry is False
        assert client.pending_state() == "RECOVERY_REQUIRED"
        with pytest.raises(ch.ReceiptChannelError):
            client.close()
        with pytest.raises(ch.ReceiptChannelError):
            client.open()
        assert calls == ["close"]


def test_captured_wire_bytes_never_replay_onto_a_new_session():
    with Env() as env:
        receipt = env.applied()
        pipe, _client, holder = env.run(receipt)
        assert "client_error" not in holder, holder.get("client_error")
        captured = pipe.client_frames[1]
        _pipe2, _holder2, result = env.scripted(env.client(receipt), raw_transfer=captured)
        assert result["code"] == "RECEIPT_CHANNEL_SESSION_BINDING_MISMATCH"
        assert result["transfer_state"] == "UNKNOWN"
        assert list(env.sink.consumed) == [receipt.receipt_sha256]


def test_second_presentation_of_an_accepted_receipt_is_a_refused_replay():
    with Env() as env:
        receipt = env.applied()
        _pipe, client, holder = env.run(receipt)
        assert "record" in holder, holder.get("client_error")
        raises(lambda: client.transfer(), "RECEIPT_CHANNEL_ONE_SHOT")
        assert raises(env.client(receipt).open, "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT").safe_retry is False
        _pipe2, _holder2, result2 = env.scripted(env.client(receipt))
        assert result2["code"] == "RECEIPT_CHANNEL_RECEIPT_REPLAY"
        assert result2["safe_retry"] is False
        assert result2["transfer_state"] == "UNKNOWN"
        assert list(env.sink.consumed) == [receipt.receipt_sha256]


def test_copied_receipt_is_not_the_original_owner_object():
    import copy

    with Env() as env:
        receipt = env.applied()
        copied = copy.copy(receipt)
        assert copied is not receipt and copied._installer is env.installer
        raises(lambda: env.client(copied), "RECEIPT_CHANNEL_FOREIGN_RECEIPT")


def test_unsigned_and_foreign_receipts_never_enter_the_channel():
    with Env(provision=False) as env:
        receipt = env.applied()
        assert receipt.signature is None
        raises(lambda: env.client(receipt, FakePipe()), "RECEIPT_CHANNEL_AUTHORITY_MISSING")
    with Env() as env:
        receipt = env.applied()
        with Env() as other:
            other.applied()
            raises(lambda: ch.BootstrapReceiptTransferClient(
                installer=other.installer, receipt=receipt, signing=other.signing,
                transport_factory=lambda: FakePipe().client,
                identity_api=other.machine.api(CLIENT_PID),
                expected_primary_binary_path=DAEMON_IMAGE), "RECEIPT_CHANNEL_FOREIGN_RECEIPT")
        document = receipt.document()
        raises(lambda: leaf.verify_bootstrap_companion_receipt(document),
               "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN")
        raises(lambda: rcpts.external_receipt_authority(document),
               "COMPANION_RECEIPT_EXTERNAL_UNPROVEN")
        raises(lambda: ch.BootstrapReceiptSink(authority=None,
                                               identity_api=env.machine.api(DAEMON_PID)),
               "RECEIPT_CHANNEL_AUTHORITY_MISSING")
        assert leaf.bootstrap_receipt_linkage_status()["host_change_receipt_linkage"] == (
            "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES")


def test_transfer_uses_only_the_original_owners_mint_time_signature():
    with Env() as env:
        receipt = env.applied()
        unrelated_signer = rcpts.mint_receipt_signing_authority()
        with pytest.raises(ch.ReceiptChannelError) as refused:
            ch.BootstrapReceiptTransferClient(
                installer=env.installer, receipt=receipt, signing=unrelated_signer,
                transport_factory=lambda: FakePipe().client,
                identity_api=env.machine.api(CLIENT_PID),
                expected_primary_binary_path=DAEMON_IMAGE)
        assert refused.value.safe_retry is False
        receipt._signature = b"\x00" * 64
        with pytest.raises(ch.ReceiptChannelError) as tampered:
            env.client(receipt, FakePipe()).build_transfer()
        assert tampered.value.safe_retry is False


def test_wire_codec_is_closed_strict_and_size_bounded():
    raises(lambda: decode(bytes(4) + b"{}"), "RECEIPT_CHANNEL_FRAME_TRUNCATED")
    raises(lambda: decode(raw(b'{"a":1,"a":2}')), "RECEIPT_CHANNEL_FRAME_INVALID")
    raises(lambda: decode(raw(b'{"x":NaN}')), "RECEIPT_CHANNEL_FRAME_INVALID")
    raises(lambda: decode(raw(b'{"x":1.5e400}')), "RECEIPT_CHANNEL_FRAME_INVALID")
    raises(lambda: decode(raw(b'{"x":1,"x":2}')), "RECEIPT_CHANNEL_FRAME_INVALID")
    raises(lambda: decode(ch.encode_frame({"schema": "other/1", "type": "HELLO"})),
           "RECEIPT_CHANNEL_FRAME_INVALID")
    raises(lambda: ch.encode_frame({"schema": ch.CHANNEL_SCHEMA, "blob": "z" * 300_000}),
           "RECEIPT_CHANNEL_FRAME_TOO_LARGE")
    with Env() as env:
        receipt = env.applied()
        nonce = ch.new_nonce()
        honest = decode(env.hello(nonce))
        skewed = {**honest, "client_creation_epoch_ms": honest["client_creation_epoch_ms"] + 1}
        raises(lambda: env.scripted(env.client(receipt), client_nonce=nonce,
                                    hello_frame=ch.encode_frame(skewed)),
               "RECEIPT_CHANNEL_FRAME_INVALID")


def test_receipt_pipe_dacl_and_channel_authority_are_pinned_exactly():
    with Env() as env:
        sddl = ch.build_pipe_sddl(env.authority)
        assert sddl == ("D:P(A;;0x001f01ff;;;SY)(A;;0x0012019f;;;" + ACTOR_SID + ")(A;;0x0012019f;;;"
                        + SERVICE_SID.upper() + ")")
        ch.verify_pipe_dacl(sddl, env.authority)
        broken = (sddl.replace("(A;;0x0012019f;;;" + ACTOR_SID + ")", ""),
                  sddl + "(A;;GA;;;IU)",
                  sddl.replace("(A;;0x0012019f;;;" + ACTOR_SID + ")",
                               "(A;;0x001f01ff;;;" + ACTOR_SID + ")"))
        for candidate in broken:
            raises(lambda candidate=candidate: ch.verify_pipe_dacl(candidate, env.authority),
                   "RECEIPT_CHANNEL_DACL_INVALID")
        raises(lambda: ch.BootstrapReceiptSink(authority=env.authority,
                                               identity_api=env.machine.api(DAEMON_PID),
                                               pipe_sddl=sddl + "(A;;GA;;;AU)"),
               "RECEIPT_CHANNEL_DACL_INVALID")
        for field, value in (("actor_user_sid", "not-a-sid"),
                             ("primary_service_sid", env.intent.service_sid),
                             ("pipe_name", r"\\.\pipe2\fixture"),
                             ("verification_key_hex", "zz" * 32)):
            raises(lambda field=field, value=value: dataclasses.replace(
                env.authority, **{field: value}), "RECEIPT_CHANNEL_AUTHORITY_INVALID")


def test_sink_uses_only_read_queries_and_delegates_no_privileged_operation():
    with Env() as env:
        receipt = env.applied()
        _pipe, _client, holder = env.run(receipt)
        assert "record" in holder, holder.get("client_error")
        assert set(env.machine.calls) <= READ_ONLY_IDENTITY_CALLS
        for forbidden in ("apply", "restore", "start", "stop", "delete", "change", "mint",
                          "grant", "record_effect"):
            assert not hasattr(env.sink, forbidden), forbidden
        assert not any(name.endswith("_service") for name in dir(env.sink))


def test_signature_primitives_are_the_pinned_cryptography_implementation():
    from cryptography.hazmat.primitives.asymmetric import ed25519 as hazmat_ed25519
    assert ch.Ed25519PrivateKey is hazmat_ed25519.Ed25519PrivateKey
    authority = rcpts.mint_receipt_signing_authority()
    assert isinstance(authority.private_key, hazmat_ed25519.Ed25519PrivateKey)
    assert type(authority.public_key) is bytes and len(authority.public_key) == 32
    assert {field.name for field in dataclasses.fields(authority)} == {
        "private_key", "public_key", "public_key_sha256"}
    assert authority.__dataclass_params__.frozen
    message = ch.transfer_sign_message(receipt_sha256="11" * 64, intent_sha256="22" * 64,
                                       primary_plan_sha256="33" * 64)
    signature = authority.sign(message)
    other = rcpts.mint_receipt_signing_authority()
    assert ch.ed25519_verify(authority.public_key, signature, message) is True
    assert ch.ed25519_verify(authority.public_key, signature, message + b" ") is False
    assert ch.ed25519_verify(other.public_key, signature, message) is False
    assert ch.ed25519_verify(authority.public_key + b"\x00", signature, message) is False
    assert ch.ed25519_verify(authority.public_key, signature[:63], message) is False
    assert ch.ed25519_verify(b"not-a-public-key", signature, message) is False
    assert ch.ed25519_verify(authority.public_key, b"\x00" * 64, message) is False
    assert ch.ed25519_verify(None, signature, message) is False


def test_production_mode_refuses_a_sink_without_a_durable_ledger():
    with Env() as env:
        raises(lambda: ch.BootstrapReceiptSink(
            authority=env.authority, identity_api=env.machine.api(DAEMON_PID),
            require_durable_ledger=True), "RECEIPT_CHANNEL_DURABLE_LEDGER_REQUIRED")
        raises(lambda: ch.BootstrapReceiptSink(
            authority=env.authority, identity_api=env.machine.api(DAEMON_PID),
            ledger=object(), require_durable_ledger=True), "RECEIPT_CHANNEL_DURABLE_LEDGER_INVALID")
        # An in-memory sink stays constructible only as an explicit non-production
        # choice; production mode never silently falls back to it.
        assert durable_sink(env, DurableLedger(env.authority))._ledger is not None


def test_durable_ledger_check_and_commit_bind_the_record_end_to_end():
    with Env() as env:
        ledger = DurableLedger(env.authority)
        env.sink = durable_sink(env, ledger)
        receipt = env.applied()
        _pipe, _client, holder = env.run(receipt)
        assert "record" in holder, holder.get("client_error") or holder.get("sink_error")
        assert ledger.checked == [receipt.receipt_sha256]
        assert ledger.committed == [receipt.receipt_sha256]
        body = ledger.commit_bodies[0]
        assert body["owner_pid"] == CLIENT_PID and body["daemon_pid"] == DAEMON_PID
        assert body["owner_image"] == INSTALLER_IMAGE and body["daemon_image"] == DAEMON_IMAGE
        assert body["owner_birth_filetime_hex"] == format(OWNER_BIRTH, "016x")
        assert body["intent_sha256"] == env.intent.sha256
        assert body["primary_plan_sha256"] == env.plan.sha256
        assert body["verification_key_sha256"] == hashlib.sha256(
            env.signing.public_key).hexdigest()
        assert holder["record"] == body
        assert ledger.entries[0]["phase"] == "APPLY"
        assert ledger.entries[0]["record_sha256"] == body["record_sha256"]


def test_durable_pairing_survives_a_sink_restart_and_replay_stays_refused():
    with Env() as env:
        ledger = DurableLedger(env.authority)
        env.sink = durable_sink(env, ledger)
        applied = env.applied()
        _pipe, _client, first = env.run(applied)
        assert "record" in first, first.get("client_error") or first.get("sink_error")
        assert [entry["phase"] for entry in ledger.entries] == ["APPLY"]
        # A restarted daemon sink has an empty in-memory view; the durable ledger
        # alone proves the APPLY, so the RESTORE chains and is accepted.
        restart = durable_sink(env, ledger)
        assert restart.accepted_apply == {} and restart.consumed == {}
        restored = env.restored()
        _pipe2, client2, second = env.run(restored, sink=restart)
        assert "record" in second, second.get("client_error") or second.get("sink_error")
        assert second["record"]["phase"] == "RESTORE"
        assert second["record"]["source_apply_receipt_sha256"] == applied.receipt_sha256
        assert client2.pending_state() == "ACCEPTED"
        assert [entry["phase"] for entry in ledger.entries] == ["APPLY", "RESTORE"]
        # A third sink instance over the same durable ledger refuses the replayed
        # APPLY with the ledger's own code; nothing new lands.
        third = durable_sink(env, ledger)
        _pipe3, _holder3, result = env.scripted(env.client(applied), sink=third)
        assert result["status"] == "REFUSED"
        assert result["code"] == "RECEIPT_LEDGER_RECEIPT_REPLAY"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert [entry["phase"] for entry in ledger.entries] == ["APPLY", "RESTORE"]


def test_restore_without_a_durable_apply_is_refused_and_nothing_lands():
    with Env() as env:
        ledger = DurableLedger(env.authority)
        env.applied()
        restore = env.restored()
        _pipe, _client, result = env.scripted(env.client(restore),
                                              sink=durable_sink(env, ledger))
        assert result["status"] == "REFUSED"
        assert result["code"] == "RECEIPT_LEDGER_RESTORE_WITHOUT_APPLY"
        assert result["transfer_state"] == "UNKNOWN" and result["safe_retry"] is False
        assert ledger.entries == [] and ledger.committed == []
        assert env.sink.records == []


def test_ambiguous_durable_commit_keeps_both_sides_unknown_without_retry():
    with Env() as env:
        ledger = DurableLedger(env.authority, ambiguous_commit=True)
        env.sink = durable_sink(env, ledger)
        receipt = env.applied()
        _pipe, client, holder = env.run(receipt)
        error = holder.get("client_error")
        assert isinstance(error, ch.ReceiptChannelError)
        assert error.code == "RECEIPT_CHANNEL_TRANSFER_UNKNOWN" and error.safe_retry is False
        assert client.pending_state() == "UNKNOWN"
        sink_error = holder.get("sink_error")
        assert isinstance(sink_error, ch.ReceiptChannelError)
        assert sink_error.code == "RECEIPT_CHANNEL_RECORD_UNKNOWN"
        assert (env.sink.pending_unknown
                and env.sink.pending_unknown[0]["receipt_sha256"] == receipt.receipt_sha256)
        assert env.sink.records == [] and ledger.committed == []
        assert ledger.checked == [receipt.receipt_sha256]
        assert ledger.fence == "RECEIPT_LEDGER_APPEND_UNKNOWN"
        # The ledger is fenced forever and the client refuses any further session.
        raises(lambda: ledger.check({}), "RECEIPT_LEDGER_RECOVERY_REQUIRED")
        raises(lambda: client.open(), "RECEIPT_CHANNEL_TRANSFER_UNKNOWN")
TESTS = [
    test_apply_transfer_binds_owner_daemon_plan_and_profile_exactly,
    test_restore_transfer_chains_to_the_apply_this_sink_accepted,
    test_restore_without_an_accepted_apply_is_refused_and_records_nothing,
    test_tampered_receipt_document_is_refused_as_tampering,
    test_signature_from_a_foreign_or_absent_authority_is_refused,
    test_envelope_and_document_must_agree_and_the_digest_must_recompute,
    test_profile_and_install_plan_pins_are_enforced,
    test_forged_peer_pid_claim_is_refused,
    test_missing_peer_pid_report_aborts_both_sides_without_a_record,
    test_client_sends_no_receipt_bytes_to_an_unauthenticated_daemon,
    test_actor_identity_that_differs_from_the_pinned_bootstrap_owner_is_refused,
    test_live_peer_that_is_not_the_pinned_actor_is_refused,
    test_installer_image_and_descriptor_pins_are_re_read_and_enforced,
    test_birth_claims_and_install_order_are_proven_not_claimed,
    test_owner_that_dies_mid_session_records_nothing_and_stays_unknown,
    test_ambiguous_native_remeasurement_after_the_ack_stays_unknown,
    test_unclassified_fault_inside_the_sink_never_becomes_a_clean_refusal,
    test_connection_loss_after_the_commit_keeps_both_sides_unknown_without_retry,
    test_captured_wire_bytes_never_replay_onto_a_new_session,
    test_second_presentation_of_an_accepted_receipt_is_a_refused_replay,
    test_unsigned_and_foreign_receipts_never_enter_the_channel,
    test_wire_codec_is_closed_strict_and_size_bounded,
    test_receipt_pipe_dacl_and_channel_authority_are_pinned_exactly,
    test_sink_uses_only_read_queries_and_delegates_no_privileged_operation,
    test_signature_primitives_are_the_pinned_cryptography_implementation,
    test_production_mode_refuses_a_sink_without_a_durable_ledger,
    test_durable_ledger_check_and_commit_bind_the_record_end_to_end,
    test_durable_pairing_survives_a_sink_restart_and_replay_stays_refused,
    test_restore_without_a_durable_apply_is_refused_and_nothing_lands,
    test_ambiguous_durable_commit_keeps_both_sides_unknown_without_retry,
]

if __name__ == "__main__":
    failures = 0
    for case in TESTS:
        try:
            case()
            print("PASS", case.__name__)
        except Exception as exc:  # noqa: BLE001 - offline driver
            failures += 1
            print("FAIL", case.__name__, repr(exc))
    raise SystemExit(1 if failures else 0)
