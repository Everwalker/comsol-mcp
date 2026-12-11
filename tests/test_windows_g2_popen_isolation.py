"""Software-only Windows Session-1 Popen isolation and drift controls."""
from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from comsol_mcp import _g2_isolation as isolation, _platform_process
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._session_context import (
    CanonicalSocket, OwnedServerProcessIdentity, SessionEndpointIdentity,
    SessionRuntimeConfig, SessionRuntimeContext, session_state_directory,
)
from comsol_mcp._session_server import _server_directories, build_server_command


def _popen(pid, args):
    # Construct exact Popen objects without launching a process.
    process = subprocess.Popen.__new__(subprocess.Popen)
    process._child_created = False
    process.pid = pid
    process.args = list(args)
    process.poll = lambda: None
    return process


@pytest.fixture
def session(tmp_path, monkeypatch):
    installation = tmp_path / r'C:\Program Files\COMSOL\COMSOL64\Multiphysics'
    source = installation / 'bin' / 'win64' / 'comsolmphserver.exe'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'inert server image')
    state_root = tmp_path / 'state'
    project_root = tmp_path / 'project'
    project_root.mkdir()
    project_id, session_id, worker_id = 'project', 'session', 'worker'
    home = session_state_directory(state_root, project_id, session_id)
    worker_state = home / 'worker'
    worker_state.mkdir(parents=True)
    directories = _server_directories(home / 'owned-server')
    directories.preferences.mkdir(parents=True)
    private = directories.private_installation / 'bin' / 'win64' / 'comsolmphserver.exe'
    private.parent.mkdir(parents=True)
    private.write_bytes(source.read_bytes())
    runtime = SessionRuntimeConfig(
        runtime_id='runtime', comsol_version='6.4', installation_root=installation,
        java_executable=installation / 'java.exe', classpath=(installation / 'x.jar',),
        preferences_dir=tmp_path / 'prefs', session_state_root=state_root,
    )
    server_args = build_server_command(directories, platform_name='win32')
    worker_args = [r'C:\Program Files\COMSOL\COMSOL64\Multiphysics\java\win64\bin\java.exe',
                   '-cp', r'C:\Program Files\COMSOL\worker.jar', 'Worker', '--state', str(worker_state)]
    server, process = _popen(90101, server_args), _popen(90102, worker_args)
    socket = CanonicalSocket('127.0.0.1', 23145)
    server_identity = OwnedServerProcessIdentity(
        pid=server.pid, birth='start_epoch_ms:1800000000450', executable=str(private.resolve()),
        listener_sockets=(socket,), start_epoch_ms=1800000000450,
        launch_argv_sha256=isolation._sha256_argv(server_args),
        executable_sha256=hashlib.sha256(source.read_bytes()).hexdigest(), runtime_id='runtime',
    )
    ledger = SimpleNamespace(session_id=session_id, server_ownership='mcp_managed', server_instance_id='server')
    service = SimpleNamespace(ledger=ledger, _windows_t037_profile=None)
    worker = SimpleNamespace(_process=process, state_dir=worker_state, generation=7)
    backend = SimpleNamespace(worker=worker, service=service, project_root=project_root,
                              endpoint_key='127.0.0.1:23145', worker_identity={
                                  'server_ownership': 'mcp_managed', 'runtime_id': 'runtime',
                                  'worker_instance_id': worker_id, 'connection_epoch': 7,
                                  'server_instance_id': 'server', 'endpoint': '127.0.0.1:23145'})
    births = {server.pid: 1800000000450, process.pid: 1800000000470}
    calls = []
    def identity(pid, *, platform_name=None):
        calls.append((pid, platform_name))
        return {'alive': pid in births, 'start_epoch_ms': births.get(pid)}
    monkeypatch.setattr(_platform_process, 'process_identity', identity)
    monkeypatch.setattr(isolation.sys, 'platform', 'win32')
    ManagedBackend._bind_runtime_observation_context(
        backend, installation_root=installation, runtime_id='runtime', worker_instance_id=worker_id,
        connection_epoch=7, server_instance_id='server', endpoint='127.0.0.1:23145', legacy=False,
    )
    endpoint = SessionEndpointIdentity('127.0.0.1', 23145, 7, socket, server_identity)
    context = SessionRuntimeContext(
        project_id=project_id, session_id=session_id, project_root=project_root, runtime=runtime,
        endpoint=endpoint, backend=backend, worker_instance_id=worker_id, worker=worker, service=service,
        server_handle=server, server_ownership='mcp_managed', process_identity=server_identity,
        client_connected=True, client_retired=False, connected_host='127.0.0.1', connected_port=23145,
        server_started_by_mcp=True,
    )
    command = [subprocess.list2cmdline(worker_args)]
    def snapshot(pid):
        return {'pid': pid, 'command': command[0], 'command_sha256': isolation._sha256_text(command[0])}
    monkeypatch.setattr(isolation, '_windows_process_snapshot', snapshot)
    rows = [
        {'pid': server.pid, 'state': 'LISTEN', 'endpoint': '127.0.0.1:23145', 'local_endpoint': '127.0.0.1:23145'},
        {'pid': server.pid, 'state': 'ESTABLISHED', 'local_endpoint': '127.0.0.1:23145', 'remote_endpoint': '127.0.0.1:42001'},
        {'pid': process.pid, 'state': 'ESTABLISHED', 'local_endpoint': '127.0.0.1:42001', 'remote_endpoint': '127.0.0.1:23145'},
    ]
    monkeypatch.setattr(isolation, '_windows_socket_rows', lambda port: rows)
    return SimpleNamespace(context=context, backend=backend, worker=worker, service=service,
                           server=server, process=process, rows=rows, births=births,
                           command=command, calls=calls, worker_args=worker_args)


