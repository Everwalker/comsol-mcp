"""SOFTWARE_ONLY SDK ABI/effect controls. No Windows or host mutation."""
import ctypes as C
import copy
import gc
import struct
import weakref
from types import MethodType

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_scm_config_materialization as m
from tests.test_windows_scm_config_materialization import fixture, installed, no_native
from tests.test_windows_host_bootstrap import raw_sd, retained_bulk_scratch


@pytest.mark.parametrize('rid,mask', [(0x2000,1),(0x3000,3),(0x4000,7)])
def test_literal_sacl_layout_uses_only_label_ace_and_documented_byte_order(rid,mask):
    raw=n.label_bytes(dict(rid=rid,mask=mask,flags=0))
    assert struct.unpack_from('<BBHIIII',raw)==(1,0,0x8010,0,0,20,0)
    assert struct.unpack_from('<BBHHH',raw,20)==(2,0,28,1,0)
    assert struct.unpack_from('<BBHI',raw,28)==(0x11,0,20,mask)
    assert raw[36:44]==bytes((1,1,0,0,0,0,0,16))
    assert int.from_bytes(raw[44:48],'little')==rid
    assert n.explicit_label(raw).ace.rid==rid
    with pytest.raises(b.BootstrapError): b.decode_sd(raw)  # existing DACL parser is NOT weakened


@pytest.mark.parametrize('change', [{'rid':True},{'rid':0x1000},{'rid':0x2001},{'mask':0},{'mask':2},
    {'mask':8},{'mask':True},{'flags':True},{'flags':1},{'flags':8},{'extra':True}])
def test_no_implicit_or_inherited_label_policy(change):
    policy=dict(rid=0x2000,mask=1,flags=0);policy.update(change)
    with pytest.raises(b.BootstrapError): n.label_bytes(policy)


@pytest.mark.parametrize('damage', ['absent','inherit_only','type','authority','ace_extent','acl_extent','offset','duplicate'])
def test_bounded_label_readback_refuses_bad_or_nonexplicit_layout(damage):
    raw=bytearray(n.label_bytes(dict(rid=0x2000,mask=1,flags=0)))
    if damage=='absent':raw=bytearray(struct.pack('<BBHIIII',1,0,0x8000,0,0,0,0))
    elif damage=='inherit_only':raw[29]=8
    elif damage=='type':raw[28]=0
    elif damage=='authority':raw[43]=5
    elif damage=='ace_extent':struct.pack_into('<H',raw,30,24)
    elif damage=='acl_extent':struct.pack_into('<H',raw,22,32)
    elif damage=='offset':struct.pack_into('<I',raw,12,2**32-1)
    elif damage=='duplicate':
        raw+=raw[28:48];struct.pack_into('<H',raw,22,48);struct.pack_into('<H',raw,24,2)
    with pytest.raises(Exception):n.explicit_label(bytes(raw))


def _witnessed_label_reads(backend):
    """Track every out-pointer slot the original GetSecurityInfo leaf is handed.

    The companion caches the SDK object it sees at prepare time, so the leaf is
    wrapped before prepare and the original-binding identity checks still pass.
    Unlike the retired caller-owned scratch, each slot records an SDK-allocated
    descriptor, so it must stay owned by its call record until exactly one
    LocalFree releases that allocation.
    """
    leaf = backend.sdk['GetSecurityInfo']
    witnessed = []

    def witnessed_leaf(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out):
        witnessed.append(weakref.ref(sd_out._obj))
        return leaf(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out)

    backend.sdk['GetSecurityInfo'] = witnessed_leaf
    return witnessed


