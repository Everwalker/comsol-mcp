"""Software-only issuer, executor and durable-store loopback grant coverage."""
import pytest

from comsol_mcp import _host_scoped_provider as p
from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp._execution_contract import ExecutionContractError
from tests import test_windows_host_control_qualification_fallback as h
from tests.test_windows_host_change import _grant, _profile, _write_provider
from tests.test_windows_w15_loopback import BASELINE, environment, loopback_manifest, loopback_plan


def scope(profile, phase, *, sid=None, bootstrap=h.BOOTSTRAP_PLAN_SHA256):
    return dict(schema=(p.MANAGED_LOOPBACK_APPLY_SCOPE_SCHEMA if phase == 'APPLY'
                        else p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA),
        platform='windows', ownership_mode='originalManagedLifetime',
        host_source=dict(t037_source_sha256=h.SOURCE_SHA256,
                         host_resource_profile_sha256=profile.sha256, host_id=profile.host_id),
        root=profile.root.as_dict(), loopback=dict(bootstrap_plan_sha256=bootstrap,
            appcontainer_sid=sid or profile.windows_isolation.appcontainer_sid), phase=phase)


def test_issuer_and_store_accept_apply_and_restore_with_literal_scope_checked_first(tmp_path, monkeypatch):
    profile, store, provider, authority = h._route(tmp_path, monkeypatch, lambda profile: [
        h._grant_row(profile, 'host.change.apply', 'loopback-apply', scope(profile, 'APPLY')),
        h._grant_row(profile, 'host.change.restore', 'loopback-restore', scope(profile, 'RESTORE'))])
    try:
        plan = loopback_plan(profile)
        wrapper = h._wrapper(profile, manifest=h._manifest())
        observed = []
        verify = provider.verify_scope
        def record(project, action, candidate, ref):
            observed.append((action, candidate))
            return verify(project, action, candidate, ref)
        monkeypatch.setattr(provider, 'verify_scope', record)
        result = h._issue_apply(profile, authority, provider, wrapper, plan, 'loopback-apply')
        assert 'error' not in result, repr(result.get('error'))
        assert 'schema' not in observed[0][1] and observed[1][1] == scope(profile, 'APPLY')
        shell = h._scope_shell(profile, origin=h._sealed_origin(wrapper))
        for phase, digest, source, ref in [('APPLY', plan.sha256, None, 'loopback-apply'),
                                          ('RESTORE', '9'*64, plan.sha256, 'loopback-restore')]:
            derived = shell._managed_qualification_scope(plan, phase=phase, plan_sha256=digest,
                                                          source_plan_sha256=source)
            assert derived == scope(profile, phase)
            observed.clear()
            _, admitted = h._begin(store, authority, provider, profile, phase=phase, plan_sha256=digest,
                authorization_ref=ref, fallback_scope=derived, source_plan_sha256=source,
                source_receipt_sha256='8'*64 if source else None)
            assert admitted['state'] == 'ADMITTED'
            assert 'schema' not in observed[0][1] and observed[1][1] == derived
        for row in h._admissions(store):
            assert row['scope_sha256'] == p.scope_sha256(profile.project_id,
                'host.change.' + row['phase'].lower(), h._literal_scope_from_row(profile, row))
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize('fault', ['extra_input', 'non_loopback', 'mismatched_sid', 'no_wrapper',
                                   'no_manifest', 'wrong_manifest', 'wrong_bootstrap'])
def test_issuer_refuses_invalid_loopback_fallback(tmp_path, monkeypatch, fault):
    profile, store, provider, authority = h._route(tmp_path, monkeypatch, lambda profile: [
        h._grant_row(profile, 'host.change.apply', 'loopback-apply', scope(profile, 'APPLY',
            sid='S-1-15-2-999' if fault == 'mismatched_sid' else None,
            bootstrap=h.OTHER_BOOTSTRAP_PLAN_SHA256 if fault == 'wrong_bootstrap' else h.BOOTSTRAP_PLAN_SHA256))])
    try:
        if fault == 'non_loopback':
            plan = h._plan_with(profile)
        else:
            action = loopback_manifest(profile)
            plan = resources.build_host_change_plan(profile, change_manifest=[action],
                operator_inputs={'extra': 'intent'} if fault == 'extra_input' else {})
        manifest = None if fault == 'no_manifest' else h._manifest(
            service_profile_sha256=h.OTHER_BOOTSTRAP_PLAN_SHA256 if fault == 'wrong_manifest' else h.SOURCE_SHA256)
        wrapper = h._wrapper(profile, manifest=manifest)
        result = h._issue_apply(profile, authority, provider, wrapper, plan, 'loopback-apply',
                                with_wrapper=fault != 'no_wrapper')
        assert 'request' not in result
        assert not h._admissions(store)
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize('fault', ['apply_wrong_plan', 'apply_source', 'restore_wrong_source',
    'bad_phase', 'extra_input', 'non_loopback', 'no_origin', 'wrong_manifest'])
def test_executor_refuses_inexact_loopback_binding(fault):
    profile = _profile()
    if fault == 'non_loopback':
        plan = h._plan_with(profile)
    else:
        action = loopback_manifest(profile)
        plan = resources.build_host_change_plan(profile, change_manifest=[action],
            operator_inputs={'extra': 'intent'} if fault == 'extra_input' else {})
    manifest = h._manifest(service_profile_sha256=h.OTHER_BOOTSTRAP_PLAN_SHA256
                           if fault == 'wrong_manifest' else h.SOURCE_SHA256)
    wrapper = h._wrapper(profile, manifest=manifest)
    shell = h._scope_shell(profile, origin=None if fault == 'no_origin' else h._sealed_origin(wrapper))
    phase = 'RESTORE' if fault == 'restore_wrong_source' else ('WRONG' if fault == 'bad_phase' else 'APPLY')
    plan_sha = '9'*64 if fault == 'apply_wrong_plan' else plan.sha256
    source = '8'*64 if fault in ('restore_wrong_source', 'apply_source') else None
    assert shell._managed_qualification_scope(plan, phase=phase, plan_sha256=plan_sha,
                                               source_plan_sha256=source) is None


