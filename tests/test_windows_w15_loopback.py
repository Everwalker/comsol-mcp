"""W15 reversible AppContainer loopback exemption: plan/journal/apply/readback/restore.

All lifecycle cases run through the real SCM issuer, ControlDaemon internal host
control path, OperationStore V2 journal and the loopback leaf, against a
SOFTWARE_ONLY executor. The native Firewallapi binding is exercised offline
against emulated DLLs to pin the netfw.h argument order, SID/attribute fidelity
and the opaque-array contract. Nothing here is native Windows acceptance.
"""
from __future__ import annotations

import ctypes as C
from dataclasses import replace
import threading
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_t037_bootstrap as bootstrap
from comsol_mcp import _windows_host_change as changes
from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_broker import SERVICE_CONTROL_STOP, WindowsScmServiceBroker, _SCM_TEST_API_TOKEN
from tests.test_windows_host_change import _grant, _profile, _write_provider
from tests.test_windows_t037_broker import _ScmApi
from tests.test_windows_service_sid_controller import dispatch

WORLD = {"sid_string": "S-1-1-0", "sid_hex": "010100000000000100000000", "attributes": 0}
ADMIN = {"sid_string": "S-1-5-32-544", "sid_hex": "01020000000000052000000020020000", "attributes": 0}
SYSTEM = {"sid_string": "S-1-5-18", "sid_hex": "010100000000000512000000", "attributes": 1}
FOREIGN = {"sid_string": "S-1-15-3-777", "sid_hex": "010200000000000f0300000009030000", "attributes": 0}
BASELINE = [dict(ADMIN), dict(SYSTEM), dict(WORLD)]


@pytest.fixture(autouse=True)
def _close_operation_stores_created_by_the_test(monkeypatch):
    """Close every OperationStore created during a test, including stores left
    behind by an early test failure or by a daemon constructor that raised.
    An unclosed sqlite connection otherwise surfaces as an unraisable
    ResourceWarning blamed on whichever unrelated test runs when GC collects
    it, corrupting the whole suite under -W error.  Closing an
    already-closed store is a no-op."""
    created = []
    real_init = OperationStore.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(OperationStore, "__init__", tracking_init)
    try:
        yield
    finally:
        while created:
            created.pop().close()


class LoopbackHost:
    """Software-only stand-in for the machine-wide exemption list."""

    def __init__(self, entries, *, store=None):
        self.state = [dict(item) for item in entries]
        self.set_calls = []
        self.store = store
        self.fault = None
        self.reads = 0
        self.poison_read_at = None

    def externally_set(self, entries):
        self.state = [dict(item) for item in entries]

    def poison_read_after(self, offset: int) -> None:
        """Make the read exactly offset reads ahead return one extra foreign entry."""
        self.poison_read_at = self.reads + offset

    def _loopback_get(self):
        self.reads += 1
        if self.poison_read_at == self.reads:
            return [dict(item) for item in self.state] + [dict(FOREIGN)]
        return [dict(item) for item in self.state]

    def _loopback_set(self, entries):
        if self.fault == "set_raise":
            raise OSError("Firewallapi raised after the effect boundary")
        if self.store is not None:
            rows = self.store.db.execute(
                "SELECT phase,baseline_json,state FROM host_control_admissions "
                "ORDER BY rowid").fetchall()
            assert rows, "the durable admission must exist before any native effect"
            for phase, baseline_json, state in rows:
                durable = json.loads(baseline_json)
                assert durable["loopback_baseline"]["entries"] == BASELINE, (
                    "the complete original baseline (SIDs and attributes) must be journaled first")
            phase, _, state = rows[-1]
            assert state in {"ADMITTED", f"{phase}_STEP_INTENT:0"}
            events = [json.loads(row[0])["event"] for row in self.store.db.execute(
                "SELECT metadata FROM job_events WHERE event='HostControlMutationJournalV2' ORDER BY id")]
            assert events and events[-1] == f"{phase}_STEP_INTENT"
        self.set_calls.append([dict(item) for item in entries])
        self.state = [dict(item) for item in entries]


def loopback_manifest(profile, *, sid=None, operation="CREATE"):
    policy = profile.windows_isolation
    return {
        "action_id": "loopback-exempt", "resource_kind": "windows_loopback_exemption",
        "resource_name": "ComsolHost", "operation": operation,
        "desired": {"schema": loopback.DESIRED_SCHEMA, "service_name": policy.service_name,
                    "appcontainer_sid": sid or policy.appcontainer_sid,
                    "profile_id": profile.applied_policy_id,
                    "policy_sha256": resources._sha256(policy.as_dict())},
        "baseline_identity": None, "baseline_sha256": None, "backup_path": None, "backup_sha256": None,
    }


def loopback_plan(profile, **kwargs):
    return resources.build_host_change_plan(
        profile, change_manifest=[loopback_manifest(profile, **kwargs)], operator_inputs={})


