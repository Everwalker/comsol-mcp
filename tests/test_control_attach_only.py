"""Local attach-only control selection: software fixtures, no live daemon."""
import builtins
import json
import stat
from types import SimpleNamespace

import pytest
from comsol_mcp import _control_client as client
from comsol_mcp import _server


class FakePath:
    def __init__(self, state, part):
        self.state, self.part = state, part

    def __truediv__(self, name):
        return FakePath(self.state, {'control-private': 'home', 'control.json': 'endpoint', 'control.log': 'log'}[name])

    def resolve(self):
        return self

    def is_symlink(self):
        return self.state.get(self.part + '_link', False)

    def lstat(self):
        if not self.state['home_exists']:
            raise FileNotFoundError('SECRET_PATH')
        kind = stat.S_IFLNK if self.state.get('home_link') else stat.S_IFDIR
        return SimpleNamespace(st_mode=kind | self.state['mode'], st_uid=self.state['uid'])

    def stat(self):
        return self.lstat()

    def exists(self):
        return self.state['endpoint_exists'] if self.part == 'endpoint' else self.state['home_exists']

    def mkdir(self, **kwargs):
        self.state['mutations'].append('mkdir')

    def read_text(self, **kwargs):
        return self.state['endpoint_json']

    def open(self, *args, **kwargs):
        self.state['mutations'].append('log-open')
        return FakeStream()


class FakeStream:
    def __enter__(self): return self
    def __exit__(self, *args): return False


@pytest.fixture
def attach(monkeypatch):
    state = {'env': {'COMSOL_SERVER_MCP_CONTROL_MODE': 'attach-only'}, 'uid': 501,
             'mode': 0o700, 'home_exists': True, 'endpoint_exists': True,
             'endpoint_json': json.dumps({'pid': 1234, 'port': 1777, 'process_start_epoch_ms': 202,
                                          'token': 'TEST_SECRET_TOKEN'}),
             'health': {'success': True, 'data': {'code_identity': client.LOADED_CODE_IDENTITY,
                                                  'control_pid': 1234, 'control_start_epoch_ms': 202}},
             'rpc': {'success': True},
             'calls': [], 'mutations': [], 'spawn': 0, 'alive': 0, 'scm': []}
    class OS:
        name = 'posix'
        environ = state['env']
        @staticmethod
        def getuid(): return 501
        @staticmethod
        def chmod(*args): state['mutations'].append('chmod')
    monkeypatch.setattr(client, 'os', OS)
    monkeypatch.setattr(_server, 'COMSOL_SERVER_MCP_HOME', FakePath(state, 'root'))
    def spawn(*args): state['spawn'] += 1
    def alive(*args): state['alive'] += 1; return True
    def request(endpoint, payload, timeout):
        state['calls'].append(payload['operation'])
        if type(endpoint.get('port')) is not int or not 1 <= endpoint['port'] <= 65535 or not isinstance(endpoint.get('token'), str):
            raise ValueError('SENSITIVE_EXCEPTION SECRET_PATH TEST_SECRET_TOKEN')
        value = state['health'] if payload['operation'] == 'session_health' else state['rpc']
        if isinstance(value, BaseException): raise value
        return value
    def verify(locator):
        state['scm'].append(locator)
        if locator != 'valid': raise ValueError('SECRET_PATH TEST_SECRET_TOKEN')
        return {'pid': 1234, 'port': 1777, 'process_start_epoch_ms': 202, 'token': 'TEST_SECRET_TOKEN'}
    monkeypatch.setattr(client, '_spawn_control_daemon', spawn)
    monkeypatch.setattr(client, '_alive', alive)
    monkeypatch.setattr(client, '_request', request)
    original_import = builtins.__import__
    def import_module(name, globals=None, locals=None, fromlist=(), level=0):
        if name == '_windows_scm_endpoint' and level == 1:
            return SimpleNamespace(verify_endpoint=verify)
        return original_import(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, '__import__', import_module)
    return state


def dispatch():
    return client.dispatch('registry_list', {'limit': 1}, {'request_id': 'r', 'idempotency_key': 'k'})


def no_effect(state):
    assert state['spawn'] == state['alive'] == 0
    assert state['mutations'] == []


