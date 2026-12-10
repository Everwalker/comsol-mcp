"""Offline contracts for the Bootstrap-owned companion APPLY/RESTORE receipts.

Runs the real CompanionServiceInstaller apply/restore cycle on the software-only
DualFake SCM model (the same fixture family as
tests/test_windows_host_bootstrap_companion.py): SOFTWARE_ONLY, no host SDK
call, no plan of this host and no native acceptance. Also runnable without
pytest: python3 -m tests.test_windows_bootstrap_companion_receipts
"""
from __future__ import annotations

import sys
import types

try:  # offline no-pytest runs: fixture modules only need decorators at import
    import pytest  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - offline driver path
    class _ImportStub:
        def __getattr__(self, name):
            return self

        def __call__(self, *args, **kwargs):
            if len(args) == 1 and not kwargs and callable(args[0]):
                return args[0]
            return lambda fn: fn

    stub = types.ModuleType("pytest")
    stub.__getattr__ = lambda name: _ImportStub()
    sys.modules["pytest"] = stub
import contextlib

from comsol_mcp import _windows_bootstrap_companion_receipts as rcpts
from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp import _windows_scm_broker_sid as leaf
from tests.test_windows_host_bootstrap_companion import COMPANION, COMPANION_SID, environment, owner_of


@contextlib.contextmanager
def fresh_companion_retention():
    original = b._retained_companions
    b._retained_companions = []
    try:
        yield
    finally:
        b._retained_companions = original


def raises_code(action, code):
    try:
        action()
    except (b.BootstrapError, ExecutionContractError) as exc:
        assert exc.code == code, (exc.code, code, str(exc))
        return exc
    raise AssertionError("expected BootstrapError/ExecutionContractError " + code)


def installed_pair(**backend_changes):
    plan, backend = environment()
    if backend_changes.get("config_known_failure"):
        backend.faults["config_known_before_write"] = True
    installer, intent = owner_of(plan, backend)
    installer.prepare()
    return plan, backend, installer, intent


def test_apply_mints_journal_bound_receipt():
    with fresh_companion_retention():
        plan, backend, installer, intent = installed_pair()
        report = installer.apply()
        receipt = installer._apply_receipt
        assert receipt is not None and installer.state == "INSTALLED_STOPPED"
        assert report["apply_receipt_sha256"] == receipt.receipt_sha256
        assert report["receipt_authority"] == "ORIGINAL_IN_PROCESS_OWNER_ONLY"
        assert report["host_change_receipt_linkage"] == "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES"
        body = receipt._body
        assert body["schema"] == rcpts.APPLY_SCHEMA
        assert body["receipt_scope"] == rcpts.RECEIPT_SCOPE
        assert body["host_change_receipt_equivalent"] is False
        assert (body["intent_sha256"], body["primary_plan_sha256"]) == (intent.sha256, plan.sha256)
        assert body["service_sid"] == COMPANION_SID == intent.service_sid
        assert body["primary_service_sid"] == intent.primary_service_sid
        assert body["created_sid_type"] == 1
        assert body["created_service_security_sha256"] == intent.service_security_sha256
        assert body["service_was_started_by_owner"] is False
        assert [row["stage"] for row in body["effect_journal"]] == list(rcpts.EFFECT_STAGES_APPLY)
        assert body["created_resource_sha256"] == rcpts.image_digest(installer.service_image)
        assert body["primary_subject_sha256"] == rcpts.image_digest(installer.primary_image)
        assert b.digest(b.canonical(body)) == receipt.receipt_sha256
        assert rcpts.verify_apply_receipt(installer, receipt) is True


def test_restore_mints_receipt_bound_to_the_original_apply():
    with fresh_companion_retention():
        _plan, backend, installer, _intent = installed_pair()
        applied = installer.apply()
        destroyed_digest = rcpts.image_digest(installer.service_image)
        restored = installer.restore()
        restore_receipt = installer._restore_receipt
        assert restore_receipt is not None and installer.state == "RESTORED"
        assert restored["restore_receipt_sha256"] == restore_receipt.receipt_sha256
        assert (restored["restore_source_apply_receipt_sha256"]
                == applied["apply_receipt_sha256"])
        body = restore_receipt._body
        assert body["schema"] == rcpts.RESTORE_SCHEMA
        assert body["source_apply_receipt_sha256"] == applied["apply_receipt_sha256"]
        assert body["destroyed_resource_sha256"] == destroyed_digest
        assert body["delete_route"] == "ORIGINAL_CREATE_SERVICE_HANDLE"
        assert body["name_absence"] == "ERROR_SERVICE_DOES_NOT_EXIST_CONFIRMED_ABSENT"
        assert [row["stage"] for row in body["effect_journal"]] == list(rcpts.EFFECT_STAGES_RESTORE)
        assert COMPANION not in backend.services
        assert rcpts.verify_restore_receipt(installer, restore_receipt) is True


