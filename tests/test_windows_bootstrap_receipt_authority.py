"""Offline contracts for the receipt-authority wiring module (SOFTWARE_ONLY).

Every object here is the real production object: genuine minted+signed
CompanionReceipt instances from the original CompanionServiceInstaller owner, a
real TrustedChannelAuthority, ReceiptStorePlan, CompanionReceiptLedger and
BootstrapReceiptSink built from the publication document, and the real
BootstrapReceiptTransferClient driven by the authority session. Only the native
seams are faked (the store test's ACL/share-modelled FakeNativeIO, the channel
test's framed pipe and identity table), so every PASS is mechanism evidence and
nothing here is native Windows acceptance (Windows lanes: NOT_RUN).

Runnable without pytest:
    python -B -W error -m tests.test_windows_bootstrap_receipt_authority
"""
from __future__ import annotations

import contextlib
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
from comsol_mcp import _windows_bootstrap_receipt_authority as au
from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from comsol_mcp import _windows_bootstrap_receipt_store as st
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_bootstrap_companion_receipts import fresh_companion_retention
from tests.test_windows_bootstrap_receipt_channel import (
    ACTOR_SID, ADMINISTRATORS, AUTH_USERS, CLIENT_PID, DAEMON_BIRTH, DAEMON_PID,
    DAEMON_IMAGE, INSTALLER_IMAGE, INSTALLER_SD, INSTALLER_SHA, LOCAL_SYSTEM,
    OWNER_BIRTH, PIPE_NAME, FakePipe, Machine, proc_row)
from tests.test_windows_bootstrap_receipt_store import (
    ACTOR_TOKEN, DAEMON_TOKEN, FakeNativeIO, STORE_NAME, STORE_PARENT,
    WITNESS_NAME, WITNESS_PARENT)
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID
from tests.test_windows_host_bootstrap_companion import environment, owner_of

OTHER_SERVICE_SID = "S-1-5-80-4-4-4-4"


def raises_authority(action, code):
    try:
        action()
    except (ExecutionContractError, b.BootstrapError) as exc:
        assert getattr(exc, "code", None) == code, (exc.code, code, str(exc))
        return exc
    raise AssertionError("expected a fail-closed refusal " + code)