def assert_refusal(state):
    result = dispatch()
    assert result['success'] is False
    assert result['error']['code'] == 'CONTROL_REQUEST_NOT_SUBMITTED'
    assert result['error']['safe_retry'] is False
    assert result['data']['status'] == 'NOT_SUBMITTED'
    assert result['data']['control_startup_outcome'] == 'NOT_ATTEMPTED'
    for secret in ('TEST_SECRET_TOKEN', 'SECRET_PATH', 'SENSITIVE_EXCEPTION'):
        assert secret not in json.dumps(result)
    no_effect(state)


def test_attach_success_health_and_real_dispatch_path(attach):
    assert client.ensure_control() == {'pid': 1234, 'port': 1777, 'process_start_epoch_ms': 202,
                                       'token': 'TEST_SECRET_TOKEN'}
    attach['calls'].clear()
    assert dispatch()['success'] is True
    assert attach['calls'] == ['session_health', 'registry_list']
    no_effect(attach)


@pytest.mark.parametrize('field,value', [
    ('home_exists', False), ('root_link', True), ('home_link', True),
    ('uid', 777), ('mode', 0o755), ('endpoint_exists', False), ('endpoint_link', True),
    ('endpoint_json', 'SECRET_PATH {'), ('endpoint_json', '[]'),
    ('endpoint_json', '{"port":1777}'), ('endpoint_json', '{"port":0,"token":"TEST_SECRET_TOKEN"}'),
    ('health', {'success': False, 'secret': 'TEST_SECRET_TOKEN'}),
    ('health', ['TEST_SECRET_TOKEN']), ('health', {'success': 1}),
    ('health', TimeoutError('SENSITIVE_EXCEPTION SECRET_PATH TEST_SECRET_TOKEN')),
])
def test_attach_refuses_unsafe_endpoint_and_health_without_effects(attach, field, value):
    attach[field] = value
    assert_refusal(attach)


@pytest.mark.parametrize('mode', ['attach-only', 'auto'])
@pytest.mark.parametrize('pid,birth', [
    (0, 0), (0, 202), (-1, 202), (2**32, 202), (True, 202), (1234.0, 202),
    (1234, 0), (1234, -1), (1234, 2**53), (1234, True), (1234, float('inf')),
])
def test_local_modes_refuse_invalid_endpoint_even_with_matching_health(attach, mode, pid, birth):
    attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = mode
    attach['endpoint_json'] = json.dumps({
        'pid': pid, 'port': 1777, 'process_start_epoch_ms': birth, 'token': 'TEST_SECRET_TOKEN',
    })
    attach['health']['data'].update(control_pid=pid, control_start_epoch_ms=birth)
    result = dispatch()
    assert result['error']['code'] == 'CONTROL_REQUEST_NOT_SUBMITTED'
    assert result['error']['safe_retry'] is False
    assert result['data']['status'] == 'NOT_SUBMITTED'
    assert attach['calls'] == []
    assert attach['spawn'] == attach['alive'] == 0
    assert 'log-open' not in attach['mutations']
    assert 'TEST_SECRET_TOKEN' not in json.dumps(result)
    if mode == 'attach-only':
        no_effect(attach)
        assert result['data']['control_startup_outcome'] == 'NOT_ATTEMPTED'


@pytest.mark.parametrize('mode', ['attach-only', 'auto'])
def test_local_modes_refuse_extra_endpoint_keys_without_replacement(attach, mode):
    attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = mode
    endpoint = json.loads(attach['endpoint_json'])
    endpoint['extra'] = 'unexpected'
    attach['endpoint_json'] = json.dumps(endpoint)
    result = dispatch()
    assert result['error']['code'] == 'CONTROL_REQUEST_NOT_SUBMITTED'
    assert result['data']['status'] == 'NOT_SUBMITTED'
    assert attach['calls'] == []
    assert attach['spawn'] == attach['alive'] == 0
    assert 'log-open' not in attach['mutations']
    if mode == 'attach-only':
        no_effect(attach)


@pytest.mark.parametrize('identity', [None, 'sha256:' + '0' * 64, 'sha256:invalid', {'digest': 'invalid'}],
                         ids=['missing', 'mismatch', 'malformed-string', 'malformed-type'])