def environment(tmp_path, monkeypatch, baseline=BASELINE):
    profile = _profile()
    plan = loopback_plan(profile)
    store = OperationStore(tmp_path / "operations.sqlite")
    host = LoopbackHost(baseline, store=store)
    provider = _write_provider(tmp_path / "provider", profile,
                               [_grant(profile, "host.change.apply", "apply-once", plan.sha256, phase="APPLY")])
    authority = ProjectAuthority(store, workspace_root=tmp_path,
                                 permission_provider=lambda: {"host_control", "inspect"},
                                 grant_ceiling={"host_control", "inspect"}, authorization_verifier=provider)
    monkeypatch.setattr(authority, "authorize_operation",
                        lambda project_id, permission: {"project_id": project_id, "workspace": profile.root.path,
                                                        "policy": {"permissions": [permission]}})
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=host, token=changes._SOFTWARE_TEST_TOKEN)
    daemon = ControlDaemon.__new__(ControlDaemon)
    daemon.store = store
    daemon.project_authority = authority
    wrapper = WindowsT037ProfileV2(profile, "a" * 64, {"device": 1, "inode": 2}, "SOFTWARE_FIXTURE_ONLY")
    daemon._windows_t037_profile = wrapper
    daemon._windows_t037_profile_path = "public-profile"
    daemon._retained_host_control_executors = {}
    monkeypatch.setattr("comsol_mcp._windows_t037.load_trusted_profile", lambda path: wrapper)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        classmethod(lambda cls, **kw: executor))
    return (profile, plan, None, None, host, store, provider, authority, executor, daemon, wrapper)

def restore_grant(profile, plan, receipt, baseline_entries, ref="restore-once", *, no_op=False):
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    target = loopback.target_entry(profile.windows_isolation)
    body = {"schema": loopback.RESTORE_BODY_SCHEMA, "source_plan_sha256": plan.sha256,
            "source_receipt_sha256": receipt.receipt_sha256, "profile_sha256": profile.sha256,
            "resource_key": action["resource_key"], "operation": "RESTORE_BASELINE",
            "baseline_sha256": loopback.config_sha(baseline_entries),
            "expected_current_config_sha256": (loopback.config_sha(baseline_entries) if no_op
                                               else loopback.config_sha(baseline_entries + [target])),
            "acceptance_target": "FULL_LIST_READBACK_EXACT"}
    return _grant(profile, "host.change.restore", ref, loopback.digest(body), phase="RESTORE",
                  source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)


def with_restore_provider(env, tmp_path, name, grant):
    profile, plan, _, _, host, store, _, authority, executor, daemon, wrapper = env
    provider = _write_provider(tmp_path / name, profile, [grant])
    authority.authorization_verifier = provider
    executor.provider = provider
    return (profile, plan, None, None, host, store, provider, authority, executor, daemon, wrapper)


def journal_events(store):
    return [json.loads(row[0])["event"] for row in store.db.execute(
        "SELECT metadata FROM job_events WHERE event='HostControlMutationJournalV2' ORDER BY id")]


def present_baseline(profile):
    """A nonempty baseline where the trusted AppContainer SID is already exempted
    with nonzero inherited attributes at a non-last position."""
    target = loopback.target_entry(profile.windows_isolation)
    return [dict(ADMIN), {**target, "attributes": 0x80000001}, dict(SYSTEM), dict(WORLD)]


def tamper_apply_leaf(store, mutate):
    """Mutate the durable APPLY leaf and recompute its hash column, so only the
    content-bound leaf validation can remain the defence."""
    stored = json.loads(store.db.execute(
        "SELECT baseline_json FROM host_control_admissions WHERE phase='APPLY'").fetchone()[0])
    mutate(stored)
    encoded = loopback.canonical(stored)
    with store.lock:
        store.db.execute("UPDATE host_control_admissions SET baseline_json=?, baseline_sha256=? "
                         "WHERE phase='APPLY'", (encoded, loopback.digest(stored)))
        store.db.commit()


