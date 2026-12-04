"""Real Controller/Store/ledger/adapter/Worker; COMSOL RPC and OS boundary fakes."""
import copy,json,time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import pytest
from comsol_mcp import _g3_results as results
from comsol_mcp._java_worker import PersistentJavaWorker,JavaWorkerPaths
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._ephemeral_result_ticket import current_scope
from tests.test_g3_results import _activity015_partial_tree,Entity,FList

class _RpcSDK:
    def __init__(self,tree):self.tree=tree;self.objects={};self.ids={};self.types={};self.calls=[];self.scope=None;self.fingerprint='persistent-stable';self.counter=0;self.fault=None;self.inject=None
    def value(self,value):
        if value is None or type(value) in (str,bytes,bytearray,bool,int,float):return value
        if isinstance(value,Mapping):return {str(key):self.value(child) for key,child in value.items()}
        if isinstance(value,(list,tuple)):return [self.value(child) for child in value]
        key=id(value);is_model=value is self.tree.model
        handle=self.ids.get(key) if is_model else None
        if handle not in self.objects:
            handle='h-'+str(uuid4());self.ids[key]=handle;self.objects[handle]=value
            self.types[handle]='com.comsol.model.Model' if is_model else 'com.comsol.model.FixtureSDKEntity'
        return {'$worker_handle':handle,'generation':1,'java_type':self.types[handle]}
    def request(self,body,*,timeout_s=None,require_source_binding=False,before_dispatch=None,predispatch_context=None):
        if (require_source_binding or body.get('type') in {'code_compile','code_execute'}
                or before_dispatch is not None or predispatch_context is not None):
            raise AssertionError('synthetic RPC does not support source-bound or code requests')
        self.calls.append(copy.deepcopy(body));self.scope=current_scope() or self.scope
        if self.inject is not None:
            injected=self.inject(body)
            if injected is not None:return injected
        try:
            kind=body['type']
            if kind=='model':value=self.tree.model
            elif kind=='model_snapshot':value={'model_tag':body['tag'],'server_instance_id':'public-test-epoch','fingerprint':self.fingerprint,'external_event_counter':self.counter}
            elif kind=='g2_entity_identity':
                left=body.get('left_handle');right=body.get('right_handle')
                if (type(body.get('generation')) is not int or body.get('generation')!=1
                        or type(left) is not str or type(right) is not str
                        or left not in self.objects or right not in self.objects):
                    raise ValueError('synthetic identity requires two current handles and generation 1')
                value={'same_reference':self.objects[left] is self.objects[right],
                       'generation':1,'identity_scope':'java_reference_identity'}
            elif kind=='g2_release_handles':
                handles=body.get('handles')
                if type(handles) is not list or not handles or len(set(handles))!=len(handles):
                    raise ValueError('invalid synthetic release handle batch')
                if any(handle not in self.objects for handle in handles):
                    raise ValueError('synthetic release referenced an unknown handle')
                if any(self.types.get(handle)=='com.comsol.model.Model' for handle in handles):
                    raise ValueError('synthetic release attempted to remove a protected Model root')
                for handle in handles:
                    released=self.objects.pop(handle)
                    self.types.pop(handle,None)
                    key=id(released)
                    if self.ids.get(key)==handle:self.ids.pop(key,None)
                value={'generation':body.get('generation'),'released_count':len(handles)}
            elif kind=='call':
                node=self.objects[body['handle']];method=body['method'];args=body.get('args',[])
                value=getattr(node,method)(*args)
            elif kind=='health':value={'instance_id':'synthetic-point-worker','generation':1,'connected':True,'server':'endpoint'}
            else:raise ValueError('unsupported synthetic RPC '+kind)
            return {'ok':True,'status':'SUCCEEDED','type':kind,'request_id':body['request_id'],'result':self.value(value),
                    'queued_at_ms':'1','started_at_ms':'2','completed_at_ms':'3'}
        except Exception as exc:return {'ok':False,'status':'FAILED','type':body['type'],'request_id':body['request_id'],
            'failure':{'code':'ENGINE_CALL_FAILED','message':str(exc),'execution_state_unknown':False},
            'execution_state_unknown':False,'result':None}

