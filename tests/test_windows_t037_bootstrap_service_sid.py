"""Bootstrap RESTORE contracts for the primary service SID leaf receipt.

The dedicated service SID receipt keeps a non-null prior_resource_sha256 (the
digest of the captured original service subject) plus the exact plan backup
path, so the plain/sequence CREATE receipt path (null prior hash) can never
accept it. These tests pin the closed Bootstrap parse-time binding (row schema,
plan/host/profile digests, canonical receipt digest) and prove the actual
restore lane still re-verifies the pinned original backup, live subject and the
durable successful APPLY record before any effect: a self-consistent forged
receipt parses but is refused with no admission and no OS call.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import threading

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_service_sid as leaf
from comsol_mcp import _windows_t037_bootstrap as bootstrap
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_host_change import _normalize_supported_actions
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_broker import (
    WindowsScmError,
    WindowsScmServiceBroker,
    _SCM_TEST_API_TOKEN,
    SERVICE_CONTROL_STOP,
)
from tests.test_windows_host_change import _profile, _write_provider, _grant
from tests.test_windows_service_sid_controller import environment
from tests.test_windows_t037_broker import _ScmApi


def _raw(document):
    return json.dumps(document, separators=(',', ':')).encode()


def _wrapper(p):
    return WindowsT037ProfileV2(p, 'a' * 64, {'device': 1, 'inode': 2}, 'SOFTWARE_FIXTURE_ONLY')


def _service_plan(p):
    policy = p.windows_isolation
    desired = {key: getattr(policy, key) for key in
               ('service_name', 'service_start_name', 'service_logon_sid', 'service_sid', 'service_sid_type')}
    desired['schema'] = leaf.DESIRED_SCHEMA
    manifest = {
        'action_id': 'service-sid-config', 'resource_kind': 'windows_service',
        'resource_name': 'ComsolHost', 'operation': 'UPDATE', 'desired': desired,
        'baseline_identity': {'service_name': 'ComsolHost', 'sid_type': 0},
        'baseline_sha256': leaf.digest({'service_name': 'ComsolHost', 'sid_type': 0}),
        'backup_path': p.root.path + '\\backup', 'backup_sha256': '1' * 64,
    }
    return resources.build_host_change_plan(p, change_manifest=[manifest], operator_inputs={})


def _restore_document(wrapper, p, plan, receipt, *, rows=None, receipt_sha=None, host_id=None):
    rows = [dict(item) for item in receipt['actions']] if rows is None else rows
    return {
        'schema': bootstrap.SCHEMA, 'service_name': wrapper.service_name,
        'profile_source_sha256': wrapper.source_sha256, 'host_profile_sha256': wrapper.sha256,
        'project_id': p.project_id, 'phase': 'RESTORE', 'authorization_ref': 'restore-once',
        'plan': {'payload_json': plan.payload_json, 'sha256': plan.sha256},
        'receipt': {'plan_sha256': plan.sha256, 'host_id': host_id or p.host_id,
                    'platform': 'windows', 'actions': rows,
                    'receipt_sha256': receipt_sha or receipt['receipt_sha256']},
    }


def _crafted_receipt(p):
    plan = _service_plan(p)
    action = _normalize_supported_actions(plan, p)[1][0]
    row = {'action_id': action['action_id'], 'resource_kind': 'windows_service',
           'resource_key': action['resource_key'], 'created_resource_sha256': 'a' * 64,
           'prior_resource_sha256': 'b' * 64, 'prior_backup_path': action['proposed_backup_path']}
    receipt_sha = leaf.digest(leaf.receipt_body(plan, p, (row,)))
    return plan, action, {'actions': [row], 'receipt_sha256': receipt_sha}


def test_bootstrap_parses_exact_dedicated_service_sid_receipt_without_null_prior_hash():
    p = _profile()
    wrapper = _wrapper(p)
    plan, action, crafted = _crafted_receipt(p)
    doc = _restore_document(wrapper, p, plan, crafted)
    parsed = bootstrap.parse_bootstrap(_raw(doc), wrapper)
    assert parsed.phase == 'RESTORE' and parsed.plan.sha256 == plan.sha256
    assert parsed.receipt.receipt_sha256 == crafted['receipt_sha256']
    assert dict(parsed.receipt.actions[0]) == crafted['actions'][0]
    assert parsed.receipt.actions[0]['prior_resource_sha256'] == 'b' * 64
    assert parsed.receipt.actions[0]['prior_backup_path'] == action['proposed_backup_path']


@pytest.mark.parametrize('field', ['digest', 'envelope_host', 'envelope_plan', 'envelope_platform'])
def test_bootstrap_refuses_foreign_envelope_or_stale_digest(field):
    p = _profile()
    wrapper = _wrapper(p)
    plan, action, crafted = _crafted_receipt(p)
    doc = _restore_document(wrapper, p, plan, crafted)
    if field == 'digest':
        doc['receipt']['receipt_sha256'] = 'f' * 64
    elif field == 'envelope_host':
        doc['receipt']['host_id'] = 'other-host'
    elif field == 'envelope_plan':
        doc['receipt']['plan_sha256'] = '0' * 64
    else:
        doc['receipt']['platform'] = 'darwin'
    with pytest.raises(ExecutionContractError) as caught:
        bootstrap.parse_bootstrap(_raw(doc), wrapper)
    assert caught.value.code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'


@pytest.mark.parametrize('drift', ['prior_null', 'prior_upper', 'created_upper', 'backup_path_null',
                                   'backup_path_foreign', 'row_extra', 'row_missing_field',
                                   'action_id', 'resource_key', 'row_kind'])
def test_bootstrap_refuses_closed_row_drift_even_with_recomputed_digest(drift):
    p = _profile()
    wrapper = _wrapper(p)
    plan, action, crafted = _crafted_receipt(p)
    changes = {
        'prior_null': {'prior_resource_sha256': None},
        'prior_upper': {'prior_resource_sha256': 'B' * 64},
        'created_upper': {'created_resource_sha256': 'A' * 64},
        'backup_path_null': {'prior_backup_path': None},
        'backup_path_foreign': {'prior_backup_path': p.root.path + '\\evil'},
        'row_extra': {'invented': True},
        'action_id': {'action_id': 'other-action'},
        'resource_key': {'resource_key': '{99999999-9999-4999-8999-999999999999}'},
        'row_kind': {'resource_kind': 'wfp_filter'},
    }
    if drift == 'row_missing_field':
        row = {key: value for key, value in crafted['actions'][0].items() if key != 'resource_kind'}
        digest = leaf.digest(leaf.receipt_body(plan, p, (row,)))
        doc = _restore_document(wrapper, p, plan, {'actions': [row], 'receipt_sha256': digest})
    else:
        row = dict(crafted['actions'][0])
        row.update(changes[drift])
        digest = leaf.digest(leaf.receipt_body(plan, p, (row,)))
        doc = _restore_document(wrapper, p, plan, {'actions': [row], 'receipt_sha256': digest})
    with pytest.raises(ExecutionContractError) as caught:
        bootstrap.parse_bootstrap(_raw(doc), wrapper)
    assert caught.value.code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'


def test_bootstrap_refuses_two_row_and_profile_drift():
    p = _profile()
    wrapper = _wrapper(p)
    plan, action, crafted = _crafted_receipt(p)
    doc = _restore_document(wrapper, p, plan, crafted, rows=[crafted['actions'][0], dict(crafted['actions'][0])])
    with pytest.raises(ExecutionContractError) as caught:
        bootstrap.parse_bootstrap(_raw(doc), wrapper)
    assert caught.value.code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'
    foreign = _wrapper(replace(_profile(), profile_id='other-profile'))
    doc = _restore_document(wrapper, p, plan, crafted)
    with pytest.raises(WindowsScmError) as other:
        bootstrap.parse_bootstrap(_raw(doc), foreign)
    assert other.value.code == 'SCM_BOOTSTRAP_PROFILE_MISMATCH'
    # A fresh build mints a new ownership GUID and plan ID, so only the
    # receipt/plan digest binding can reject the swapped plan envelope.
    drifted = _service_plan(p)
    doc = _restore_document(wrapper, p, drifted, crafted)
    with pytest.raises(ExecutionContractError) as plan_drift:
        bootstrap.parse_bootstrap(_raw(doc), wrapper)
    assert plan_drift.value.code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'


def test_bootstrap_sequence_accepts_service_sid_restore_step():
    p = _profile()
    wrapper = _wrapper(p)
    plan, action, crafted = _crafted_receipt(p)
    step = {'step_index': 0, 'phase': 'RESTORE', 'authorization_ref': 'restore-once',
            'plan': {'payload_json': plan.payload_json, 'sha256': plan.sha256},
            'receipt': {'plan_sha256': plan.sha256, 'host_id': p.host_id, 'platform': 'windows',
                        'actions': [crafted['actions'][0]], 'receipt_sha256': crafted['receipt_sha256']}}
    document = {'schema': bootstrap.SEQUENCE_SCHEMA, 'service_name': wrapper.service_name,
                'profile_source_sha256': wrapper.source_sha256, 'host_profile_sha256': wrapper.sha256,
                'project_id': p.project_id, 'phase': 'RESTORE', 'apply_plan_order': [plan.sha256],
                'steps': [step]}
    parsed = bootstrap.parse_sequence(_raw(document), wrapper)
    assert parsed.phase == 'RESTORE' and len(parsed.steps) == 1
    assert parsed.steps[0].receipt.receipt_sha256 == crafted['receipt_sha256']
    bad_order = {**document, 'apply_plan_order': ['0' * 64]}
    with pytest.raises(WindowsScmError) as order:
        bootstrap.parse_sequence(_raw(bad_order), wrapper)
    assert order.value.code == 'SCM_BOOTSTRAP_APPLY_ORDER_INVALID'


def _restore_sha(env, receipt):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    action = _normalize_supported_actions(plan, p)[1][0]
    backup = leaf.read_backup(action['proposed_backup_path'], action['proposed_backup_sha256'])
    original = backup['document']['subject']
    subject = adapter._service_sid_observe(p.windows_isolation.service_name)
    return leaf.digest({
        'schema': 'comsol-mcp.windows-service-sid-restore/1', 'source_plan_sha256': plan.sha256,
        'source_receipt_sha256': receipt.receipt_sha256, 'profile_sha256': p.sha256,
        'subject_sha256': leaf.digest(subject), 'backup_sha256': backup['raw_sha256'],
        'original_subject_sha256': leaf.digest(original), 'resource_key': action['resource_key']})


def _bootstrap_submit(env, doc, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    monkeypatch.setattr(bootstrap, 'read_private_bootstrap', lambda _path: _raw(doc))
    if getattr(daemon, '_scoped_host_provider', None) is None:
        daemon._scoped_host_provider = provider
    daemon.queue = ThreadPoolExecutor(max_workers=1)
    daemon._dispatch_condition = threading.Condition()
    daemon._closing = False
    daemon._control_dispatch_inflight = 0
    holder = {}
    scm = _ScmApi()

    def main(runtime):
        runtime.mark_running()
        try:
            holder['result'] = bootstrap.submit_bootstrap(daemon, runtime, 'private-request').result(timeout=10)
        except BaseException as error:
            holder['error'] = error
        scm.handler(SERVICE_CONTROL_STOP, 0, None, None)

    try:
        WindowsScmServiceBroker._for_software_test(
            p.windows_isolation.service_name, main, api=scm, token=_SCM_TEST_API_TOKEN).run()
    finally:
        daemon.queue.shutdown(wait=True)
    return holder


def _restore_provider(tmp_path, p, plan, receipt, restore_sha):
    return _write_provider(tmp_path / 'restore-provider', p, [
        _grant(p, 'host.change.restore', 'restore-once', restore_sha, phase='RESTORE',
               source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])


def _wire_restore_provider(env, restore_provider):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    authority.authorization_verifier = restore_provider
    executor.provider = restore_provider
    daemon._scoped_host_provider = restore_provider


def test_actual_apply_bootstrap_restore_parse_and_simulated_execution(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, 'apply-once'))
        assert sdk.sid_type == 3
        doc = _restore_document(wrapper, p, plan,
                                {'actions': [dict(a) for a in receipt.actions],
                                 'receipt_sha256': receipt.receipt_sha256})
        parsed = bootstrap.parse_bootstrap(_raw(doc), wrapper)
        assert dict(parsed.receipt.actions[0]) == dict(receipt.actions[0])
        assert parsed.receipt.actions[0]['prior_resource_sha256'] is not None
        restore_provider = _restore_provider(tmp_path, p, plan, receipt, _restore_sha(env, receipt))
        _wire_restore_provider(env, restore_provider)
        result = _bootstrap_submit(env, doc, monkeypatch)
        assert 'error' not in result, repr(result.get('error'))
        assert result['result']['host_change_state'] == 'RESTORED_UNVERIFIED'
        assert sdk.sid_type == 0
        assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_self_consistent_forged_prior_hash_parses_but_restore_refuses_without_effect(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, 'apply-once'))
        forged_row = {**dict(receipt.actions[0]), 'prior_resource_sha256': 'e' * 64}
        forged_sha = leaf.digest(leaf.receipt_body(plan, p, (forged_row,)))
        doc = _restore_document(wrapper, p, plan,
                                {'actions': [forged_row], 'receipt_sha256': forged_sha})
        parsed = bootstrap.parse_bootstrap(_raw(doc), wrapper)  # shape-only parse must accept
        assert parsed.receipt.actions[0]['prior_resource_sha256'] == 'e' * 64
        restore_provider = _restore_provider(tmp_path, p, plan, receipt, _restore_sha(env, receipt))
        _wire_restore_provider(env, restore_provider)
        result = _bootstrap_submit(env, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'
        assert sdk.sid_type == 3  # forged prior hash never reached the service
        assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_tampered_original_backup_refuses_bootstrap_restore_before_admission(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, 'apply-once'))
        doc = _restore_document(wrapper, p, plan,
                                {'actions': [dict(a) for a in receipt.actions],
                                 'receipt_sha256': receipt.receipt_sha256})
        assert bootstrap.parse_bootstrap(_raw(doc), wrapper).receipt.receipt_sha256 == receipt.receipt_sha256
        tampered = json.loads(files.raw)
        tampered['profile_sha256'] = 'f' * 64
        files.raw = leaf.canonical(tampered)  # pinned backup bytes drift from the approved hash
        result = _bootstrap_submit(env, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_BACKUP_MISMATCH'
        assert sdk.sid_type == 3
        assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    finally:
        provider.close()
        store.close()


def test_missing_durable_apply_record_refuses_bootstrap_restore_without_effect(tmp_path, monkeypatch):
    env = environment(tmp_path, monkeypatch)
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = env
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, 'apply-once'))
        restore_provider = _restore_provider(tmp_path, p, plan, receipt, _restore_sha(env, receipt))
        with store.lock:
            store.db.execute("DELETE FROM operations")
            store.db.commit()
        doc = _restore_document(wrapper, p, plan,
                                {'actions': [dict(a) for a in receipt.actions],
                                 'receipt_sha256': receipt.receipt_sha256})
        assert bootstrap.parse_bootstrap(_raw(doc), wrapper).receipt.receipt_sha256 == receipt.receipt_sha256
        _wire_restore_provider(env, restore_provider)
        result = _bootstrap_submit(env, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_SCM_RECEIPT_MISMATCH'
        assert sdk.sid_type == 3
        assert store.db.execute("SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
        restore_provider.close()
    finally:
        provider.close()
        store.close()

