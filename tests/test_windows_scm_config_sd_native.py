"""SOFTWARE_ONLY fake-ABI controls for the config-native per-node LABEL read.

The selected read is GetSecurityInfo(SE_FILE_OBJECT=1, LABEL_SECURITY_INFORMATION,
four NULL component outputs, &descriptor), sized by GetSecurityDescriptorLength and
released exactly once by LocalFree through the adopted _Handle.
GetSecurityInfo(SE_FILE_OBJECT) is the selected documented file-object route, and
this lifecycle uses it for every per-node LABEL read; the kernel-object
GetKernelObjectSecurity route, which Microsoft documents for backup-semantics
handles in a backup context, is never taken here.
Every allocation is synthetic process memory behind a software fake: this file is
never native Windows acceptance, and native LABEL readback remains NOT_RUN.
"""
import copy
import ctypes as C
import struct

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp._windows_t037_mic import MicReadError
from tests.test_windows_scm_config_materialization import fixture, installed, no_native
from tests.test_windows_host_bootstrap import retained_bulk_scratch

SD_TRIO = ("GetSecurityInfo", "GetSecurityDescriptorLength", "LocalFree")


def _instrument(backend):
    """Record and script the documented SD trio without replacing fixture ownership checks."""
    info, size, free = (backend.sdk[name] for name in SD_TRIO)
    script = {"info": None, "length": None, "free": None}
    seen = []

    def security_info(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out):
        seen.append((arg.value, object_type, mask, owner_out, group_out, dacl_out, sacl_out))
        mode = script["info"]
        if mode is None:
            return info(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out)
        if mode == "silent":  # ERROR_SUCCESS that delivered no out-pointer allocation
            return 0
        if mode == "refuse_clean":  # clean ERROR_ACCESS_DENIED refusal, no out-pointer write
            backend.error = 5
            return 5
        if mode == "refuse_slot":  # refusal that still wrote an out-pointer
            info(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out)
            backend.error = 5
            return 5
        if mode == "raise":  # unreturned transfer after the out-pointer was written
            info(arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out)
            raise OSError("SOFTWARE_ONLY GetSecurityInfo raised after the slot write")
        raise AssertionError("unknown scripted mode")

    def descriptor_length(sd_arg):
        actual = size(sd_arg)
        return actual if script["length"] is None else script["length"]

    def local_free(pointer):
        result = free(pointer)
        mode = script["free"]
        if mode == "address":
            # The documented still-allocated HLOCAL return proves this free did
            # not release the object, so the ownership record opens again and
            # only the proven documented retry may free the same address twice.
            script["free"] = None
            backend.label_frees.remove(pointer.value)
            return C.c_void_p(pointer.value)
        if mode == "raise":
            raise OSError("SOFTWARE_ONLY LocalFree raised after dispatch")
        return result

    backend.sdk.update(GetSecurityInfo=security_info, GetSecurityDescriptorLength=descriptor_length,
                       LocalFree=local_free)
    return script, seen


def _installed_instrumented():
    original, backend, _ = fixture(prepared=False)
    script, seen = _instrument(backend)
    original.prepare()
    result = original.apply(approved_plan_sha256=original.intent.sha256)
    assert result["runtime_qualification"] == "NOT_QUALIFIED"
    return original, backend, script, seen


def _allocation(original, opened):
    rows = [handle for handle in original.owner.handles if handle.opened is opened]
    assert len(rows) == 1
    return rows[0]