def test_apply_persists_exact_baseline_before_the_set_effect(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, _ = env
    result = dispatch(env)
    assert "error" not in result, repr(result.get("error"))
    receipt = result["result"]
    target = loopback.target_entry(profile.windows_isolation)
    assert host.state == BASELINE + [target]
    assert host.set_calls[0] == BASELINE + [target]
    assert journal_events(store) == ["APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED"]
    admission = store.db.execute("SELECT baseline_json,state FROM host_control_admissions").fetchone()
    assert admission[1] == "APPLIED"
    assert json.loads(admission[0])["loopback_baseline"]["entries"] == BASELINE
    assert receipt.actions[0]["prior_resource_sha256"] == loopback.config_sha(BASELINE)
    assert receipt.actions[0]["created_resource_sha256"] == loopback.config_sha(BASELINE + [target])
    operation = store.db.execute("SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()
    assert json.loads(operation[0])["host_change_state"] == "APPLIED_EXACT_LIST_READBACK_VERIFIED"
    assert not daemon._retained_host_control_executors


def test_restore_returns_the_exact_ordered_baseline(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    env2 = with_restore_provider(env, tmp_path, "restore-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    assert host.state == BASELINE
    assert host.set_calls[-1] == BASELINE
    assert restored["result"]["host_change_state"] == "RESTORED_EXACT_BASELINE_READBACK_VERIFIED"
    assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    assert not daemon._retained_host_control_executors
    env2[6].close()


def test_restore_after_process_restart_uses_only_the_durable_journal(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    store.close()
    reopened = OperationStore(tmp_path / "operations.sqlite")
    host_after_restart = LoopbackHost(host.state)
    restore_provider = _write_provider(tmp_path / "restart-provider", profile,
                                       [restore_grant(profile, plan, receipt, BASELINE)])
    authority2 = ProjectAuthority(reopened, workspace_root=tmp_path,
                                  permission_provider=lambda: {"host_control", "inspect"},
                                  grant_ceiling={"host_control", "inspect"},
                                  authorization_verifier=restore_provider)
    monkeypatch.setattr(authority2, "authorize_operation",
                        lambda project_id, permission: {"project_id": project_id, "workspace": profile.root.path,
                                                        "policy": {"permissions": [permission]}})
    executor2 = changes.WindowsHostChangeExecutor._for_software_test(
        store=reopened, authority=authority2, profile=profile, api=host_after_restart,
        token=changes._SOFTWARE_TEST_TOKEN)
    daemon.project_authority = authority2
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        classmethod(lambda cls, **kw: executor2))
    env2 = (profile, plan, None, None, host_after_restart, reopened, restore_provider, authority2,
            executor2, daemon, wrapper)
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    assert host_after_restart.state == BASELINE
    assert restored["result"]["host_change_state"] == "RESTORED_EXACT_BASELINE_READBACK_VERIFIED"
    reopened.close()
    restore_provider.close()


def test_failed_readback_keeps_effect_and_fences_replay(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, _, _, _, host, store, _, _, _, daemon, _ = env
    target = loopback.target_entry(profile.windows_isolation)
    # Reads are 1) the baseline capture, 2) the pre-Set re-read, 3) the readback.
    host.poison_read_after(3)
    first = dispatch(env)
    assert "error" in first and first["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert first["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_READBACK_MISMATCH"
    assert host.state == BASELINE + [target]
    assert len(host.set_calls) == 1
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "UNKNOWN"
    assert store.db.execute("SELECT state FROM host_control_admissions").fetchone()[0] == "RECOVERY_REQUIRED"
    assert "RECOVERY_REQUIRED" in journal_events(store)
    operation_result = store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()[0]
    recorded = json.loads(operation_result)
    assert recorded["loopback_compensation_state"] == "EFFECT_PRESENT_RECOVERY_REQUIRED"
    assert recorded["execution_state"] == "UNKNOWN" and recorded["safe_retry"] is False
    second = dispatch(env)
    assert "error" in second and second["error"].code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
    assert len(host.set_calls) == 1 and host.state == BASELINE + [target]


def test_apply_refuses_the_set_when_the_live_list_drifts_before_it(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    _, _, _, _, host, store, _, _, _, daemon, _ = env
    # The 2nd read is the re-observation immediately before Set.
    host.poison_read_after(2)
    first = dispatch(env)
    assert "error" in first and first["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert first["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT"
    assert first["error"].details["write_attempted"] is False
    assert host.set_calls == [] and host.state == BASELINE
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "UNKNOWN"
    assert store.db.execute("SELECT state FROM host_control_admissions").fetchone()[0] == "RECOVERY_REQUIRED"
    assert journal_events(store) == ["APPLY_STEP_INTENT", "RECOVERY_REQUIRED"]
    recorded = json.loads(store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()[0])
    assert recorded["cause_code"] == "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT"
    assert recorded["loopback_compensation_state"] == "INTERFERENCE_PRESERVED"
    assert recorded["loopback_write_attempted"] is False
    second = dispatch(env)
    assert "error" in second and second["error"].code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
    assert host.set_calls == [] and host.state == BASELINE


def test_write_failure_keeps_unknown_without_compensating_when_effect_took(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, provider, authority, executor, daemon, wrapper = env
    target = loopback.target_entry(profile.windows_isolation)

    calls = []

    def applied_then_raise(entries):
        host.set_calls.append([dict(item) for item in entries])
        host.state = [dict(item) for item in entries]
        calls.append(len(host.set_calls))
        if len(calls) == 1:
            raise OSError("Set completed in the OS then the binding raised")

    host._loopback_set = applied_then_raise
    first = dispatch(env)
    assert "error" in first and first["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert first["error"].safe_retry is False
    assert first["error"].details["cause_code"] == "OSError"
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "UNKNOWN"
    operation_result = json.loads(store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()[0])
    assert operation_result["loopback_compensation_state"] == "NOT_ATTEMPTED"
    assert operation_result["loopback_write_attempted"] is True
    assert host.state == BASELINE + [target]
    assert len(host.set_calls) == 1


def test_native_set_hresult_canonicalizes_into_the_durable_unknown_result(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    _, _, _, _, host, store, _, _, _, _, _ = env

    def native_failure(entries):
        # Mirrors the real native failure: the field carries the uint32 while
        # its message contains descriptive text that must not be persisted.
        raise loopback.LoopbackApiError(
            "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE",
            "NetworkIsolationSetAppContainerConfig failed with DWORD status 0x8007042A",
            hresult=0x8007042A)

    host._loopback_set = native_failure
    first = dispatch(env)
    assert "error" in first and first["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert first["error"].safe_retry is False
    assert first["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE"
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "UNKNOWN"
    raw = store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()[0]
    recorded = json.loads(raw)
    assert recorded["cause_code"] == "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE"
    assert recorded["hresult"] == "0x8007042A"
    assert recorded["execution_state"] == "UNKNOWN" and recorded["safe_retry"] is False
    assert recorded["host_change_state"] == "RECOVERY_REQUIRED"
    assert recorded["loopback_write_attempted"] is True
    assert recorded["loopback_compensation_state"] == "NOT_ATTEMPTED"
    # The durable record carries only the canonical integer, never the
    # exception message or any other cause text.
    assert "DWORD" not in raw and "failed with" not in raw
    assert host.state == BASELINE and host.set_calls == []


class _UnknownResultExecutor:
    software_only = True


@pytest.mark.parametrize("hresult,canonical", [
    (0x8007042A, "0x8007042A"),
    (-2147023830, "0x8007042A"),
    (0x80070005, "0x80070005"),
    (-2147024891, "0x80070005"),
    (5, "0x00000005"),  # Firewallapi ERROR_ACCESS_DENIED observed in Session 0.
    (0, "0x00000000"),
    (-2**31, "0x80000000"),
    (2**32 - 1, "0xFFFFFFFF"),
])
def test_unknown_result_canonicalizes_signed_and_unsigned_hresult(hresult, canonical):
    cause = loopback.LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_FAILURE",
                                      "NetworkIsolationSetAppContainerConfig failed",
                                      hresult=hresult)
    result = loopback._unknown_result(_UnknownResultExecutor(), "APPLY", cause=cause,
                                      compensation="NO_EFFECT_CONFIRMED")
    assert result["hresult"] == canonical
    assert result["cause_code"] == "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE"
    # Only the masked integer is emitted; no cause message text can leak.
    assert "failed" not in json.dumps(result)


@pytest.mark.parametrize("hresult", [None, True, 1.0, "0x8007042A", 2**32, -2**31 - 1])
def test_unknown_result_omits_absent_or_malformed_hresult(hresult):
    cause = loopback.LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_FAILURE",
                                      "failed", hresult=hresult)
    result = loopback._unknown_result(_UnknownResultExecutor(), "APPLY", cause=cause,
                                      compensation=None)
    assert "hresult" not in result
    assert result["cause_code"] == "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE"
    assert result["execution_state"] == "UNKNOWN" and result["safe_retry"] is False


def test_unknown_result_ignores_hresult_carried_by_a_non_loopback_cause():
    cause = ExecutionContractError("HOST_CHANGE_LOOPBACK_READBACK_MISMATCH", "readback differs")
    cause.hresult = 0x8007042A
    result = loopback._unknown_result(_UnknownResultExecutor(), "RESTORE", cause=cause,
                                      compensation=None)
    assert "hresult" not in result
    assert result["cause_code"] == "HOST_CHANGE_LOOPBACK_READBACK_MISMATCH"
    assert result["operation"] == "host.change.restore"


def test_restore_refuses_external_drift_without_effects(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)
    host.externally_set(BASELINE + [target, dict(FOREIGN)])
    env2 = with_restore_provider(env, tmp_path, "drift-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RESTORE_DRIFT"
    assert len(host.set_calls) == 1
    assert host.state == BASELINE + [target, dict(FOREIGN)]
    assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_restore_refuses_the_set_when_the_live_list_drifts_before_it(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)
    # Restore reads are 1) the preflight compare and 2) the re-read before Set.
    host.poison_read_after(2)
    env2 = with_restore_provider(env, tmp_path, "pre-effect-drift-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert restored["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT"
    assert restored["error"].details["write_attempted"] is False
    assert len(host.set_calls) == 1 and host.state == BASELINE + [target]
    assert store.db.execute(
        "SELECT state FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == "RECOVERY_REQUIRED"
    assert "RESTORE_STEP_READBACK_VERIFIED" not in journal_events(store)
    env2[6].close()


def test_restore_still_lands_on_baseline_when_its_readback_fails(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    receipt = applied["result"]
    # Restore reads are 1) preflight, 2) re-read before Set, 3) post-Set readback.
    host.poison_read_after(3)
    env2 = with_restore_provider(env, tmp_path, "restore-readback-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert restored["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_READBACK_MISMATCH"
    assert restored["error"].details["compensation_state"] == "BASELINE_RESTORED_VERIFIED"
    assert host.state == BASELINE
    assert len(host.set_calls) == 2 and host.set_calls[-1] == BASELINE
    assert store.db.execute(
        "SELECT state FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == "RECOVERY_REQUIRED"
    assert "RESTORE_STEP_READBACK_VERIFIED" not in journal_events(store)
    recorded = json.loads(store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.restore'").fetchone()[0])
    assert recorded["loopback_compensation_state"] == "BASELINE_RESTORED_VERIFIED"
    assert recorded["execution_state"] == "UNKNOWN" and recorded["safe_retry"] is False
    again = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in again and again["error"].code == "HOST_CHANGE_LOOPBACK_ALREADY_RESTORED"
    assert len(host.set_calls) == 2 and host.state == BASELINE
    env2[6].close()


@pytest.mark.parametrize("variant", ["already_restored", "reordered"])
def test_restore_refuses_states_that_are_not_the_applied_effect(tmp_path, monkeypatch, variant):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)
    if variant == "already_restored":
        host.externally_set(BASELINE)
        code = "HOST_CHANGE_LOOPBACK_ALREADY_RESTORED"
    else:
        host.externally_set([BASELINE[1], BASELINE[0], BASELINE[2], target])
        code = "HOST_CHANGE_LOOPBACK_RESTORE_DRIFT"
    env2 = with_restore_provider(env, tmp_path, f"provider-{variant}",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == code
    assert len(host.set_calls) == 1
    assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_apply_no_op_admits_and_never_writes_when_the_sid_is_already_exempted(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    _, _, _, _, host, store, _, _, _, daemon, _ = env
    result = dispatch(env)
    assert "error" not in result, repr(result.get("error"))
    receipt = result["result"]
    assert host.set_calls == [] and host.state == present
    assert journal_events(store) == ["APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED"]
    admission = store.db.execute("SELECT baseline_json,state FROM host_control_admissions").fetchone()
    assert admission[1] == "APPLIED"
    durable = json.loads(admission[0])
    assert durable["loopback_apply_mode"] == loopback.MODE_NO_OP_PREEXISTING
    assert durable["loopback_baseline"]["entries"] == present
    assert receipt.actions[0]["prior_resource_sha256"] == loopback.config_sha(present)
    assert receipt.actions[0]["created_resource_sha256"] == loopback.config_sha(present)
    assert receipt.actions[0]["prior_backup_path"] is None
    recorded = json.loads(store.db.execute(
        "SELECT result FROM operations WHERE operation='host.change.apply'").fetchone()[0])
    assert recorded["host_change_state"] == loopback.APPLY_NO_OP_STATE
    assert recorded["loopback_set_performed"] is False
    assert not daemon._retained_host_control_executors


def test_no_op_restore_revalidates_the_exact_list_without_any_write(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    plan, host, store, daemon = env[1], env[4], env[5], env[9]
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    env2 = with_restore_provider(env, tmp_path, "noop-restore-provider",
                                 restore_grant(profile, plan, receipt, present, no_op=True))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    # No Set happened in either phase, so the pre-existing exemption and every
    # other principal's entry keep their original SIDs, attributes and order.
    assert host.set_calls == [] and host.state == present
    assert restored["result"]["host_change_state"] == loopback.RESTORE_NO_OP_STATE
    assert restored["result"]["loopback_set_performed"] is False
    assert journal_events(store)[-1] == "RESTORE_STEP_READBACK_VERIFIED"
    assert store.db.execute(
        "SELECT state FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == "RESTORED"
    assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    assert not daemon._retained_host_control_executors
    env2[6].close()


def test_no_op_apply_refuses_when_the_live_list_drifts_before_verification(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    _, _, _, _, host, store, _, _, _, daemon, _ = env
    # The 2nd read is the verification re-read after the journaled intent.
    host.poison_read_after(2)
    first = dispatch(env)
    assert "error" in first and first["error"].code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert first["error"].details["cause_code"] == "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT"
    assert first["error"].details["write_attempted"] is False
    assert host.set_calls == [] and host.state == present
    assert store.db.execute("SELECT status FROM jobs").fetchone()[0] == "UNKNOWN"
    assert store.db.execute("SELECT state FROM host_control_admissions").fetchone()[0] == "RECOVERY_REQUIRED"
    assert journal_events(store) == ["APPLY_STEP_INTENT", "RECOVERY_REQUIRED"]
    second = dispatch(env)
    assert "error" in second and second["error"].code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
    assert host.set_calls == [] and host.state == present


@pytest.mark.parametrize("variant", ["foreign_added", "target_reordered", "target_removed"])
def test_no_op_restore_refuses_any_deviation_without_touching_the_list(tmp_path, monkeypatch, variant):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    plan, host, store = env[1], env[4], env[5]
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    if variant == "foreign_added":
        drift = present + [dict(FOREIGN)]
    elif variant == "target_reordered":
        drift = [present[0], present[2], present[3], present[1]]
    else:
        drift = [dict(present[0]), dict(present[2]), dict(present[3])]
    host.externally_set(drift)
    env2 = with_restore_provider(env, tmp_path, f"noop-drift-{variant}",
                                 restore_grant(profile, plan, receipt, present, no_op=True))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RESTORE_DRIFT"
    assert host.set_calls == [] and host.state == drift
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_no_op_restore_after_process_restart_uses_only_the_durable_journal(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    plan, host, store, daemon, wrapper = env[1], env[4], env[5], env[9], env[10]
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    store.close()
    reopened = OperationStore(tmp_path / "operations.sqlite")
    host_after_restart = LoopbackHost(host.state)
    restore_provider = _write_provider(tmp_path / "noop-restart-provider", profile,
                                       [restore_grant(profile, plan, receipt, present, no_op=True)])
    authority2 = ProjectAuthority(reopened, workspace_root=tmp_path,
                                  permission_provider=lambda: {"host_control", "inspect"},
                                  grant_ceiling={"host_control", "inspect"},
                                  authorization_verifier=restore_provider)
    monkeypatch.setattr(authority2, "authorize_operation",
                        lambda project_id, permission: {"project_id": project_id, "workspace": profile.root.path,
                                                        "policy": {"permissions": [permission]}})
    executor2 = changes.WindowsHostChangeExecutor._for_software_test(
        store=reopened, authority=authority2, profile=profile, api=host_after_restart,
        token=changes._SOFTWARE_TEST_TOKEN)
    daemon.project_authority = authority2
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        classmethod(lambda cls, **kw: executor2))
    env2 = (profile, plan, None, None, host_after_restart, reopened, restore_provider, authority2,
            executor2, daemon, wrapper)
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    assert host_after_restart.set_calls == [] and host_after_restart.state == present
    assert restored["result"]["host_change_state"] == loopback.RESTORE_NO_OP_STATE
    reopened.close()
    restore_provider.close()


def test_restore_refuses_an_apply_leaf_with_the_target_injected_into_its_baseline(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)

    def inject(stored):
        entries = [dict(item) for item in stored["loopback_baseline"]["entries"]]
        entries.insert(1, dict(target))
        stored["loopback_baseline"] = {"schema": loopback.BASELINE_SCHEMA, "entries": entries,
                                       "baseline_sha256": loopback.config_sha(entries)}

    tamper_apply_leaf(store, inject)
    env2 = with_restore_provider(env, tmp_path, "inject-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CONTROL_JOURNAL_CORRUPT"
    assert len(host.set_calls) == 1 and host.state == BASELINE + [target]
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_no_op_restore_refuses_an_apply_leaf_relabelled_to_add_target(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    plan, host, store = env[1], env[4], env[5]
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    tamper_apply_leaf(store, lambda stored: stored.update(
        {"loopback_apply_mode": loopback.MODE_ADD_TARGET}))
    env2 = with_restore_provider(env, tmp_path, "relabel-provider",
                                 restore_grant(profile, plan, receipt, present, no_op=True))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CONTROL_JOURNAL_CORRUPT"
    assert host.set_calls == [] and host.state == present
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_no_op_restore_refuses_a_re_signed_receipt_that_adopts_the_preexisting_entry(tmp_path, monkeypatch):
    profile = _profile()
    present = present_baseline(profile)
    env = environment(tmp_path, monkeypatch, baseline=present)
    plan, host, store = env[1], env[4], env[5]
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)
    claimed = [dict(item) if item["sid_hex"] != target["sid_hex"] else dict(target) for item in present]
    forged_row = dict(receipt.actions[0],
                      prior_resource_sha256=loopback.config_sha(claimed),
                      created_resource_sha256=loopback.config_sha(claimed))
    forged_sha = loopback.digest({"schema": loopback.RECEIPT_SCHEMA, "plan_sha256": plan.sha256,
                                  "host_id": profile.host_id, "platform": "windows",
                                  "actions": [forged_row]})
    forged = resources.AppliedHostChangeReceipt(plan.sha256, profile.host_id, "windows",
                                                (forged_row,), forged_sha)
    env2 = with_restore_provider(env, tmp_path, "forged-receipt-provider",
                                 restore_grant(profile, plan, forged, present, no_op=True))
    restored = dispatch(env2, "RESTORE", forged, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH"
    assert host.set_calls == [] and host.state == present
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    env2[6].close()


def test_restore_still_honours_a_legacy_apply_leaf_without_the_effect_mode_field(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    target = loopback.target_entry(profile.windows_isolation)

    def strip(stored):
        assert stored["loopback_apply_mode"] == loopback.MODE_ADD_TARGET
        del stored["loopback_apply_mode"]

    tamper_apply_leaf(store, strip)
    env2 = with_restore_provider(env, tmp_path, "legacy-leaf-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" not in restored, repr(restored.get("error"))
    assert host.state == BASELINE and host.set_calls[-1] == BASELINE
    assert restored["result"]["host_change_state"] == "RESTORED_EXACT_BASELINE_READBACK_VERIFIED"
    assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    env2[6].close()


def test_restore_refuses_a_tampered_durable_baseline(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    receipt = applied["result"]
    stored = json.loads(store.db.execute(
        "SELECT baseline_json FROM host_control_admissions WHERE phase='APPLY'").fetchone()[0])
    tampered = [dict(ADMIN), {**SYSTEM, "attributes": 9}, dict(WORLD)]
    stored["loopback_baseline"] = {"schema": loopback.BASELINE_SCHEMA, "entries": tampered,
                                   "baseline_sha256": loopback.config_sha(tampered)}
    with store.lock:
        store.db.execute("UPDATE host_control_admissions SET baseline_json=? WHERE phase='APPLY'",
                         (loopback.canonical(stored),))
        store.db.commit()
    env2 = with_restore_provider(env, tmp_path, "tamper-provider",
                                 restore_grant(profile, plan, receipt, BASELINE))
    restored = dispatch(env2, "RESTORE", receipt, "restore-once")
    assert "error" in restored and restored["error"].code == "HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH"
    assert len(host.set_calls) == 1
    assert host.state == BASELINE + [loopback.target_entry(profile.windows_isolation)]
    env2[6].close()


def test_plan_scope_rejections():
    profile = _profile()
    with pytest.raises(ExecutionContractError) as mismatch:
        loopback_plan(profile, sid="S-1-15-3-999")
    assert mismatch.value.code == "HOST_CHANGE_LOOPBACK_PROFILE_MISMATCH"
    wfp = {"action_id": "filter-a", "resource_kind": "wfp_filter", "resource_name": "server-loopback",
           "operation": "CREATE",
           "desired": {"filter_key": "{33333333-3333-4333-8333-333333333333}",
                       "provider_key": "{11111111-1111-4111-8111-111111111111}",
                       "sublayer_key": "{22222222-2222-4222-8222-222222222222}", "action": "PERMIT",
                       "grant_sha256": resources._sha256(profile.windows_isolation.wfp_grants[0].as_dict())},
           "baseline_identity": None, "baseline_sha256": None, "backup_path": None, "backup_sha256": None}
    mixed = resources.build_host_change_plan(
        profile, change_manifest=[loopback_manifest(profile), wfp], operator_inputs={})
    with pytest.raises(ExecutionContractError) as mixed_error:
        changes._normalize_supported_actions(mixed, profile)
    assert mixed_error.value.code == "HOST_CHANGE_LOOPBACK_MIXED_PLAN"
    update_document = dict(loopback_manifest(profile, operation="UPDATE"),
                           baseline_identity={"marker": "previous"}, baseline_sha256="e" * 64,
                           backup_path=profile.root.path + "\\backup", backup_sha256="f" * 64)
    updated = resources.build_host_change_plan(profile, change_manifest=[update_document], operator_inputs={})
    with pytest.raises(ExecutionContractError) as update_error:
        changes._normalize_supported_actions(updated, profile)
    assert update_error.value.code == "HOST_CHANGE_LOOPBACK_OPERATION_UNSUPPORTED"


def bootstrap_document(profile, wrapper, plan, phase, ref, receipt=None):
    """One closed SCM Bootstrap request document, exactly as the service reads it."""
    return json.dumps({
        "schema": bootstrap.SCHEMA, "service_name": wrapper.service_name,
        "profile_source_sha256": wrapper.source_sha256, "host_profile_sha256": profile.sha256,
        "project_id": profile.project_id, "phase": phase, "authorization_ref": ref,
        "plan": {"payload_json": plan.payload_json, "sha256": plan.sha256},
        "receipt": (None if receipt is None else {
            "plan_sha256": receipt.plan_sha256, "host_id": receipt.host_id,
            "platform": receipt.platform, "actions": [dict(item) for item in receipt.actions],
            "receipt_sha256": receipt.receipt_sha256})}, sort_keys=True).encode()


def test_bootstrap_scm_lane_applies_and_restores_loopback_through_the_daemon(tmp_path, monkeypatch):
    """Full SCM Bootstrap parse plus queued daemon apply and baseline restore."""
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, authority, executor, daemon, wrapper = env
    target = loopback.target_entry(profile.windows_isolation)
    daemon.queue = ThreadPoolExecutor(max_workers=1)
    daemon._dispatch_condition = threading.Condition()
    daemon._closing = False
    daemon._control_dispatch_inflight = 0
    daemon._scoped_host_provider = env[6]
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: bootstrap_document(
            profile, wrapper, plan, "APPLY", "apply-once"))
        applied = bootstrap.submit_bootstrap(daemon, runtime, "loopback-apply-request").result(timeout=10)
        receipt = applied
        assert type(receipt) is resources.AppliedHostChangeReceipt
        assert host.state == BASELINE + [target] and len(host.set_calls) == 1
        restore_env = with_restore_provider(env, tmp_path, "bootstrap-restore-provider",
                                            restore_grant(profile, plan, receipt, BASELINE))
        daemon._scoped_host_provider = restore_env[6]
        document = bootstrap_document(profile, wrapper, plan, "RESTORE", "restore-once", receipt)
        # The bootstrap parser must accept the exact applied receipt, including
        # its non-null baseline prior hash, and mint no replacement receipt.
        parsed = bootstrap.parse_bootstrap(document, wrapper)
        assert parsed.receipt.receipt_sha256 == receipt.receipt_sha256
        monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: document)
        restored = bootstrap.submit_bootstrap(daemon, runtime, "loopback-restore-request").result(timeout=10)
        holder["restored"] = restored
        restore_env[6].close()
        assert runtime.service_name == profile.windows_isolation.service_name
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        WindowsScmServiceBroker._for_software_test(
            profile.windows_isolation.service_name, service_main, api=scm,
            token=_SCM_TEST_API_TOKEN).run()
    finally:
        daemon.queue.shutdown(wait=True)
    assert host.state == BASELINE and host.set_calls[-1] == BASELINE and len(host.set_calls) == 2
    assert holder["restored"]["host_change_state"] == "RESTORED_EXACT_BASELINE_READBACK_VERIFIED"
    assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    assert not daemon._retained_host_control_executors


def test_bootstrap_restore_refuses_a_sequence_shaped_loopback_receipt_row(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    profile, plan, _, _, host, store, _, _, _, daemon, wrapper = env
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    receipt = applied["result"]
    row = dict(receipt.actions[0])
    row["prior_resource_sha256"] = None
    document = json.dumps({
        "schema": bootstrap.SCHEMA, "service_name": wrapper.service_name,
        "profile_source_sha256": wrapper.source_sha256, "host_profile_sha256": profile.sha256,
        "project_id": profile.project_id, "phase": "RESTORE", "authorization_ref": "restore-once",
        "plan": {"payload_json": plan.payload_json, "sha256": plan.sha256},
        "receipt": {"plan_sha256": receipt.plan_sha256, "host_id": receipt.host_id,
                    "platform": receipt.platform, "actions": [row],
                    "receipt_sha256": receipt.receipt_sha256}}, sort_keys=True).encode()
    with pytest.raises(ExecutionContractError) as refused:
        bootstrap.parse_bootstrap(document, wrapper)
    assert refused.value.code == "HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH"
    assert len(host.set_calls) == 1 and host.state == BASELINE + [loopback.target_entry(
        profile.windows_isolation)]
    assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0


class _NativeFunction:
    def __init__(self, callback, name):
        self.callback, self.name = callback, name
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.callback(*args)


class _NativeDll:
    def __init__(self, name, functions, accessed):
        self.name, self.functions, self.accessed = name, functions, accessed

    def __getattr__(self, item):
        self.accessed.append((self.name, item))
        if item in self.functions:
            return self.functions[item]
        raise AttributeError(f"{self.name}:{item} is unavailable")


class _FirewallapiEmulation:
    """Emulated netfw.h surface over real ctypes memory (no Windows required)."""

    def __init__(self, entries):
        self.state = [dict(item) for item in entries]
        self.keepalive = []
        self.set_arguments = []

    @staticmethod
    def _length(address):
        return 8 + 4 * C.string_at(address, 2)[1]

    def get(self, count, array_ref):
        buffers, rows = [], []
        for item in self.state:
            raw = bytes.fromhex(item["sid_hex"])
            buffer = C.create_string_buffer(raw, len(raw))
            buffers.append(buffer)
            rows.append(loopback._SidAttributes(C.addressof(buffer), item["attributes"]))
        array = (loopback._SidAttributes * len(rows))(*rows) if rows else None
        self.keepalive.append((buffers, array))
        count.value = len(rows)
        if array is not None:
            C.cast(array_ref, C.POINTER(C.POINTER(loopback._SidAttributes)))[0] = array
        return 0

    def set(self, count, array):
        self.set_arguments.append(count)
        entries = []
        for index in range(count):
            item = array[index]
            raw = C.string_at(item.Sid, self._length(item.Sid))
            entries.append({"sid_string": loopback.sid_text_from_bytes(raw), "sid_hex": raw.hex(),
                            "attributes": item.Attributes})
        self.state = entries
        return 0

    def is_valid_sid(self, address):
        return 1

    def length_sid(self, address):
        return self._length(address)


def test_firewallapi_argument_order_sid_fidelity_and_opaque_retention(monkeypatch):
    emulation = _FirewallapiEmulation([dict(ADMIN), dict(SYSTEM)])
    accessed = []
    functions = {
        "Firewallapi.dll": {
            "NetworkIsolationGetAppContainerConfig": _NativeFunction(emulation.get, "get"),
            "NetworkIsolationSetAppContainerConfig": _NativeFunction(emulation.set, "set")},
        "advapi32.dll": {"IsValidSid": _NativeFunction(emulation.is_valid_sid, "IsValidSid"),
                         "GetLengthSid": _NativeFunction(emulation.length_sid, "GetLengthSid")},
    }
    monkeypatch.setattr(C, "WinDLL",
                        lambda name, **kwargs: _NativeDll(name, functions[name], accessed),
                        raising=False)
    with pytest.raises(loopback.LoopbackApiError) as gate:
        loopback.FirewallapiLoopbackApi()
    assert gate.value.code == "HOST_CHANGE_LOOPBACK_WINDOWS_REQUIRED"
    api = loopback.FirewallapiLoopbackApi.__new__(loopback.FirewallapiLoopbackApi)
    api._bind()
    assert api.get_config.argtypes == (C.POINTER(loopback.DWORD), C.POINTER(C.POINTER(loopback._SidAttributes)))
    assert api.set_config.argtypes == (loopback.DWORD, C.POINTER(loopback._SidAttributes))
    assert api.get_config.restype is loopback.DWORD
    assert api.set_config.restype is loopback.DWORD
    assert api.read() == [dict(ADMIN), dict(SYSTEM)]
    assert len(api.keepalive) == 1
    target = loopback.target_entry(_profile().windows_isolation)
    api.write([dict(ADMIN), dict(SYSTEM), target])
    assert emulation.set_arguments == [3]
    assert api.read() == [dict(ADMIN), dict(SYSTEM), target]
    assert api.keepalive[0][1] is not None
    assert not any(item == "CoTaskMemFree" for _, item in accessed)


@pytest.mark.parametrize("status", [5, 0x80070005, 0xFFFFFFFF])
def test_firewallapi_dword_failure_preserves_exact_status(status):
    api = loopback.FirewallapiLoopbackApi.__new__(loopback.FirewallapiLoopbackApi)
    with pytest.raises(loopback.LoopbackApiError) as caught:
        api._hresult(status, "NetworkIsolationSetAppContainerConfig")
    assert caught.value.code == "HOST_CHANGE_LOOPBACK_NATIVE_FAILURE"
    assert caught.value.hresult == status


@pytest.mark.parametrize("status", [True, -1, 2**32, "5"])
def test_firewallapi_rejects_invalid_dword_status(status):
    api = loopback.FirewallapiLoopbackApi.__new__(loopback.FirewallapiLoopbackApi)
    with pytest.raises(loopback.LoopbackApiError) as caught:
        api._hresult(status, "NetworkIsolationSetAppContainerConfig")
    assert caught.value.code == "HOST_CHANGE_LOOPBACK_NATIVE_RETURN"


def test_sid_codec_matches_the_memory_layout():
    assert loopback.sid_bytes_from_text("S-1-5-32-544").hex() == "01020000000000052000000020020000"
    assert loopback.sid_bytes_from_text("S-1-5-18").hex() == "010100000000000512000000"
    assert loopback.sid_bytes_from_text("S-1-1-0").hex() == "010100000000000100000000"
    assert loopback.sid_bytes_from_text("S-1-15-2-123456789").hex() == "010200000000000f0200000015cd5b07"
    assert loopback.sid_text_from_bytes(bytes.fromhex("010200000000000f0200000015cd5b07")) == "S-1-15-2-123456789"
    for bad in ("S-1-0x1-2", "S-1-5-32-544 ",
                "S-1-1-0-" + "-".join(str(index) for index in range(1, 70))):
        with pytest.raises(ExecutionContractError):
            loopback.sid_bytes_from_text(bad)
    with pytest.raises(ExecutionContractError):
        loopback.validate_entry({"sid_string": "S-1-5-18", "sid_hex": ADMIN["sid_hex"], "attributes": 1})
    with pytest.raises(ExecutionContractError):
        loopback.validate_entry({"sid_string": "S-1-5-18", "sid_hex": "0101000000000005120000", "attributes": 1})
    with pytest.raises(ExecutionContractError):
        loopback.target_entry(replace(_profile().windows_isolation, appcontainer_sid="S-1-1-0"))

