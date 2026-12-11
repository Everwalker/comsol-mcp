"""Receipt witness behavior for the product's original SYSTEM installer."""

from dataclasses import replace

import pytest

from comsol_mcp import _windows_bootstrap_receipt_store as store
from comsol_mcp import _windows_bootstrap_receipt_provision as provision
from comsol_mcp import _windows_host_bootstrap as bootstrap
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


class CollapsingNativeIO(fixtures.FakeNativeIO):
    """Model exact duplicate ACE collapse at creation and DACL sealing."""

    def seed_directory(self, path, sddl, owner):
        obj = super().seed_directory(path, sddl, owner)
        obj.aces = list(dict.fromkeys(obj.aces))
        return obj

    def create_child(self, parent_path, name, *, creation_sddl):
        handle = super().create_child(parent_path, name, creation_sddl=creation_sddl)
        obj = self.opens[handle]["object"]
        obj.aces = list(dict.fromkeys(obj.aces))
        return handle

    def create_child_directory(self, parent_path, name, *, actor_user_sid):
        handle = super().create_child_directory(parent_path, name, actor_user_sid=actor_user_sid)
        obj = self.opens[handle]["object"]
        obj.aces = list(dict.fromkeys(obj.aces))
        return handle

    def set_dacl(self, handle, sddl):
        super().set_dacl(handle, sddl)
        obj = self.opens[handle]["object"]
        obj.aces = list(dict.fromkeys(obj.aces))


def _raw_rows(rows, owner):
    return fixtures.policy_sd(owner.upper(), fixtures.LOCAL_SYSTEM,
                              [(kind, flags, mask, sid.upper()) for kind, flags, mask, sid in rows])


def _expected(kind, actor):
    return store.expected_ace_rows(provision.sealed_sddl(
        kind, daemon_service_sid=fixtures.SERVICE_SID, actor_user_sid=actor))


@pytest.mark.parametrize("kind", ["store_parent", "store_file"])
def test_collapsed_system_store_descriptor_is_accepted(kind):
    actor = fixtures.LOCAL_SYSTEM
    expected = _expected(kind, actor)
    collapsed = tuple(dict.fromkeys(expected))
    assert len(expected) == 3 and len(collapsed) == 2
    raw = _raw_rows(collapsed, actor)
    provision.check_sealed_sd(raw, kind=kind, daemon_service_sid=fixtures.SERVICE_SID,
                              actor_user_sid=actor)
    store._security_guard(
        {"raw_sd": raw, "owner_sid": actor, "aces": collapsed},
        expected_sd_sha256=store.canonical_security_descriptor_sha256(raw),
        expected_rows=expected, owner_actor=actor.casefold(), what=kind, actor_user_sid=actor)


def test_collapsed_system_provision_and_ledger_bind():
    system = fixtures.LOCAL_SYSTEM
    native = CollapsingNativeIO({"user": system, "groups": [system, fixtures.ADMINISTRATORS],
                                 "restricted": []})
    parent_sddl = store.store_parent_sddl(daemon_service_sid=fixtures.SERVICE_SID,
                                          actor_user_sid=system)
    native.seed_directory(fixtures.PREFIX, parent_sddl, system.casefold())
    native.seed_directory(fixtures.STORE_PARENT, parent_sddl, system.casefold())
    completion = store.provision_receipt_store(
        native=native, parent_path=fixtures.STORE_PARENT, file_name=fixtures.STORE_NAME,
        witness_parent_path=fixtures.WITNESS_PARENT, witness_file_name=fixtures.WITNESS_NAME,
        daemon_service_sid=fixtures.SERVICE_SID, actor_user_sid=system)
    assert len(native._object_at(fixtures.STORE_PARENT).aces) == 2
    assert len(native._object_at(fixtures.STORE_PATH).aces) == 2
    assert len(native._object_at(fixtures.WITNESS_PARENT).aces) == 3
    assert len(native._object_at(fixtures.WITNESS_PATH).aces) == 3
    with fixtures.receipt_session() as env:
        native.token = fixtures.DAEMON_TOKEN
        authority = replace(fixtures.authority_for(env, env["signing"].public_key.hex()),
                            actor_user_sid=system)
        plan = store.ReceiptStorePlan.from_provisioning(
            completion, primary_plan_sha256=env["plan"].sha256, intent_sha256=env["intent"].sha256)
        ledger = fixtures.daemon_ledger(native, completion, authority, plan)
        ledger.close()


@pytest.mark.parametrize("kind", ["store_parent", "store_file"])
def test_non_system_actor_cannot_use_collapsed_system_descriptor(kind):
    actor = fixtures.ACTOR_SID
    expected = _expected(kind, actor)
    # A two-ACE SYSTEM/daemon readback has lost the distinct actor ACE.
    actual = (expected[0], expected[2])
    assert not store.aces_match_expected(actual, expected, actor_user_sid=actor)
    raw = _raw_rows(actual, actor)
    with pytest.raises(bootstrap.BootstrapError) as refused:
        provision.check_sealed_sd(raw, kind=kind, daemon_service_sid=fixtures.SERVICE_SID,
                                  actor_user_sid=actor)
    assert refused.value.code == "CONFIG_RECEIPT_SECURITY"