def _verify(s):
    return isolation.verify_session_owned_server(s.context, backend=s.backend, worker=s.worker, service=s.service)


def _refused(s):
    with pytest.raises(ExecutionContractError) as caught:
        _verify(s)
    assert caught.value.code == 'ISOLATION_PROOF_REQUIRED'


def test_windows_popen_binding_and_verification(session):
    binding = session.backend._runtime_observation_binding
    assert binding.worker_native_owner is None
    assert binding.worker_process_pid == session.process.pid
    assert binding.worker_process_start_epoch_ms == session.births[session.process.pid]
    assert binding.worker_process_argv_sha256 == isolation._sha256_argv(session.worker_args)
    assert binding.worker_state_dir == str(Path(session.worker.state_dir).resolve())
    assert '"C:\\Program Files\\COMSOL' in session.command[0]
    proof = _verify(session)
    assert proof['verified'] is True and proof['worker_pid'] == session.process.pid
    assert session.calls.count((session.server.pid, 'nt')) == 2
    assert session.calls.count((session.process.pid, 'nt')) == 3


@pytest.mark.parametrize('mutation', ['fake_server', 'profile', 'native_binding'])
def test_non_popen_or_native_profile_routes_to_strict_verifier(session, monkeypatch, mutation):
    actual = isolation._verify_windows_session_owned_server
    calls = []
    def strict(*args, **kwargs):
        calls.append(True)
        return actual(*args, **kwargs)
    monkeypatch.setattr(isolation, '_verify_windows_session_owned_server', strict)
    if mutation == 'fake_server':
        session.context = replace(session.context, server_handle=SimpleNamespace(pid=session.server.pid))
    elif mutation == 'profile':
        session.service._windows_t037_profile = object()
    else:
        session.backend._runtime_observation_binding = replace(session.backend._runtime_observation_binding, worker_native_owner=object())
    _refused(session)
    assert calls == [True]


@pytest.mark.parametrize('tamper', ['extra_arg', 'different_path'])
def test_tampered_command_fails(session, tamper):
    args = list(session.worker_args)
    if tamper == 'extra_arg':
        args.append('--extra')
    else:
        args[0] = args[0].replace('COMSOL64', 'other')
    session.command[0] = subprocess.list2cmdline(args)
    _refused(session)


@pytest.mark.parametrize('tamper', ['missing', 'unpaired', 'pid'])
def test_socket_drift_fails(session, tamper):
    if tamper == 'missing':
        session.rows.pop()
    elif tamper == 'unpaired':
        session.rows[-1]['local_endpoint'] = '127.0.0.1:42002'
    else:
        session.rows[-1]['pid'] = 99999
    _refused(session)


@pytest.mark.parametrize('tamper', ['pid', 'birth', 'binding'])
def test_worker_identity_drift_fails(session, tamper):
    if tamper == 'pid':
        session.process.pid += 1
    elif tamper == 'birth':
        session.births[session.process.pid] += 1
    else:
        session.backend._runtime_observation_binding = replace(
            session.backend._runtime_observation_binding, worker_process_pid=99999)
    _refused(session)


def test_binding_replacement_during_socket_inspection_fails(session, monkeypatch):
    def rows(_port):
        session.backend._runtime_observation_binding = replace(session.backend._runtime_observation_binding)
        return session.rows
    monkeypatch.setattr(isolation, '_windows_socket_rows', rows)
    _refused(session)


@pytest.mark.parametrize('mutation', ['worker_process', 'birth', 'argv', 'identity', 'profile'])
def test_drift_during_socket_inspection_fails(session, monkeypatch, mutation):
    def rows(_port):
        if mutation == 'worker_process':
            session.worker._process = _popen(session.process.pid, session.worker_args)
        elif mutation == 'birth':
            session.births[session.process.pid] += 1
        elif mutation == 'argv':
            session.process.args.append('--tampered')
        elif mutation == 'identity':
            session.backend.worker_identity['runtime_id'] = 'other'
        else:
            session.service._windows_t037_profile = object()
        return session.rows
    monkeypatch.setattr(isolation, '_windows_socket_rows', rows)
    _refused(session)


def test_windows_command_line_uses_exact_quoted_argv(monkeypatch):
    args = [r'C:\Program Files\COMSOL\COMSOL64\Multiphysics\bin\win64\comsolmphserver.exe',
            '-prefsdir', r'C:\Users\Some User\session\preferences']
    command = [subprocess.list2cmdline(args)]
    monkeypatch.setattr(isolation, '_process_snapshot', lambda pid, **kw: {
        'pid': pid, 'command': command[0], 'command_sha256': isolation._sha256_text(command[0])})
    isolation._verify_macos_live_command(1234, args, label='Server', is_windows=True)
    command[0] += ' --extra'
    with pytest.raises(ExecutionContractError) as caught:
        isolation._verify_macos_live_command(1234, args, label='Server', is_windows=True)
    assert caught.value.code == 'ISOLATION_PROOF_REQUIRED'


def test_windows_admission_owner_is_unsupported(session):
    session.worker._coupled_admission_owner = object()
    with pytest.raises(ExecutionContractError) as caught:
        _verify(session)
    assert caught.value.code == 'UNSUPPORTED_PLATFORM'