def _public(tmp_path,monkeypatch):
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    args['points']=[{'x':-10.0,'y':0.0}];args['frame']='spatial'
    tree.model.collections['func']=FList()
    for component in tree.components.items.values():component.collections['func']=FList()
    monkeypatch.setattr('comsol_mcp._managed_backend.default_comsol_help_roots',lambda project_root:[Path(project_root)])
    sdk=_RpcSDK(tree);root=tmp_path/'project';root.mkdir()
    worker=PersistentJavaWorker(JavaWorkerPaths(root,Path('/usr/bin/java'),project_root=root),state_dir=tmp_path/'worker')
    worker._generation=1
    def recorded_request(body,**kwargs):
        worker.__dict__.setdefault('_submitted_request_types',{})[body['request_id']]=body['type']
        reply=sdk.request(body,**kwargs)
        if reply.get('request_id')==body['request_id']:
            worker._known_requests[body['request_id']]=dict(reply)
        return reply
    worker._request=recorded_request
    service=ExecutionService(SessionLedger('public-test-session','public-test-epoch'),SimpleNamespace(model_snapshot=worker.backend_snapshot),project_root=root)
    ref=service.bind_model('Model')['execution']['model_ref']
    monkeypatch.setattr(ManagedBackend,'_require_g2_isolation',lambda self:{'status':'SYNTHETIC_OS_BOUNDARY_ONLY'})
    daemon=ControlDaemon(tmp_path/'control',service=service,registry={},worker=worker,project_root=root)
    daemon.backend.worker_identity={'connection_epoch':1,'worker_instance_id':'synthetic-point-worker','server_instance_id':'public-test-epoch'}
    created=daemon.dispatch({'operation':'project.create','arguments':{'label':'ephemeral read ticket software test','workspace':str(root/'workspace'),'policy':{'permissions':['inspect','project_write','compute'],'timeouts':{}}},'execution':{'request_id':'create','idempotency_key':'create'}})
    assert created['success'];project=created['data']['project']['project_id'];daemon.backend._bind_model_project(ref,project);daemon.backend.persist()
    return daemon,service,ref,project,sdk,tree,nodes,args

def test_rpc_sdk_refuses_source_binding_and_code_requests():
    sdk=_RpcSDK(SimpleNamespace())
    for body,kwargs in (
        ({'type':'call'}, {'require_source_binding':True}),
        ({'type':'code_execute'}, {}),
        ({'type':'code_compile'}, {}),
        ({'type':'call'}, {'before_dispatch':lambda:None}),
        ({'type':'call'}, {'predispatch_context':object()}),
    ):
        with pytest.raises(AssertionError,match='does not support source-bound or code requests'):
            sdk.request(body,**kwargs)
    assert sdk.calls==[]

def _call(daemon,ref,project,args,key,revision):
    response=daemon.dispatch({'operation':'operation_call','arguments':{'operation_id':'result.at_points','arguments':copy.deepcopy(args)},'execution':{'project_id':project,'session_id':ref['session_id'],'model_ref':ref,'expected_revision':revision,'request_id':key,'idempotency_key':key,'rpc_timeout_s':10,'queue_timeout_s':10,'execution_timeout_s':None}})
    if response.get('execution',{}).get('job_id'):
        from tools.run_native_w23_te_science import _wait_job
        response=_wait_job(daemon,response,deadline_epoch=time.time()+10,cleanup_reserve_s=1,label=key,evidence=daemon.state_dir if hasattr(daemon,'state_dir') else daemon.backend.home)
    return response


def test_actual_public_builtin_ticket_preserves_revision_for_consecutive_units(tmp_path,monkeypatch):
    daemon,service,ref,project,sdk,tree,nodes,args=_public(tmp_path,monkeypatch)
    try:
        first=_call(daemon,ref,project,args,'Hz',0)
        assert first['success'],first
        failed=[r for r in sdk.scope.rows if r['status']=='FAILED']
        assert failed and all(r['handled_failure'] is True and r['ok'] is False and r['failure']['code']=='ENGINE_CALL_FAILED' for r in failed)
        assert first['data']['solution_axes']['pair_mapping_complete'] is False
        proof=sdk.scope._quarantine_disposition
        assert proof is not None and proof.scope is sdk.scope and proof.ticket is sdk.scope.ticket
        assert proof.worker is sdk.scope.binding.worker and proof.generation==sdk.scope.binding.identity['connection_epoch']
        assert sdk.scope._release_rows_valid() is False and sdk.scope._quarantine_disposition_used is True
        assert service.ledger._models['Model'].revision==0, (
            sdk.scope.invalid, sdk.scope.entered, sdk.scope.finished,
            sdk.scope.consumed, sdk.scope.binding.used,
            sdk.scope._release_rows_valid(), sdk.scope.container, sdk.scope.feature,
            [(r['kind'],r['method'],r.get('status'),r.get('release_handles'),
              r.get('release_receipt'),r.get('value')) for r in sdk.scope.rows],
        )
        args['spec']['units']=['GHz']
        second=_call(daemon,ref,project,args,'GHz',0)
        assert second['success'],second
        assert service.ledger._models['Model'].revision==0
        assert tree.numerical.items=={} and all(node.type_id=='Interp' for node in nodes)
    finally:daemon.close()


@pytest.mark.parametrize('ownership,unverified', [
    ('mcp_owned', False), ('user_owned', False), ('user_owned', True)])