class Stack:
    """One full install session wired through the new module only.

    The owner provisions its signing authority before prepare/apply, applies the
    companion, provisions the durable store as the measured actor, publishes the
    CORE-pin-able document, and the daemon side is constructed ONLY from that
    document plus its pinned CORE digest and its trusted broker identity.
    """

    def __init__(self):
        self._retention = fresh_companion_retention()
        self._retention.__enter__()
        self.plan, self.backend = environment()
        self.installer, self.intent = owner_of(self.plan, self.backend)
        self.key_publication = au.provision_companion_receipt_authority(self.installer)
        self.installer.prepare()
        self.machine = Machine()
        self.machine.rows[CLIENT_PID] = proc_row(
            CLIENT_PID, OWNER_BIRTH, INSTALLER_IMAGE, ACTOR_SID,
            [ACTOR_SID, ADMINISTRATORS, AUTH_USERS], [], 1, True)
        self.machine.rows[DAEMON_PID] = proc_row(
            DAEMON_PID, DAEMON_BIRTH, DAEMON_IMAGE, LOCAL_SYSTEM,
            [LOCAL_SYSTEM, SERVICE_SID], [SERVICE_SID, "S-1-5-33"], 0, False)
        self.machine.services[self.plan.service_name] = {"sid": SERVICE_SID, "sid_type": 3,
                                                         "running_pid": DAEMON_PID}
        self.machine.files[INSTALLER_IMAGE] = {"sha256": INSTALLER_SHA,
                                               "security_sha256": INSTALLER_SD}
        self.machine.files[DAEMON_IMAGE] = {"sha256": self.intent.binary_sha256,
                                            "security_sha256": self.intent.binary_security_sha256}
        self.owner_api = self.machine.api(CLIENT_PID)
        self.daemon_api = self.machine.api(DAEMON_PID)
        self.installer.apply()
        self.native = FakeNativeIO(ACTOR_TOKEN)
        parent_sddl = st.store_parent_sddl(daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID)
        self.native.seed_directory(PREFIX, parent_sddl, ACTOR_SID.casefold())
        self.native.seed_directory(STORE_PARENT, parent_sddl, ACTOR_SID.casefold())
        self.completion = au.provision_companion_receipt_store(
            native=self.native, identity_api=self.owner_api, installer=self.installer,
            store_parent_path=STORE_PARENT, store_file_name=STORE_NAME,
            witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME)
        self.document = au.build_receipt_channel_publication(
            installer=self.installer, identity_api=self.owner_api,
            store_completion=self.completion, pipe_name=PIPE_NAME)
        self.expected_core = au.receipt_channel_core_sha256(self.document)
        self.native.token = DAEMON_TOKEN
        self.stack = au.build_daemon_receipt_stack(
            receipt_channel_document=self.document,
            expected_receipt_core_sha256=self.expected_core,
            trusted_broker_identity=self.trusted_identity(),
            identity_api=self.daemon_api, store_native=self.native)
        self.current_pipe = None
        self.session = au.CompanionReceiptAuthoritySession(
            installer=self.installer, identity_api=self.owner_api,
            transport_factory=lambda: self.current_pipe.client)

    def trusted_identity(self, **changes):
        row = {"primary_service_name": self.plan.service_name,
               "primary_service_sid": SERVICE_SID,
               "broker_service_name": self.intent.service_name,
               "broker_service_sid": self.intent.service_sid,
               "broker_binary_path": self.intent.binary_path,
               "broker_binary_sha256": self.intent.binary_sha256,
               "broker_service_security_sha256": self.intent.service_security_sha256}
        row.update(changes)
        return row

    def drive(self, action):
        """Run one authority transfer against the live daemon stack on a real session."""
        pipe = FakePipe()
        self.current_pipe = pipe
        holder = {}
        holder["exc"] = None
        holder["error"] = None
        holder["result"] = None

        def serve():
            try:
                holder["result"] = self.stack.serve_next(pipe.server)
            except BaseException as exc:  # noqa: BLE001 - surfaced to assertions
                holder["error"] = exc
            finally:
                pipe.server_finished = True

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            holder["out"] = action()
        except BaseException as exc:  # noqa: BLE001 - surfaced to assertions
            holder["exc"] = exc
        finally:
            # A fenced client never touches the pipe; close it so the daemon
            # session ends deterministically instead of timing out. FakePipe
            # close is idempotent, so sessions that already closed are fine.
            pipe.close()
        thread.join(30)
        holder["stuck"] = thread.is_alive()
        return holder

    def close(self):
        self._retention.__exit__(None, None, None)


@contextlib.contextmanager
def stack():
    fixture = Stack()
    try:
        yield fixture
    finally:
        fixture.close()


def fresh_process(receipt):
    """Model a FRESH owner process holding the same original receipt objects.

    Same store-test convention: the ONLY fence that is genuinely per owner
    process is the one-shot transfer reservation (and the module-level session
    registration); body, signature and installer binding are untouched. This
    lets the durable ledger's own refusal be observed across owner processes.
    """
    receipt._transfer_claimed = False
    receipt._installer._receipt_transfer_session = None
    return receipt


# ---------------------------------------------------------------------------
# Owner-side provisioning order and forgery fences
# ---------------------------------------------------------------------------