@pytest.mark.parametrize("kind", ["witness_parent", "witness_file"])
@pytest.mark.parametrize("removed", [0, 1])
def test_witness_requires_both_distinct_system_aces(kind, removed):
    actor = fixtures.LOCAL_SYSTEM
    expected = _expected(kind, actor)
    assert expected[0][3] == expected[1][3] and expected[0][2] != expected[1][2]
    actual = tuple(row for index, row in enumerate(expected) if index != removed)
    raw = _raw_rows(actual, actor)
    with pytest.raises(bootstrap.BootstrapError) as refused:
        provision.check_sealed_sd(raw, kind=kind, daemon_service_sid=fixtures.SERVICE_SID,
                                  actor_user_sid=actor)
    assert refused.value.code == "CONFIG_RECEIPT_SECURITY"
    with pytest.raises(store.ReceiptStoreError) as refused:
        store._security_guard(
            {"raw_sd": raw, "owner_sid": actor, "aces": actual},
            expected_sd_sha256=store.canonical_security_descriptor_sha256(raw),
            expected_rows=expected, owner_actor=actor.casefold(), what=kind, actor_user_sid=actor)
    assert refused.value.code == "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH"


@pytest.mark.parametrize("kind", ["store_parent", "store_file"])
@pytest.mark.parametrize("mutation", ["swapped", "widened", "extra", "missing_daemon"])
def test_collapsed_store_refuses_other_descriptor_changes(kind, mutation):
    actor = fixtures.LOCAL_SYSTEM
    expected = _expected(kind, actor)
    system, daemon = tuple(dict.fromkeys(expected))
    actual = {
        "swapped": (daemon, system),
        "widened": (system, (daemon[0], daemon[1], daemon[2] | store.WRITE_DAC, daemon[3])),
        "extra": (system, daemon, (0, 0, 1, fixtures.ACTOR_SID.casefold())),
        "missing_daemon": (system,),
    }[mutation]
    raw = _raw_rows(actual, actor)
    with pytest.raises(bootstrap.BootstrapError) as refused:
        provision.check_sealed_sd(raw, kind=kind, daemon_service_sid=fixtures.SERVICE_SID,
                                  actor_user_sid=actor)
    assert refused.value.code == "CONFIG_RECEIPT_SECURITY"
    with pytest.raises(store.ReceiptStoreError) as refused:
        store._security_guard(
            {"raw_sd": raw, "owner_sid": actor, "aces": actual},
            expected_sd_sha256=store.canonical_security_descriptor_sha256(raw),
            expected_rows=expected, owner_actor=actor.casefold(), what=kind, actor_user_sid=actor)
    assert refused.value.code == "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH"


def test_helper_never_collapses_other_duplicate_principals():
    system = (0, 0, store.FILE_ALL_ACCESS, store.LOCAL_SYSTEM_SID)
    other = (0, 0, 1, fixtures.ACTOR_SID.casefold())
    expected = (system, system, other, other)
    assert not store.aces_match_expected((system, other), expected, actor_user_sid=fixtures.LOCAL_SYSTEM)
    assert not store.aces_match_expected((system, other), (system, system, other),
                                         actor_user_sid=fixtures.ACTOR_SID)


@pytest.mark.parametrize("kind,actor,removed,code", [
    ("store_parent", fixtures.ACTOR_SID, 1, "RECEIPT_LEDGER_PROVISION_PARENT_NOT_SEALED"),
    ("store_file", fixtures.ACTOR_SID, 1, "RECEIPT_LEDGER_PROVISION_DACL_READBACK"),
    ("witness_parent", fixtures.LOCAL_SYSTEM, 0, "RECEIPT_LEDGER_PROVISION_DACL_READBACK"),
    ("witness_parent", fixtures.LOCAL_SYSTEM, 1, "RECEIPT_LEDGER_PROVISION_DACL_READBACK"),
    ("witness_file", fixtures.LOCAL_SYSTEM, 0, "RECEIPT_LEDGER_PROVISION_DACL_READBACK"),
    ("witness_file", fixtures.LOCAL_SYSTEM, 1, "RECEIPT_LEDGER_PROVISION_DACL_READBACK"),
])
def test_provision_rejects_missing_distinct_ace(kind, actor, removed, code):
    paths = {"store_parent": fixtures.STORE_PARENT, "store_file": fixtures.STORE_PATH,
             "witness_parent": fixtures.WITNESS_PARENT, "witness_file": fixtures.WITNESS_PATH}

    class MissingReadbackACE(CollapsingNativeIO):
        def security(self, handle):
            security = super().security(handle)
            if self.opens[handle]["object"].path == paths[kind]:
                security["aces"] = [row for index, row in enumerate(security["aces"])
                                    if index != removed]
            return security

    native = MissingReadbackACE({"user": actor, "groups": [actor, fixtures.ADMINISTRATORS],
                                "restricted": []})
    sddl = store.store_parent_sddl(daemon_service_sid=fixtures.SERVICE_SID,
                                   actor_user_sid=actor)
    native.seed_directory(fixtures.PREFIX, sddl, actor.casefold())
    native.seed_directory(fixtures.STORE_PARENT, sddl, actor.casefold())
    with pytest.raises(store.ReceiptStoreError) as refused:
        store.provision_receipt_store(
            native=native, parent_path=fixtures.STORE_PARENT, file_name=fixtures.STORE_NAME,
            witness_parent_path=fixtures.WITNESS_PARENT, witness_file_name=fixtures.WITNESS_NAME,
            daemon_service_sid=fixtures.SERVICE_SID, actor_user_sid=actor)
    assert refused.value.code == code
