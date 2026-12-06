"""SOURCE_ONLY real production G3/Scope/Service with synthetic SDK transport.
Actual021 rows prove identities/domain scope, not actual Interp numerical results.
"""
import copy,json,os
from pathlib import Path
import pytest
from tests.test_ephemeral_result_ticket import _public,_call,Entity,_failed
from tools import run_native_w23_saved_mph_diagnostic as runner

class Selection(Entity):
    def __init__(self,*,global_=False):
        super().__init__();self.g='geom1';self.d=1;self.n='selInputPort' if global_ else '';self.ids=[1,3,5] if global_ else [];self.global_=global_
    def geom(self,*args):
        self._guard('geom',args)
        if args:self.g,self.d=args
        return self.g if not args else self
    def dim(self):self._guard('dim',());return self.d
    def named(self,*args):
        self._guard('named',args)
        if args:self.n=args[0];self.ids=[1,3,5] if self.n=='selInputPort' else [8,10,12]
        return self.n if not args else self
    def entities(self):self._guard('entities',());return list(self.ids)
    def isInheriting(self):self._guard('isInheriting',());return False
    def set(self,ids):self._guard('set',(ids,));self.ids=list(ids)

class SelectionList(Entity):
    def __init__(self,tags):super().__init__();self._tags=list(tags)
    def tags(self):self._guard('tags',());return list(self._tags)