def test_signing_authority_binds_the_real_owner_before_any_effect():
    with fresh_companion_retention():
        plan, backend = environment()
        installer, _intent = owner_of(plan, backend)
        publication = au.provision_companion_receipt_authority(installer)
        assert publication["verification_key_hex"] == installer._receipt_signing.public_key.hex()
        assert publication["verification_key_sha256"] == installer._receipt_signing.public_key_sha256
        # One-shot: the private half was minted once and never replaced.
        first = installer._receipt_signing
        raises_authority(lambda: au.provision_companion_receipt_authority(installer),
                         "COMPANION_RECEIPT_AUTHORITY")
        assert installer._receipt_signing is first
        installer.prepare()
        installer.apply()
        # After the effect, late provisioning can never seal a retroactive key.
        second_plan, second_backend = environment()
        late, _late_intent = owner_of(second_plan, second_backend)
        late.prepare()
        late.apply()
        raises_authority(lambda: au.provision_companion_receipt_authority(late),
                         "COMPANION_RECEIPT_AUTHORITY")
        raises_authority(lambda: au.build_receipt_channel_publication(
            installer=late, identity_api=Machine().api(CLIENT_PID),
            store_completion={}, pipe_name=PIPE_NAME), "RECEIPT_AUTHORITY_SIGNING_MISSING")
        raises_authority(lambda: au.CompanionReceiptAuthoritySession(
            installer=late, identity_api=Machine().api(CLIENT_PID),
            transport_factory=lambda: None), "RECEIPT_AUTHORITY_SIGNING_MISSING")
        # A bare dict installer is refused by the owner guard, never adopted.
        raises_authority(lambda: au.CompanionReceiptAuthoritySession(
            installer={"intent": late.intent}, identity_api=Machine().api(CLIENT_PID),
            transport_factory=lambda: None), "ORIGINAL_OWNER")


def test_publication_binds_only_measured_owner_facts_and_the_provisioned_store():
    with stack() as fixture:
        document = fixture.document
        assert document["installer_pid"] == CLIENT_PID
        assert document["installer_birth_filetime_hex"] == format(OWNER_BIRTH, "016x")
        assert document["installer_image_path"] == INSTALLER_IMAGE
        assert document["installer_image_sha256"] == INSTALLER_SHA
        assert document["installer_image_security_sha256"] == INSTALLER_SD
        assert document["actor_user_sid"] == ACTOR_SID.casefold()
        assert document["verification_key_hex"] == fixture.installer._receipt_signing.public_key.hex()
        assert document["expected_plan_sha256"] == fixture.plan.sha256
        for field in au.STORE_COMPLETION_FIELDS:
            assert document[field] == fixture.completion[field]
        assert au.validate_receipt_channel_document(document) == document
        assert au.receipt_channel_core_sha256(document) == fixture.expected_core
        # The cycle fence: an intent digest in the CORE document is refused.
        cycled = dict(document)
        cycled["expected_intent_sha256"] = fixture.intent.sha256
        raises_authority(lambda: au.validate_receipt_channel_document(cycled),
                         "RECEIPT_AUTHORITY_DOCUMENT_FIELDS")
        # A foreign store completion is refused before any pin is emitted.
        foreign = dict(fixture.completion)
        foreign["actor_user_sid"] = OTHER_SERVICE_SID
        raises_authority(lambda: au.build_receipt_channel_publication(
            installer=fixture.installer, identity_api=fixture.owner_api,
            store_completion=foreign, pipe_name=PIPE_NAME), "RECEIPT_AUTHORITY_PROVISION_RECORD")


