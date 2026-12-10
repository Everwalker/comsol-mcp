"""Receipt witness behavior for the product's original SYSTEM installer."""

from dataclasses import replace

import pytest

from comsol_mcp import _windows_bootstrap_receipt_store as store
from tests import test_windows_bootstrap_receipt_store as fixtures


def provision_as_system():
    system = fixtures.LOCAL_SYSTEM
    daemon = fixtures.SERVICE_SID
    token = {"user": system, "groups": [system, fixtures.ADMINISTRATORS], "restricted": []}
    native = fixtures.FakeNativeIO(token)
    parent_sddl = store.store_parent_sddl(daemon_service_sid=daemon, actor_user_sid=system)
    native.seed_directory(fixtures.PREFIX, parent_sddl, system.casefold())
    native.seed_directory(fixtures.STORE_PARENT, parent_sddl, system.casefold())
    completion = store.provision_receipt_store(
        native=native, parent_path=fixtures.STORE_PARENT, file_name=fixtures.STORE_NAME,
        witness_parent_path=fixtures.WITNESS_PARENT, witness_file_name=fixtures.WITNESS_NAME,
        daemon_service_sid=daemon, actor_user_sid=system)
    return native, completion


def test_system_installer_can_provision_without_claiming_independence_from_system():
    """SYSTEM is the trusted OS root; the restricted daemon is not that root."""
    native, completion = provision_as_system()
    system = fixtures.LOCAL_SYSTEM
    daemon = fixtures.SERVICE_SID
    plan = store.ReceiptStorePlan.from_provisioning(completion, primary_plan_sha256="ab" * 32)
    assert plan.actor_user_sid == system.casefold()
    assert plan.witness_protection_scope == "RESTRICTED_DAEMON_SYSTEM_TRUSTED"
    verdict = store.witness_independence(
        store.expected_ace_rows(plan.witness_file_sddl), actor_user_sid=system,
        daemon_service_sid=daemon, witness_owner_sid=plan.witness_owner_sid, kind="file")
    assert verdict["ok"] is False and "ACTOR_OWNS_WITNESS" in verdict["problems"]
    overly_powerful = store.evaluate_effective_access(
        store.expected_ace_rows(plan.witness_file_sddl), token_user_sid=system,
        token_group_sids=[system, daemon],
        token_restricted_sids=[system, daemon, "S-1-5-33"],
        daemon_service_sid=daemon, kind="file")
    assert not overly_powerful["ok"]
    assert "EFFECTIVE_ACCESS_WIDER_THAN_APPEND_READ" in overly_powerful["problems"]
    native.token = fixtures.DAEMON_TOKEN
    for path in (fixtures.STORE_PATH, fixtures.WITNESS_PATH):
        with pytest.raises(PermissionError):
            native.probe_open(path, store.FILE_WRITE_DATA, fixtures.DAEMON_TOKEN)
        with pytest.raises(PermissionError):
            native.probe_open(path, store.DELETE, fixtures.DAEMON_TOKEN)


def test_system_installer_receipts_refuse_replay_and_one_sided_rollback():
    with fixtures.receipt_session() as env:
        native, completion = provision_as_system()
        native.token = fixtures.DAEMON_TOKEN
        authority = replace(fixtures.authority_for(env, env["signing"].public_key.hex()),
                            actor_user_sid=fixtures.LOCAL_SYSTEM)
        plan = store.ReceiptStorePlan.from_provisioning(
            completion, primary_plan_sha256=env["plan"].sha256, intent_sha256=env["intent"].sha256)
        ledger = fixtures.daemon_ledger(native, completion, authority, plan)
        env.update({"bootstrap_plan": env["plan"], "plan": plan, "ledger": ledger})
        peer = {**fixtures.PEER, "token_user": fixtures.LOCAL_SYSTEM.casefold()}

        def record(transfer):
            return store.build_transfer_record_body(
                authority=authority, transfer=transfer, peer=peer,
                daemon_self=fixtures.SELF_MEASURED, session_key="k" * 32)

        applied = fixtures.make_transfer(env, fixtures.receipt_of(env, "APPLY"), "APPLY")
        ledger.commit(applied, record(applied))
        ledger.close()
        ledger = fixtures.daemon_ledger(native, completion, authority, plan)
        with pytest.raises(store.ReceiptStoreError) as replay:
            ledger.commit(applied, record(applied))
        assert replay.value.safe_retry is False
        assert replay.value.code == "RECEIPT_LEDGER_RECEIPT_REPLAY"
        restored = fixtures.make_transfer(env, fixtures.receipt_of(env, "RESTORE"), "RESTORE",
                                          source=applied["receipt_sha256"])
        ledger.commit(restored, record(restored))
        ledger.close()
        native.bypass_truncate(fixtures.STORE_PATH, 0)
        with pytest.raises(store.ReceiptStoreError) as rollback:
            fixtures.daemon_ledger(native, completion, authority, plan)
        assert rollback.value.safe_retry is False
        assert rollback.value.code == "RECEIPT_LEDGER_WITNESS_ROLLBACK"
