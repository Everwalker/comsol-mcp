"""SOFTWARE_ONLY typed qualification grant authoring; no install or native authority."""
import copy
from datetime import datetime, timedelta, timezone
import json

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _host_scoped_provider as p
from comsol_mcp import _windows_t037_qualification_recipe as recipes
from comsol_mcp._windows_t037 import parse_profile_v4_document
from tests import test_windows_scm_config_materialization as h
from tests.test_windows_scm_config_materialization import no_native
from tests.test_windows_scm_stop_grant_authoring import _stdio_identity_seam

_literal_recipe_doc = h.recipe_doc
RECIPE4 = 'comsol-mcp.windows-scm-config-recipe/4'
QUALIFICATION = 'comsol-mcp.windows-original-managed-qualification-grant/1'
STOP_MARKER = 'comsol-mcp.windows-original-managed-stop-grant/1'
RUNTIME_CLASS = 'comsol_mcp._session_context.SessionRuntimeConfig'
RUNTIME_ID = 'software-runtime'
_SOFTWARE_REF = 'SOFTWARE_ONLY_not_an_issued_authorization'


def qualification_body():
    return dict(schema=recipes.SCHEMA, runtime_id=RUNTIME_ID, comsol_version='6.4.0.293',
                vendor_roles=['server', 'worker'], os_controls=list(recipes.CONTROLS))


def qualification_marker(body=None):
    return dict(schema=QUALIFICATION, platform='windows', ownership_mode='originalManagedLifetime',
                source='FINAL_TRUSTED_PROFILE',
                qualification=qualification_body() if body is None else body)


def stop_marker(runtime_id=RUNTIME_ID):
    return dict(schema=STOP_MARKER, platform='windows', ownership_mode='originalManagedLifetime',
                source='FINAL_TRUSTED_PROFILE',
                runtime_id=dict(id=runtime_id, **{'class': RUNTIME_CLASS}))