def test_receipts_bind_only_the_minting_owner_instance():
    with fresh_companion_retention():
        _plan1, _b1, installer1, _i1 = installed_pair()
        installer1.apply()
        _plan2, _b2, installer2, _i2 = installed_pair()
        receipt1 = installer1._apply_receipt
        raises_code(lambda: rcpts.verify_apply_receipt(installer2, receipt1),
                    "COMPANION_RECEIPT_FOREIGN_OWNER")
        raises_code(lambda: rcpts.verify_apply_receipt(installer2, receipt1.document()),
                    "COMPANION_RECEIPT_FOREIGN_OWNER")
        raises_code(lambda: rcpts.CompanionReceipt(object(), installer2, dict(receipt1._body),
                                                   {}, {}), "ORIGINAL_OWNER")
        assert installer2._apply_receipt is None


def test_one_shot_no_replay_and_closed_stage_order():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent = installed_pair()
        installer.apply()
        receipt = installer._apply_receipt
        raises_code(lambda: rcpts.mint_apply_receipt(installer), "COMPANION_RECEIPT_MINT")
        raises_code(lambda: rcpts.record_effect(installer, "FULL_COMPARE",
                                                b.digest(b.canonical("again"))),
                    "COMPANION_RECEIPT_STAGE")
        assert rcpts.verify_apply_receipt(installer, receipt) is True
        installer.restore()
        raises_code(lambda: rcpts.mint_restore_receipt(installer), "COMPANION_RECEIPT_MINT")
        assert rcpts.verify_restore_receipt(installer, installer._restore_receipt) is True


def test_stage_out_of_order_is_refused():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent = installed_pair()
        raises_code(lambda: rcpts.record_effect(installer, "SID_TYPE_SET_READBACK",
                                                b.digest(b.canonical("x"))),
                    "COMPANION_RECEIPT_STAGE")
        raises_code(lambda: rcpts.record_effect(installer, "DELETE_VIA_ORIGINAL_HANDLE",
                                                b.digest(b.canonical("x"))),
                    "COMPANION_RECEIPT_STAGE")
        assert installer._effect_journal == []


def test_live_drift_refuses_original_owner_verification():
    with fresh_companion_retention():
        _plan, backend, installer, _intent = installed_pair()
        installer.apply()
        backend.services[COMPANION]["sid_type"] = 3
        raises_code(lambda: rcpts.verify_apply_receipt(installer, installer._apply_receipt),
                    "COMPANION_RECEIPT_DRIFT")
        backend.services[COMPANION]["sid_type"] = 1
        assert rcpts.verify_apply_receipt(installer, installer._apply_receipt) is True
        installer.restore()
        backend.services[COMPANION] = dict(backend.services[installer.plan.service_name])
        raises_code(lambda: rcpts.verify_restore_receipt(installer, installer._restore_receipt),
                    "COMPANION_RECEIPT_DRIFT")


def test_partial_known_restore_never_mints_a_restore_receipt():
    with fresh_companion_retention():
        _plan, backend, installer, _intent = installed_pair(config_known_failure=True)
        raises_code(installer.apply, "SDK_KNOWN_FAILURE")
        assert installer.state == "PARTIAL_KNOWN" and installer._apply_receipt is None
        report = installer.restore()
        assert installer.state == "RESTORED" and installer._restore_receipt is None
        assert report["restore_receipt_sha256"] == "ABSENT_APPLY_UNPROVEN"
        assert report["restore_source_apply_receipt_sha256"] is None
        assert COMPANION not in backend.services
        assert [row["stage"] for row in installer._restore_journal] == [
            stage for stage in rcpts.EFFECT_STAGES_RESTORE if stage != "APPLY_RECEIPT_VERIFIED"]


def test_external_authority_and_daemon_gate_refuse_genuine_receipts():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent = installed_pair()
        installer.apply()
        document = installer._apply_receipt.document()
        raises_code(lambda: rcpts.external_receipt_authority(document),
                    "COMPANION_RECEIPT_EXTERNAL_UNPROVEN")
        raises_code(lambda: rcpts.external_receipt_authority(None),
                    "COMPANION_RECEIPT_EXTERNAL_UNPROVEN")
        raises_code(lambda: leaf.verify_bootstrap_companion_receipt(document),
                    "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN")
        status = leaf.bootstrap_receipt_linkage_status()
        assert status["host_change_receipt_linkage"] == "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES"
        assert status["minting_an_apply_receipt_from_readback"] == "FORBIDDEN"
        assert len(status["required_proofs"]) == 3


def test_receipt_document_digest_detects_tampering():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent = installed_pair()
        installer.apply()
        document = installer._apply_receipt.document()
        assert (b.digest(b.canonical({k: v for k, v in document.items()
                                      if k != "receipt_sha256"}))
                == document["receipt_sha256"])
        forged = dict(document)
        forged["created_sid_type"] = 0
        assert (b.digest(b.canonical({k: v for k, v in forged.items()
                                      if k != "receipt_sha256"}))
                != document["receipt_sha256"])


