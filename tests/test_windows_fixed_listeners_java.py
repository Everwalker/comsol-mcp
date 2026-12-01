"""Real local Java/software startup controls; no Windows/native admission proof."""
from dataclasses import replace
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import textwrap

import pytest

from comsol_mcp import _java_worker as worker_module, _session_server as server, _windows_t037 as t037
from tests.test_java_worker import COMSOL_ROOT, JDK11
from tests.test_session_server import _startup_runtime
from tests.test_windows_fixed_listeners import factory_for
from tests.test_windows_network_intent import network_profile_and_plan

ROOT=Path(__file__).resolve().parents[1]
JAVA_SOURCE=ROOT/'comsol_mcp/worker_java/PersistentComsolWorker.java'
HARNESS=ROOT/'tests/java/PersistentComsolWorkerFixedListenerHarness.java'


def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope='module')
def java_setup(tmp_path_factory):
    output=os.environ.get('COMSOL_MCP_FIXED_LISTENER_TEST_EVIDENCE')
    base=Path(output) if output else tmp_path_factory.mktemp('fixed-listener-java-software')
    base.mkdir(parents=True,exist_ok=True)
    if (base/'java-compile.json').exists():raise AssertionError('REFUSE_TEST_EVIDENCE_OVERWRITE')
    javac=JDK11/'bin'/('javac.exe' if sys.platform=='win32' else 'javac')
    java=JDK11/'bin'/('java.exe' if sys.platform=='win32' else 'java')
    if not javac.is_file() or not java.is_file():pytest.skip('NOT_RUN: existing JDK11 compiler/runtime unavailable')
    jars=sorted((COMSOL_ROOT/'apiplugins').glob('*.jar'))
    if not jars:pytest.skip('NOT_RUN: existing API classpath unavailable for production Worker compile')
    classes=base/'classes';classes.mkdir();classpath=os.pathsep.join(map(str,jars))
    command=[str(javac),'-encoding','UTF-8','-cp',classpath,'-d',str(classes),str(JAVA_SOURCE),str(HARNESS)]
    completed=subprocess.run(command,cwd=ROOT,capture_output=True,text=True,timeout=120)
    (base/'java-compile.stdout').write_text(completed.stdout);(base/'java-compile.stderr').write_text(completed.stderr)
    receipt={'command':command,'exit':completed.returncode,'production_source_sha256':digest(JAVA_SOURCE),
        'harness_source_sha256':digest(HARNESS),'scope':'Compile only; no COMSOL Server/GUI or ModelUtil call'}
    (base/'java-compile.json').write_text(json.dumps(receipt,indent=2)+'\n')
    assert completed.returncode==0,completed.stdout+completed.stderr
    return base,java,classes,classpath


@pytest.mark.parametrize('prefer_ipv6',['true','false'])
def test_real_constructor_and_ready_bind_ipv4_even_when_default_prefers_ipv6(java_setup,prefer_ipv6):
    base,java,classes,classpath=java_setup
    tmp=base/('jvm-tmp-'+prefer_ipv6);tmp.mkdir()
    command=[str(java),'-Djava.net.preferIPv6Addresses='+prefer_ipv6,'-Djava.io.tmpdir='+str(tmp),
        '-cp',str(classes)+os.pathsep+classpath,'comsol_mcp.worker_java.PersistentComsolWorkerFixedListenerHarness',
        str(base/('probe-'+prefer_ipv6))]
    completed=subprocess.run(command,cwd=ROOT,capture_output=True,text=True,timeout=30)
    (base/('probe-'+prefer_ipv6+'.stdout')).write_text(completed.stdout)
    (base/('probe-'+prefer_ipv6+'.stderr')).write_text(completed.stderr)
    receipt={'command':command,'exit':completed.returncode,'production_source_sha256':digest(JAVA_SOURCE),
        'harness_source_sha256':digest(HARNESS),'actual_main_class_sha256':digest(classes/'comsol_mcp/worker_java/PersistentComsolWorker.class')}
    (base/('probe-'+prefer_ipv6+'.json')).write_text(json.dumps(receipt,indent=2)+'\n')
    assert completed.returncode==0,completed.stdout+completed.stderr
    line=next(line for line in completed.stdout.splitlines() if line.startswith('FIXED_LISTENER_SOFTWARE_PASS '))
    result=json.loads(line.split(' ',1)[1]);assert result['occupied_fixed_port_refused']
    assert result['cases'][0]['requested_port']==0 and result['cases'][1]['requested_port']>0
    assert all(r['actual_host']==r['ready_host']=='127.0.0.1' and r['actual_port']==r['ready_port']
        and r['actual_tcp_accept'] for r in result['cases'])
    assert result['COMSOL_calls']==0 and result['native_admission']=='NOT_RUN'