def test_stationary_singleton_count_only_skips_empty_tuple_in_real_ticket_path(tmp_path, monkeypatch, ownership, unverified):
    from tests.test_g3_results import _stationary_count_tree, FInterp

    daemon, service, ref, project, sdk, _tree, _nodes, _args = _public(tmp_path, monkeypatch)
    tree = _stationary_count_tree(1)
    tree.model.collections['func'] = FList()
    for component in tree.components.items.values():
        component.collections['func'] = FList()
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard('getSolnum', (outer, strict)) or [1]
    tree.numerical.factory = lambda tag, kind: FInterp(
        tag, kind, complex_=False, props={'data': None, 'expr': [], 'unit': ['K'], 'coord': None})
    def coordinates(self, values):
        self._guard('setInterpolationCoordinates', (values,))
        self.coords, self.values = values, [[[300.0]]]
    monkeypatch.setattr(FInterp, 'setInterpolationCoordinates', coordinates, raising=False)
    monkeypatch.setattr(FInterp, 'getCoordinates', lambda self: self.coords, raising=False)
    sdk.tree = tree
    service.ledger.model_ownership['Model'] = ownership
    if unverified:
        tree.solver.props['getNU'] = 2
        def unknown_diagnostic(body):
            if body.get('method') == 'getNU':
                return {'ok': False, 'status': 'FAILED', 'type': body['type'], 'request_id': body['request_id'],
                        'failure': {'code': 'ENGINE_CALL_FAILED', 'execution_state_unknown': True},
                        'execution_state_unknown': True}
            return None
        sdk.inject = unknown_diagnostic
    args = {'points': [{'x': 0.005, 'y': 0.0}], 'coordinate_unit': 'm', 'frame': 'spatial',
            'spec': {'expressions': ['T'], 'units': ['K'], 'complex_mode': 'real',
                     'solution': {'dataset': 'dset1', 'solution': 'sol1'}}}
    try:
        result = _call(daemon, ref, project, args, 'stationary-'+ownership, 0)
        if unverified:
            assert result['success'] is False and result['error']['code'] == 'EXECUTION_STATE_UNKNOWN'
            assert any(call.get('method') == 'getNU' for call in sdk.calls), [
                (call.get('type'), call.get('method'), call.get('args')) for call in sdk.calls
            ]
            assert not any(call.get('method') == 'getData' for call in sdk.calls)
            return
        assert result['success'], result
        assert result['data']['solution_axes']['numeric_count_observation']['numeric_solution_count'] == 1
        assert result['data']['solution_axes']['pair_mapping_complete'] is False
        assert not any(call.get('method') == 'getSolnums' for call in sdk.calls)
        if ownership == 'user_owned':
            assert sdk.scope.invalid is True
            assert service.ledger._models['Model'].revision == 1
    finally:
        daemon.close()


def _failed(body,status='FAILED'):
    return {'ok':False,'status':status,'type':body['type'],'request_id':body['request_id'],
            'failure':{'code':'ENGINE_CALL_FAILED','message':'synthetic native boundary refusal',
                       'execution_state_unknown':False},
            'execution_state_unknown':False,'result':None}

@pytest.mark.parametrize('fault', ['required-unit','required-data','required-budget','mutation','cleanup','timeout','unobserved',
    'incomplete','unknown-failure','wrong-request','wrong-receiver','wrong-mutation-receiver','epoch','generation','ref','ticket','callback','fingerprint','counter','tags'])
