"""Fail-closed SCM-absence proof and the original-owner receipt channel chain.

Both halves belong to the original Bootstrap owner + host.change.restore
lifecycle.  (1) Companion restore may only conclude the service name is gone
from ERROR_SERVICE_DOES_NOT_EXIST (1060): a marked-for-delete, access-denied or
any other SDK answer proves nothing, and an unresolved bounded window fails
closed with resources retained.  (2) The genuine APPLY/RESTORE receipts are
minted only by the minting in-process installer; any bare document -- even
byte-identical to a genuine receipt body -- is refused as external authority,
while the daemon-side structural validator only proves tamper-evidence and
exact profile-pin binding for the authenticated channel (owned by other units)
to consume.  SOFTWARE_ONLY fixtures: no host SDK call; native Windows behavior
is NOT_RUN.
"""
from __future__ import annotations

import itertools

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_bootstrap_companion_receipts as receipts
from comsol_mcp import _windows_scm_broker_sid as broker_sid
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_host_bootstrap import SERVICE_SID
from tests.test_windows_host_bootstrap_companion import COMPANION, COMPANION_SID
from tests.test_windows_host_bootstrap_companion_lifecycle import installed_dual, install_companion

ERROR_ACCESS_DENIED = 5
ERROR_SERVICE_MARKED_FOR_DELETE = 1072
ERROR_SERVICE_DOES_NOT_EXIST = 1060


class _LookupFake:
    """Minimal SCM lookup surface for the absence witnesses only."""

    def __init__(self, open_error=None):
        self.error = 0
        self.open_error = open_error
        self._next = 7000
        self.sdk = {"OpenSCManagerW": self._manager,
                    "OpenServiceW": self._service,
                    "CloseServiceHandle": self._close}

    def _manager(self, machine, database, access):
        self.error = 0
        handle = self._next
        self._next += 1
        return handle

    def _service(self, manager_arg, name, access):
        assert access == 0x20005, "absence witnesses keep the pinned query-only access"
        if self.open_error is not None:
            self.error = self.open_error
            return 0
        self.error = 0
        handle = self._next
        self._next += 1
        return handle

    def _close(self, handle):
        self.error = 0
        return 1


def _backend(fake):
    return b._Windows._test(sdk=fake.sdk, get_last_error=lambda: fake.error,
                            seal=b._TEST_SEAL)


def test_service_absent_refuses_every_non_1060_lookup_answer():
    for error, label in ((ERROR_ACCESS_DENIED, "access denied"),
                         (ERROR_SERVICE_MARKED_FOR_DELETE, "marked for delete")):
        fake = _LookupFake(open_error=error)
        backend = _backend(fake)
        manager = backend.manager(False)
        with pytest.raises(b.KnownSdkFailure) as caught:
            backend.service_absent(manager, "svc")
        assert caught.value.function == "OpenServiceW"
        assert caught.value.winerror == error, label
    # 1060 alone answers absence, and a successful open answers presence.
    absent_backend = _backend(_LookupFake(open_error=ERROR_SERVICE_DOES_NOT_EXIST))
    assert absent_backend.service_absent(absent_backend.manager(False), "svc") is True
    present_backend = _backend(_LookupFake())
    assert present_backend.service_absent(present_backend.manager(False), "svc") is False