def test_full_python_fixed_startup_rejects_ordinary_popen_as_original_t037_owner(java_setup,monkeypatch,tmp_path):
    """Real ordinary JVM cannot supply the private original Windows HANDLE."""
    from tests._prepared_launch_software_fixture import enter_test, worker_start
    base,java,classes,classpath=java_setup
    actual_identity=worker_module.process_identity
    original_popen=subprocess.Popen
    original_children=[];launches=[]
    with ExitStack() as stack:
        enter_test(stack)
        factory,worker,processes,commands,compiled,health,reads=worker_start(monkeypatch,tmp_path/'prepared')
        api=factory._api;env=api._prepared_fixture;model=api._software_child_model
        server_port=factory.network_intent.server_listen_port
        worker_port=factory.network_intent.worker_listen_port
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as reservation:
            reservation.bind(('127.0.0.1',worker_port))
        launcher=server.OwnedServerLauncher(process_factory=factory,platform_name='win32',
            process_identity_reader=lambda pid:dict(alive=model['alive'],start_epoch_ms=123456),
            listener_reader=lambda port:[(456,server.CanonicalSocket('127.0.0.1',port))] if model['alive'] else [],
            ready_timeout_s=0.1,poll_interval_s=0.001)
        handle=launcher.start(env.runtime(),'project','session')
        monkeypatch.setattr(worker_module,'process_identity',actual_identity)
        monkeypatch.setattr(worker_module.socket,'create_connection',lambda *a,**kw:pytest.fail('RPC without original T037 owner'))
        monkeypatch.setattr(worker,'health',lambda **kw:pytest.fail('health without original T037 owner'))
        def software_factory(self,command,**options):
            from comsol_mcp._windows_t037_admission import _factory_birth_scope, _factory_static_a_scope, _require_factory_runtime
            with _factory_birth_scope(self), _factory_static_a_scope(self):
                self.preflight()
                _require_factory_runtime(self)
                assert self is factory and '--endpoint-file' in command
                from comsol_mcp._windows_t037_launch_inputs import consume_launch_inputs
                inputs=consume_launch_inputs(self,command,options,'worker')
                inputs.verify_protected_material(self)
                endpoint=env.Path(command[command.index('--endpoint-file')+1])._host()
                lock_root=env.Path(command[command.index('--server-lock-root')+1])._host()
                actual=[str(java),'-Djava.io.tmpdir='+str(tmp_path),'-Djava.net.preferIPv6Addresses=true',
                    '-cp',str(classes)+os.pathsep+classpath,'comsol_mcp.worker_java.PersistentComsolWorker',
                    '--port',str(worker_port),'--endpoint-file',str(endpoint),
                    '--server-lock-root',str(lock_root),'--generation','1']
                environment=dict(os.environ,COMSOL_MCP_WORKER_TOKEN=options['env']['COMSOL_MCP_WORKER_TOKEN'])
                child=original_popen(actual,cwd=str(tmp_path),env=environment,
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
                original_children.append(child)
                launches.append(dict(requested_command=list(command),actual_command=actual,pid=child.pid))
                return child
        monkeypatch.setattr(t037.T037SessionProcessFactory,'__call__',software_factory)
        record={'scope':'PREPARED_MANIFEST_WITH_ORDINARY_LOCAL_JVM_NOT_T037_NATIVE',
            'production_source_sha256':digest(JAVA_SOURCE),'profile_sha256':factory.profile.sha256,
            'source_profile_sha256':factory.profile.source_sha256,
            'expected_server_port':server_port,'expected_worker_port':worker_port,
            'COMSOL_Server_GUI_starts':0,'Windows_host_changes':0,'native_admission':'NOT_RUN'}
        try:
            with pytest.raises(worker_module.JavaWorkerError) as caught:worker.start(startup_timeout_s=30)
            ready=json.loads((worker.state_dir/'worker_endpoint.json').read_text())
            assert caught.value.execution_state_unknown and worker._startup_unknown is caught.value
            assert handle.endpoint==handle.expected_endpoint==factory.network_endpoint('server')
            assert worker._expected_endpoint==('127.0.0.1',worker_port)
            assert handle.network_intent==worker._network_intent==factory.network_intent
            assert ready['host']=='127.0.0.1' and ready['port']==worker_port and ready['pid']==worker._process.pid
            assert ready['process_start_epoch_ms']==actual_identity(worker._process.pid)['start_epoch_ms']
            assert worker._fixed_process is worker._process and worker._fixed_launch_owner is None
            assert t037._native_g2_session_launch_owner(worker._process) is None
            assert worker._listener_identity is None and worker._port is None and worker._generation is None
            with pytest.raises(worker_module.JavaWorkerError):worker.endpoint
            with pytest.raises(worker_module.JavaWorkerError):worker.close()
            record.update(state='SOFTWARE_STARTUP_REFUSED_NO_ORIGINAL_T037_OWNER',
                ready={k:v for k,v in ready.items() if k!='token'},ready_token_matches_launch=ready['token']==worker._token,
                ordinary_popen_is_not_native_owner=True,worker_identity='UNKNOWN_ORIGINAL_PROCESS_RETAINED',RPC_calls=0,
                actual_worker_class_sha256=digest(classes/'comsol_mcp/worker_java/PersistentComsolWorker.class'))
            stopped=launcher.stop(handle,timeout_s=5)
            record['production_cleanup']={'worker_original_retained':worker._process is not None,'server_stop':stopped}
        except BaseException as exc:
            record.update(state='FAILED_SOFTWARE_STARTUP',error_type=type(exc).__name__,message=str(exc),
                worker_unknown=worker._startup_unknown is not None,original_worker_retained=worker._process is not None)
            raise
        finally:
            cleanup=[]
            for child in original_children:
                if child.poll() is None:child.terminate()
                code=child.wait(timeout=10);cleanup.append({'pid':child.pid,'returncode':code,'exact_original_popen_reaped':True})
            record['launches']=launches;record['test_fixture_original_children_cleanup']=cleanup
            (base/'full-python-startup.json').write_text(json.dumps(record,indent=2,default=lambda x:x.__dict__)+'\n')