def test_actual_public_untrusted_or_incomplete_audit_never_suppresses_revision(tmp_path,monkeypatch,fault):
    daemon,service,ref,project,sdk,tree,nodes,args=_public(tmp_path,monkeypatch)
    injected=False
    def inject(body):
        nonlocal injected
        method=body.get('method')
        target={'required-unit':'getStringArray','required-data':'getData','required-budget':'getSize',
                'mutation':'set','cleanup':'remove','timeout':'getSolnums','unobserved':'getSolnums','incomplete':'getSolnums',
                'unknown-failure':'getSolnums','wrong-request':'getSolnums','wrong-receiver':'getSolnums','wrong-mutation-receiver':'getData',
                'epoch':'getData','generation':'getData','ref':'getData','ticket':'getData','callback':'getData','fingerprint':'getData','counter':'getData','tags':'remove'}[fault]
        if injected or method!=target or fault=='required-unit' and body.get('args')!=['unit']:return None
        injected=True
        if fault in {'required-unit','required-data','required-budget','mutation','cleanup'}:return _failed(body)
        if fault=='timeout':
            from comsol_mcp._java_worker import JavaWorkerTimeout
            raise JavaWorkerTimeout('synthetic native timeout')
        if fault=='unobserved':return _failed(body,'RUNNING')
        if fault=='incomplete':return {'ok':False,'type':body['type'],'request_id':body['request_id']}
        if fault=='unknown-failure':return {**_failed(body),'failure':{'code':'ENGINE_CALL_FAILED','execution_state_unknown':True,'message':'terminal FAILED but effect unknown'}}
        if fault=='wrong-request':return {**_failed(body),'request_id':'different actual request'}
        if fault in {'wrong-receiver','wrong-mutation-receiver'}:
            from comsol_mcp._java_worker import RemoteJava
            receiver=sdk.scope.container if fault=='wrong-mutation-receiver' else sdk.ids[id(tree.numerical)]
            try:RemoteJava(daemon.backend.worker,receiver,1)._call('set' if fault=='wrong-mutation-receiver' else 'getSolnums',*(['data','dset1'] if fault=='wrong-mutation-receiver' else [[]]))
            except Exception:pass
        if fault=='epoch':daemon.backend.worker_identity={**daemon.backend.worker_identity,'worker_instance_id':'changed-actor'}
        if fault=='generation':daemon.backend.worker._generation+=1
        if fault=='ref':
            from dataclasses import replace
            service.ledger._models['Model'].ref=replace(service.ledger._models['Model'].ref,generation=2)
        if fault=='ticket':object.__setattr__(sdk.scope.ticket,'request_hash','different-ticket')
        if fault=='callback':sdk.scope.binding.callback=lambda _: None
        if fault=='fingerprint':sdk.fingerprint='persistent changed'
        if fault=='counter':sdk.counter+=1
        if fault=='tags':tree.numerical.items['foreign-persistent']=Entity('Foreign')
        return None
    sdk.inject=inject
    try:
        response=_call(daemon,ref,project,args,'fault-'+fault,0)
        assert injected
        import os
        capture = os.environ.get('W23_ACTIVITY020_TICKET_CAPTURE')
        if capture:
            out = Path(capture); out.mkdir(parents=True, exist_ok=True)
            (out / ('original19-fault-' + fault + '.json')).write_text(json.dumps({
                'source_only': True, 'native': 'NOT_RUN', 'fault': fault,
                'injected': injected, 'actual_sdk_requests': sdk.calls,
                'private_scope_rows': sdk.scope.rows if sdk.scope is not None else [],
                'private_scope_invalid': sdk.scope.invalid if sdk.scope is not None else None,
                'response': response, 'revision': service.ledger._models['Model'].revision,
            }, indent=2, sort_keys=True) + '\n')
        assert service.ledger._models['Model'].revision>0 or not response['success'],response
        if response['success']:assert service.ledger._models['Model'].revision==1
        assert sdk.scope is not None
        # The same server-only context cannot be consumed a second time.
        assert sdk.scope.consume({},'succeeded',False,sdk.scope.callback) is False
    finally:daemon.close()


def test_caller_json_cannot_mint_builtin_context_and_generic_evaluate_bumps(tmp_path,monkeypatch):
    daemon,service,ref,project,sdk,tree,nodes,args=_public(tmp_path,monkeypatch)
    try:
        from comsol_mcp._execution_contract import ModelRef
        result=service.execute_legacy('result_at_points',lambda _: {'success':True,'readonly':True,'changed':False,
            'cleanup':{'created':True,'removed':True},'data':{'cleanup':{'created':True,'removed':True}}},
            {'readonly':True},model_ref=service.ledger._models[ref['model_tag']].ref,expected_revision=0,request_id='fake-json',effect='evaluate')
        assert service.ledger._models['Model'].revision==1
    finally:daemon.close()


def test_actual_store_idempotency_replay_does_not_reuse_or_redispatch_private_proof(tmp_path,monkeypatch):
    daemon,service,ref,project,sdk,tree,nodes,args=_public(tmp_path,monkeypatch)
    try:
        first=_call(daemon,ref,project,args,'same-ticket',0)
        assert first['success'] and service.ledger._models['Model'].revision==0
        count=len(sdk.calls);scope=sdk.scope
        second=_call(daemon,ref,project,args,'same-ticket',0)
        assert second['success'] and len(sdk.calls)==count
        assert scope.consumed is True and scope.binding.used is True
        assert scope.consume(first,'succeeded',False,scope.callback) is False
    finally:daemon.close()


def test_ordinary_write_ticket_still_increments_managed_revision(tmp_path,monkeypatch):
    daemon,service,ref,project,sdk,tree,nodes,args=_public(tmp_path,monkeypatch)
    try:
        service.execute_legacy('node_property_set',lambda _: {'success':True,'data':{'status':'APPLIED'}}, {},
            model_ref=service.ledger._models['Model'].ref,expected_revision=0,request_id='ordinary-write',effect='project_write')
        assert service.ledger._models['Model'].revision==1
    finally:daemon.close()