def test_daemon_stack_refuses_unpinned_drifted_or_incomplete_inputs():
    with stack() as fixture:
        document = fixture.document
        # The pinned CORE digest of the daemon's trusted profile is mandatory:
        # the same document with a mismatching pin is a plain refusal.
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=document,
            expected_receipt_core_sha256="0" * 64,
            trusted_broker_identity=fixture.trusted_identity(),
            identity_api=fixture.daemon_api, store_native=fixture.native),
            "RECEIPT_AUTHORITY_CORE_PIN_MISMATCH")
        # A swapped verification key only passes if the attacker also re-pins;
        # against the original pin it refuses, which is the point of the pin.
        swapped = dict(document)
        swapped["verification_key_hex"] = "33" * 32
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=swapped,
            expected_receipt_core_sha256=fixture.expected_core,
            trusted_broker_identity=fixture.trusted_identity(),
            identity_api=fixture.daemon_api, store_native=fixture.native),
            "RECEIPT_AUTHORITY_CORE_PIN_MISMATCH")
        # Trusted identity must agree with the pinned store daemon SID.
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=document,
            expected_receipt_core_sha256=fixture.expected_core,
            trusted_broker_identity=fixture.trusted_identity(primary_service_sid=OTHER_SERVICE_SID),
            identity_api=fixture.daemon_api, store_native=fixture.native),
            "RECEIPT_AUTHORITY_IDENTITY_CROSS_BIND")
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=document,
            expected_receipt_core_sha256=fixture.expected_core,
            trusted_broker_identity={k: v for k, v in fixture.trusted_identity().items()
                                     if k != "broker_binary_sha256"},
            identity_api=fixture.daemon_api, store_native=fixture.native),
            "RECEIPT_AUTHORITY_TRUSTED_IDENTITY_INVALID")
        # A widened store DACL in the document never survives the sealed plan.
        widened = dict(document)
        widened["file_sddl"] = st.store_file_sddl(
            daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID).replace(
            format(st.DAEMON_FILE_ACCESS, "x"), format(st.FILE_ALL_ACCESS, "x"))
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=widened,
            expected_receipt_core_sha256=au.receipt_channel_core_sha256(widened),
            trusted_broker_identity=fixture.trusted_identity(),
            identity_api=fixture.daemon_api, store_native=fixture.native),
            "RECEIPT_LEDGER_PLAN_INVALID")
        # No usable store seam -> no ledger -> no sink -> no stack.
        raises_authority(lambda: au.build_daemon_receipt_stack(
            receipt_channel_document=document,
            expected_receipt_core_sha256=fixture.expected_core,
            trusted_broker_identity=fixture.trusted_identity(),
            identity_api=fixture.daemon_api,
            store_native=type("Seam", (), {"open_directory": None})()),
            "RECEIPT_LEDGER_NATIVE_MISSING")


def test_client_refuses_forged_documents_and_bare_receipts_stay_gated():
    with stack() as fixture:
        receipt = fixture.installer._apply_receipt
        document = receipt.document()
        raises_authority(lambda: ch.BootstrapReceiptTransferClient(
            installer=fixture.installer, receipt=document, signing=fixture.installer._receipt_signing,
            transport_factory=lambda: FakePipe().client,
            identity_api=fixture.owner_api), "RECEIPT_CHANNEL_FOREIGN_RECEIPT")
        raises_authority(lambda: rcpts.external_receipt_authority(document),
                         "COMPANION_RECEIPT_EXTERNAL_UNPROVEN")


# ---------------------------------------------------------------------------
# The live APPLY -> RESTORE pair, and the primary-alive requirement
# ---------------------------------------------------------------------------