class _NameWitness:
    """backend stand-in exposing only compare_service_name for the removal watcher."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)

    def compare_service_name(self, manager, name, image):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _drive_removal_watch(outcomes, *, limit=1000.0, step=1.0):
    clock = itertools.count(0, step)
    originals = (b._service_delete_clock, b._service_delete_wait,
                 b.SERVICE_DELETE_OBSERVATION_LIMIT_S)
    try:
        b._service_delete_clock = lambda: float(next(clock))
        b._service_delete_wait = lambda seconds: None
        b.SERVICE_DELETE_OBSERVATION_LIMIT_S = limit
        b.await_scm_name_removal(_NameWitness(outcomes), None, "svc", {})
    finally:
        b._service_delete_clock, b._service_delete_wait, b.SERVICE_DELETE_OBSERVATION_LIMIT_S = originals


def test_removal_watch_never_reads_a_non_1060_answer_as_absence():
    for error in (ERROR_ACCESS_DENIED, ERROR_SERVICE_MARKED_FOR_DELETE):
        with pytest.raises(b.KnownSdkFailure) as caught:
            _drive_removal_watch([
                None,  # the pinned same-name object is still observable
                b.KnownSdkFailure("OpenServiceW", error),
            ])
        assert caught.value.winerror == error


def test_removal_watch_times_out_closed_but_1060_inside_the_window_completes():
    with pytest.raises(b.BootstrapError) as caught:
        _drive_removal_watch([None] * 400, limit=10.0, step=25.0)  # pinned image never disappears
    assert caught.value.code == "SERVICE_DELETE_PENDING"
    _drive_removal_watch([None, None,
                          b.KnownSdkFailure("OpenServiceW", ERROR_SERVICE_DOES_NOT_EXIST)])


@pytest.fixture(autouse=True)
def software_retention(monkeypatch):
    monkeypatch.setattr(b, "_retained", [])
    monkeypatch.setattr(b, "_retained_companions", [])


def _restored_dual_with_receipts():
    original, plan, _backend = installed_dual()
    _report, doc = install_companion(original, plan)
    assert original.restore()["state"] == "RESTORED"
    installer = original._companion
    assert installer._apply_receipt is not None and installer._restore_receipt is not None
    return installer, plan, doc


def test_genuine_receipt_documents_carry_no_external_authority():
    installer, _plan, _doc = _restored_dual_with_receipts()
    for receipt in (installer._apply_receipt, installer._restore_receipt):
        document = receipt.document()
        # Even a document byte-identical to the genuine sealed body is refused;
        # this is the honest BLOCKED state, not a validator awaiting input.
        with pytest.raises(b.BootstrapError) as external:
            receipts.external_receipt_authority(document)
        assert external.value.code == "COMPANION_RECEIPT_EXTERNAL_UNPROVEN"
        with pytest.raises(ExecutionContractError) as daemon:
            broker_sid.verify_bootstrap_companion_receipt(document)
        assert daemon.value.code == "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN"
    # The RESTORE receipt binds exactly its own owner's APPLY, phase-wise.
    restore_body = installer._restore_receipt._body
    assert (restore_body["source_apply_receipt_sha256"]
            == installer._apply_receipt.receipt_sha256)
    assert restore_body["delete_route"] == "ORIGINAL_CREATE_SERVICE_HANDLE"
    assert restore_body["name_absence"] == "ERROR_SERVICE_DOES_NOT_EXIST_CONFIRMED_ABSENT"
    assert restore_body["service_was_started_by_owner"] is False


def test_channel_facing_validator_binds_the_real_document_and_rejects_tampering():
    installer, plan, doc = _restored_dual_with_receipts()
    intent = installer.intent
    pins = dict(broker_service_name=COMPANION, broker_service_sid=COMPANION_SID,
                broker_binary_path=intent.binary_path,
                broker_binary_sha256=intent.binary_sha256,
                broker_service_security_sha256=intent.service_security_sha256,
                primary_service_name=plan.service_name, primary_service_sid=SERVICE_SID)
    for receipt, phase in ((installer._apply_receipt, "APPLY"),
                           (installer._restore_receipt, "RESTORE")):
        answer = broker_sid.validate_companion_receipt_document(receipt.document(), **pins)
        assert answer == {"schema": receipt.schema, "phase": phase,
                          "receipt_sha256": receipt.receipt_sha256,
                          "intent_sha256": intent.sha256,
                          "primary_plan_sha256": installer.plan.sha256}
    restore = installer._restore_receipt.document()
    tampered = {**restore, "effect_journal": list(reversed(restore["effect_journal"]))}
    with pytest.raises(ExecutionContractError) as journal:
        broker_sid.validate_companion_receipt_document(tampered, **pins)
    assert journal.value.code == "SCM_BROKER_RECEIPT_JOURNAL_INVALID"
    flipped = {**restore, "destroyed_resource_sha256":
               ("0" if restore["destroyed_resource_sha256"][0] != "0" else "1")
               + restore["destroyed_resource_sha256"][1:]}
    with pytest.raises(ExecutionContractError) as digest:
        broker_sid.validate_companion_receipt_document(flipped, **pins)
    assert digest.value.code == "SCM_BROKER_RECEIPT_TAMPERED"
    drifted = {**restore, "service_name": "other-service"}
    with pytest.raises(ExecutionContractError) as pin:
        broker_sid.validate_companion_receipt_document(drifted, **pins)
    assert pin.value.code == "SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH"