@pytest.mark.parametrize('mode', ['attach-only', 'scm'])
def test_explicit_attach_rejects_unproven_code_identity_without_spawn(attach, identity, mode):
    if mode == 'scm':
        attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = 'valid'
    attach['health'] = {'success': True, 'data': {'control_pid': 1234, 'control_start_epoch_ms': 202}}
    if identity is not None:
        attach['health']['data']['code_identity'] = identity
    result = dispatch()
    no_effect(attach)
    assert result['success'] is False
    assert result['error']['code'] == 'CONTROL_REQUEST_NOT_SUBMITTED'
    assert result['error']['type'] == 'ControlCodeIdentityError'
    assert 'owner_pid=1234' in result['error']['message']
    assert 'owner_start_epoch_ms=202' in result['error']['message']
    assert 'TEST_SECRET_TOKEN' not in json.dumps(result)
    assert result['data']['control_startup_outcome'] == 'NOT_ATTEMPTED'
    assert attach['calls'] == ['session_health']


@pytest.mark.parametrize('mode', ['attach-only', 'scm'])
@pytest.mark.parametrize('field,value', [('control_pid', 1235), ('control_start_epoch_ms', 203)])
def test_explicit_attach_rejects_mismatched_owner(attach, mode, field, value):
    if mode == 'scm':
        attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = 'valid'
    attach['health']['data'][field] = value
    result = dispatch()
    assert result['error']['type'] == 'ControlCodeIdentityError'
    assert 'owner_pid=1234' in result['error']['message']
    assert 'owner_start_epoch_ms=202' in result['error']['message']
    assert result['data']['control_startup_outcome'] == 'NOT_ATTEMPTED'
    assert attach['calls'] == ['session_health']
    no_effect(attach)


@pytest.mark.parametrize('mode', ['auto', 'attach-only', 'scm'])
@pytest.mark.parametrize('field', ['control_pid', 'control_start_epoch_ms'])
@pytest.mark.parametrize('value', ['missing', None, True, '1234', 1234.0])
def test_all_attach_modes_reject_missing_or_malformed_owner(attach, mode, field, value):
    if mode == 'scm':
        attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = 'valid'
    else:
        attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = mode
    if value == 'missing':
        del attach['health']['data'][field]
    else:
        attach['health']['data'][field] = value
    result = dispatch()
    assert result['success'] is False
    assert result['error']['type'] == 'ControlCodeIdentityError'
    assert result['data']['status'] == 'NOT_SUBMITTED'
    assert attach['calls'] == ['session_health']
    assert attach['spawn'] == attach['alive'] == 0


@pytest.mark.parametrize('mode', ['attach-only', 'scm'])
def test_explicit_attach_rejects_malformed_matching_identity(attach, monkeypatch, mode):
    if mode == 'scm':
        attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = 'valid'
    monkeypatch.setattr(client, 'LOADED_CODE_IDENTITY', 'sha256:invalid')
    attach['health']['data']['code_identity'] = client.LOADED_CODE_IDENTITY
    result = dispatch()
    assert result['error']['type'] == 'ControlCodeIdentityError'
    assert result['data']['control_startup_outcome'] == 'NOT_ATTEMPTED'
    assert attach['calls'] == ['session_health']
    no_effect(attach)


@pytest.mark.parametrize('value', ['', 'AUTO', 'invalid'])
def test_invalid_mode_fails_closed(attach, value):
    attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = value
    assert_refusal(attach)
    assert attach['calls'] == []


def test_scm_takes_priority_even_blank_or_invalid_mode(attach):
    attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = ''
    assert_refusal(attach)
    assert attach['scm'] == [''] and attach['calls'] == []
    attach['env']['COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG'] = 'valid'
    attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = 'invalid'
    assert client.ensure_control()['port'] == 1777
    assert attach['scm'] == ['', 'valid'] and attach['calls'] == ['session_health']
    no_effect(attach)


@pytest.mark.parametrize('mode', [None, 'auto'])
def test_auto_existing_preserves_creation_and_health(attach, mode):
    if mode is None: del attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE']
    else: attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = mode
    assert dispatch()['success'] is True
    assert attach['calls'] == ['session_health', 'registry_list']
    assert attach['mutations'] == ['mkdir', 'chmod']
    assert attach['spawn'] == attach['alive'] == 0