def test_exact_apply_then_paired_restore_over_the_pinned_durable_stack():
    with stack() as fixture:
        # The pinned session refuses to be built with a bare intent pin; the
        # cycle rule keeps the intent out of the CORE while signature, plan pin
        # and APPLY chaining still bind the exact install session.
        assert fixture.stack.authority.expected_intent_sha256 is None
        assert fixture.stack.store_plan.intent_sha256 is None
        assert fixture.stack.sink._ledger is fixture.stack.ledger
        apply_run = fixture.drive(lambda: fixture.session.transfer_apply())
        assert apply_run["exc"] is None, apply_run["exc"]
        assert apply_run["stuck"] is False
        apply_record = apply_run["out"]
        assert apply_record["receipt_sha256"] == fixture.installer._apply_receipt.receipt_sha256
        assert fixture.session.state()["apply"] == "ACCEPTED"
        # The companion teardown follows the required order: the owner deletes
        # the companion and mints the genuine RESTORE first, and THIS is the
        # window in which the RESTORE must cross the pipe: primary still live.
        fixture.installer.restore()
        restore_run = fixture.drive(lambda: fixture.session.transfer_restore())
        assert restore_run["exc"] is None, restore_run["exc"]
        restore_record = restore_run["out"]
        assert restore_record["source_apply_receipt_sha256"] == apply_record["receipt_sha256"]
        pair = fixture.session.completed_pair()
        state = fixture.stack.ledger.read_state()
        assert state["entry_count"] == 2 and state["witness_entry_count"] == 2
        assert state["witness_confirmed"] is True
        assert state["accepted_apply_by_intent"] == {
            fixture.intent.sha256: fixture.installer._apply_receipt.receipt_sha256}
        assert state["restored_intents"] == [fixture.intent.sha256]
        # The durable entries bind the very records the session returned, even
        # though the intent was never pinned in the config CORE.
        assert sorted(entry["record_sha256"] for entry in state["entries"]) == sorted(
            (apply_record["record_sha256"], restore_record["record_sha256"]))
        assert state["entries"][1]["intent_sha256"] == fixture.intent.sha256
        assert pair["pair_sha256"] == ch.canonical_sha256(
            {"apply_receipt_sha256": apply_record["receipt_sha256"],
             "restore_receipt_sha256": restore_record["receipt_sha256"]})
        # After the pair, nothing further may be presented through this session.
        raises_authority(lambda: fixture.session.transfer_apply(), "RECEIPT_AUTHORITY_APPLY_DONE")
        raises_authority(lambda: fixture.session.transfer_restore(), "RECEIPT_AUTHORITY_RESTORE_DONE")


def test_restore_transfer_refused_once_the_primary_service_is_stopped():
    """The all-stopped-then-transfer sequence is refused, never queued or faked."""
    with stack() as fixture:
        apply_run = fixture.drive(lambda: fixture.session.transfer_apply())
        assert apply_run["exc"] is None, apply_run["exc"]
        fixture.installer.restore()
        # Model the primary ControlDaemon having been stopped first: the SCM no
        # longer reports a running PID for the pinned SID3 service, so the
        # client cannot prove a live authenticated peer and refuses the session.
        fixture.machine.services[fixture.plan.service_name]["running_pid"] = None
        restore_run = fixture.drive(lambda: fixture.session.transfer_restore())
        assert isinstance(restore_run["exc"], ExecutionContractError)
        assert restore_run["exc"].code == "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"
        assert restore_run["stuck"] is False
        assert fixture.session.state() == {"apply": "ACCEPTED", "restore": "UNKNOWN",
                                           "fence": "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"}
        # No replay: the fenced session refuses without even opening a pipe.
        before = fixture.stack.ledger.read_state()
        replay = fixture.drive(lambda: fixture.session.transfer_restore())
        assert replay["exc"].code == "RECEIPT_CHANNEL_DAEMON_IDENTITY_MISMATCH"
        after = fixture.stack.ledger.read_state()
        assert after["entry_count"] == before["entry_count"] == 1


def test_restore_cannot_be_presented_before_the_apply_is_accepted():
    with stack() as fixture:
        fixture.installer.restore()
        run = fixture.drive(lambda: fixture.session.transfer_restore())
        assert isinstance(run["exc"], au.ReceiptAuthorityError)
        assert run["exc"].code == "RECEIPT_AUTHORITY_APPLY_UNACCEPTED"
        assert run.get("result") is None
        assert fixture.stack.ledger.read_state()["entry_count"] == 0


