"""Software-only typed loopback grant authoring and closed-scope tests."""
import copy
import json

import pytest

from comsol_mcp import _host_scoped_provider as p
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp._execution_contract import ExecutionContractError
from tests import test_windows_scm_config_materialization as h
from tests.test_windows_scm_config_materialization import no_native
from tests import test_windows_scm_qualification_grant_authoring as q


def marker():
    return dict(schema=m.LOOPBACK_GRANT_SCHEMA, platform='windows',
                ownership_mode='originalManagedLifetime', source='FINAL_TRUSTED_PROFILE')


def document():
    doc, source, server = q.typed_recipe_doc(())
    rows = q._rows(doc)
    project = doc['provisioning']['templates'][m.CONFIG_PATHS[0]]['host_resource_profile']['project_id']
    for kind, action in [('loopback', 'host.change.apply'), ('qualification', 'host.change.apply'),
                         ('qualification', 'host.change.restore'), ('loopback', 'host.change.restore'),
                         ('stop', 'session.stop')]:
        typed = marker() if kind == 'loopback' else (q.qualification_marker() if kind == 'qualification'
                                                     else q.stop_marker())
        rows.append(q.grant_row(project, action, ref='fixture-' + kind + action, scope=typed))
    return doc, source, server


def expected_scope(raw, action, bootstrap):
    profile = q._profile(raw)
    host = profile.host_resource_profile
    return dict(schema=(p.MANAGED_LOOPBACK_APPLY_SCOPE_SCHEMA if action == 'host.change.apply'
                        else p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA),
                platform='windows', ownership_mode='originalManagedLifetime',
                host_source=dict(t037_source_sha256=profile.source_sha256,
                                 host_resource_profile_sha256=host.sha256, host_id=host.host_id),
                root=host.root.as_dict(),
                loopback=dict(bootstrap_plan_sha256=bootstrap,
                              appcontainer_sid=loopback.target_entry(host.windows_isolation)['sid_string']),
                phase=m.QUALIFICATION_ACTIONS[action])


@pytest.mark.parametrize('existing_root', [False, True])
def test_four_grants_and_stop_compile_to_exact_late_bound_scopes(existing_root, monkeypatch):
    monkeypatch.setattr(h, 'recipe_doc', document)
    original, backend, doc = h.installed(existing_root=existing_root)
    trusted, provider = original._configuration.resolved.files[:2]
    rows = json.loads(provider[1])['grants']
    for index in (0, 3):
        row = rows[index]
        scope = expected_scope(trusted[1], row['action'], original.intent.sha256)
        assert row['scope_sha256'] == p.scope_sha256(row['project_id'], row['action'], scope)
        assert {k: v for k, v in row.items() if k != 'scope_sha256'} == {
            k: v for k, v in q._rows(doc)[index].items() if k != 'scope_sha256'}
    for index in (1, 2):
        row = rows[index]
        project, scope = q.expected_qualification_scope(trusted[1], row['action'], original.intent.sha256)
        assert row['scope_sha256'] == p.scope_sha256(project, row['action'], scope)
    project, scope = q.expected_stop_scope(trusted[1])
    assert rows[4]['scope_sha256'] == p.scope_sha256(project, 'session.stop', scope)
    assert m.LOOPBACK_GRANT_SCHEMA not in provider[1].decode()
    original.restore()
    assert backend.tree == backend.original


@pytest.mark.parametrize('fault', ['duplicate_apply', 'duplicate_restore', 'qualification_conflict',
    'literal_conflict', 'stop_action', 'stop_in_apply', 'project', 'extra', 'phase', 'platform', 'source', 'misplaced', 'recipe3'])
