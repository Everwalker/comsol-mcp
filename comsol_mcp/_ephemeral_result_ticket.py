"""Server-only one-ticket audit of one built-in temporary Interp graph.

This certifies controlled dispatch/cleanup, not full external CAS, solver
inactivity, scientific acceptance, or engine-internal cache immutability.
"""
from contextvars import ContextVar
from contextlib import contextmanager
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib,json,math,re
from ._execution_contract import ExecutionContractError

_SEAL=object();_ACTIVE=ContextVar('ephemeral_result_ticket',default=None)
_HANDLE_ID_RE=re.compile(r'h-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')
_READS=frozenset('tags get result numerical dataset sol study feature component geom getType type getString getStringArray getDouble getDoubleArray getDoubleMatrix getInt getIntArray getBoolean getBooleanArray getSize getSizeMulti getLastComputationDate getLastComputationVersion getSolutioninfo getLevelNames getLevels getOuterSolnum getMaxInner getSolnum getSolnums getPVals getPValsImag getPNames getPNamesOuter getPUnitsOuter getPUnits getPvals getUnits getUnit getSolverSequence getParamNames getParamVals getN isEmpty isInitialized isComplex isAxisymmetric getSDim getSpaceDimension getCoordinates lengthUnit properties modelNode getSequenceType isAttached getParameterUnit param tag getComsolVersion getData getImagData getReal getImag'.split())
_SUPPLEMENTAL_FAILURE_METHODS=frozenset({'getOuterSolnum','getLevelNames','getSolnums','getSolnum','getPNames','getPvals','getUnits'})

@dataclass(frozen=True,slots=True,init=False)
class _LeaseQuarantineDisposition:
    _seal: object
    scope: object
    ticket: object
    worker: object
    generation: int
    lease: object
    handles: tuple[str,...]
    request_ids: tuple[str,...]

    def __init__(self,scope,ticket,worker,generation,lease,handles,request_ids,*,seal):
        if seal is not _SEAL:raise TypeError('private lease quarantine proof required')
        for name,value in (('_seal',seal),('scope',scope),('ticket',ticket),('worker',worker),
                           ('generation',generation),('lease',lease),('handles',tuple(handles)),
                           ('request_ids',tuple(request_ids))):
            object.__setattr__(self,name,value)

def _hash(value):
    digest=hashlib.sha256();size=0
    for block in json.JSONEncoder(sort_keys=True,separators=(',',':'),allow_nan=False).iterencode(value):
        raw=block.encode();size+=len(raw)
        if size>64*1024*1024:raise ValueError('ephemeral audit exceeds bounded digest input')
        digest.update(raw)
    return digest.hexdigest()

def _handle(value):
    if not isinstance(value,Mapping) or set(value)!={'$worker_handle','generation','java_type'}:return None
    if not isinstance(value['$worker_handle'],str) or not value['$worker_handle'] or type(value['generation']) is not int:return None
    return value['$worker_handle']

class _Binding:
    def __init__(self,backend,callback,function,ref,*,seal):
        if seal is not _SEAL:raise TypeError('private server binding required')
        self._seal=seal;self.backend=backend;self.service=backend.service;self.worker=backend.worker
        self.identity=dict(backend.worker_identity or {});self.ref=ref;self.callback=callback;self.function=function;self.used=False
    def intact(self):
        from ._java_worker import PersistentJavaWorker
        return (self._seal is _SEAL and type(self.worker) is PersistentJavaWorker and self.backend.worker is self.worker
            and self.backend.service is self.service and self.backend.worker_identity==self.identity
            and self.worker.generation==self.identity.get('connection_epoch')
            and isinstance(self.identity.get('worker_instance_id'),str) and bool(self.identity['worker_instance_id'])
            and self.identity.get('server_instance_id')==self.ref.server_instance_id
            and self.service.ledger.session_id==self.ref.session_id
            and self.service.ledger._state_for(self.ref).ref==self.ref)