def test_terminal_label_read_frees_its_sdk_allocation_once_and_keeps_the_slot_owned():
    """A LABEL read takes one SDK allocation per node per pass; it must be freed once."""
    original, backend, _ = fixture(prepared=False)
    witnessed = _witnessed_label_reads(backend)
    original.prepare()
    original.apply(approved_plan_sha256=original.intent.sha256)
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    assert companion.read_label(node.handle) == node.label
    calls = original.owner.calls[before:]
    assert [call.name for call in calls] == ['GetSecurityInfo', 'GetSecurityDescriptorLength', 'LocalFree']
    query, size_query, free_call = calls
    assert (query.state, size_query.state, free_call.state) == ('SUCCEEDED',) * 3
    assert query.scalar == 0 and free_call.args[0].value == query.outputs[0].value
    # Arity survives and nothing is emptied early: the SUCCEEDED query keeps the
    # exact out-pointer slot that received the SDK-allocated descriptor.
    assert len(query.args) == 8 and query.args[7]._obj is query.outputs[0]
    assert query.args[1] == 1 and query.args[2] == n.LABEL_SECURITY_INFORMATION
    address = query.outputs[0].value
    assert address in backend.label_allocations
    # One GetSecurityInfo allocation, released by exactly one LocalFree.
    assert backend.label_frees == frees_before + [address]
    gc.collect()
    assert len(witnessed) >= 4 and all(reference() is not None for reference in witnessed)
    assert retained_bulk_scratch(original.owner) == []
    original.restore()