def test_read_label_asks_se_file_object_for_label_only_and_frees_the_allocation_once():
    original, backend, _script, seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    assert companion.read_label(node.handle) == node.label
    query, size_query, free_call = original.owner.calls[before:]
    assert [call.name for call in original.owner.calls[before:]] == list(SD_TRIO)
    # SE_FILE_OBJECT (1), LABEL_SECURITY_INFORMATION only, and NULL in all four
    # component out-pointers: only the complete self-relative LABEL descriptor.
    assert seen[-1] == (node.handle.original_value, 1, n.LABEL_SECURITY_INFORMATION,
                        None, None, None, None)
    assert query.mode == "DWORD" and query.scalar == 0
    assert query.fn is companion.getter is backend.function("GetSecurityInfo")
    assert size_query.fn is companion.length is backend.function("GetSecurityDescriptorLength")
    assert free_call.fn is companion.closer is backend.function("LocalFree")
    assert query.args[0] is node.handle.argument
    assert all(arg is None for arg in query.args[3:7])
    assert len(query.args) == 8 and query.args[7]._obj is query.outputs[0]
    assert query.outputs[1] is companion.closer
    address = query.args[7]._obj.value
    assert address in backend.label_allocations
    assert size_query.args[0].value == address and size_query.state == "SUCCEEDED"
    allocation = _allocation(original, query)
    assert (allocation.closer_name == "LocalFree" and allocation.result_from_output is True
            and allocation.original_value == address and allocation.closed is True
            and allocation.close_call is free_call and free_call.state == "SUCCEEDED")
    # Exactly one LocalFree for the one GetSecurityInfo allocation; a re-close is inert.
    assert backend.label_frees == frees_before + [address]
    allocation.close()
    assert backend.label_frees == frees_before + [address]
    # The out-pointer slot is not bulk ctypes scratch and stays unpinned-accounted.
    assert [row for row in retained_bulk_scratch(original.owner) if row[0] in SD_TRIO] == []
    original.restore()


def test_full_config_lifecycle_frees_every_label_allocation_exactly_once_and_never_the_kernel_query():
    original, backend, _ = installed()
    names = [call.name for call in original.owner.calls]
    # the companion selects the GetSecurityInfo(SE_FILE_OBJECT) route for every
    # per-node LABEL read, so the kernel-object query never appears here
    assert "GetKernelObjectSecurity" not in names
    queries = [call for call in original.owner.calls if call.name == "GetSecurityInfo"]
    frees = [call for call in original.owner.calls if call.name == "LocalFree"]
    allocations = [handle for handle in original.owner.handles if handle.opened.name == "GetSecurityInfo"]
    assert queries and len(queries) == len(frees) == len(allocations)
    assert all(allocation.closed and allocation.close_call.state == "SUCCEEDED"
               for allocation in allocations)
    assert backend.label_frees == list(dict.fromkeys(backend.label_frees))
    assert names.count("GetSecurityDescriptorLength") == len(queries)
    assert not any(call.state == "UNKNOWN" for call in original.owner.calls)


def test_success_without_written_pointer_is_unknown_unseen_allocation_and_frees_nothing():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["info"] = "silent"
    before = len(original.owner.calls)
    with pytest.raises(b.BootstrapError) as raised:
        companion.read_label(node.handle)
    assert raised.value.code == "SD_ALLOCATION_UNKNOWN"
    query = original.owner.calls[before]
    assert query.name == "GetSecurityInfo" and query.state == "UNKNOWN"
    assert len(query.args) == 8 and query.outputs[0].value is None
    assert not [handle for handle in original.owner.handles if handle.opened is query]
    with pytest.raises(b.BootstrapError) as fence:
        companion.read_label(node.handle)
    assert fence.value.code == "SDK_UNKNOWN"


def test_clean_refusal_is_known_failure_with_null_slot_and_frees_nothing():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["info"] = "refuse_clean"
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(b.KnownSdkFailure) as raised:
        companion.read_label(node.handle)
    assert raised.value.function == "GetSecurityInfo" and raised.value.winerror == 5
    query = original.owner.calls[before]
    assert query.state == "KNOWN_FAILURE" and query.outputs[0].value is None
    assert not [handle for handle in original.owner.handles if handle.opened is query]
    assert backend.label_frees == frees_before
    # A clean refusal fences nothing: the next read through the same owner succeeds.
    script["info"] = None
    assert companion.read_label(node.handle) == node.label


def test_refusal_with_written_slot_retains_the_pointer_and_fences_replay():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["info"] = "refuse_slot"
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(b.KnownSdkFailure):
        companion.read_label(node.handle)
    query = original.owner.calls[before]
    assert query.state == "UNKNOWN"
    # The partial pointer stays in the original call holder: retained, never freed.
    assert query.outputs[0] is query.args[7]._obj
    assert query.outputs[0].value in backend.label_allocations
    assert not [handle for handle in original.owner.handles if handle.opened is query]
    assert backend.label_frees == frees_before
    with pytest.raises(b.BootstrapError) as fence:
        companion.read_label(node.handle)
    assert fence.value.code == "SDK_UNKNOWN"


