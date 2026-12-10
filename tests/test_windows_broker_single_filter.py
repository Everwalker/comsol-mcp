"""Validator checks for the broker-pinned single-filter WFP sequence (/11).

SOFTWARE_ONLY evidence, offline: real OperationStore journal transactions and
real executor helpers through the private software-test seam; no Windows WFP
call and no broker process.  These tests pin the daemon-side half of the
contract that the broker-owned file must mirror for
comsol-mcp.host-control-mutation-sequence/11:

* the sequence carries exactly one wfp_filter step in APPLY and one in RESTORE;
* the profile provider and sublayer are bound only as already-present
  dependency rows, never created or deleted by a /11 admission;
* the step journal is the same hash-chained V2 ledger: one intent plus one
  readback per step, refusing drift, replay, phase mixing and recovery;
* a /11 admission can never fall back to the V1 filter journal;
* the non-broker single-filter legacy path (V1 journal, receipt/1) is
  untouched.

Cross-process broker acceptance of /11 is NOT covered here: it belongs to the
broker-side agent and is gated in tests/test_windows_host_broker_integration.py.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_host_change import (
    SINGLE_FILTER_SEQUENCE_SCHEMA, WindowsHostChangeExecutor)
from comsol_mcp._windows_host_change import _SOFTWARE_TEST_TOKEN
from comsol_mcp._windows_t037_wfp import sha256
from comsol_mcp import _windows_t037_native as native
from tests.test_windows_host_change import (
    FILTER_KEY, PROVIDER_KEY, SUBLAYER_KEY, FakeWfp, _grant, _plan, _profile,
    _provider_sublayer_plan, _row, _write_provider)

PROVIDER_ROW = {"provider_key": PROVIDER_KEY, "display_name": "COMSOL MCP",
                "flags": 1, "service_name": "ComsolHost",
                "provider_data_sha256": hashlib.sha256(b"").hexdigest(),
                "security_sha256": "3" * 64}
SUBLAYER_ROW = {"sublayer_key": SUBLAYER_KEY, "display_name": "COMSOL MCP",
                "flags": 1, "provider_key": PROVIDER_KEY,
                "provider_data_sha256": hashlib.sha256(b"").hexdigest(),
                "weight": 2048, "security_sha256": "5" * 64}


def _snapshot(providers, sublayers, filters, provider_contexts=()):
    content = {"providers": [dict(row) for row in providers],
               "sublayers": [dict(row) for row in sublayers],
               "filters": [dict(row) for row in filters],
               "provider_contexts": [dict(row) for row in provider_contexts]}
    encoded = json.dumps(content, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    counts = {"providers": len(content["providers"]),
              "sublayers": len(content["sublayers"]),
              "filters": len(content["filters"]),
              "provider_contexts": len(content["provider_contexts"]),
              "conditions": 0, "pages": 4,
              "pages_by_kind": {"Provider": 1, "SubLayer": 1, "Filter": 1,
                                "ProviderContext": 1},
              "total_records": sum(len(content[key]) for key in
                                   ("providers", "sublayers", "filters",
                                    "provider_contexts")),
              "total_bytes": len(encoded), "elapsed_ms": 1}
    limits = {"max_page_size": native.MAX_ENUM_PAGE,
              "max_pages_per_kind": native.MAX_ENUM_PAGES,
              "max_total_pages": native.MAX_ENUM_PAGES * 4,
              "max_total_records": native.MAX_ENUM_ROWS,
              "max_total_bytes": native.MAX_ENUM_TOTAL_BYTES,
              "max_elapsed_ms": native.MAX_ENUM_SECONDS * 1000}
    return {"state": "COMPLETE_READ_ONLY", "counts": counts, "limits": limits,
            "snapshot_sha256": hashlib.sha256(encoded).hexdigest(),
            "reasons": ["WFP_EFFECTIVE_ARBITRATION_NOT_PROVEN"], **content}


def _harness(tmp_path, profile, grants, label, monkeypatch):
    store = OperationStore(tmp_path / ("operations-" + label + ".sqlite"))
    provider = _write_provider(Path(tmp_path) / ("provider-" + label), profile, grants)
    authority = ProjectAuthority(
        store, workspace_root=tmp_path,
        permission_provider=lambda: {"host_control"},
        grant_ceiling={"host_control"}, authorization_verifier=provider)
    monkeypatch.setattr(authority, "authorize_operation",
                        lambda project_id, permission: {
                            "project_id": project_id, "workspace": profile.root.path,
                            "policy": {"permissions": [permission]},
                        })
    return store, provider, authority


def _v11_baseline(profile, action, *, phase, snapshot=None,
                  expected_resources=None, plan_sha256):
    return changes._snapshot_sequence_dependencies(
        snapshot if snapshot is not None else _snapshot([PROVIDER_ROW], [SUBLAYER_ROW], []),
        profile, (action,), phase=phase,
        expected_resources=expected_resources,
        admitted_plan_sha256=plan_sha256,
        sequence_schema=SINGLE_FILTER_SEQUENCE_SCHEMA)


def test_v11_apply_baseline_binds_present_provider_sublayer_and_one_filter_step():
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    snapshot = _snapshot([PROVIDER_ROW], [SUBLAYER_ROW], [])
    baseline = _v11_baseline(profile, action, phase="APPLY", snapshot=snapshot,
                             plan_sha256=plan.sha256)
    assert baseline["schema"] == "comsol-mcp.windows-wfp-plan-baseline/2"
    assert baseline["provider"] == PROVIDER_ROW and baseline["sublayer"] == SUBLAYER_ROW
    assert baseline["dependency_sha256"] == sha256(
        {"provider": PROVIDER_ROW, "sublayer": SUBLAYER_ROW})
    assert baseline["target_filter_sha256"] is None
    sequence = baseline["mutation_sequence"]
    assert sequence["schema"] == SINGLE_FILTER_SEQUENCE_SCHEMA
    assert sequence["phase"] == "APPLY" and sequence["plan_sha256"] == plan.sha256
    assert sequence["steps"] == [{
        "step_index": 0, "action_id": action["action_id"],
        "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
        "identity_sha256": action["desired_identity_sha256"],
        "dependency_sha256": baseline["dependency_sha256"],
        "expected_resource_sha256": None}]


def test_v11_schema_refuses_anything_but_one_filter_step():
    profile = _profile()
    plan = _provider_sublayer_plan(profile, with_filter=True)
    actions = changes._normalize_supported_actions(plan, profile)[1]
    snapshot = _snapshot([], [], [])
    with pytest.raises(changes.WindowsHostChangeError) as refused:
        changes._snapshot_sequence_dependencies(
            snapshot, profile, actions, phase="APPLY",
            admitted_plan_sha256=plan.sha256, sequence_schema=SINGLE_FILTER_SEQUENCE_SCHEMA)
    assert refused.value.code == "HOST_CHANGE_ACTION_SET_UNSUPPORTED"


def test_v11_apply_baseline_requires_present_profile_dependencies():
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    for rows, code in (
            (([], [SUBLAYER_ROW], []), "HOST_CHANGE_WFP_DEPENDENCY_MISSING"),
            (([PROVIDER_ROW], [dict(SUBLAYER_ROW, provider_key=
                                    "{99999999-9999-4999-8999-999999999999}")], []),
             "HOST_CHANGE_WFP_DEPENDENCY_UNSUPPORTED"),
    ):
        with pytest.raises(changes.WindowsHostChangeError) as refused:
            _v11_baseline(profile, action, phase="APPLY",
                          snapshot=_snapshot(*rows), plan_sha256=plan.sha256)
        assert refused.value.code == code
    with pytest.raises(changes.WindowsHostChangeError) as exists:
        _v11_baseline(profile, action, phase="APPLY",
                      snapshot=_snapshot([PROVIDER_ROW], [SUBLAYER_ROW],
                                         [_row(profile, action)]),
                      plan_sha256=plan.sha256)
    assert exists.value.code == "HOST_CHANGE_WFP_RESOURCE_EXISTS"


def test_v11_restore_baseline_binds_receipt_resource_and_refuses_drift():
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    created = _row(profile, action)
    snapshot = _snapshot([PROVIDER_ROW], [SUBLAYER_ROW], [created])
    created_sha = sha256(created)
    baseline = _v11_baseline(profile, action, phase="RESTORE", snapshot=snapshot,
                             expected_resources={action["action_id"]: created_sha},
                             plan_sha256="2" * 64)
    sequence = baseline["mutation_sequence"]
    assert sequence["schema"] == SINGLE_FILTER_SEQUENCE_SCHEMA
    assert sequence["phase"] == "RESTORE" and sequence["plan_sha256"] == "2" * 64
    assert sequence["steps"][0]["expected_resource_sha256"] == created_sha
    assert baseline["target_filter_sha256"] == created_sha
    for expected, code in (
            ({action["action_id"]: "1" * 64}, "HOST_CHANGE_RESTORE_DRIFT"),
            ({}, "HOST_CHANGE_RECEIPT_MISMATCH"),
    ):
        with pytest.raises(changes.WindowsHostChangeError) as refused:
            _v11_baseline(profile, action, phase="RESTORE", snapshot=snapshot,
                          expected_resources=expected, plan_sha256="2" * 64)
        assert refused.value.code == code
    with pytest.raises(changes.WindowsHostChangeError) as absent:
        _v11_baseline(profile, action, phase="RESTORE",
                      snapshot=_snapshot([PROVIDER_ROW], [SUBLAYER_ROW], []),
                      expected_resources={action["action_id"]: created_sha},
                      plan_sha256="2" * 64)
    assert absent.value.code == "HOST_CHANGE_RESTORE_DRIFT"


def test_v11_journal_advances_once_and_refuses_replay(tmp_path, monkeypatch):
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    ref = "v11-journal-apply"
    store, provider, authority = _harness(
        tmp_path, profile,
        [_grant(profile, "host.change.apply", ref, plan.sha256, phase="APPLY")],
        "v11-apply", monkeypatch)
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=object(),
        token=_SOFTWARE_TEST_TOKEN)
    baseline = _v11_baseline(profile, action, phase="APPLY", plan_sha256=plan.sha256)
    admission = executor._admit(
        phase="APPLY", plan_sha256=plan.sha256,
        approval=resources.HostChangeApproval(plan.sha256, ref),
        baseline=baseline, plan=plan)
    executor._start(admission)
    intent = {"step_index": 0, "action_id": action["action_id"],
              "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
              "desired_identity_sha256": action["desired_identity_sha256"],
              "dependency_sha256": baseline["dependency_sha256"]}
    record = store.append_host_control_mutation_step_event(
        admission_id=admission.admission_id, event="APPLY_STEP_INTENT", payload=intent)
    assert record["state"] == "APPLY_STEP_INTENT:0"
    with pytest.raises(resources.ResourcePolicyError) as replay:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="APPLY_STEP_INTENT", payload=intent)
    assert replay.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    verified = {**intent, "created_resource_sha256": "6" * 64}
    record = store.append_host_control_mutation_step_event(
        admission_id=admission.admission_id,
        event="APPLY_STEP_READBACK_VERIFIED", payload=verified)
    assert record["state"] == "APPLIED"
    with pytest.raises(resources.ResourcePolicyError) as extra:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="APPLY_STEP_INTENT", payload=intent)
    assert extra.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    # The consumed one-use authorization reference can never re-admit this plan.
    with pytest.raises(resources.ResourcePolicyError) as readmit:
        executor._admit(
            phase="APPLY", plan_sha256=plan.sha256,
            approval=resources.HostChangeApproval(plan.sha256, ref),
            baseline=baseline, plan=plan)
    assert readmit.value.code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions").fetchone()[0] == 1
    provider.close()
    store.close()


def test_v11_journal_refuses_phase_mixing_and_non_filter_steps(tmp_path, monkeypatch):
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    ref = "v11-journal-phase"
    store, provider, authority = _harness(
        tmp_path, profile,
        [_grant(profile, "host.change.apply", ref, plan.sha256, phase="APPLY"),
         _grant(profile, "host.change.apply", "tampered-kind", plan.sha256, phase="APPLY"),
         _grant(profile, "host.change.apply", "tampered-second", plan.sha256,
                phase="APPLY")],
        "v11-phase", monkeypatch)
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=object(),
        token=_SOFTWARE_TEST_TOKEN)
    baseline = _v11_baseline(profile, action, phase="APPLY", plan_sha256=plan.sha256)
    admission = executor._admit(
        phase="APPLY", plan_sha256=plan.sha256,
        approval=resources.HostChangeApproval(plan.sha256, ref),
        baseline=baseline, plan=plan)
    executor._start(admission)
    intent = {"step_index": 0, "action_id": action["action_id"],
              "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
              "desired_identity_sha256": action["desired_identity_sha256"],
              "dependency_sha256": baseline["dependency_sha256"]}
    with pytest.raises(resources.ResourcePolicyError) as crossed:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="RESTORE_STEP_INTENT",
            payload={k: intent[k] for k in
                     ("step_index", "action_id", "resource_kind", "resource_key")}
            | {"expected_resource_sha256": "1" * 64,
               "dependency_sha256": baseline["dependency_sha256"]})
    assert crossed.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    # A tampered admitted sequence may not widen /11 beyond one filter step.
    # A tampered admitted sequence may not widen /11 beyond one filter step.
    for tamper, tamper_ref, why in (
        (lambda tampered: tampered["mutation_sequence"]["steps"][0].update(
            {"resource_kind": "wfp_sublayer"}), "tampered-kind", "non-filter step kind"),
        (lambda tampered: tampered["mutation_sequence"]["steps"].append(
            {**tampered["mutation_sequence"]["steps"][0], "step_index": 1,
             "action_id": "second-filter",
             "resource_key": "{44444444-4444-4444-8444-444444444444}"}),
         "tampered-second", "second step"),
    ):
        tampered = copy.deepcopy(baseline)
        tamper(tampered)
        with pytest.raises(resources.ResourcePolicyError) as refused:
            admission2 = executor._admit(
                phase="APPLY", plan_sha256=plan.sha256,
                approval=resources.HostChangeApproval(plan.sha256, tamper_ref),
                baseline=tampered, plan=plan)
            executor._start(admission2)
            store.append_host_control_mutation_step_event(
                admission_id=admission2.admission_id, event="APPLY_STEP_INTENT",
                payload=intent)
        assert refused.value.code == "HOST_CONTROL_JOURNAL_CORRUPT", why
    # A readback that does not confirm its exact durable intent is refused.
    store.append_host_control_mutation_step_event(
        admission_id=admission.admission_id, event="APPLY_STEP_INTENT", payload=intent)
    with pytest.raises(resources.ResourcePolicyError) as drift:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id,
            event="APPLY_STEP_READBACK_VERIFIED",
            payload={**intent, "created_resource_sha256": "6" * 64,
                     "dependency_sha256": "7" * 64})
    assert drift.value.code == "HOST_CONTROL_JOURNAL_INVALID"
    provider.close()
    store.close()


def test_v11_restore_journal_requires_exact_receipt_resource(tmp_path, monkeypatch):
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    created = _row(profile, action)
    created_sha = sha256(created)
    restore_sha = "2" * 64
    ref = "v11-journal-restore"
    store, provider, authority = _harness(
        tmp_path, profile,
        [_grant(profile, "host.change.restore", ref, restore_sha, phase="RESTORE",
                source_plan=plan.sha256, source_receipt="9" * 64)],
        "v11-restore", monkeypatch)
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=object(),
        token=_SOFTWARE_TEST_TOKEN)
    baseline = _v11_baseline(
        profile, action, phase="RESTORE",
        snapshot=_snapshot([PROVIDER_ROW], [SUBLAYER_ROW], [created]),
        expected_resources={action["action_id"]: created_sha},
        plan_sha256=restore_sha)
    admission = executor._admit(
        phase="RESTORE", plan_sha256=restore_sha,
        approval=resources.HostChangeApproval(restore_sha, ref),
        baseline=baseline, source_plan_sha256=plan.sha256,
        source_receipt_sha256="9" * 64, plan=plan)
    executor._start(admission)
    intent = {"step_index": 0, "action_id": action["action_id"],
              "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
              "expected_resource_sha256": created_sha,
              "dependency_sha256": baseline["dependency_sha256"]}
    record = store.append_host_control_mutation_step_event(
        admission_id=admission.admission_id, event="RESTORE_STEP_INTENT", payload=intent)
    assert record["state"] == "RESTORE_STEP_INTENT:0"
    with pytest.raises(resources.ResourcePolicyError) as wrong:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id,
            event="RESTORE_STEP_READBACK_VERIFIED",
            payload={**intent, "removed_resource_sha256": "1" * 64})
    assert wrong.value.code == "HOST_CONTROL_JOURNAL_INVALID"
    record = store.append_host_control_mutation_step_event(
        admission_id=admission.admission_id,
        event="RESTORE_STEP_READBACK_VERIFIED",
        payload={**intent, "removed_resource_sha256": created_sha})
    assert record["state"] == "RESTORED"
    with pytest.raises(resources.ResourcePolicyError) as late:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="RECOVERY_REQUIRED",
            payload={"reason_code": "late", "failed_event": "RESTORE_STEP_INTENT",
                     "step_index": 0, "action_id": action["action_id"],
                     "resource_kind": "wfp_filter", "resource_key": FILTER_KEY})
    assert late.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    provider.close()
    store.close()


def test_v1_filter_journal_refused_on_sequence_bound_admission(tmp_path, monkeypatch):
    profile = _profile()
    plan = _plan(profile)
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    ref = "v1-on-v11"
    store, provider, authority = _harness(
        tmp_path, profile,
        [_grant(profile, "host.change.apply", ref, plan.sha256, phase="APPLY")],
        "v1-on-v11", monkeypatch)
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=object(),
        token=_SOFTWARE_TEST_TOKEN)
    baseline = _v11_baseline(profile, action, phase="APPLY", plan_sha256=plan.sha256)
    admission = executor._admit(
        phase="APPLY", plan_sha256=plan.sha256,
        approval=resources.HostChangeApproval(plan.sha256, ref),
        baseline=baseline, plan=plan)
    executor._start(admission)
    with pytest.raises(resources.ResourcePolicyError) as refused:
        store.append_host_control_mutation_event(
            admission_id=admission.admission_id, event="APPLY_INTENT",
            payload={"action_id": action["action_id"], "filter_key": FILTER_KEY,
                     "desired_identity_sha256": action["desired_identity_sha256"],
                     "dependency_sha256": baseline["dependency_sha256"]})
    assert refused.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    assert store.db.execute(
        "SELECT state FROM host_control_admissions WHERE admission_id=?",
        (admission.admission_id,)).fetchone()[0] == "ADMITTED"
    provider.close()
    store.close()


def test_legacy_v1_journal_semantics_unchanged(tmp_path, monkeypatch):
    """Non-broker single-filter admissions still use the V1 filter journal."""
    profile = _profile()
    plan = _plan(profile)
    ref = "legacy-v1-still"
    store, provider, authority = _harness(
        tmp_path, profile,
        [_grant(profile, "host.change.apply", ref, plan.sha256, phase="APPLY")],
        "legacy-v1", monkeypatch)
    action = changes._normalize_supported_plan(plan, profile)[1]
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=FakeWfp(profile, action),
        token=_SOFTWARE_TEST_TOKEN)
    _, actions, baseline, use_v2 = executor._preflight_sequence(plan)
    assert use_v2 is False and len(actions) == 1 and "mutation_sequence" not in baseline
    action = actions[0]
    admission = executor._admit(
        phase="APPLY", plan_sha256=plan.sha256,
        approval=resources.HostChangeApproval(plan.sha256, ref),
        baseline=baseline, plan=plan)
    executor._start(admission)
    intent = {"action_id": action["action_id"], "filter_key": action["filter_key"],
              "desired_identity_sha256": action["desired_identity_sha256"],
              "dependency_sha256": baseline["dependency_sha256"]}
    record = store.append_host_control_mutation_event(
        admission_id=admission.admission_id, event="APPLY_INTENT", payload=intent)
    assert record["state"] == "APPLY_INTENT"
    with pytest.raises(resources.ResourcePolicyError) as replay:
        store.append_host_control_mutation_event(
            admission_id=admission.admission_id, event="APPLY_INTENT", payload=intent)
    assert replay.value.code == "HOST_CONTROL_STATE_CONFLICT"
    with pytest.raises(resources.ResourcePolicyError) as mixed:
        store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="APPLY_STEP_INTENT",
            payload={"step_index": 0, "action_id": action["action_id"],
                     "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
                     "desired_identity_sha256": action["desired_identity_sha256"],
                     "dependency_sha256": baseline["dependency_sha256"]})
    assert mixed.value.code == "HOST_CONTROL_JOURNAL_STATE_CONFLICT"
    provider.close()
    store.close()


def test_single_filter_route_matrix_stays_legacy_without_a_pinned_broker(tmp_path, monkeypatch):
    """Software-only and non-pinned executors keep the single-filter V1 route."""
    from tests.test_windows_broker_authority_plan import _pinned_profile
    store, provider, authority = _harness(tmp_path, _profile(), [], "route-matrix", monkeypatch)
    plain_profile = _profile()
    pinned = _pinned_profile()
    plain_action = changes._normalize_supported_plan(_plan(plain_profile), plain_profile)[1]
    api = FakeWfp(plain_profile, plain_action)
    executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=plain_profile, api=api,
        token=_SOFTWARE_TEST_TOKEN)
    assert executor._host_broker_client is None
    _payload, actions, baseline, use_v2 = executor._preflight_sequence(_plan(plain_profile))
    assert use_v2 is False and len(actions) == 1
    assert "mutation_sequence" not in baseline
    pinned_executor = WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=pinned, api=api,
        token=_SOFTWARE_TEST_TOKEN)
    assert pinned_executor._host_broker_client is None
    _payload, _actions, baseline, use_v2 = pinned_executor._preflight_sequence(_plan(pinned))
    assert use_v2 is False and "mutation_sequence" not in baseline
    provider.close()
    store.close()