def test_replay_of_the_genuine_receipt_stays_unknown_with_no_durable_replay():
    with stack() as fixture:
        apply_run = fixture.drive(lambda: fixture.session.transfer_apply())
        assert apply_run["exc"] is None, apply_run["exc"]
        # A second in-process session on the same owner is refused outright.
        raises_authority(lambda: au.CompanionReceiptAuthoritySession(
            installer=fixture.installer, identity_api=fixture.owner_api,
            transport_factory=lambda: FakePipe().client), "RECEIPT_AUTHORITY_SESSION_EXISTS")
        # A FRESH owner process re-presenting the same original receipt reaches
        # the daemon only to be refused by the durable ledger: REFUSED, UNKNOWN,
        # no retry, and the durable pair unchanged.
        fresh_process(fixture.installer._apply_receipt)
        session2 = au.CompanionReceiptAuthoritySession(
            installer=fixture.installer, identity_api=fixture.owner_api,
            transport_factory=lambda: fixture.current_pipe.client)
        replay = fixture.drive(lambda: session2.transfer_apply())
        assert isinstance(replay["exc"], ExecutionContractError)
        assert replay["exc"].code == "RECEIPT_LEDGER_RECEIPT_REPLAY"
        assert replay["result"]["status"] == "REFUSED"
        assert replay["result"]["transfer_state"] == "UNKNOWN"
        assert replay["result"]["safe_retry"] is False
        assert fixture.stack.sink.refusals[-1]["code"] == "RECEIPT_LEDGER_RECEIPT_REPLAY"
        state = fixture.stack.ledger.read_state()
        assert state["entry_count"] == 1
        assert session2.state()["apply"] == "UNKNOWN"
        blocked = fixture.drive(lambda: session2.transfer_apply())
        assert blocked["exc"].code == "RECEIPT_LEDGER_RECEIPT_REPLAY"


def test_peer_drift_at_the_restore_window_refuses_without_recording():
    with stack() as fixture:
        apply_run = fixture.drive(lambda: fixture.session.transfer_apply())
        assert apply_run["exc"] is None, apply_run["exc"]
        fixture.installer.restore()
        # The transport-authenticated peer is no longer the pinned original
        # owner instance (birth replacement on the same PID, still before the
        # daemon): the sink refuses the session before the ACK, nothing durable
        # is recorded, and the client is fenced with an UNKNOWN outcome it can
        # never replay.
        row = fixture.machine.rows[CLIENT_PID]
        drifted_birth = OWNER_BIRTH + 3_000_000_000
        row.update({"creation_filetime_100ns": drifted_birth,
                    "creation_filetime_hex": format(drifted_birth, "016x"),
                    "creation_epoch_ms": (drifted_birth - ch.FILETIME_EPOCH_100NS) // 10_000})
        restore_run = fixture.drive(lambda: fixture.session.transfer_restore())
        assert isinstance(restore_run["error"], ExecutionContractError)
        assert restore_run["error"].code == "RECEIPT_CHANNEL_ORIGINAL_OWNER_MISMATCH"
        assert restore_run["exc"].code == "RECEIPT_CHANNEL_SESSION_RECOVERY_REQUIRED"
        assert restore_run["stuck"] is False
        assert fixture.stack.sink.aborted_sessions[-1]["code"] == "RECEIPT_CHANNEL_ORIGINAL_OWNER_MISMATCH"
        assert fixture.stack.ledger.read_state()["entry_count"] == 1
        assert fixture.session.state()["restore"] == "UNKNOWN"


def test_store_provisioning_requires_the_bound_authority_first():
    with fresh_companion_retention():
        plan, backend = environment()
        installer, _intent = owner_of(plan, backend)
        installer.prepare()
        raises_authority(lambda: au.provision_companion_receipt_store(
            native=FakeNativeIO(ACTOR_TOKEN), identity_api=Machine().api(CLIENT_PID),
            installer=installer, store_parent_path=STORE_PARENT, store_file_name=STORE_NAME,
            witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME),
            "RECEIPT_AUTHORITY_SIGNING_MISSING")


if __name__ == "__main__":
    failures = []
    for test_name in sorted(globals()):
        test_fn = globals()[test_name]
        if test_name.startswith("test_") and callable(test_fn):
            try:
                test_fn()
                print("PASS", test_name)
            except BaseException as failure:  # noqa: BLE001 - driver reporting
                failures.append(test_name)
                print("FAIL", test_name, repr(failure))
    if failures:
        raise SystemExit("failures: " + ",".join(failures))
    print("ALL SOFTWARE_ONLY CONTRACTS PASSED")
