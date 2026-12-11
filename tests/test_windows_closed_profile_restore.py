"""SOFTWARE_ONLY materialized profile chain and closed-wrapper regression tests."""
import ctypes as C
import json
import socket
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comsol_mcp import _windows_bootstrap_host_restore_guard as guard
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp import _windows_scm_broker_sid as sid
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_t037 as t
from comsol_mcp import _windows_t037_wfp as wfp
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_bootstrap_broker_materialization import (
    HOST, materialized, plan_for_companion)
from tests.test_windows_bootstrap_service_lifecycle import model_wfp_snapshot

_WFP_API_TYPE = wfp.CtypesWindowsWfpMutationApi


@pytest.fixture
def installed(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail('SOFTWARE_ONLY: native/process/network unavailable')
    monkeypatch.setattr(C, 'WinDLL', refused, raising=False)
    monkeypatch.setattr(subprocess, 'Popen', refused)
    monkeypatch.setattr(subprocess, 'run', refused)
    monkeypatch.setattr(socket, 'create_connection', refused)
    monkeypatch.setattr(b, '_retained', [])
    monkeypatch.setattr(b, '_retained_companions', [])
    monkeypatch.setattr(n, 'host_domains', lambda: dict(HOST))
    original, backend, _ = materialized()
    original.handoff_runtime()
    raw, _ = plan_for_companion(original)
    original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    # Exercise the native owner's actual frozen-chain branch, with only native
    # observation APIs modeled; the install and manifest pins remain real fakes.
    original._seal = b._SEAL
    monkeypatch.setattr(loopback, 'FirewallapiLoopbackApi', lambda: SimpleNamespace(read=lambda: []))
    monkeypatch.setattr(wfp, 'CtypesWindowsWfpMutationApi',
                        lambda: SimpleNamespace(observe_snapshot=model_wfp_snapshot))
    original._lifecycle['phase'] = 'RUNNING'
    return original, backend


def docs(original):
    files = dict(original._configuration.resolved.files)
    return json.loads(files[m.CONFIG_PATHS[0]]), json.loads(files[m.BROKER_CONFIG_PATH])


def with_version(document, version):
    result = dict(document)
    result['schema'] = getattr(t, 'PROFILE_SCHEMA_V' + str(version))
    if version < 4:
        result.pop('finite_targets')
        result.pop('prepared_launch', None)
    if version < 3:
        result.pop('job_limits')
    return result


def replace_chain(monkeypatch, original, profile_raw, config_raw):
    # Isolate the cross-document checks with controlled tampering: the authentic
    # configuration would reject changed frozen bytes earlier at check_original.
    cfg = original._configuration
    files = dict(cfg.resolved.files)
    files[m.CONFIG_PATHS[0]], files[m.BROKER_CONFIG_PATH] = profile_raw, config_raw
    monkeypatch.setattr(cfg, 'resolved', replace(cfg.resolved, files=tuple(files.items())))
    monkeypatch.setattr(cfg, 'check_original', lambda owner: None)
    monkeypatch.setattr(cfg, 'compare_external', lambda: None)
    monkeypatch.setattr(cfg, 'compare_manifest_node', lambda node: None)


@pytest.mark.parametrize('version', [2, 3, 4])
def test_closed_versions_bind_frozen_chain_and_witness(installed, monkeypatch, version):
    original, _ = installed
    profile, config = docs(original)
    if version != 4:
        raw = b.canonical(with_version(profile, version))
        config['profile_document_sha256'] = b.digest(raw)
        replace_chain(monkeypatch, original, raw, b.canonical(config))
    baseline = guard.capture_host_baseline(original)
    witness = guard.prove_broker_host_effects_restored(original)
    assert baseline['target_present'] is False
    assert witness['profile_sha256'] == b.digest(dict(original._configuration.resolved.files)[m.CONFIG_PATHS[0]])
    assert witness['wfp_pinned_resources_absent'] is True
    assert witness['loopback_state'] == 'TARGET_ABSENT'


@pytest.mark.parametrize('damage,code', [
    ('v1', 'HOST_RESTORE_PROFILE_UNBOUND'), ('unknown', 'HOST_RESTORE_PROFILE_UNBOUND'),
    ('mismatched', 'HOST_RESTORE_PROFILE_UNBOUND'),
    ('extra', 'HOST_RESTORE_PROFILE_UNBOUND'), ('duplicate', 'HOST_RESTORE_PROFILE_UNBOUND'),
    ('digest', 'HOST_RESTORE_PROFILE_CHAIN'), ('core', 'HOST_RESTORE_PROFILE_CHAIN'),
    ('sid', 'HOST_RESTORE_PROFILE_BINDING'), ('primary_sid', 'HOST_RESTORE_PROFILE_BINDING')])
@pytest.mark.parametrize('stage', ['baseline', 'restore'])
def test_frozen_chain_refuses_mutations(installed, monkeypatch, damage, code, stage):
    original, _ = installed
    guard.capture_host_baseline(original)
    profile, config = docs(original)
    if damage == 'v1': profile['schema'] = t.PROFILE_SCHEMA
    if damage == 'unknown': profile['schema'] = 'unknown'
    if damage == 'mismatched': profile['schema'] = t.PROFILE_SCHEMA_V2
    if damage == 'extra': profile['unexpected'] = True
    raw = b.canonical(profile)
    if damage == 'duplicate': raw = raw[:-1] + b',"schema":"duplicate"}'
    config['profile_document_sha256'] = b.digest(raw)
    if damage == 'digest': config['profile_document_sha256'] = 'f' * 64
    if damage == 'core': config['store_security_descriptor_sha256'] = 'f' * 64
    if damage == 'sid': original._companion.service_sid = 'S-1-5-18'
    if damage == 'primary_sid': original.service_sid = 'S-1-5-18'
    replace_chain(monkeypatch, original, raw, b.canonical(config))
    with pytest.raises(b.BootstrapError) as error:
        (guard.capture_host_baseline if stage == 'baseline'
         else guard.prove_broker_host_effects_restored)(original)
    assert error.value.code == code


def test_drifted_barrier_source_refused(installed):
    original, backend = installed
    guard.capture_host_baseline(original)
    node = original.nodes[b.BARRIER_SOURCE_RELATIVE]
    backend.tree[node.path]['data'] = b'drift'
    with pytest.raises(b.BootstrapError) as error:
        guard.prove_broker_host_effects_restored(original)
    assert error.value.code == 'TREE_DRIFT'


@pytest.mark.parametrize('value', [None, [], {'schema': []}, {'schema': t.PROFILE_SCHEMA}, {'schema': 'unknown'}])
def test_dispatch_rejects_unclosed_schema(value):
    with pytest.raises(t.WindowsT037Error) as error:
        t.parse_closed_profile_wrapper_document(value, source_sha256='0' * 64)
    assert error.value.code == t.ERROR_PROFILE_INVALID


@pytest.mark.parametrize('version', [2, 3, 4])
def test_broker_pinned_profile_versions(installed, monkeypatch, version):
    original, _ = installed
    document, _ = docs(original)
    raw = b.canonical(with_version(document, version))
    wrapper = t.parse_closed_profile_wrapper_document(json.loads(raw), source_sha256=b.digest(raw))
    executor = SimpleNamespace(profile=wrapper.host_resource_profile)
    actual = {'raw': raw, 'sha256': b.digest(raw), 'security': {'identity': {}, 'security_semantics': 'TEST'}}
    monkeypatch.setattr(sid, '_read_pinned_file', lambda *args, **kwargs: actual)
    sid._verify_broker_profile_document(executor, 'pinned', b.digest(raw))


def test_broker_v4_uses_pinned_handle_reader(installed, tmp_path, monkeypatch):
    from tests.test_windows_scm_broker_sid import BROKER_PROFILE, stack
    original, _ = installed
    raw = dict(original._configuration.resolved.files)[m.CONFIG_PATHS[0]]
    wrapper = t.parse_closed_profile_wrapper_document(json.loads(raw), source_sha256=b.digest(raw))
    monkeypatch.setattr(wfp, 'CtypesWindowsWfpMutationApi', _WFP_API_TYPE)
    _, _, files, adapter = stack(tmp_path, monkeypatch)
    files.files['t037.json'] = raw
    executor = SimpleNamespace(profile=wrapper.host_resource_profile, api=adapter, software_only=True)
    sid._verify_broker_profile_document(executor, BROKER_PROFILE, b.digest(raw))
    assert any(row[0] == 'read' for row in files.calls if isinstance(row, tuple))


@pytest.mark.parametrize('damage,code', [
    ('v1', 'HOST_CHANGE_SCM_BROKER_PROFILE_INVALID'),
    ('unknown', 'HOST_CHANGE_SCM_BROKER_PROFILE_INVALID'),
    ('mismatched', 'HOST_CHANGE_SCM_BROKER_PROFILE_INVALID'),
    ('extra', 'HOST_CHANGE_SCM_BROKER_PROFILE_INVALID'),
    ('duplicate', 'HOST_CHANGE_SCM_BROKER_PROFILE_INVALID'),
    ('digest', 'HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED'),
    ('host', 'HOST_CHANGE_SCM_BROKER_PROFILE_HOST_MISMATCH')])
def test_broker_pinned_profile_refuses_invalid(installed, monkeypatch, damage, code):
    original, _ = installed
    document, _ = docs(original)
    parsed = t.parse_closed_profile_wrapper_document(document, source_sha256='0' * 64)
    executor = SimpleNamespace(profile=parsed.host_resource_profile)
    if damage == 'v1': document['schema'] = t.PROFILE_SCHEMA
    if damage == 'unknown': document['schema'] = 'unknown'
    if damage == 'mismatched': document['schema'] = t.PROFILE_SCHEMA_V2
    if damage == 'extra': document['unexpected'] = True
    if damage == 'host': document['host_resource_profile']['profile_id'] = 'different'
    raw = b.canonical(document)
    if damage == 'duplicate': raw = raw[:-1] + b',"schema":"duplicate"}'
    actual = {'raw': raw, 'sha256': b.digest(raw), 'security': {'identity': {}, 'security_semantics': 'TEST'}}
    monkeypatch.setattr(sid, '_read_pinned_file', lambda *args, **kwargs: actual)
    with pytest.raises(ExecutionContractError) as error:
        sid._verify_broker_profile_document(executor, 'pinned', 'f' * 64 if damage == 'digest' else b.digest(raw))
    assert error.value.code == code