class _Scope:
    def __init__(self,binding,ticket,service,callback,args,*,seal):
        if seal is not _SEAL:raise TypeError('private original ticket required')
        self._seal=seal;self.binding=binding;self.ticket=ticket;self.service=service;self.callback=callback
        self.request_hash=ticket.request_hash;self.ticket_state=tuple(getattr(ticket,k) for k in ("operation_id","request_id","request_hash","operation","model_ref","expected_revision","external_event_counter","fingerprint"));self.args_hash=_hash(args);self.rows=[];self.pending=set();self.invalid=False;self.known_handles=set();self.supplemental=None
        self._handled_failure_ordinals=set();self._quarantine_disposition=None;self._quarantine_disposition_used=False
        self.selection_request=json.loads(json.dumps(args.get("spec", {}).get("selection"))) if isinstance(args,Mapping) else None;self.selection_handle=None;self.selection_expected=None;self.selection_records={};self.selection_java_type=None
        self.entered=False;self.finished=False;self.consumed=False;self.container=None;self.feature=None;self.tag=None;self.before=None;self.after=None;self.data_hash=None
    def before_submit(self,worker,kind,body):
        try:
            if worker is not self.binding.worker or not self.binding.intact() or len(self.rows)>=10000:self.invalid=True
            method=body.get('method');args=body.get('args',[])
            if kind=='call' and body.get('handle') not in self.known_handles:self.invalid=True
            row={'ordinal':len(self.rows),'kind':kind,'method':method,'receiver':body.get('handle'),'args_hash':_hash(args),
                 'args':json.loads(json.dumps(args)) if method not in {'setInterpolationCoordinates'} else None,
                 'request_id':body.get('request_id'),'tag':body.get('tag'),'generation':body.get('generation'),'done':False,'supplemental':self.supplemental is not None,'handled_failure':False}
            if kind=='g2_release_handles':
                handles=body.get('handles')
                row['release_generation']=body.get('generation')
                row['release_handles_are_list']=type(handles) is list
                row['release_handles']=json.loads(json.dumps(handles)) if type(handles) is list else None
            self.rows.append(row);self.pending.add(id(row));return row
        except Exception:self.invalid=True;return None
    def after_submit(self,row,worker,reply):
        if row is None:return
        try:
            if worker is not self.binding.worker or not self.binding.intact():self.invalid=True
            if reply.get('request_id')!=row['request_id'] or reply.get('type')!=row['kind']:self.invalid=True
            row['ok']=reply.get('ok');row['status']=reply.get('status')
            failure=reply.get('failure');row['failure_hash']=_hash(failure)
            row['failure']={k:str(failure[k])[:2048] for k in ('code','message') if k in failure} if isinstance(failure,Mapping) else None
            danger_keys={'execution_state_unknown','partial_change','serialization_failed','outcome_unknown','timeout','unobserved'}
            def dangerous(value):
                if isinstance(value,Mapping):
                    return (any(value.get(k) for k in danger_keys) or value.get('code') in {'EXECUTION_STATE_UNKNOWN','WORKER_UNRESPONSIVE','RPC_TIMEOUT','OUTCOME_UNKNOWN','SERIALIZATION_FAILED'} or any(dangerous(v) for v in value.values()))
                return isinstance(value,(list,tuple)) and any(dangerous(v) for v in value)
            row['dangerous_reply']=bool(dangerous(reply))
            if row['dangerous_reply']:self.invalid=True
            if reply.get('ok') is not True or reply.get('status')!='SUCCEEDED':
                if not (reply.get('ok') is False and reply.get('status')=='FAILED' and isinstance(reply.get('failure'),Mapping) and isinstance(reply['failure'].get('code'),str) and reply['failure'].get('code') and row['supplemental'] is True):self.invalid=True
            value=reply.get('result');row['result_hash']=_hash(value);row['return_handle']=_handle(value)
            row['return_generation']=value.get('generation') if isinstance(value,Mapping) else None
            row['return_java_type']=value.get('java_type') if isinstance(value,Mapping) else None
            if row['kind']=='g2_release_handles':
                row['release_receipt']=json.loads(json.dumps(value)) if isinstance(value,Mapping) else None
            if row['return_handle'] and row['ok'] is True and row['status']=='SUCCEEDED':self.known_handles.add(row['return_handle'])
            if row['method'] in {'tags','getType','tag','geom','dim','named','entities','isInheriting'}:row['value']=value
            row['done']=True;self.pending.remove(id(row))
        except Exception:self.invalid=True
    @contextmanager
    def supplemental_solution_info(self,info):
        """Only the original resolver may consume caught SolutionInfo failures.

        Required count/budget getters run outside this phase. Terminal FAILED
        is retained verbatim; handled does not mean SUCCEEDED.
        """
        from ._java_worker import RemoteJava
        phase=object();start=len(self.rows)
        valid=(self.entered and self.supplemental is None and isinstance(info,RemoteJava)
            and info._worker is self.binding.worker and info._generation==self.binding.identity['connection_epoch']
            and info._handle in self.known_handles and any(r['method']=='getSolutioninfo' and r.get('return_handle')==info._handle
                and r.get('ok') is True and r.get('status')=='SUCCEEDED' for r in self.rows))
        if not valid:self.invalid=True
        self.supplemental=phase
        result=[]
        try:
            yield result
            if len(result)!=1 or not isinstance(result[0],Mapping):self.invalid=True;return
            errors=result[0].get('read_errors',[])
            if not isinstance(errors,list):self.invalid=True;return
            for row in self.rows[start:]:
                if row.get('ok') is True and row.get('status')=='SUCCEEDED':continue
                method,args=row['method'],row['args']
                allowed=(method in {'getOuterSolnum','getLevelNames'} and args==[]
                    or method=='getSolnums' and args==[[]]
                    or method=='getSolnum' and len(args)==2 and type(args[0]) is int and args[0]>0 and type(args[1]) is bool
                    or method in {'getPNames','getPvals','getUnits'} and len(args)==1 and isinstance(args[0],list))
                # A rejected getSolnums diagnostic may be discarded by the
                # resolver only after the strict getSolnum fallback succeeds.
                fallback=(method=='getSolnums' and any(r['method']=='getSolnum' and r['receiver']==info._handle
                    and r.get('ok') is True and r.get('status')=='SUCCEEDED' for r in self.rows[start:]))
                if (valid and row['kind']=='call' and row['receiver']==info._handle and allowed
                    and row.get('ok') is False and row.get('status')=='FAILED'
                    and isinstance(row.get('failure'),Mapping)
                    and (any(e.get('method')==method for e in errors if isinstance(e,Mapping)) or fallback)):
                    row['handled_failure']=True
                    row['supplemental_info_handle']=info._handle
                    self._handled_failure_ordinals.add(row['ordinal'])
                else:self.invalid=True
        finally:self.supplemental=None

    def enter_builtin(self,worker,tag,args,function):
        if (self.entered or self.binding.function is not function or worker is not self.binding.worker
                or tag!=self.binding.ref.model_tag or _hash(args)!=self.args_hash):self.invalid=True
        self.entered=True
    def original_container(self,container,tags):
        from ._java_worker import RemoteJava
        if not isinstance(container,RemoteJava) or container._worker is not self.binding.worker or container._generation!=self.binding.identity['connection_epoch']:self.invalid=True;return
        self.container=container._handle;self.before=tuple(tags)
        roots={r.get('return_handle') for r in self.rows if r['kind']=='model' and r['tag']==self.binding.ref.model_tag and r.get('ok') is True}
        results={r.get('return_handle') for r in self.rows if r['method']=='result' and r['receiver'] in roots and r['args']==[] and r.get('ok') is True}
        if not any(r['method']=='numerical' and r['receiver'] in results and r['args']==[] and r.get('return_handle')==self.container and r.get('ok') is True for r in self.rows):self.invalid=True
        if any(type(tag) is not str for tag in tags) or len(set(tags))!=len(tags):self.invalid=True
    def created(self,feature,tag):
        from ._java_worker import RemoteJava
        if (not isinstance(feature,RemoteJava) or feature._worker is not self.binding.worker
                or feature._generation!=self.binding.identity['connection_epoch'] or not self.container
                or self.feature is not None or self.before is None or tag in self.before):self.invalid=True;return
        self.feature=feature._handle;self.tag=tag
        if feature._call('getType')!='Interp' or feature._call('tag')!=tag:
            raise ExecutionContractError('EXECUTION_STATE_UNKNOWN','created Interp receiver origin/type/tag is unverified',stage='post_dispatch')
    def selection_child(self,node,requested,expected):
        from ._java_worker import RemoteJava
        if (not self.entered or not self.binding.intact() or not self.feature or self.selection_request!=dict(requested)
            or not isinstance(node,RemoteJava) or node._worker is not self.binding.worker
            or node._generation!=self.binding.identity['connection_epoch']):self.invalid=True;raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "temporary Interp selection child provenance is invalid", stage="post_dispatch")
        matching=[r for r in self.rows if r['method']=='selection' and r['receiver']==self.feature and r['args']==[]
            and r.get('ok') is True and r.get('status')=='SUCCEEDED' and r.get('return_handle')==node._handle
            and r.get('return_generation')==self.binding.identity['connection_epoch']]
        if not matching:self.invalid=True;raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "temporary Interp selection child provenance is invalid", stage="post_dispatch")
        first=matching[0]['ordinal']
        if self.selection_handle is None:
            if any(r.get('return_handle')==node._handle for r in self.rows[:first]) or node._handle==self.feature:
                self.invalid=True;raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "temporary Interp selection child provenance is invalid", stage="post_dispatch")
            self.selection_handle=node._handle;self.selection_expected=json.loads(json.dumps(expected));self.selection_java_type=matching[0]['return_java_type']
        elif self.selection_handle!=node._handle or self.selection_expected!=dict(expected):self.invalid=True
    def selection_observed(self,node,stage,record):
        if node._handle!=self.selection_handle or stage not in {'before_numeric_read','after_numeric_read'} or stage in self.selection_records:
            self.invalid=True;return
        self.selection_records[stage]=json.loads(json.dumps(record))

    def _named_selection_chain(self):
        req=self.selection_request
        epoch=self.binding.identity.get('connection_epoch')
        if (not isinstance(req,Mapping) or req.get('kind')!='named'
            or type(req.get('component')) is not str or not req['component']
            or type(req.get('tag')) is not str or not req['tag'] or type(epoch) is not int):return None
        def current_call(row):
            return (row.get('kind')=='call' and row.get('done') is True and row.get('ok') is True
                and row.get('status')=='SUCCEEDED' and type(row.get('generation')) is int and row.get('generation')==epoch)
        roots=[r for r in self.rows if r.get('kind')=='model' and r.get('tag')==self.binding.ref.model_tag]
        if (not roots or any(r.get('done') is not True or r.get('ok') is not True or r.get('status')!='SUCCEEDED'
                or not r.get('return_handle') or r.get('return_handle') not in self.known_handles
                or r.get('return_generation')!=epoch for r in roots)):return None
        root_handles={r['return_handle'] for r in roots}
        component_rows=[r for r in self.rows if r.get('kind')=='call' and r.get('method')=='component'
            and r.get('args')==[req['component']]]
        if (not component_rows or any(not current_call(r) or r.get('receiver') not in root_handles
                or not r.get('return_handle') or r.get('return_handle') not in self.known_handles
                or r.get('return_generation')!=epoch
                or not any(root.get('return_handle')==r.get('receiver') and root['ordinal']<r['ordinal'] for root in roots)
                for r in component_rows)):return None
        # Freshness is scoped to a Worker generation. It proves distinct
        # Worker return handles, not distinct native Java object identities.
        component_handles=set()
        for row in component_rows:
            handle=row['return_handle']
            identity=(row.get('return_generation'),handle)
            earlier_returned={prior.get('return_handle')
                for prior in self.rows if prior.get('ordinal')<row['ordinal'] and prior.get('return_handle')}
            earlier_known={(prior.get('return_generation'),prior.get('return_handle'))
                for prior in self.rows if prior.get('ordinal')<row['ordinal']
                and prior.get('return_handle') in self.known_handles}
            if (handle in earlier_returned or identity in earlier_known
                or handle==row.get('receiver') or handle in component_handles):return None
            component_handles.add(handle)
        accessors=[r for r in self.rows if r.get('kind')=='call' and r.get('method')=='selection'
            and r.get('receiver') in component_handles]
        lists=[r for r in accessors if r.get('args')==[]]
        selected=[r for r in accessors if r.get('args')==[req['tag']]]
        if len(accessors)!=2 or len(lists)!=1 or len(selected)!=1:return None
        list_row,selected_row=lists[0],selected[0]
        component_handle=list_row.get('receiver')
        if (not component_handle or selected_row.get('receiver')!=component_handle
            or not any(r.get('return_handle')==component_handle and r['ordinal']<list_row['ordinal']
                for r in component_rows)):return None
        list_handle=list_row.get('return_handle')
        if (not current_call(list_row) or not list_handle or list_row.get('return_generation')!=epoch
            or list_handle not in self.known_handles or list_handle==component_handle
            or any(r.get('return_handle')==list_handle and r['ordinal']<list_row['ordinal'] for r in self.rows)):
            return None
        list_reads=[r for r in self.rows if r.get('kind')=='call' and r.get('receiver')==list_handle]
        tag_reads=[r for r in list_reads if r.get('method')=='tags' and r.get('args')==[]]
        in_scope_tags=[r for r in self.rows if r.get('kind')=='call' and r.get('method')=='tags'
            and list_row['ordinal']<r['ordinal']<selected_row['ordinal']]
        if (len(list_reads)!=1 or len(tag_reads)!=1 or not current_call(tag_reads[0])
            or in_scope_tags!=tag_reads or not list_row['ordinal']<tag_reads[0]['ordinal']<selected_row['ordinal']):return None
        tags=tag_reads[0].get('value')
        if (type(tags) is not list or any(type(tag) is not str for tag in tags)
            or len(set(tags))!=len(tags) or tags.count(req['tag'])!=1):return None
        selected_handle=selected_row.get('return_handle')
        if (not current_call(selected_row) or not selected_handle or selected_row.get('return_generation')!=epoch
            or selected_handle in {component_handle,list_handle} or selected_handle not in self.known_handles
            or any(r.get('return_handle')==selected_handle and r['ordinal']<selected_row['ordinal'] for r in self.rows)):
            return None
        return component_handle,selected_handle

    def finish_builtin(self,data):
        try:
            self.data_hash=_hash({k:v for k,v in data.items() if k!='observation_ref'})
            self.finished=True
        except Exception:self.invalid=True
    def _release_rows_valid(self):
        epoch=self.binding.identity.get('connection_epoch')
        rows=[(index,row) for index,row in enumerate(self.rows) if row.get('kind')=='g2_release_handles']
        if type(epoch) is not int or epoch<1 or not rows:return False
        first=rows[0][0]
        if any(row.get('kind')!='g2_release_handles' for row in self.rows[first:]):return False
        root_ids={row.get('return_handle') for row in self.rows
            if row.get('return_handle') and (row.get('kind')=='model'
                or row.get('return_java_type')=='com.comsol.model.Model')}
        released=set();release_request_ids=set()
        for index,row in rows:
            handles=row.get('release_handles')
            receipt=row.get('release_receipt')
            request_id=row.get('request_id')
            prior_request_ids={candidate.get('request_id') for candidate in self.rows[:index]}
            if (row.get('done') is not True or row.get('ok') is not True or row.get('status')!='SUCCEEDED'
                or type(request_id) is not str or not request_id
                or request_id in prior_request_ids or request_id in release_request_ids
                or type(row.get('generation')) is not int or row.get('generation')!=epoch
                or type(row.get('release_generation')) is not int or row.get('release_generation')!=epoch
                or row.get('release_handles_are_list') is not True or type(handles) is not list
                or not handles or len(handles)>512
                or any(type(handle) is not str or not _HANDLE_ID_RE.fullmatch(handle) for handle in handles)
                or len(set(handles))!=len(handles)
                or not isinstance(receipt,Mapping) or set(receipt)!={'generation','released_count'}
                or type(receipt.get('generation')) is not int or receipt.get('generation')!=epoch
                or type(receipt.get('released_count')) is not int or receipt.get('released_count')!=len(handles)):
                return False
            prior_returns={candidate.get('return_handle') for candidate in self.rows[:index]
                if candidate.get('done') is True and candidate.get('ok') is True
                and candidate.get('status')=='SUCCEEDED' and candidate.get('return_handle')
                and type(candidate.get('return_generation')) is int
                and candidate.get('return_generation')==epoch}
            if (not set(handles).issubset(prior_returns) or set(handles).intersection(root_ids)
                or released.intersection(handles)):
                return False
            released.update(handles)
            release_request_ids.add(request_id)
        return bool(released)
    def _quarantine_rows_valid(self,worker,generation,lease,handles,request_ids):
        try:
            from ._java_worker import (_HandleLeaseState,_handle_lease_uncertain,
                _handle_lease_owner,_structured_worker_unknown,_task_reply_unresolved,_worker_lock)
            epoch=self.binding.identity.get('connection_epoch')
            if (worker is not self.binding.worker or type(generation) is not int or generation!=epoch
                or worker.generation!=generation or not self.binding.intact()
                or type(lease) is not _HandleLeaseState or lease.worker is not worker
                or lease.generation!=generation or lease.parent is not None or not self.entered or not self.finished
                or self.supplemental is not None or self.pending or self.invalid):return False
            owner=_handle_lease_owner()
            if lease.owner_thread!=owner[0] or lease.owner_task is not owner[1]:return False
            with lease.lock:
                lease_handles=tuple(sorted(lease.handles))
                lease_request_ids=tuple(lease.request_ids)
                reasons=frozenset(lease.quarantine_reasons)
                quarantined=lease.quarantined
                release_attempted=lease.release_attempted
                releasing=lease.releasing
                fresh_request_ids=set(lease.fresh_request_ids)
            if (not quarantined or reasons!=frozenset({'terminal_worker_failure'}) or release_attempted
                or releasing or fresh_request_ids or tuple(handles)!=lease_handles
                or not handles or len(set(handles))!=len(handles)
                or tuple(sorted(set(request_ids)))!=tuple(sorted(set(lease_request_ids)))):return False
            if _handle_lease_uncertain(lease,allow_quarantined=True):return False
            if any(row.get('kind')=='g2_release_handles' for row in self.rows):return False
            rows=self.rows
            row_ids=[row.get('request_id') for row in rows]
            if (any(row.get('done') is not True for row in rows) or any(type(item) is not str or not item for item in row_ids)
                or len(row_ids)!=len(set(row_ids)) or set(row_ids)!=set(lease_request_ids)
                or set(request_ids)!=set(lease_request_ids)):return False
            failed_rows=[row for row in rows if row.get('status')=='FAILED' or row.get('ok') is False]
            if (not failed_rows or any(row.get('ok') is not False or row.get('status')!='FAILED'
                    or row.get('handled_failure') is not True or row.get('supplemental') is not True
                    or row.get('kind')!='call' or row.get('method') not in _SUPPLEMENTAL_FAILURE_METHODS
                    or row.get('supplemental_info_handle')!=row.get('receiver')
                    or row.get('dangerous_reply') is not False or not isinstance(row.get('failure'),Mapping)
                    or type(row.get('failure',{}).get('code')) is not str or not row['failure']['code']
                    or row.get('generation')!=generation for row in failed_rows)
                or self._handled_failure_ordinals!={row['ordinal'] for row in failed_rows}):return False
            for row in rows:
                if (row.get('ok') is True and row.get('status')!='SUCCEEDED'
                    or row.get('ok') is not True and row not in failed_rows):return False
            with _worker_lock(worker):
                known=getattr(worker,'_known_requests',{})
                owners=getattr(worker,'_leased_handle_owners',{})
                if any(owners.get(handle) is not lease for handle in handles):return False
                replies={request_id:known.get(request_id) for request_id in row_ids}
            root_ids={row.get('return_handle') for row in rows if row.get('return_handle')
                and (row.get('kind')=='model' or row.get('return_java_type')=='com.comsol.model.Model')}
            returned={row.get('return_handle') for row in rows if row.get('done') is True
                and row.get('ok') is True and row.get('status')=='SUCCEEDED'
                and row.get('return_generation')==generation and row.get('return_handle')}
            if not set(handles).issubset(returned) or set(handles).intersection(root_ids):return False
            for row in rows:
                request_id=row['request_id'];reply=replies.get(request_id)
                if (not isinstance(reply,Mapping) or reply.get('request_id')!=request_id
                    or reply.get('type')!=row.get('kind') or reply.get('ok')!=row.get('ok')
                    or reply.get('status')!=row.get('status')
                    or _task_reply_unresolved(reply,request_id,row.get('kind'))
                    or _structured_worker_unknown(reply)):
                    return False
                if row in failed_rows:
                    failure=reply.get('failure')
                    if (not isinstance(failure,Mapping) or _hash(failure)!=row.get('failure_hash')
                        or row.get('method') not in _SUPPLEMENTAL_FAILURE_METHODS):return False
                    method,args=row.get('method'),row.get('args')
                    allowed=(method in {'getOuterSolnum','getLevelNames'} and args==[]
                        or method=='getSolnums' and args==[[]]
                        or method=='getSolnum' and isinstance(args,list) and len(args)==2
                            and type(args[0]) is int and args[0]>0 and type(args[1]) is bool
                        or method in {'getPNames','getPvals','getUnits'} and isinstance(args,list)
                            and len(args)==1 and isinstance(args[0],list))
                    if not allowed:return False
            return True
        except Exception:return False
    def _quarantine_disposition_valid(self,*,consume=False):
        try:
            if self._quarantine_disposition_used:return False
            disposition=self._quarantine_disposition
            if (type(disposition) is not _LeaseQuarantineDisposition or disposition._seal is not _SEAL
                or disposition.scope is not self or disposition.ticket is not self.ticket
                or disposition.worker is not self.binding.worker
                or disposition.generation!=self.binding.identity.get('connection_epoch')
                or disposition.handles!=tuple(sorted(disposition.lease.handles))):return False
            if not self._quarantine_rows_valid(disposition.worker,disposition.generation,
                    disposition.lease,disposition.handles,disposition.request_ids):return False
            if consume:self._quarantine_disposition_used=True
            return True
        except Exception:return False
    def _release_proof_valid(self,*,consume_quarantine=False):
        return self._release_rows_valid() or self._quarantine_disposition_valid(consume=consume_quarantine)
    def consume(self,data,outcome,changed_engine,callback):
        if self.consumed:return False
        self.consumed=True
        try:
            b=self.binding
            if (self._seal is not _SEAL or b.used or not b.intact() or self.service is not b.service
                or callback is not b.callback or self.callback is not callback or self.ticket.model_ref!=b.ref
                or tuple(getattr(self.ticket,k) for k in ("operation_id","request_id","request_hash","operation","model_ref","expected_revision","external_event_counter","fingerprint"))!=self.ticket_state
                or self.service.ledger._state_for(b.ref).active_operation_id!=self.ticket.operation_id
                or self.ticket.request_hash!=self.request_hash or self.pending or self.invalid
                or not self.entered or not self.finished or outcome!='succeeded' or changed_engine):return False
            named_component_handle=named_selection_handle=None
            if isinstance(self.selection_request,Mapping) and self.selection_request.get('kind')=='named':
                chain=self._named_selection_chain()
                if chain is None:return False
                named_component_handle,named_selection_handle=chain
            b.used=True
            detail=data.get('data');domain=data.get('domain_outcome')
            if not isinstance(detail,Mapping) or not isinstance(domain,Mapping) or domain.get('operation')!='result.at_points':return False
            if not self._release_rows_valid() and not self._quarantine_disposition_valid(consume=True):return False
            if _hash({k:v for k,v in detail.items() if k!='observation_ref'})!=self.data_hash:return False
            if detail.get('coordinate_readback',{}).get('status')!='VERIFIED' or detail.get('result_budget',{}).get('publish_allowed') is not True:return False
            units=detail.get('feature_readback',{}).get('requested_unit_application',{})
            if units.get('status')!='VERIFIED_REQUESTED_UNITS_BEFORE_AND_AFTER_NUMERIC_READ':return False
            cleanup=detail.get('cleanup',{})
            if cleanup.get('tag')!=self.tag or cleanup.get('type_id')!='Interp' or cleanup.get('created') is not True or cleanup.get('removed') is not True or cleanup.get('cleanup_failed') is not False:return False
            selection_evidence=detail.get('feature_readback',{}).get('selection_application',{})
            if self.selection_request is not None:
                if (not self.selection_handle or self.selection_records.keys()!={'before_numeric_read','after_numeric_read'}
                    or selection_evidence!={'before':self.selection_records['before_numeric_read'],'after':self.selection_records['after_numeric_read']}):return False
                req=self.selection_request;expected=self.selection_expected['entities']
                for record in self.selection_records.values():
                    ob=record['native_selection_readback']
                    if (ob['geometry']!=req['geometry'] or type(ob['dimension']) is not int or ob['dimension']!=req['entity_dimension']
                        or sorted(ob['entities'])!=sorted(expected) or ob['is_inheriting'] is not False
                        or req['kind']=='named' and ob['named']!=req['tag']):return False
            elif selection_evidence or self.selection_handle is not None:return False
            creates=[];removes=[];reads=[];coords=[]
            from ._domain_outcome import is_mutation_call
            for row in self.rows:
                kind,method,args=row['kind'],row['method'],row['args']
                if not row['done'] or not (row.get('ok') is True and row.get('status')=='SUCCEEDED' or row.get('handled_failure') is True):return False
                if kind=='model':
                    if row['tag']!=b.ref.model_tag:return False
                elif kind=='call':
                    if row['generation']!=b.identity['connection_epoch']:return False
                    receiver=row['receiver']
                    if method=='create':
                        if receiver!=self.container or args!=[self.tag,'Interp'] or row['return_handle']!=self.feature or row['return_generation']!=b.identity['connection_epoch']:return False
                        creates.append(row)
                    elif method=='remove':
                        if receiver!=self.container or args!=[self.tag]:return False
                        removes.append(row)
                    elif receiver==self.selection_handle:
                        req=self.selection_request
                        if method=='geom' and args:
                            if args!=[req['geometry'],req['entity_dimension']]:return False
                        elif method=='named' and args:
                            if req['kind']!='named' or args!=[req['tag']]:return False
                        elif method=='set':
                            if req['kind']!='explicit' or args!=[req['entities']]:return False
                        elif method in {'geom','dim','named','entities','isInheriting'} and args==[]:
                            target={'geom':req['geometry'],'dim':req['entity_dimension'],'named':req.get('tag') if req['kind']=='named' else self.selection_records['before_numeric_read']['native_selection_readback']['named'],
                                    'entities':self.selection_expected['entities'],'isInheriting':False}[method]
                            value=row.get('value')
                            if method=='entities':
                                if not isinstance(value,list) or sorted(value)!=sorted(target):return False
                            elif value!=target:return False
                        else:return False
                    elif method=='selection':
                        if receiver==self.feature:
                            if args!=[] or row.get('return_handle')!=self.selection_handle:return False
                        else:
                            req=self.selection_request
                            if (req is None or req.get('kind')!='named' or receiver!=named_component_handle
                                or args not in ([],[req['tag']])):return False
                    elif method in {'dim','entities','named','isInheriting'}:
                        req=self.selection_request
                        if req is None or req.get('kind')!='named' or receiver!=named_selection_handle or args:return False
                    elif method in {'set','setIndex','setInterpolationCoordinates','run'}:
                        if receiver!=self.feature:return False
                        if method=='set' and (not args or args[0] not in {'data','expr','outersolnum','solnum','innerinput','outerinput'}):return False
                        if method=='setIndex' and (len(args)!=3 or args[0]!='unit' or type(args[2]) is not int or args[2]<0):return False
                        if method=='run' and args:return False
                        if method=='setInterpolationCoordinates':coords.append(row)
                    elif method in {'getLastComputationDate','getLastComputationVersion'}:
                        if args or is_mutation_call(method,args=args,command='call',receiver=receiver):return False
                    elif method not in _READS or (is_mutation_call(method,args=args or (),command='call',receiver=receiver) and not (method in {'getSequenceType','isAttached','modelNode','properties','getSize','getSizeMulti','getLevels'} and args==[] or method=='getParameterUnit' and len(args)==1 and type(args[0]) is str or method=='getPValsImag' and len(args)==1 and type(args[0]) is int and args[0]>0)):return False
                    if method in {'getData','getImagData','getReal','getImag'} and receiver!=self.feature:return False
                    if method=='tags' and receiver==self.container:reads.append(row)
                elif kind=='modelutil':
                    if method not in {'tags','getComsolVersion'} or args:return False
                elif kind=='model_snapshot':
                    if row['tag']!=b.ref.model_tag:return False
                elif kind=='g2_release_handles':
                    continue
                else:return False
            if self.selection_request is not None:
                req=self.selection_request
                childrows=[r for r in self.rows if r['receiver']==self.selection_handle]
                setters=[r for r in childrows if r['method']=='geom' and r['args']==[req['geometry'],req['entity_dimension']]]
                binds=[r for r in childrows if r['method'] in {'named','set'} and r['args']]
                if len(setters)!=1 or len(binds)!=1:return False
                numeric=[r['ordinal'] for r in self.rows if r['method'] in {'run','getData','getImagData'} and r['receiver']==self.feature]
                if not numeric or setters[0]['ordinal']>=min(numeric) or binds[0]['ordinal']>=min(numeric):return False
                for method in ['geom','dim','named','entities','isInheriting']:
                    getters=[r for r in childrows if r['method']==method and r['args']==[]]
                    if not any(r['ordinal']<min(numeric) for r in getters) or not any(r['ordinal']>max(numeric) for r in getters):return False
            if len(creates)!=1 or len(removes)!=1 or len(coords)!=1 or self.before is None:return False
            first=creates[0]['ordinal'];last=removes[0]['ordinal']
            if any(r.get('return_handle')==self.feature for r in self.rows[:first]):return False
            if any((r['method'] in {'set','setIndex','setInterpolationCoordinates','run'} or r['receiver']==self.selection_handle and r['method'] in {'geom','named'} and r['args']) and not first<r['ordinal']<last for r in self.rows):return False
            before=[r for r in reads if r['ordinal']<first];after=[r for r in reads if r['ordinal']>last]
            if not before or not after or tuple(before[-1].get('value',()))!=self.before or tuple(after[-1].get('value',()))!=self.before:return False
            if first>=last:return False
            if not any(r['method']=='getData' and r['receiver']==self.feature and first<r['ordinal']<last for r in self.rows):return False
            if coords[0]['args_hash']!=_hash([detail['coordinate_readback']['coordinates']]):return False
            return True
        except Exception:return False


