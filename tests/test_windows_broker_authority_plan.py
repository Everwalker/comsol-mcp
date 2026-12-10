"""Software checks for persisting the exact approved WFP source plan."""
from dataclasses import replace

import pytest

from comsol_mcp import _windows_host_change as changes
from tests.test_windows_host_broker_integration import _pinned_profile
from tests.test_windows_host_change import _plan, _provider_sublayer_plan


def test_broker_baseline_keeps_exact_apply_or_restore_source_plan():
    plan = _provider_sublayer_plan(_pinned_profile(), with_filter=True)
    original = {"schema": "comsol-mcp.windows-wfp-plan-baseline/2", "dependency_sha256": "1" * 64}
    for phase, digest, source in (("APPLY", plan.sha256, None),
                                  ("RESTORE", "2" * 64, plan.sha256)):
        result = changes._broker_wfp_authority_baseline(
            original, plan, phase=phase, plan_sha256=digest, source_plan_sha256=source)
        assert result["broker_authority_plan"] == {"payload_json": plan.payload_json, "sha256": plan.sha256}
        assert "broker_authority_plan" not in original


@pytest.mark.parametrize("phase,source", [("APPLY", None), ("RESTORE", "2" * 64)])
def test_broker_baseline_refuses_a_different_approved_plan(phase, source):
    plan = _provider_sublayer_plan(_pinned_profile())
    with pytest.raises(changes.WindowsHostChangeError) as caught:
        changes._broker_wfp_authority_baseline(
            {"schema": "comsol-mcp.windows-wfp-plan-baseline/2"}, plan,
            phase=phase, plan_sha256="3" * 64, source_plan_sha256=source)
    assert caught.value.code == "HOST_CHANGE_BROKER_PLAN_UNBOUND"


def test_broker_baseline_refuses_a_changed_plan_payload():
    plan = _provider_sublayer_plan(_pinned_profile())
    changed = replace(plan, payload_json=plan.payload_json + " ")
    with pytest.raises(changes.WindowsHostChangeError) as caught:
        changes._broker_wfp_authority_baseline(
            {"schema": "comsol-mcp.windows-wfp-plan-baseline/2"}, changed,
            phase="APPLY", plan_sha256=plan.sha256, source_plan_sha256=None)
    assert getattr(caught.value, "code", None) == "HOST_PLAN_TAMPERED"
    assert caught.value.safe_retry is False


def test_broker_baseline_persists_the_single_filter_source_plan():
    """The /11 route must hand the broker the exact original single-filter plan.

    The broker re-derives the admitted filter action from this persisted plan
    document instead of trusting wire digests; APPLY binds its own plan digest
    and RESTORE binds the source plan its admission names.
    """
    profile = _pinned_profile()
    plan = _plan(profile)
    original = {"schema": "comsol-mcp.windows-wfp-plan-baseline/2", "dependency_sha256": "1" * 64}
    applied = changes._broker_wfp_authority_baseline(
        original, plan, phase="APPLY", plan_sha256=plan.sha256, source_plan_sha256=None)
    assert applied["broker_authority_plan"] == {
        "payload_json": plan.payload_json, "sha256": plan.sha256}
    restored = changes._broker_wfp_authority_baseline(
        original, plan, phase="RESTORE", plan_sha256="2" * 64, source_plan_sha256=plan.sha256)
    assert restored["broker_authority_plan"] == {
        "payload_json": plan.payload_json, "sha256": plan.sha256}
    assert "broker_authority_plan" not in original
    with pytest.raises(changes.WindowsHostChangeError) as crossed:
        changes._broker_wfp_authority_baseline(
            original, plan, phase="RESTORE", plan_sha256="2" * 64, source_plan_sha256="3" * 64)
    assert crossed.value.code == "HOST_CHANGE_BROKER_PLAN_UNBOUND"