def grant_row(project, action, ref=_SOFTWARE_REF, scope=None):
    return dict(project_id=project, action=action, authorization_ref_sha256=b.digest(ref.encode()),
                scope_sha256=scope,
                expires_at_utc=(datetime.now(timezone.utc) + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ'))


def typed_recipe_doc(actions=('host.change.apply', 'host.change.restore')):
    doc, source, server = _literal_recipe_doc()
    recipe = doc['provisioning']
    recipe['schema'] = RECIPE4
    project = recipe['templates'][m.CONFIG_PATHS[0]]['host_resource_profile']['project_id']
    rows = []
    for action in actions:
        scope = qualification_marker() if action in m.QUALIFICATION_ACTIONS else stop_marker()
        rows.append(grant_row(project, action, scope=scope))
    recipe['templates'][m.CONFIG_PATHS[1]]['grants'] = rows
    return doc, source, server


def _rows(doc):
    return doc['provisioning']['templates'][m.CONFIG_PATHS[1]]['grants']


def _profile(raw):
    return parse_profile_v4_document(json.loads(raw), source_sha256=b.digest(raw))


def expected_qualification_scope(raw, action, bootstrap_plan_sha256):
    host = _profile(raw).host_resource_profile
    schema = (p.MANAGED_QUALIFICATION_APPLY_SCOPE_SCHEMA if action == 'host.change.apply'
              else p.MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA)
    return host.project_id, dict(schema=schema, platform='windows',
        ownership_mode='originalManagedLifetime',
        host_source=dict(t037_source_sha256=b.digest(raw), host_resource_profile_sha256=host.sha256,
                         host_id=host.host_id),
        root=host.root.as_dict(),
        qualification=dict(qualification_body(), bootstrap_plan_sha256=bootstrap_plan_sha256),
        phase=m.QUALIFICATION_ACTIONS[action])


def expected_stop_scope(raw):
    host = _profile(raw).host_resource_profile
    return host.project_id, dict(schema=p.MANAGED_STOP_SCOPE_SCHEMA,
        runtime_id=dict(id=RUNTIME_ID, **{'class': RUNTIME_CLASS}), platform='windows',
        ownership_mode='originalManagedLifetime',
        host_source=dict(t037_source_sha256=b.digest(raw), host_resource_profile_sha256=host.sha256,
                         host_id=host.host_id))


_ALL = ('host.change.apply', 'host.change.restore', 'session.stop')


@pytest.mark.parametrize('actions', [
    ('host.change.apply', 'host.change.restore'),
    ('host.change.apply',),
    ('host.change.restore',),
    _ALL,
], ids=['apply+restore', 'apply-only', 'restore-only', 'with-stop'])
@pytest.mark.parametrize('existing_root', [False, True], ids=['new-root', 'existing-root'])
def test_compiled_qualification_grants_match_provider_scope_and_clean_bootstrap_restore(
        actions, existing_root, monkeypatch):
    monkeypatch.setattr(h, 'recipe_doc', lambda: typed_recipe_doc(actions))
    original, backend, doc = h.installed(existing_root=existing_root)
    files = original._configuration.resolved.files
    assert tuple(path for path, raw in files) == m.CONFIG_PATHS
    rows = json.loads(files[1][1])['grants']
    assert tuple(row['action'] for row in rows) == actions
    for row, approved in zip(rows, _rows(doc)):
        if row['action'] == 'session.stop':
            project, scope = expected_stop_scope(files[0][1])
            assert row['scope_sha256'] == p.scope_sha256(project, 'session.stop', scope)
            continue
        project, scope = expected_qualification_scope(files[0][1], row['action'], original.intent.sha256)
        assert row['scope_sha256'] == p.scope_sha256(project, row['action'], scope)
        assert {k: v for k, v in row.items() if k != 'scope_sha256'} == {
            k: v for k, v in approved.items() if k != 'scope_sha256'}
    assert QUALIFICATION not in files[1][1].decode()
    assert STOP_MARKER not in files[1][1].decode()
    original.restore()
    assert backend.tree == backend.original


def test_bootstrap_plan_digest_is_late_bound_from_applied_plan_bytes(monkeypatch):
    monkeypatch.setattr(h, 'recipe_doc', lambda: typed_recipe_doc(('host.change.apply',)))
    original, backend, doc = h.installed()
    first_files = original._configuration.resolved.files
    # Every install regenerates its own plan bytes (the grant expiry is
    # time-stamped per generated plan), so each expectation is built only from
    # that run's own frozen profile and that run's own intent digest. Nothing
    # is assumed identical between the two installs.
    first_project, first_scope = expected_qualification_scope(
        first_files[0][1], 'host.change.apply', original.intent.sha256)
    first_row = json.loads(first_files[1][1])['grants'][0]
    assert p.scope_sha256(first_project, 'host.change.apply', first_scope) == first_row['scope_sha256']
    observed = []
    digest = p.scope_sha256
    def record(project, action, scope):
        observed.append(copy.deepcopy(scope))
        return digest(project, action, scope)
    monkeypatch.setattr(p, 'scope_sha256', record)
    second, _, _ = h.installed()
    second_files = second._configuration.resolved.files
    second_project, second_scope = expected_qualification_scope(
        second_files[0][1], 'host.change.apply', second.intent.sha256)
    assert observed == [second_scope]
    second_row = json.loads(second_files[1][1])['grants'][0]
    assert second_row['scope_sha256'] == digest(second_project, 'host.change.apply', second_scope)
    assert observed[0]['qualification']['bootstrap_plan_sha256'] == second.intent.sha256
    original.restore()
    second.restore()


def test_intent_projection_never_computes_a_provisional_qualification_scope(monkeypatch):
    calls = []
    def forbidden(*args):
        calls.append(args)
        pytest.fail('projection cannot mint a scope digest')
    monkeypatch.setattr(p, 'scope_sha256', forbidden)
    doc, _, _ = typed_recipe_doc(_ALL)
    intent = b.parse_plan(b.canonical(doc))
    assert json.loads(intent.provisioning) == doc['provisioning']
    assert calls == []


@pytest.mark.parametrize('existing_root', [False, True], ids=['new-root', 'existing-root'])
def test_actual_root_observation_late_binds_only_at_final_compilation(existing_root, monkeypatch):
    monkeypatch.setattr(h, 'recipe_doc', lambda: typed_recipe_doc(_ALL))
    first, _, _ = h.installed(existing_root=existing_root)
    first_files = first._configuration.resolved.files
    first.restore()
    initial = h.ConfigWindows.__init__
    def shifted(self, *args):
        initial(self, *args)
        self.next_id += 77  # Synthetic original SDK allocator; no output/owner replacement.
    monkeypatch.setattr(h.ConfigWindows, '__init__', shifted)
    observed = {}
    digest = p.scope_sha256
    def record(project, action, scope):
        observed.setdefault(action, []).append((project, copy.deepcopy(scope)))
        return digest(project, action, scope)
    monkeypatch.setattr(p, 'scope_sha256', record)
    second, _, _ = h.installed(existing_root=existing_root)
    files = second._configuration.resolved.files
    # One binding per grantable action; the order the two phases are compiled inside
    # compile() is an implementation detail, so the bindings are keyed by action.
    assert sorted(observed) == sorted(_ALL)
    for action, entries in observed.items():
        assert len(entries) == 1
        project, scope = entries[0]
        expected_project, expected = (expected_stop_scope(files[0][1]) if action == 'session.stop'
            else expected_qualification_scope(files[0][1], action, second.intent.sha256))
        assert (project, scope) == (expected_project, expected)
    # The shifted allocator moved the observed root identity of THIS install, so the
    # compiled scope follows the live observation while the approved recipe intent stays.
    _, before = expected_qualification_scope(first_files[0][1], 'host.change.apply', first.intent.sha256)
    _, applied = observed['host.change.apply'][0]
    assert applied['root'] != before['root'] and applied['host_source'] != before['host_source']
    assert ({key: value for key, value in applied['qualification'].items()
            if key != 'bootstrap_plan_sha256'}
            == {key: value for key, value in before['qualification'].items()
                if key != 'bootstrap_plan_sha256'})
    assert files[0][1] != first_files[0][1]
    assert (json.loads(files[1][1])['grants'][0]['scope_sha256']
            != json.loads(first_files[1][1])['grants'][0]['scope_sha256'])
    second.restore()


@pytest.mark.parametrize('fault', [
    'recipe3', 'marker_extra_phase', 'marker_runtime_id', 'marker_bootstrap', 'marker_schema_other',
    'marker_source_sha', 'q_manifest', 'q_schema', 'q_schema_missing', 'q_runtime_bool', 'q_runtime_empty',
    'q_runtime_missing', 'q_version_bad', 'q_version_65', 'q_version_missing', 'q_roles_empty',
    # No tuple form is exercised here: the authoring selector only ever sees a plan
    # document after JSON canonicalization, which already turns a tuple into a list.
    # Container exactness is therefore asserted at the provider boundary instead.
    'q_roles_order', 'q_roles_unknown', 'q_roles_str', 'q_controls_order',
    'q_controls_partial', 'q_controls_missing', 'platform', 'mode', 'source', 'project', 'action_wrong',
    'stop_in_apply_row', 'duplicate_apply', 'duplicate_restore', 'conflicting_literal', 'row_extra',
    'list_marker', 'callback', 'unresolved', 'place_trusted', 'place_memory', 'place_recipe',
    'place_destination', 'place_ref',
])
def test_closed_qualification_marker_errors_are_before_bootstrap_or_any_sdk(fault):
    doc, source, server = typed_recipe_doc(_ALL)
    recipe = doc['provisioning']
    rows = _rows(doc)
    apply_row, restore_row, stop_row = rows[0], rows[1], rows[2]
    marker = apply_row['scope_sha256']
    body = marker['qualification']
    if fault == 'recipe3': recipe['schema'] = m.SCHEMA
    elif fault == 'marker_extra_phase': marker['phase'] = 'APPLY'
    elif fault == 'marker_runtime_id': marker['runtime_id'] = dict(id=RUNTIME_ID, **{'class': RUNTIME_CLASS})
    elif fault == 'marker_bootstrap': body['bootstrap_plan_sha256'] = 'd' * 64
    elif fault == 'marker_schema_other': marker['schema'] = 'comsol-mcp.windows-host-change-qualification/1'
    elif fault == 'marker_source_sha': marker['source'] = 'f' * 64
    elif fault == 'q_manifest': body['prepared_manifest_sha256'] = 'f' * 64
    elif fault == 'q_schema': body['schema'] = recipes.SCHEMA[:-1] + '2'
    elif fault == 'q_schema_missing': del body['schema']
    elif fault == 'q_runtime_bool': body['runtime_id'] = True
    elif fault == 'q_runtime_empty': body['runtime_id'] = ''
    elif fault == 'q_runtime_missing': del body['runtime_id']
    elif fault == 'q_version_bad': body['comsol_version'] = '5.6.0.0'
    elif fault == 'q_version_65': body['comsol_version'] = '6.5.0.0'
    elif fault == 'q_version_missing': del body['comsol_version']
    elif fault == 'q_roles_empty': body['vendor_roles'] = []
    elif fault == 'q_roles_order': body['vendor_roles'] = ['worker', 'server']
    elif fault == 'q_roles_unknown': body['vendor_roles'] = ['server', 'ghost']
    elif fault == 'q_roles_str': body['vendor_roles'] = 'server'
    elif fault == 'q_controls_order': body['os_controls'] = list(reversed(recipes.CONTROLS))
    elif fault == 'q_controls_partial': body['os_controls'] = [recipes.CONTROLS[0]]
    elif fault == 'q_controls_missing': del body['os_controls']
    elif fault == 'platform': marker['platform'] = 'darwin'
    elif fault == 'mode': marker['ownership_mode'] = 'adopted'
    elif fault == 'source': marker['source'] = 'caller-profile'
    elif fault == 'project': apply_row['project_id'] = 'another-project'
    elif fault == 'action_wrong': apply_row['action'] = 'session.stop'
    elif fault == 'stop_in_apply_row': apply_row['scope_sha256'] = stop_marker()
    elif fault == 'duplicate_apply': rows.append(copy.deepcopy(apply_row))
    elif fault == 'duplicate_restore': rows.append(copy.deepcopy(restore_row))
    elif fault == 'conflicting_literal':
        rows.append(grant_row(apply_row['project_id'], 'host.change.apply', scope='f' * 64))
    elif fault == 'row_extra': apply_row['renew'] = True
    elif fault == 'list_marker': apply_row['scope_sha256'] = [marker]
    elif fault == 'callback': apply_row['scope_sha256'] = {'callback': 'calculate-scope'}
    elif fault == 'unresolved': body['runtime_id'] = m._slot('service_sid')
    elif fault == 'place_trusted': recipe['templates'][m.CONFIG_PATHS[0]]['qualification'] = marker
    elif fault == 'place_memory': recipe['templates'][m.CONFIG_PATHS[2]]['qualification'] = marker
    elif fault == 'place_recipe': recipe['qualification'] = marker
    elif fault == 'place_destination': recipe['templates'][m.CONFIG_PATHS[1]]['destinations'] = [marker]
    elif fault == 'place_ref': apply_row['authorization_ref_sha256'] = marker
    backend = h.ConfigWindows(source, server)
    before = copy.deepcopy(backend.tree)
    with pytest.raises(b.BootstrapError):
        intent = b.parse_plan(b.canonical(doc))
        b.Bootstrap(intent, backend, seal=b._TEST_SEAL).prepare()
    assert backend.tree == before and backend.service is None and backend.calls == []


def _reference_scope():
    return dict(schema=p.MANAGED_QUALIFICATION_APPLY_SCOPE_SCHEMA, platform='windows',
        ownership_mode='originalManagedLifetime',
        host_source=dict(t037_source_sha256='a' * 64, host_resource_profile_sha256='b' * 64,
                         host_id='host-a'),
        root=dict(path='C:\\project', volume_id='1', file_id='2', owner_id='S-1-5-18'),
        qualification=dict(qualification_body(), bootstrap_plan_sha256='d' * 64), phase='APPLY')


def test_provider_typed_scope_is_strict_and_literal_scope_is_untouched():
    scope = _reference_scope()
    assert p._normalize_scope('proj', 'host.change.apply', scope) == scope
    assert (p.scope_sha256('proj', 'host.change.apply', scope)
            == p.scope_sha256('proj', 'host.change.apply', dict(scope)))
    restore = dict(scope, schema=p.MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA, phase='RESTORE')
    assert p._normalize_scope('proj', 'host.change.restore', restore) == restore
    literal = dict(root=dict(path='C:\\project', volume_id='1', file_id='2', owner_id='S-1-5-18'),
        host_id='host-a', profile_sha256='b' * 64, plan_sha256='c' * 64, phase='APPLY',
        source_plan_sha256=None, source_receipt_sha256=None)
    assert p._normalize_scope('proj', 'host.change.apply', literal) == literal
    assert p.scope_sha256('proj', 'host.change.apply', literal) != p.scope_sha256('proj', 'host.change.apply', scope)


class _StringSubclass(str):
    pass


class _ListSubclass(list):
    pass


@pytest.mark.parametrize('mutation', [
    'schema_other', 'schema_cross_phase', 'schema_absent_literal', 'extra_field',
    'bootstrap_missing', 'bootstrap_manifest', 'bootstrap_upper', 'bootstrap_subclass',
    'roles_subclass', 'roles_tuple', 'role_subclass', 'version_subclass', 'version_65',
    'runtime_subclass', 'runtime_empty', 'controls_partial', 'root_control_char', 'phase_mismatch',
])
def test_provider_rejects_every_forged_qualification_scope(mutation):
    scope = _reference_scope()
    body = scope['qualification']
    action = 'host.change.apply'
    if mutation == 'schema_other': scope['schema'] = 'comsol-mcp.windows-host-change-qualification/1'
    elif mutation == 'schema_cross_phase':
        action = 'host.change.restore'
        scope['phase'] = 'RESTORE'
    elif mutation == 'schema_absent_literal':
        del scope['schema']; del scope['qualification']
        scope.update(dict(profile_sha256='b' * 64, plan_sha256='c' * 64,
                          source_plan_sha256=None, source_receipt_sha256=None))
    elif mutation == 'extra_field': scope['runtime_id'] = dict(id=RUNTIME_ID)
    elif mutation == 'bootstrap_missing': del body['bootstrap_plan_sha256']
    elif mutation == 'bootstrap_manifest': body['prepared_manifest_sha256'] = 'f' * 64
    elif mutation == 'bootstrap_upper': body['bootstrap_plan_sha256'] = 'D' * 64
    elif mutation == 'bootstrap_subclass': body['bootstrap_plan_sha256'] = _StringSubclass('d' * 64)
    elif mutation == 'roles_subclass': body['vendor_roles'] = _ListSubclass(['server', 'worker'])
    elif mutation == 'roles_tuple': body['vendor_roles'] = ('server', 'worker')
    elif mutation == 'role_subclass': body['vendor_roles'] = [_StringSubclass('server'), 'worker']
    elif mutation == 'version_subclass': body['comsol_version'] = _StringSubclass('6.4.0.293')
    elif mutation == 'version_65': body['comsol_version'] = '6.5.0.0'
    elif mutation == 'runtime_subclass': body['runtime_id'] = _StringSubclass(RUNTIME_ID)
    elif mutation == 'runtime_empty': body['runtime_id'] = ''
    elif mutation == 'controls_partial': body['os_controls'] = list(recipes.CONTROLS[:1])
    elif mutation == 'root_control_char': scope['root']['owner_id'] = 'S-1-5-\x0018'
    elif mutation == 'phase_mismatch': scope['phase'] = 'RESTORE'
    with pytest.raises(p.ExecutionContractError):
        p._normalize_scope('proj', action, scope)


@pytest.mark.parametrize('existing_root', [False, True], ids=['new-root', 'existing-root'])
def test_real_provider_verifies_compiled_qualification_grants_without_literal_downgrade(
        existing_root, monkeypatch, tmp_path):
    monkeypatch.setattr(h, 'recipe_doc', lambda: typed_recipe_doc(_ALL))
    original, backend, sdk, _ = h._normal_loader_environment(monkeypatch, tmp_path, existing_root=existing_root)
    _stdio_identity_seam(monkeypatch, tmp_path, original, backend)
    loaded = original.load_configurations()
    provider = loaded[1]
    files = original._configuration.resolved.files
    for action in ('host.change.apply', 'host.change.restore'):
        project, scope = expected_qualification_scope(files[0][1], action, original.intent.sha256)
        assert provider.verify_scope(project, action, scope, _SOFTWARE_REF) is True
        assert provider.verify_scope(project, action, scope, 'SOFTWARE_ONLY_wrong_reference') is False
        assert provider.verify_scope('wrong-project', action, scope, _SOFTWARE_REF) is False
        forged = copy.deepcopy(scope)
        forged['qualification']['bootstrap_plan_sha256'] = 'd' * 64
        assert provider.verify_scope(project, action, forged, _SOFTWARE_REF) is False
    project, apply_scope = expected_qualification_scope(files[0][1], 'host.change.apply', original.intent.sha256)
    assert provider.verify_scope(project, 'host.change.restore', apply_scope, _SOFTWARE_REF) is False
    literal = dict(root=apply_scope['root'], host_id=apply_scope['host_source']['host_id'],
                   profile_sha256=apply_scope['host_source']['host_resource_profile_sha256'],
                   plan_sha256='c' * 64, phase='APPLY', source_plan_sha256=None, source_receipt_sha256=None)
    assert provider.verify_scope(project, 'host.change.apply', literal, _SOFTWARE_REF) is False
    assert provider.config_sha256 == b.digest(files[1][1])