def test_loopback_marker_rejects_bad_authoring_before_install(fault):
    doc, _, _ = document()
    recipe, rows = doc['provisioning'], q._rows(doc)
    if fault == 'duplicate_apply': rows.append(copy.deepcopy(rows[0]))
    elif fault == 'duplicate_restore': rows.append(copy.deepcopy(rows[3]))
    elif fault == 'qualification_conflict': rows[1]['authorization_ref_sha256'] = rows[0]['authorization_ref_sha256']
    elif fault == 'literal_conflict':
        row = copy.deepcopy(rows[0]); row['scope_sha256'] = 'a' * 64; rows.append(row)
    elif fault == 'stop_action': rows[0]['action'] = 'session.stop'
    elif fault == 'stop_in_apply': rows[0]['scope_sha256'] = q.stop_marker()
    elif fault == 'project': rows[0]['project_id'] = 'another-project'
    elif fault == 'extra': rows[0]['scope_sha256']['extra'] = True
    elif fault == 'phase': rows[0]['scope_sha256']['phase'] = 'RESTORE'
    elif fault == 'platform': rows[0]['scope_sha256']['platform'] = 'darwin'
    elif fault == 'source': rows[0]['scope_sha256']['source'] = 'caller'
    elif fault == 'misplaced': recipe['templates'][m.CONFIG_PATHS[2]]['unexpected'] = marker()
    elif fault == 'recipe3': recipe['schema'] = m.SCHEMA
    with pytest.raises((b.BootstrapError, ExecutionContractError)):
        b.parse_plan(b.canonical(doc))


@pytest.mark.parametrize('fault', ['wrong_phase', 'wrong_schema', 'extra', 'sid', 'sid_overflow',
                                   'bootstrap', 'root', 'source'])
def test_loopback_scope_rejects_malformed_or_cross_phase_values(fault):
    doc, _, _ = document()
    host = doc['provisioning']['templates'][m.CONFIG_PATHS[0]]['host_resource_profile']
    root = dict(path='C:/project', volume_id='1', file_id='2', owner_id='S-1-5-18')
    scope = dict(schema=p.MANAGED_LOOPBACK_APPLY_SCOPE_SCHEMA, platform='windows',
        ownership_mode='originalManagedLifetime', host_source=dict(t037_source_sha256='a'*64,
        host_resource_profile_sha256='b'*64, host_id='host'), root=root,
        loopback=dict(bootstrap_plan_sha256='c'*64, appcontainer_sid='S-1-15-2-123'), phase='APPLY')
    if fault == 'wrong_phase': scope['phase'] = 'RESTORE'
    elif fault == 'wrong_schema': scope['schema'] = p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA
    elif fault == 'extra': scope['loopback']['extra'] = 1
    elif fault == 'sid': scope['loopback']['appcontainer_sid'] = 'S-1-1-0'
    elif fault == 'sid_overflow': scope['loopback']['appcontainer_sid'] = 'S-1-15-2-4294967296'
    elif fault == 'bootstrap': scope['loopback']['bootstrap_plan_sha256'] = 'x'*64
    elif fault == 'root': scope['root']['path'] = ''
    elif fault == 'source': scope['host_source']['host_id'] = ''
    with pytest.raises(ExecutionContractError):
        p.scope_sha256(host['project_id'], 'host.change.apply', scope)


@pytest.mark.parametrize('sid', ['S-1-15-2-123', 'S-1-5-80-1-2-3-4-5'])
@pytest.mark.parametrize('phase', ['APPLY', 'RESTORE'])
def test_loopback_scope_accepts_canonical_appcontainer_and_service_sids(sid, phase):
    action = 'host.change.' + phase.lower()
    scope = dict(schema=(p.MANAGED_LOOPBACK_APPLY_SCOPE_SCHEMA if phase == 'APPLY'
                         else p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA),
        platform='windows', ownership_mode='originalManagedLifetime',
        host_source=dict(t037_source_sha256='a'*64, host_resource_profile_sha256='b'*64, host_id='host'),
        root=dict(path='C:/project', volume_id='1', file_id='2', owner_id='S-1-5-18'),
        loopback=dict(bootstrap_plan_sha256='c'*64, appcontainer_sid=sid), phase=phase)
    assert len(p.scope_sha256('project', action, scope)) == 64