def test_leaf_raising_after_slot_write_is_unknown_and_retains_the_partial_pointer():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["info"] = "raise"
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(OSError):
        companion.read_label(node.handle)
    query = original.owner.calls[before]
    assert query.state == "UNKNOWN"
    assert query.args[7]._obj is query.outputs[0]
    assert query.outputs[0].value in backend.label_allocations
    assert backend.label_frees == frees_before


def test_oversized_descriptor_rejects_then_close_frees_the_one_allocation_once():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["length"] = b.MAX_SD + 1
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(b.BootstrapError) as raised:
        companion.read_label(node.handle)
    assert raised.value.code == "LABEL_BOUNDS"
    query, size_query = original.owner.calls[before:before + 2]
    assert size_query.state == "SUCCEEDED" and size_query.scalar == b.MAX_SD + 1
    allocation = _allocation(original, query)
    assert not allocation.closed and backend.label_frees == frees_before
    allocation.close()
    assert allocation.closed and backend.label_frees == frees_before + [allocation.original_value]
    allocation.close()  # already released: no second LocalFree
    assert backend.label_frees == frees_before + [allocation.original_value]


def test_zero_descriptor_length_is_known_failure_with_allocation_retained():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["length"] = 0
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(b.KnownSdkFailure) as raised:
        companion.read_label(node.handle)
    assert raised.value.function == "GetSecurityDescriptorLength"
    query = original.owner.calls[before]
    allocation = _allocation(original, query)
    assert not allocation.closed and backend.label_frees == frees_before
    allocation.close()  # close_all-style cleanup: the one allocation still frees once
    assert backend.label_frees == frees_before + [allocation.original_value]


def test_malformed_label_bytes_are_rejected_after_the_single_free():
    original, backend, _script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    backend.tree[node.path]["label"] = (struct.pack("<BBHIIII", 1, 0, 0x8010, 0, 0, 20, 0)
                                        + struct.pack("<BBHHH", 9, 0, 16, 1, 0))
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    with pytest.raises(MicReadError) as raised:
        companion.read_label(node.handle)
    assert raised.value.code == "MIC_ACL_BOUNDS"
    query, _size_query, free_call = original.owner.calls[before:]
    allocation = _allocation(original, query)
    assert allocation.closed and allocation.close_call is free_call
    # Freed exactly once even though the content was rejected after the copy.
    assert backend.label_frees == frees_before + [allocation.original_value]


def test_localfree_returning_the_allocation_permits_only_a_proven_retry():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["free"] = "address"
    before = len(original.owner.calls)
    frees_before = list(backend.label_frees)
    attempts_before = len([row for row in backend.calls if row[0] == "LABEL_FREE"])
    with pytest.raises(b.KnownSdkFailure) as raised:
        companion.read_label(node.handle)
    assert raised.value.function == "LocalFree"
    query = original.owner.calls[before]
    allocation = _allocation(original, query)
    assert not allocation.closed and allocation.close_call.state == "KNOWN_FAILURE"
    # The still-allocated HLOCAL return is the only proven retry path; the
    # ordinary close refuses to replay, and the retry releases exactly once.
    with pytest.raises(b.BootstrapError) as replay:
        allocation.close()
    assert replay.value.code == "SDK_NO_REPEAT"
    allocation.close(retry_known=True)
    assert allocation.closed and backend.label_frees == frees_before + [allocation.original_value]
    attempts = [row for row in backend.calls if row[0] == "LABEL_FREE"]
    assert len(attempts) == attempts_before + 2


def test_localfree_raising_mid_call_is_unknown_and_never_blindly_retried():
    original, backend, script, _seen = _installed_instrumented()
    companion = original._configuration.native
    node = original.nodes[m.CONFIG_PATHS[0]]
    script["free"] = "raise"
    before = len(original.owner.calls)
    attempts_before = len([row for row in backend.calls if row[0] == "LABEL_FREE"])
    with pytest.raises(OSError):
        companion.read_label(node.handle)
    query = original.owner.calls[before]
    allocation = _allocation(original, query)
    assert not allocation.closed and allocation.close_call.state == "UNKNOWN"
    assert allocation.close_call.args[0].value == allocation.original_value
    with pytest.raises(b.BootstrapError) as raised:
        allocation.close(retry_known=True)
    assert raised.value.code == "SDK_UNKNOWN"
    assert len([row for row in backend.calls if row[0] == "LABEL_FREE"]) == attempts_before + 1