def test_unknown_label_read_keeps_original_args_outputs_and_blocks_the_owner():
    """An unreturned transfer keeps the fail-closed record; nothing is freed blindly."""
    original, backend, _ = installed()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    backend.faults['LABEL_READ'] = 'raise'
    before = len(original.owner.calls)
    backend_before = list(backend.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(OSError):
        companion.read_label(node.handle)
    calls = original.owner.calls[before:]
    assert len(calls) == 1 and calls[0].state == 'UNKNOWN'
    call = calls[0]
    assert call.name == 'GetSecurityInfo' and len(call.outputs) == 2
    # The written slot stays in the original call holder and is adopted by no
    # handle: the partial SDK allocation is retained and never released after a
    # lost transfer, and no sizing/free dispatch follows it.
    assert type(call.outputs[0]) is b.HANDLE and call.args[7]._obj is call.outputs[0]
    address = call.outputs[0].value
    assert address in backend.label_allocations and address not in backend.label_frees
    assert not [handle for handle in original.owner.handles if handle.opened is call]
    assert backend.calls == backend_before + [('LABEL_READ', node.path)]
    gc.collect()
    assert retained_bulk_scratch(original.owner) == []
    with pytest.raises(b.BootstrapError) as error:
        companion.read_label(node.handle)
    assert error.value.code == 'SDK_UNKNOWN'
    assert len(original.owner.calls) == before + 1
    assert backend.calls == backend_before + [('LABEL_READ', node.path)]
    assert backend.label_frees == frees_before
    assert address in backend.label_allocations


@pytest.mark.parametrize('stage,sdk_leaf', [('CONFIG_WRITE', 'WriteFile'), ('CONFIG_FLUSH', 'FlushFileBuffers')])
def test_generated_config_write_releases_scratch_only_on_a_terminal_transfer(stage, sdk_leaf):
    """The generated-content buffer is shared by the write and flush holders."""
    original, backend, _ = fixture()
    backend.faults[stage] = 'raise'
    with pytest.raises(b.BootstrapError):
        original.apply(approved_plan_sha256=original.intent.sha256)
    assert original.state == 'UNKNOWN'
    content = original._configuration.resolved.files[0][1]
    failed = [call for call in original.owner.calls if call.state == 'UNKNOWN' and call.name == sdk_leaf]
    assert len(failed) == 1
    assert isinstance(failed[0].outputs[0], C.Array)
    assert C.sizeof(failed[0].outputs[0]) == len(content)
    assert len(failed[0].args) == (5 if sdk_leaf == 'WriteFile' else 1)
    assert b._RELEASED_OUTPUT_STORAGE not in failed[0].args
    returned = [call for call in original.owner.calls
                if call.name in ('WriteFile', 'FlushFileBuffers') and call.state != 'UNKNOWN']
    assert returned and all(call.outputs == () and call.args
                            and b._RELEASED_OUTPUT_STORAGE not in call.outputs for call in returned)
    assert retained_bulk_scratch(original.owner) == [(sdk_leaf, 'UNKNOWN', len(content))]


def test_original_setter_keeps_whole_buffer_original_arguments_and_output_after_gc():
    original,backend,_=installed()
    record=original._configuration.native.label_calls[-1]
    gc.collect()
    args=record.call.args
    assert record.call.state=='SUCCEEDED' and record.call.scalar==0
    assert args[:6]==(record.argument,1,0x10,None,None,None)
    assert args[6].value==C.addressof(record.storage)+20
    assert bytes(record.storage.raw)==record.raw
    assert record.handle.owner is record.owner is original.owner
    assert record.original_root is original.nodes['']
    assert record.before==original.nodes[m.CONFIG_PATHS[-1]].image
    assert record.call.fn is original._configuration.native.setter
    assert all(c.name not in ('AdjustTokenPrivileges','SetNamedSecurityInfoW','StartServiceW') for c in original.owner.calls)
    original.restore()


@pytest.mark.parametrize('outcome',[5,True,None,'0',0.0])
def test_dword_failure_or_malformed_setter_never_replays_or_becomes_ack(outcome):
    original,backend,_=fixture()
    sdk=backend.sdk['SetSecurityInfo'];calls=[]
    def result(*args):
        calls.append(args);sdk(*args);return outcome
    backend.sdk['SetSecurityInfo']=result
    # Original binding is frozen at prepare; replace it before a NEW prepare.
    original.abandon_readonly()
    fresh,backend,_=fixture(prepared=False)
    sdk=backend.sdk['SetSecurityInfo']
    def result(*args):calls.append(args);sdk(*args);return outcome
    backend.sdk['SetSecurityInfo']=result
    fresh.prepare()
    with pytest.raises(b.BootstrapError):fresh.apply(approved_plan_sha256=fresh.intent.sha256)
    assert fresh.state=='UNKNOWN'
    count=len(calls)
    for f in (fresh.restore, fresh.acknowledge_configuration):
        with pytest.raises(b.BootstrapError):f()
    assert len(calls)==count==1
    assert fresh in b.retained_bootstrap_owners()


@pytest.mark.parametrize('stage',['LABEL_READ','CONFIG_WRITE','CONFIG_FLUSH'])
@pytest.mark.parametrize('fault',['raise','invalid'])
def test_partial_or_opaque_outputs_keep_original_nodes_slots_and_no_retry(stage,fault):
    original,backend,_=fixture()
    backend.faults[stage]=fault
    with pytest.raises(b.BootstrapError):original.apply(approved_plan_sha256=original.intent.sha256)
    assert original.state=='UNKNOWN'
    calls=list(backend.calls);handles=tuple(original.owner.handles)
    for f in (original.handoff_runtime,original.restore,original.acknowledge_configuration):
        with pytest.raises(b.BootstrapError):f()
    assert backend.calls==calls and tuple(original.owner.handles)==handles
    assert any(c.state=='UNKNOWN' for c in original.owner.calls)


@pytest.mark.parametrize('drift',['handle','argument','closer','call','owner','recipe','resolved'])
def test_ack_never_upgrades_original_binding_drift(drift,monkeypatch):
    original,backend,_=fixture()
    checkpoint = original.owner.checkpoint
    def lost(stage, *args):
        if stage == 'CONFIG_NODE_POSTIMAGE':
            raise RuntimeError('lost ack')
        return checkpoint(stage, *args)
    monkeypatch.setattr(original.owner,'checkpoint',lost)
    with pytest.raises(b.BootstrapError):original.apply(approved_plan_sha256=original.intent.sha256)
    assert original.state == 'CONFIGURATION_ACK_PENDING'
    ack=original._configuration_ack
    if drift=='handle':ack.handle.original_value+=1
    elif drift=='argument':ack.handle.argument=b.HANDLE(ack.handle.original_value)
    elif drift=='closer':backend.sdk['SetSecurityInfo']=lambda *a:0
    elif drift=='call':ack.label_call.call.scalar=5
    elif drift=='owner':original.owner=b._Owner(backend)
    elif drift=='recipe':original._configuration.recipe['labels']['file']['rid']=0x3000
    elif drift=='resolved':original._configuration.resolved=m.ResolvedConfiguration('0'*64,'S-1-5-80-0-0-0-0-0',(0,0),())
    before=list(backend.calls)
    with pytest.raises(b.BootstrapError):original.acknowledge_configuration()
    assert backend.calls==before and original.state=='CONFIGURATION_ACK_PENDING'


def test_label_only_effect_cannot_hide_other_security_or_content_change():
    original,backend,_=fixture(prepared=False)
    setter=backend.sdk['SetSecurityInfo']
    def bad(*args):
        result=setter(*args)
        backend.tree[backend.target(args[0])]['sd']=raw_sd(True,broad=True)
        return result
    backend.sdk['SetSecurityInfo']=bad
    original.prepare()
    with pytest.raises(b.BootstrapError) as exc:original.apply(approved_plan_sha256=original.intent.sha256)
    assert exc.value.code=='CONFIG_SET_DRIFT' and original.state=='UNKNOWN'


# Main counter copied unchanged; imports/autouse SOFTWARE_ONLY seam are above.
def test_replaced_cached_setter_is_rejected_before_any_install_effect():
    original, backend, _ = fixture()
    companion = original._configuration.native
    original_setter = companion.setter
    calls = []
    before_tree = dict(backend.tree)

    def substituted_setter(*args):
        calls.append(args)
        return original_setter(*args)

    companion.setter = substituted_setter
    with pytest.raises(b.BootstrapError) as error:
        original.apply(approved_plan_sha256=original.intent.sha256)
    assert error.value.code == 'CONFIG_NATIVE_ORIGIN'
    assert calls == []
    assert backend.tree == before_tree


def test_replaced_cached_getter_refuses_apply_before_any_create_or_dispatch():
    original,backend,_=fixture();companion=original._configuration.native
    fn=companion.getter;spy=[]
    def replacement(*args):spy.append(args);return fn(*args)
    companion.getter=replacement
    before_tree=copy.deepcopy(backend.tree);before_calls=list(backend.calls)
    with pytest.raises(b.BootstrapError) as error:original.apply(approved_plan_sha256=original.intent.sha256)
    assert error.value.code=='CONFIG_NATIVE_ORIGIN'
    assert not spy and backend.tree==before_tree and backend.calls==before_calls
    assert not original.nodes and original.service is None


@pytest.mark.parametrize('alias',['setter','getter'])
@pytest.mark.parametrize('operation',['read_label','set_label','set_descriptor'])
def test_each_real_companion_path_rejects_alias_wrapper_before_any_query_or_effect(alias,operation):
    original,backend,_=installed();companion=original._configuration.native
    fn=getattr(companion,alias);spy=[]
    def replacement(*args):spy.append(args);return fn(*args)
    setattr(companion,alias,replacement)
    node=original.nodes[m.CONFIG_PATHS[0]]
    before_tree=copy.deepcopy(backend.tree);before_calls=list(backend.calls);before_handles=tuple(original.owner.handles)
    with pytest.raises(b.BootstrapError) as error:
        if operation=='read_label':companion.read_label(node.handle)
        elif operation=='set_label':companion.set_label(node,node.label)
        else:companion.set_descriptor(node,node.image.raw_sd)
    assert error.value.code=='CONFIG_NATIVE_ORIGIN'
    assert not spy and backend.calls==before_calls and backend.tree==before_tree
    assert tuple(original.owner.handles)==before_handles and not node.handle.closed


@pytest.mark.parametrize('alias',['setter','getter'])
def test_equal_normalized_bound_method_does_not_replace_original_cached_object(alias):
    original,backend,_=fixture();companion=original._configuration.native
    fn=getattr(companion,alias);other=MethodType(fn.__func__,fn.__self__)
    assert other is not fn and b._binding(other)==b._binding(fn)
    setattr(companion,alias,other)
    before=list(backend.calls)
    with pytest.raises(b.BootstrapError) as error:original.apply(approved_plan_sha256=original.intent.sha256)
    assert error.value.code=='CONFIG_NATIVE_ORIGIN' and backend.calls==before and not original.nodes


def _original_typed_software_functions():
    """Only callable metadata emulates ctypes; callbacks remain SOFTWARE_ONLY."""
    from tests.test_windows_host_preflight_owner import Function
    original,backend,_=fixture(prepared=False)
    P,D=b.HANDLE,b.DWORD
    for name,result,args in (('SetSecurityInfo',D,[P,D,D,P,P,P,P]),
                             ('GetSecurityInfo',D,[P,D,D,P,P,P,P,C.POINTER(P)]),
                             ('GetSecurityDescriptorLength',D,[P]),
                             ('LocalFree',P,[P])):
        fn=Function(backend.sdk[name]);fn.restype=result;fn.argtypes=list(args)
        backend.sdk[name]=fn
    original.prepare()
    return original,backend


@pytest.mark.parametrize('alias',['setter','getter'])
@pytest.mark.parametrize('drift',['restype','argtypes_inplace','argtypes_none','argtypes_invalid','removed_restype'])
def test_same_original_sdk_function_with_signature_drift_refuses_before_install(alias,drift):
    original,backend=_original_typed_software_functions();companion=original._configuration.native
    fn=getattr(companion,alias)
    assert fn is backend.function('SetSecurityInfo' if alias=='setter' else 'GetSecurityInfo')
    if drift=='restype':fn.restype=b.HANDLE
    elif drift=='argtypes_inplace':fn.argtypes[0]=b.DWORD
    elif drift=='argtypes_none':fn.argtypes=None
    elif drift=='argtypes_invalid':fn.argtypes=True
    else:del fn.restype
    before=copy.deepcopy(backend.tree);calls=list(backend.calls)
    with pytest.raises(b.BootstrapError) as error:original.apply(approved_plan_sha256=original.intent.sha256)
    assert error.value.code=='CONFIG_NATIVE_ORIGIN'
    assert not original.nodes and backend.tree==before and backend.calls==calls


def test_read_label_dispatches_the_same_original_cached_functions_and_sdk_identities():
    original,backend=_original_typed_software_functions()
    original.apply(approved_plan_sha256=original.intent.sha256)
    companion=original._configuration.native;node=original.nodes[m.CONFIG_PATHS[0]]
    before=len(original.owner.calls)
    assert companion.read_label(node.handle)==node.label
    calls=original.owner.calls[before:]
    assert [call.name for call in calls]==['GetSecurityInfo','GetSecurityDescriptorLength','LocalFree']
    query,size_query,free_call=calls
    assert query.mode=='DWORD' and query.state=='SUCCEEDED' and query.scalar==0
    assert query.fn is companion.getter is backend.function('GetSecurityInfo')
    assert size_query.fn is companion.length is backend.function('GetSecurityDescriptorLength')
    assert free_call.fn is companion.closer is backend.function('LocalFree')
    original.restore()


@pytest.mark.parametrize('operation',['set_label','set_descriptor'])
def test_alias_drift_during_original_read_is_rejected_before_setter_dispatch(operation):
    original,backend,_=fixture(prepared=False);state={'armed':False};spy=[]
    getter=backend.sdk['GetSecurityInfo'];setter=backend.sdk['SetSecurityInfo']
    def replacement(*args):spy.append(args);return setter(*args)
    def read_then_drift(*args):
        result=getter(*args)
        if state['armed']:original._configuration.native.setter=replacement
        return result
    backend.sdk['GetSecurityInfo']=read_then_drift
    original.prepare();original.apply(approved_plan_sha256=original.intent.sha256)
    companion=original._configuration.native;node=original.nodes[m.CONFIG_PATHS[0]]
    before_tree=copy.deepcopy(backend.tree);before_calls=len(backend.calls);before_records=len(companion.label_calls)
    state['armed']=True
    with pytest.raises(b.BootstrapError) as error:
        if operation=='set_label':companion.set_label(node,node.label)
        else:companion.set_descriptor(node,node.image.raw_sd)
    assert error.value.code=='CONFIG_NATIVE_ORIGIN' and not spy
    assert not any(c[0] in ('DACL_SET','LABEL_SET','CREATE_NEW') for c in backend.calls[before_calls:])
    assert len(companion.label_calls)==before_records and backend.tree==before_tree