def setup(tmp_path,monkeypatch):
    out=_public(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out
    global_sel=Selection(global_=True);selection_list=SelectionList(['selInputPort']);comp=tree.components.items['comp1']
    def component_selection(*args):
        if not args:return selection_list
        if len(args)==1 and args[0]=='selInputPort':return global_sel
        raise KeyError(args)
    comp.selection=component_selection;comp.selection_list=selection_list
    factory=tree.numerical.factory
    def create(tag,kind):
        node=factory(tag,kind);child=Selection();node.selection=lambda:child;node.child=child;return node
    tree.numerical.factory=create
    args['spec']['selection']=runner.plane_selection('1');args['spec']['entity_dim']=1
    return out,global_sel

def _fresh_model_component_handles(sdk,tree):
    import uuid
    original_value=sdk.value;serial=0
    def value(obj):
        nonlocal serial
        result=original_value(obj)
        if obj is tree.model or obj is tree.components.items['comp1']:
            # Every published handle must stay in the SDK's handle→type table,
            # both so a later lookup of the same object reuses a described
            # handle and so the Model-root release guard still recognises it.
            serial+=1;handle='h-'+str(uuid.uuid4());sdk.objects[handle]=obj;sdk.ids[id(obj)]=handle
            sdk.types[handle]=result['java_type']
            return {**result,'$worker_handle':handle}
        return result
    sdk.value=value

def _named_chain_scope():
    from types import SimpleNamespace
    from comsol_mcp._ephemeral_result_ticket import _Scope
    scope=SimpleNamespace(
        selection_request={'kind':'named','component':'comp1','tag':'selInputPort'},
        binding=SimpleNamespace(identity={'connection_epoch':1},ref=SimpleNamespace(model_tag='Model')),
        known_handles={'root','component','list','selected'},
        rows=[
            {'ordinal':0,'kind':'model','tag':'Model','done':True,'ok':True,'status':'SUCCEEDED',
             'return_handle':'root','return_generation':1},
            {'ordinal':1,'kind':'call','method':'component','receiver':'root','args':['comp1'],
             'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'component','return_generation':1},
            {'ordinal':2,'kind':'call','method':'selection','receiver':'component','args':[],
             'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'list','return_generation':1},
            {'ordinal':3,'kind':'call','method':'tags','receiver':'list','args':[],'generation':1,
             'done':True,'ok':True,'status':'SUCCEEDED','value':['selInputPort']},
            {'ordinal':4,'kind':'call','method':'selection','receiver':'component','args':['selInputPort'],
             'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'selected','return_generation':1},
        ])
    return _Scope,scope

def capture(fault,sdk,response,revision):
    dest=os.environ.get('W23_ACTIVITY022_SELECTION_CAPTURE')
    if dest:
        p=Path(dest);p.mkdir(parents=True,exist_ok=True);(p/(fault+'.json')).write_text(json.dumps({'source_only':True,'native':'NOT_RUN','fault':fault,'response':response,'revision':revision,'actual_sdk_requests':sdk.calls,'private_scope_rows':sdk.scope.rows,'private_consume':sdk.scope.consumed,'scope_invalid':sdk.scope.invalid,'selection_records':sdk.scope.selection_records},indent=2)+'\n')

def test_original_public_scope_consume_accepts_only_actual_child_and_readbacks(tmp_path,monkeypatch):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out
    _fresh_model_component_handles(sdk,tree)
    try:
        response=_call(daemon,ref,project,args,'selection-positive',0)
        capture('positive',sdk,response,service.ledger._models['Model'].revision)
        assert response['success'],response
        assert not sdk.scope.invalid
        assert sdk.scope.consumed and sdk.scope.binding.used
        assert sdk.scope.selection_java_type=='com.comsol.model.FixtureSDKEntity' # concrete implementation intentionally not LocalSelection interface
        assert set(sdk.scope.selection_records)=={'before_numeric_read','after_numeric_read'}
        assert not [c for c in g.calls if c[0] in {'set','named','geom'} and c[1]]
        component_selection_calls=[r for r in sdk.scope.rows if r['method']=='selection' and r['receiver']!=sdk.scope.feature]
        assert any(r['args']==[] and r['status']=='SUCCEEDED' for r in component_selection_calls)
        assert any(r['args']==['selInputPort'] and r['status']=='SUCCEEDED' for r in component_selection_calls)
        assert any(r['method']=='tags' and r.get('value')==['selInputPort'] for r in sdk.scope.rows)
        assert service.ledger._models['Model'].revision==0,(
            sdk.scope.invalid,sdk.scope.binding.used,
            [(r['method'],r['args'],r['status']) for r in component_selection_calls])
    finally:daemon.close()

def test_fresh_uuid_model_component_retrievals_preserve_one_exact_chain_and_revision(tmp_path,monkeypatch):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out
    _fresh_model_component_handles(sdk,tree)
    try:
        response=_call(daemon,ref,project,args,'selection-fresh-uuid-handles',0)
        assert response['success'],response
        assert not sdk.scope.invalid
        roots=[r for r in sdk.scope.rows if r['kind']=='model' and r['tag']=='Model']
        components=[r for r in sdk.scope.rows if r['kind']=='call' and r['method']=='component' and r['args']==['comp1']]
        assert len({r['return_handle'] for r in roots})>1
        assert len({r['return_handle'] for r in components})>1
        assert all(sdk.objects[r['return_handle']] is tree.model for r in roots)
        assert all(sdk.objects[r['return_handle']] is tree.components.items['comp1'] for r in components)
        accessors=[r for r in sdk.scope.rows if r['method']=='selection' and r['receiver'] in {c['return_handle'] for c in components}]
        listed=[r for r in accessors if r['args']==[]]
        selected=[r for r in accessors if r['args']==['selInputPort']]
        assert len(accessors)==2 and len(listed)==1 and len(selected)==1
        assert listed[0]['receiver']==selected[0]['receiver']
        source=next(c for c in components if c['return_handle']==listed[0]['receiver'])
        root=next(r for r in roots if r['return_handle']==source['receiver'])
        tags=next(r for r in sdk.scope.rows if r['method']=='tags' and r['receiver']==listed[0]['return_handle'])
        assert root['ordinal']<source['ordinal']<listed[0]['ordinal']<tags['ordinal']<selected[0]['ordinal']
        assert service.ledger._models['Model'].revision==0,response
    finally:daemon.close()

@pytest.mark.parametrize('fault',['mismatched-component-receiver','mismatched-list-receiver',
    'mismatched-tag-receiver','stale-generation','out-of-order','duplicate-accessor','foreign-tag-receiver'])
def test_named_chain_rejects_receiver_generation_order_and_duplicate_faults(fault):
    scope_type,scope=_named_chain_scope();rows=scope.rows
    if fault=='mismatched-component-receiver':
        scope.known_handles.add('component-2')
        rows.insert(2,{'ordinal':2,'kind':'call','method':'component','receiver':'root','args':['comp1'],
            'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'component-2','return_generation':1})
        rows[3]['ordinal']=3;rows[4]['ordinal']=4;rows[5]['ordinal']=5
        rows[5]['receiver']='component-2'
    elif fault=='mismatched-list-receiver':
        rows[3]['receiver']='other-list';scope.known_handles.add('other-list')
    elif fault=='mismatched-tag-receiver':
        rows[4]['receiver']='foreign-component'
    elif fault=='stale-generation':
        rows[1]['generation']=0
    elif fault=='out-of-order':
        rows[3]['ordinal']=5;rows[4]['ordinal']=4
    elif fault=='duplicate-accessor':
        scope.known_handles.add('list-2')
        rows.append({'ordinal':5,'kind':'call','method':'selection','receiver':'component','args':[],
            'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'list-2','return_generation':1})
    else:
        rows.insert(4,{'ordinal':3.5,'kind':'call','method':'tags','receiver':'foreign-list','args':[],
            'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','value':['selInputPort']})
        scope.known_handles.add('foreign-list')
    assert scope_type._named_selection_chain(scope) is None,fault

@pytest.mark.parametrize('fault',['known-root','known-foreign-component','duplicate-component-return'])
def test_named_chain_rejects_component_handle_reuse(fault):
    scope_type,scope=_named_chain_scope();rows=scope.rows
    if fault=='known-root':
        rows[1]['return_handle']='root'
        rows[2]['receiver']='root';rows[4]['receiver']='root'
    elif fault=='known-foreign-component':
        rows.insert(1,{'ordinal':1,'kind':'call','method':'component','receiver':'root','args':['compOther'],
            'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'foreign-component',
            'return_generation':1,'request_id':'component-other-current'})
        for row in rows[2:]:row['ordinal']+=1
        rows[2]['return_handle']='foreign-component'
        rows[3]['receiver']='foreign-component';rows[5]['receiver']='foreign-component'
        scope.known_handles.add('foreign-component')
    else:
        rows.insert(2,{'ordinal':2,'kind':'call','method':'component','receiver':'root','args':['comp1'],
            'generation':1,'done':True,'ok':True,'status':'SUCCEEDED','return_handle':'component','return_generation':1,
            'request_id':'component-duplicate-current'})
        for row in rows[3:]:row['ordinal']+=1
    assert scope_type._named_selection_chain(scope) is None,fault

def test_named_chain_reply_with_wrong_request_id_fails_closed(tmp_path,monkeypatch):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out;fired=False
    _fresh_model_component_handles(sdk,tree)
    def inject(body):
        nonlocal fired
        if (fired or body.get('method')!='tags'
                or sdk.objects.get(body.get('handle')) is not tree.components.items['comp1'].selection_list):return None
        fired=True
        return {'ok':True,'status':'SUCCEEDED','type':body['type'],'request_id':'different-request','result':['selInputPort']}
    sdk.inject=inject
    try:
        response=_call(daemon,ref,project,args,'selection-wrong-request',0)
        assert fired and sdk.scope is not None and sdk.scope.invalid
        assert not response['success'] or service.ledger._models['Model'].revision==1,response
    finally:daemon.close()

@pytest.mark.parametrize('fault',['malformed-tags','missing-tag','missing-tags','tags-failed','tags-unknown',
    'wrong-receiver','wrong-component','stale-list-generation','stale-selected-generation','reordered-selection',
    'extra-accessor','wrong-arguments','ambiguous-component','aliased-known-root',
    'aliased-known-foreign-component','duplicate-component-return'])
def test_named_component_selection_chain_fail_closed(tmp_path,monkeypatch,fault):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out;fired=False
    component=tree.components.items['comp1'];foreign_handle=None;matching_reply_ids=[]
    if fault in {'aliased-known-root','aliased-known-foreign-component','duplicate-component-return'}:
        _fresh_model_component_handles(sdk,tree)
    from comsol_mcp._java_worker import RemoteJava
    def reply(body,result):
        response={'ok':True,'status':'SUCCEEDED','type':body['type'],'request_id':body['request_id'],'result':result}
        if fault in {'aliased-known-root','aliased-known-foreign-component','duplicate-component-return'}:
            matching_reply_ids.append((body['request_id'],response['request_id']))
        return response
    def call(handle,method,*call_args):
        return RemoteJava(daemon.backend.worker,handle,1)._call(method,*call_args)
    def inject(body):
        nonlocal fired,foreign_handle
        if fired:return None
        method=body.get('method');av=body.get('args',[]);node=sdk.objects.get(body.get('handle'))
        if method=='tags' and node is component.selection_list and fault in {'malformed-tags','missing-tag','missing-tags','tags-failed','tags-unknown'}:
            fired=True
            if fault=='malformed-tags':return reply(body,['selInputPort',7])
            if fault=='missing-tag':return reply(body,['another-selection'])
            if fault=='missing-tags':return reply(body,None)
            failed=_failed(body)
            if fault=='tags-unknown':failed['failure']['execution_state_unknown']=True
            return failed
        if method=='selection' and node is component and av==[]:
            if fault=='stale-list-generation':
                fired=True;return reply(body,{**sdk.value(component.selection_list),'generation':2})
            if fault in {'wrong-receiver','wrong-component','reordered-selection','extra-accessor','wrong-arguments'}:
                fired=True
                if fault=='wrong-receiver':
                    foreign=Entity();foreign.selection=lambda:SelectionList(['selInputPort'])
                    call(sdk.value(foreign)['$worker_handle'],'selection')
                elif fault=='wrong-component':
                    foreign_list=SelectionList(['selInputPort']);foreign=Entity()
                    foreign.selection=lambda *selection_args:foreign_list if not selection_args else g
                    tree.model.collections['component'].items['compOther']=foreign
                    model_handle=sdk.ids[id(tree.model)]
                    other=call(model_handle,'component','compOther')
                    listed=other._call('selection')
                    listed._call('tags')
                    other._call('selection','selInputPort')
                elif fault=='reordered-selection':call(body['handle'],'selection','selInputPort')
                elif fault=='extra-accessor':call(body['handle'],'selection')
                else:call(body['handle'],'selection','selReceiverX8')
        if method=='selection' and node is component and av==['selInputPort'] and fault=='stale-selected-generation':
            fired=True;return reply(body,{**sdk.value(g),'generation':2})
        if method=='component' and av==['comp1'] and fault in {
            'aliased-known-root','aliased-known-foreign-component','duplicate-component-return'}:
            component_calls=[r for r in sdk.calls if r.get('method')=='component' and r.get('args')==['comp1']]
            if fault=='aliased-known-foreign-component' and len(component_calls)==1:
                foreign=Entity();foreign.selection=component.selection
                tree.model.collections['component'].items['compOther']=foreign
                foreign_handle=call(body['handle'],'component','compOther')._handle
            elif len(component_calls)==3:
                fired=True
                if fault=='aliased-known-root':
                    tree.model.selection=component.selection
                    return reply(body,{'$worker_handle':body['handle'],'generation':1,
                        'java_type':'com.comsol.model.FixtureSDKEntity'})
                if fault=='aliased-known-foreign-component':
                    assert foreign_handle is not None
                    return reply(body,{'$worker_handle':foreign_handle,'generation':1,
                        'java_type':'com.comsol.model.FixtureSDKEntity'})
                prior=next(r['return_handle'] for r in sdk.scope.rows
                    if r.get('method')=='component' and r.get('args')==['comp1'] and r.get('return_handle'))
                return reply(body,{'$worker_handle':prior,'generation':1,
                    'java_type':'com.comsol.model.FixtureSDKEntity'})
        if method=='component' and av==['comp1'] and fault=='ambiguous-component':
            component_calls=[r for r in sdk.calls if r.get('method')=='component' and r.get('args')==['comp1']]
            if len(component_calls)==3:
                fired=True;alt_list=SelectionList(['selInputPort']);alt=Entity()
                alt.selection=lambda *selection_args:alt_list if not selection_args else g
                return reply(body,sdk.value(alt))
        return None
    sdk.inject=inject
    try:
        response=_call(daemon,ref,project,args,'selection-chain-'+fault,0)
        revision=service.ledger._models['Model'].revision
        assert fired,fault
        assert sdk.scope is not None
        if fault in {'aliased-known-root','aliased-known-foreign-component','duplicate-component-return'}:
            assert matching_reply_ids and all(request_id==reply_id for request_id,reply_id in matching_reply_ids)
            assert sdk.scope._named_selection_chain() is None
        assert not response['success'] or revision==1,response
        if fault in {'tags-failed','tags-unknown'}:assert sdk.scope.invalid
    finally:daemon.close()

@pytest.mark.parametrize('fault',['global-child','wrong-parent','child-generation','ignored-geom','ignored-named','wrong-members','wrong-dim','missing-getter','unknown-getter','global-mutation','post-read-change','revision','units','incomplete'])
def test_actual_fault_fires_and_never_exempts_revision(tmp_path,monkeypatch,fault):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out;fired=False
    def inject(body):
        nonlocal fired
        method=body.get('method');av=body.get('args',[]);node=sdk.objects.get(body.get('handle'));is_child=nodes and node is getattr(nodes[-1],'child',None)
        targets={'global-child':'selection','wrong-parent':'selection','child-generation':'selection','ignored-geom':'geom','ignored-named':'named','wrong-members':'entities','wrong-dim':'dim','missing-getter':'isInheriting','unknown-getter':'isInheriting','global-mutation':'getData','post-read-change':'getData','revision':'getData','units':'getStringArray','incomplete':'getData'}
        if fired or method!=targets[fault]:return None
        if fault in {'global-child','wrong-parent','child-generation'} and (av or node not in nodes):return None
        if fault in {'ignored-geom','ignored-named','wrong-members','wrong-dim','missing-getter','unknown-getter'} and not is_child:return None
        if fault in {'ignored-geom','ignored-named'} and not av:return None
        if fault=='units' and av!=['unit']:return None
        fired=True
        if fault in {'global-child','wrong-parent','child-generation'}:
            if fault=='global-child':
                # The SDK hands out a fresh handle for every retrieval, so the
                # only Worker-visible form of "this is the model's global
                # selection, not the feature's own child" is the Worker reusing
                # the handle it already returned for that named selection.
                prior=next(r['return_handle'] for r in sdk.scope.rows
                    if r.get('method')=='selection' and r.get('args')==['selInputPort'] and r.get('return_handle'))
                value={'$worker_handle':prior,'generation':1,'java_type':'com.comsol.model.FixtureSDKEntity'}
            else:value=sdk.value(nodes[-1].child)
            if fault=='child-generation':value={**value,'generation':2}
            if fault=='wrong-parent':sdk.scope.feature='foreign-parent'
            return {'ok':True,'status':'SUCCEEDED','type':body['type'],'request_id':body['request_id'],'result':value}
        if fault in {'ignored-geom','ignored-named'}:
            if fault=='ignored-geom':node.g='foreign-geom'
            return {'ok':True,'status':'SUCCEEDED','type':body['type'],'request_id':body['request_id'],'result':sdk.value(node)}
        if fault in {'wrong-members','wrong-dim'}:
            return {'ok':True,'status':'SUCCEEDED','type':body['type'],'request_id':body['request_id'],'result':[2] if fault=='wrong-members' else 2}
        if fault in {'missing-getter','unknown-getter'}:
            x=_failed(body)
            if fault=='unknown-getter':x['failure']['execution_state_unknown']=True
            return x
        if fault=='global-mutation':
            from comsol_mcp._java_worker import RemoteJava
            h=sdk.value(g);RemoteJava(daemon.backend.worker,h['$worker_handle'],1)._call('set',[2])
        if fault=='post-read-change':nodes[-1].child.ids=[2]
        if fault=='revision':sdk.counter+=1
        if fault=='units':return _failed(body)
        if fault=='incomplete':return {'ok':False,'type':body['type'],'request_id':body['request_id']}
        return None
    sdk.inject=inject
    try:
        response=_call(daemon,ref,project,args,'selection-'+fault,0);assert fired,fault
        capture(fault,sdk,response,service.ledger._models['Model'].revision)
        assert not response['success'] or service.ledger._models['Model'].revision>0,response
        if fault=='global-child':assert not [c for c in g.calls if c[0] in {'geom','named','set'} and c[1]]
    finally:daemon.close()

def test_exact_plane_guard_accepts14_and_rejects_cross_plane_no_native():
    for port,x in [('1',-10.),('2',8.)]:
        expr=runner.plane_field_expressions(port);assert len(expr)==14 and len(set(expr))==14
        a={'spec':{'expressions':list(expr),'units':list(runner.plane_field_units(port)),'solution':{'dataset':'dset1','solution':'sol1'},'complex_mode':'preserve','selection':runner.plane_selection(port),'entity_dim':1},'points':runner._public_points(runner._field_points(x,641)),'coordinate_unit':'um','frame':'spatial'}
        assert runner._allowed_saved_point_read(a)
        a['spec']['selection']=runner.plane_selection('2' if port=='1' else '1');assert not runner._allowed_saved_point_read(a)
        assert all(e.startswith('down(emw.') for e in expr[:6]);assert all(not e.startswith('down') for e in expr[6:])


def install_boundary_selection_fixture(tree,monkeypatch):
    globals_={tag:Selection(global_=True) for tag in ['selInputPort','selReceiverX8']}
    globals_['selReceiverX8'].n='selReceiverX8';globals_['selReceiverX8'].ids=[8,10,12]
    tree.components.items['comp1'].selection=lambda tag:globals_[tag]
    factory=tree.numerical.factory
    def create(tag,kind):
        node=factory(tag,kind);node.child=Selection();node.selection=lambda:node.child;return node
    tree.numerical.factory=create
    return globals_


def test_actual021_rows_prove_aliases_scopes_and_selected_domain_side_not_values():
    import hashlib,collections
    p=Path(__file__).parent/'fixtures/w23_activity021/ACTUAL021_DEFINITION_BOUNDARY_RAW.json'
    assert hashlib.sha256(p.read_bytes()).hexdigest()=='ab6bbea6828ae36fd592bd4476227c857b3549904f8bb717d8175fb4cbf45565'
    r=json.loads(p.read_text())['readback'];assert r['physics_tag']=='ewfd' and r['physics_scope_raw']=='root.comp1.emw'
    allrows=[row for table in r['definition_tables'] for row in table['raw_rows'] if row]
    for port,boundarytext in [('1','边界 1, 3, 5'),('2','边界 8, 10, 12')]:
        for e in runner.plane_field_expressions(port):
            alias=e[5:-1] if e.startswith('down(') else e
            hits=[row for row in allrows if row[1]==alias];assert hits,alias
            if 'mode' in alias:assert all(row[5]==boundarytext for row in hits)
    for name,expression in [('emw.Ex','0'),('emw.Ey','0'),('emw.Ez','Ez')]:
        assert all(row[2]==expression for row in allrows if row[1]==name)
    for p in ['1','2']:
        for name in runner.protocol.bma_point_expressions(p, field_scheme="emw_down"):assert any(row[1]==name and row[5]=='全局' for row in allrows)
    domains={}
    for selection in r['named_selections']:
        if selection['dimension_raw']==2:
            for row in selection['adjacency_and_edge_samples_raw']:
                edges=tuple(row['adjacent_entities_raw']);d=row['entity'];assert d not in domains or domains[d]==edges;domains[d]=edges
    assert set(domains)==set(range(1,7))
    inverse={b:tuple(sorted(d for d,edges in domains.items() if b in edges)) for b in range(1,18)}
    columns=list(zip(*r['boundary_up_down_raw']))
    assert collections.Counter(inverse.values())==collections.Counter(tuple(sorted(d for d in c if d)) for c in columns)
    for b,physical,pml in [(1,1,0),(3,2,0),(5,3,0),(8,1,4),(10,2,5),(12,3,6)]:
        compatible=[c for c in columns if tuple(sorted(d for d in c if d))==inverse[b]]
        assert compatible and all(c==(pml,physical) for c in compatible)
    assert len([c for c in columns if tuple(sorted(d for d in c if d))==inverse[1]])==2 # deliberately not fake all17unique index proof

@pytest.mark.parametrize('fault',['missing','wrong-parent-geometry','wrong-dimension','wrong-name','wrong-membership','unknown-inheriting','inheriting','after-change','wrong-stage','wrong-component'])
def test_original_selection_consumer_rejects_invalid_actual_shape_before_science(tmp_path,monkeypatch,fault):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out
    try:
        response=_call(daemon,ref,project,args,'selection-consumer',0);assert response['success']
        result=copy.deepcopy(response['data']);sel=runner.plane_selection('1')
        runner.protocol._require_point_selection_application(result,sel)
        application=result['feature_readback']['selection_application']
        if fault=='missing':application.pop('after')
        elif fault=='wrong-stage':application['before']['stage']='after_numeric_read'
        elif fault=='wrong-component':application['before']['component']='compOther'
        else:
            ob=application['after' if fault=='after-change' else 'before']['native_selection_readback']
            field,value={'wrong-parent-geometry':('geometry','geom2'),'wrong-dimension':('dimension',True),'wrong-name':('named','selReceiverX8'),'wrong-membership':('entities',[8,10,12]),'unknown-inheriting':('is_inheriting',None),'inheriting':('is_inheriting',True),'after-change':('entities',[2])}[fault];ob[field]=value
        with pytest.raises(runner.protocol.ScienceProtocolError):runner.protocol._require_point_selection_application(result,sel)
    finally:daemon.close()


def test_actual_saved_campaign_point_and_decoder_calls_bind_original_signatures():
    import ast,inspect
    tree=ast.parse(Path(runner.__file__).read_text())
    counts={"decode_production_complex_point_readback":0,"_at_points_once":0}
    for node in ast.walk(tree):
        if not isinstance(node,ast.Call):continue
        if isinstance(node.func,ast.Attribute) and isinstance(node.func.value,ast.Name) and node.func.value.id=="protocol" and node.func.attr=="decode_production_complex_point_readback":
            target=runner.protocol.decode_production_complex_point_readback;name=node.func.attr
        elif isinstance(node.func,ast.Name) and node.func.id=="_at_points_once":target=runner._at_points_once;name=node.func.id
        else:continue
        assert all(k.arg is not None for k in node.keywords)
        inspect.signature(target).bind(*[object() for a in node.args],**{k.arg:object() for k in node.keywords})
        counts[name]+=1
    assert counts["decode_production_complex_point_readback"]==3 and counts["_at_points_once"]==3
    with pytest.raises(TypeError):inspect.signature(runner.protocol.decode_production_complex_point_readback).bind(object(),selection={})


def test_generic_component_named_legacy_read_errors_remain_unverified_while_private_final_route_fails_closed(monkeypatch):
    from comsol_mcp._g3_common import resolve_selection_entities
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests.test_g3_results import _requested_unit_point_tree
    tree,nodes,args=_requested_unit_point_tree(monkeypatch)
    selection=Selection(global_=True);selection.raises['dim']=RuntimeError('SOURCE_ONLY missingdim')
    tree.components.items['comp1'].selection=lambda tag:selection
    requested={'kind':'named','component':'comp1','entity_dimension':1,'tag':'selInputPort'}
    legacy=resolve_selection_entities(tree.worker,'Model',requested)
    assert legacy['entities']==[1,3,5] and legacy['source']=='component_named_selection'
    requested['geometry']='geom1'
    with pytest.raises(Exception,match='missingdim'):resolve_selection_entities(tree.worker,'Model',requested,_component_final_entity=True)
    assert not [c for c in selection.calls if c[0] in {'set','named','geom'} and c[1]]


def test_before_after_readback_reuses_first_original_child_not_new_wrapper(tmp_path,monkeypatch):
    out,g=setup(tmp_path,monkeypatch);daemon,service,ref,project,sdk,tree,nodes,args=out
    _fresh_model_component_handles(sdk,tree)
    factory=tree.numerical.factory;children=[]
    def create(tag,kind):
        node=factory(tag,kind)
        def selection():
            child=Selection();children.append(child);return child
        node.selection=selection;return node
    tree.numerical.factory=create
    try:
        response=_call(daemon,ref,project,args,'selection-wrapper-identity',0)
        assert response['success'],response
        assert not sdk.scope.invalid
        assert len(children)==1
        original=sdk.scope.selection_handle
        assert sdk.scope.consumed and sdk.scope.binding.used
        assert len([r for r in sdk.scope.rows if r['method']=='selection' and r['receiver']==sdk.scope.feature])==1
        for name in ['geom','dim','named','entities','isInheriting']:
            assert len([r for r in sdk.scope.rows if r['method']==name and r['receiver']==original and r['args']==[]])==2
        assert service.ledger._models['Model'].revision==0,response
    finally:daemon.close()