@pytest.mark.parametrize("alias", ["getter", "length", "closer"])
def test_wrapper_on_any_cached_sd_function_refuses_before_query_size_or_free(alias):
    original, backend, _ = installed()
    companion = original._configuration.native
    fn = getattr(companion, alias)
    spy = []

    def replacement(*args):
        spy.append(args)
        return fn(*args)

    setattr(companion, alias, replacement)
    node = original.nodes[m.CONFIG_PATHS[0]]
    before_calls = list(backend.calls)
    before_handles = tuple(original.owner.handles)
    with pytest.raises(b.BootstrapError) as error:
        companion.read_label(node.handle)
    assert error.value.code == "CONFIG_NATIVE_ORIGIN"
    assert not spy and backend.calls == before_calls and tuple(original.owner.handles) == before_handles


def _typed_documented_trio(backend):
    """Only callable metadata emulates ctypes; callbacks remain SOFTWARE_ONLY."""
    from tests.test_windows_host_preflight_owner import Function
    P, D = b.HANDLE, b.DWORD
    documented = {
        "SetSecurityInfo": (D, [P, D, D, P, P, P, P]),
        "GetSecurityInfo": (D, [P, D, D, P, P, P, P, C.POINTER(P)]),
        "GetSecurityDescriptorLength": (D, [P]),
        "LocalFree": (P, [P]),
    }
    for name, (result, arguments) in documented.items():
        fn = Function(backend.sdk[name])
        fn.restype, fn.argtypes = result, list(arguments)
        backend.sdk[name] = fn
    return documented


def test_documented_sd_trio_signatures_are_what_the_companion_freezes_and_installs_on():
    original, backend, _ = fixture(prepared=False)
    documented = _typed_documented_trio(backend)
    original.prepare()
    companion = original._configuration.native
    P, D = b.HANDLE, b.DWORD
    assert companion.getter is backend.function("GetSecurityInfo")
    assert companion.length is backend.function("GetSecurityDescriptorLength")
    assert companion.closer is backend.function("LocalFree")
    assert companion.signatures[1] == (documented["GetSecurityInfo"][0],
                                       tuple(documented["GetSecurityInfo"][1]))
    assert companion.signatures[2] == (D, (P,)) and companion.signatures[3] == (P, (P,))
    result = original.apply(approved_plan_sha256=original.intent.sha256)
    assert result["runtime_qualification"] == "NOT_QUALIFIED"
    original.restore()


@pytest.mark.parametrize("alias", ["getter", "length", "closer"])
@pytest.mark.parametrize("drift", ["restype", "argtypes_inplace", "argtypes_none", "removed_restype"])
def test_same_original_sd_function_with_signature_drift_refuses_before_install(alias, drift):
    original, backend, _ = fixture(prepared=False)
    _typed_documented_trio(backend)
    original.prepare()
    fn = getattr(original._configuration.native, alias)
    assert fn is backend.function({"getter": "GetSecurityInfo",
                                   "length": "GetSecurityDescriptorLength", "closer": "LocalFree"}[alias])
    if drift == "restype":
        # LocalFree already returns HANDLE; choose a genuinely different type.
        fn.restype = b.DWORD if alias == "closer" else b.HANDLE
    elif drift == "argtypes_inplace":
        fn.argtypes[0] = b.DWORD
    elif drift == "argtypes_none":
        fn.argtypes = None
    else:
        del fn.restype
    before = copy.deepcopy(backend.tree)
    calls = list(backend.calls)
    with pytest.raises(b.BootstrapError) as error:
        original.apply(approved_plan_sha256=original.intent.sha256)
    assert error.value.code == "CONFIG_NATIVE_ORIGIN"
    assert not original.nodes and backend.tree == before and backend.calls == calls