def test_auto_missing_endpoint_preserves_spawn_path(attach, monkeypatch):
    del attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE']
    reads = iter([None, {'pid': 1234, 'process_start_epoch_ms': 202, 'port': 1777, 'token': 'TEST_SECRET_TOKEN'}])
    monkeypatch.setattr(client, '_read_endpoint', lambda home: next(reads))
    assert client.ensure_control()['port'] == 1777
    assert attach['spawn'] == 1 and attach['calls'] == ['session_health']
    assert attach['mutations'] == ['mkdir', 'chmod', 'log-open']


def test_postdispatch_unknown_never_replays_or_leaks(attach):
    attach['rpc'] = TimeoutError('SENSITIVE_EXCEPTION SECRET_PATH TEST_SECRET_TOKEN')
    result = dispatch()
    assert result['error']['code'] == 'EXECUTION_STATE_UNKNOWN'
    assert result['error']['safe_retry'] is False and result['data']['status'] == 'UNKNOWN'
    assert attach['calls'] == ['session_health', 'registry_list']
    assert all(secret not in json.dumps(result) for secret in ('SENSITIVE_EXCEPTION', 'SECRET_PATH', 'TEST_SECRET_TOKEN'))
    no_effect(attach)


def test_real_request_auth_with_fake_urlopen(attach, monkeypatch):
    # Restore the canonical function saved before the fixture patches transport.
    monkeypatch.setattr(client, '_request', ORIGINAL_REQUEST)
    calls = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return json.dumps({'success': True, 'data': {'code_identity': client.LOADED_CODE_IDENTITY,
                                                          'control_pid': 1234, 'control_start_epoch_ms': 202}}).encode()
    def urlopen(request, timeout):
        calls.append((request.full_url, request.get_header('Authorization'), json.loads(request.data)['operation'], timeout))
        return Response()
    monkeypatch.setattr(client, 'urlopen', urlopen)
    assert dispatch()['success'] is True
    assert [call[2] for call in calls] == ['session_health', 'registry_list']
    assert all(call[0] == 'http://127.0.0.1:1777/rpc' and call[1] == 'Bearer TEST_SECRET_TOKEN' for call in calls)
    assert calls[0][3] == 1.0
    no_effect(attach)


ORIGINAL_REQUEST = client._request


@pytest.mark.parametrize('value', ['BAD_MODE_SENTINEL', 'attach_only', 'AUTO', ''])
def test_invalid_control_mode_names_variable_without_echoing_value(attach, value):
    attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = value
    assert_refusal(attach)
    result = dispatch()
    message = result['error']['message']
    assert result['error']['type'] == 'ControlModeSelectionError'
    assert 'COMSOL_SERVER_MCP_CONTROL_MODE' in message
    assert 'auto' in message and 'attach-only' in message
    assert 'COMSOL_SERVER_MCP_CONTROL_MODE' in result['error']['action']
    assert attach['calls'] == []
    if value:
        assert value not in json.dumps(result)


def test_attach_only_preflight_failure_keeps_attach_only_diagnostic(attach):
    attach['home_exists'] = False
    result = dispatch()
    assert result['error']['type'] == 'LocalAttachOnlyError'
    assert 'attach-only control preflight' in result['error']['message']
    assert 'COMSOL_SERVER_MCP_CONTROL_MODE' not in json.dumps(result)
    assert_refusal(attach)


@pytest.mark.parametrize('mode', [None, 'auto', 'attach-only'])
def test_supported_modes_keep_existing_routes_without_mode_diagnostic(attach, mode):
    if mode is None:
        del attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE']
    else:
        attach['env']['COMSOL_SERVER_MCP_CONTROL_MODE'] = mode
    assert dispatch()['success'] is True
    assert attach['calls'] == ['session_health', 'registry_list']
    if mode == 'attach-only':
        assert attach['mutations'] == []
    else:
        assert attach['mutations'] == ['mkdir', 'chmod']
    assert attach['spawn'] == attach['alive'] == 0