def new_binding(backend,callback,function,ref):
    from ._managed_backend import ManagedBackend
    from ._g3_results import _BUILTIN_RESULT_AT_POINTS
    if type(backend) is not ManagedBackend or function is not _BUILTIN_RESULT_AT_POINTS or ref is None:return None
    binding=_Binding(backend,callback,function,ref,seal=_SEAL)
    return binding if binding.intact() else None

@contextmanager
def ticket_scope(binding,ticket,service,callback,args):
    if type(binding) is not _Binding or binding._seal is not _SEAL or binding.used or binding.service is not service or binding.callback is not callback:
        yield None;return
    try:scope=_Scope(binding,ticket,service,callback,args,seal=_SEAL)
    except Exception:
        yield None;return
    token=_ACTIVE.set(scope)
    try:yield scope
    finally:_ACTIVE.reset(token)

def _record_quarantined_handle_lease(worker,generation,lease,handles,request_ids):
    from ._java_worker import _HandleLeaseState,_HANDLE_LEASE_CONTEXT,_active_handle_lease
    scope=current_scope()
    if (type(scope) is not _Scope or scope._seal is not _SEAL
        or type(lease) is not _HandleLeaseState or _active_handle_lease(worker) is not lease
        or not any(active is lease for active in _HANDLE_LEASE_CONTEXT.get())):return False
    if scope._quarantine_disposition is not None:
        scope.invalid=True
        return False
    if not scope._quarantine_rows_valid(worker,generation,lease,handles,request_ids):return False
    try:
        scope._quarantine_disposition=_LeaseQuarantineDisposition(
            scope,scope.ticket,worker,generation,lease,handles,request_ids,seal=_SEAL)
        return True
    except Exception:
        scope.invalid=True
        return False

def before_submit(worker,kind,body):
    scope=_ACTIVE.get()
    return (scope,scope.before_submit(worker,kind,body)) if scope is not None else None

def after_submit(token,worker,reply):
    if token is not None:token[0].after_submit(token[1],worker,reply)

def current_scope():return _ACTIVE.get()