def sealed_pair(**backend_changes):
    """One install session whose owner holds an install-session signing authority."""
    plan, backend = environment()
    installer, intent = owner_of(plan, backend)
    authority = rcpts.mint_receipt_signing_authority()
    assert rcpts.provision_receipt_signing_authority(installer, authority) is True
    installer.prepare()
    return plan, backend, installer, intent, authority


def seal_message(receipt, intent, plan):
    return ch.transfer_sign_message(receipt_sha256=receipt.receipt_sha256,
                                    intent_sha256=intent.sha256,
                                    primary_plan_sha256=plan.sha256)


def test_authority_provisions_once_before_any_companion_effect():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent, authority = sealed_pair()
        assert installer._receipt_signing is authority
        raises_code(lambda: rcpts.provision_receipt_signing_authority(
            installer, rcpts.mint_receipt_signing_authority()), "COMPANION_RECEIPT_AUTHORITY")
        raises_code(lambda: rcpts.provision_receipt_signing_authority(installer, object()),
                    "COMPANION_RECEIPT_AUTHORITY")
        raises_code(lambda: rcpts.provision_receipt_signing_authority(object(), authority),
                    "ORIGINAL_OWNER")
        installer.apply()
        raises_code(lambda: rcpts.provision_receipt_signing_authority(
            installer, rcpts.mint_receipt_signing_authority()), "COMPANION_RECEIPT_AUTHORITY")


def test_minted_receipts_carry_a_verifiable_install_session_seal():
    with fresh_companion_retention():
        plan, _backend, installer, intent, authority = sealed_pair()
        applied = installer.apply()
        apply_receipt = installer._apply_receipt
        assert type(apply_receipt.signature) is bytes and len(apply_receipt.signature) == 64
        assert ch.ed25519_verify(authority.public_key, apply_receipt.signature,
                                 seal_message(apply_receipt, intent, plan)) is True
        restored = installer.restore()
        restore_receipt = installer._restore_receipt
        assert ch.ed25519_verify(authority.public_key, restore_receipt.signature,
                                 seal_message(restore_receipt, intent, plan)) is True
        stranger = rcpts.mint_receipt_signing_authority()
        assert ch.ed25519_verify(stranger.public_key, apply_receipt.signature,
                                 seal_message(apply_receipt, intent, plan)) is False
        assert ch.ed25519_verify(authority.public_key, restore_receipt.signature,
                                 seal_message(apply_receipt, intent, plan)) is False
        assert authority.public_key != stranger.public_key
        # the seal never enters the document: body digests and field sets are identical
        # to an unsealed mint of the same effect
        document = apply_receipt.document()
        assert "signature" not in document
        assert (b.digest(b.canonical({k: v for k, v in document.items()
                                      if k != "receipt_sha256"}))
                == document["receipt_sha256"] == applied["apply_receipt_sha256"])
    with fresh_companion_retention():
        _plan, _backend, installer, _intent, _authority = sealed_pair()
        installer.apply()
        sealed_document = installer._apply_receipt.document()
    with fresh_companion_retention():
        _plan, _backend, plain, _intent = installed_pair()
        plain.apply()
        plain_document = plain._apply_receipt.document()
        assert plain._apply_receipt.signature is None
        assert set(sealed_document) == set(plain_document)


def test_unsigned_receipts_cannot_enter_the_transfer_channel():
    with fresh_companion_retention():
        _plan, _backend, installer, _intent = installed_pair()
        installer.apply()
        receipt = installer._apply_receipt
        assert receipt.signature is None
        raises_code(lambda: ch.BootstrapReceiptTransferClient(
            installer=installer, receipt=receipt, signing=None,
            transport_factory=lambda: None, identity_api=object()),
            "RECEIPT_CHANNEL_AUTHORITY_MISSING")
        # and the mint-side seal is only mechanism: the daemon gate still refuses
        raises_code(lambda: leaf.verify_bootstrap_companion_receipt(receipt.document()),
                    "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN")


TESTS = [test_apply_mints_journal_bound_receipt,
         test_restore_mints_receipt_bound_to_the_original_apply,
         test_receipts_bind_only_the_minting_owner_instance,
         test_one_shot_no_replay_and_closed_stage_order,
         test_stage_out_of_order_is_refused,
         test_live_drift_refuses_original_owner_verification,
         test_partial_known_restore_never_mints_a_restore_receipt,
         test_external_authority_and_daemon_gate_refuse_genuine_receipts,
         test_receipt_document_digest_detects_tampering,
         test_authority_provisions_once_before_any_companion_effect,
         test_minted_receipts_carry_a_verifiable_install_session_seal,
         test_unsigned_receipts_cannot_enter_the_transfer_channel]

if __name__ == "__main__":
    failures = 0
    for test in TESTS:
        try:
            test()
            print("PASS", test.__name__)
        except Exception as exc:
            failures += 1
            print("FAIL", test.__name__, repr(exc))
    raise SystemExit(1 if failures else 0)