def test_plan_builder_rejects_a_mismatched_loopback_target():
    profile = _profile()
    with pytest.raises(ExecutionContractError, match='target differs'):
        resources.build_host_change_plan(profile,
            change_manifest=[loopback_manifest(profile, sid='S-1-15-2-999')], operator_inputs={})


@pytest.mark.parametrize('fault', ['phase', 'schema', 'host', 'root', 'profile'])
def test_store_refuses_loopback_fallback_with_wrong_binding(tmp_path, monkeypatch, fault):
    profile, store, provider, authority = h._route(tmp_path, monkeypatch, lambda profile: [
        h._grant_row(profile, 'host.change.apply', 'loopback-apply', scope(profile, 'APPLY'))])
    try:
        candidate = scope(profile, 'APPLY')
        if fault == 'phase': candidate['phase'] = 'RESTORE'
        elif fault == 'schema': candidate['schema'] = p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA
        elif fault == 'host': candidate['host_source']['host_id'] = 'another-host'
        elif fault == 'root': candidate['root']['file_id'] = 'another-root'
        elif fault == 'profile': candidate['host_source']['host_resource_profile_sha256'] = 'f'*64
        with pytest.raises(resources.ResourcePolicyError):
            h._begin(store, authority, provider, profile, phase='APPLY', plan_sha256='d'*64,
                     authorization_ref='loopback-apply', fallback_scope=candidate)
        assert not h._admissions(store)
    finally:
        provider.close()
        store.close()


def test_executor_does_not_derive_fallback_for_successful_literal_grant(tmp_path, monkeypatch):
    plan = loopback_plan(_profile())
    profile, store, provider, authority = h._route(tmp_path, monkeypatch, lambda profile: [
        _grant(profile, 'host.change.apply', 'literal-apply', plan.sha256, phase='APPLY')])
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=object(), token=changes._SOFTWARE_TEST_TOKEN)
    try:
        def forbidden(*args, **kwargs):
            pytest.fail('literal authorization must precede fallback derivation')
        monkeypatch.setattr(executor, '_managed_qualification_scope', forbidden)
        executor._admit(phase='APPLY', plan_sha256=plan.sha256,
            approval=resources.HostChangeApproval(plan.sha256, 'literal-apply'),
            baseline={'dependency_sha256': 'e'*64}, plan=plan)
    finally:
        provider.close()
        store.close()


def test_non_boolean_literal_provider_result_never_enables_fallback(tmp_path, monkeypatch):
    profile, store, provider, authority = h._route(tmp_path, monkeypatch, lambda profile: [])
    try:
        monkeypatch.setattr(provider, 'verify_scope', lambda *args: None)
        def forbidden(*args, **kwargs):
            pytest.fail('fallback requires the literal provider to return False')
        monkeypatch.setattr('comsol_mcp._windows_t037_broker.WindowsT037HostControlIssuer.'
                            '_managed_qualification_apply_scope', forbidden)
        result = h._issue_apply(profile, authority, provider, h._wrapper(profile, manifest=h._manifest()),
                                loopback_plan(profile), 'loopback-apply')
        assert result['error'].code == 'HOST_CONTROL_AUTHORIZATION_REQUIRED'
        with pytest.raises(resources.ResourcePolicyError):
            h._begin(store, authority, provider, profile, phase='APPLY', plan_sha256='d'*64,
                     authorization_ref='loopback-apply', fallback_scope=forbidden)
        assert not h._admissions(store)
    finally:
        provider.close()
        store.close()


def test_typed_grants_drive_software_loopback_apply_and_restore(tmp_path, monkeypatch):
    """The real journal and leaf run against a fake host; the native scope uses a sealed test seam."""
    profile, plan, _, _, host, store, original_provider, authority, executor, _, _ = environment(
        tmp_path, monkeypatch)
    provider = _write_provider(tmp_path / 'managed-provider', profile, [
        h._grant_row(profile, 'host.change.apply', 'loopback-apply', scope(profile, 'APPLY')),
        h._grant_row(profile, 'host.change.restore', 'loopback-restore', scope(profile, 'RESTORE'))])
    authority.authorization_verifier = provider
    executor.provider = provider
    wrapper = h._wrapper(profile, manifest=h._manifest())
    shell = h._scope_shell(profile, origin=h._sealed_origin(wrapper))
    monkeypatch.setattr(executor, '_managed_qualification_scope', shell._managed_qualification_scope)
    try:
        issued = h._issue_apply(profile, authority, provider, wrapper, plan, 'loopback-apply')
        assert 'error' not in issued, repr(issued.get('error'))
        receipt = executor.apply(plan, approval=issued['request'].approval)
        assert len(host.state) == len(BASELINE) + 1
        result = executor.restore(plan, receipt, authorization_ref='loopback-restore')
        assert host.state == BASELINE
        assert result['host_change_state'] == 'RESTORED_EXACT_BASELINE_READBACK_VERIFIED'
        assert result['evidence_classification'] == 'SOFTWARE_ONLY'
        assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    finally:
        provider.close()
        original_provider.close()
        store.close()
