"""SOFTWARE_ONLY fake-native fixtures for the Bootstrap file/dir SD readback.

The corrected leaf reads a file or directory descriptor with the documented
GetSecurityInfo(SE_FILE_OBJECT, OWNER|GROUP|DACL) + GetSecurityDescriptorLength
+ LocalFree sequence; the SCM service and unnamed-event paths keep
QueryServiceObjectSecurity / GetKernelObjectSecurity. Every allocation here is
synthetic process memory behind a software fake: this file is never native
Windows acceptance, and native readback remains NOT_RUN.
"""
from __future__ import annotations

import ast
import ctypes as C
import inspect
import struct
import textwrap
from types import SimpleNamespace

import pytest

from comsol_mcp import _windows_host_bootstrap as b


FILE_PATH = r"C:\Protected\ComsolMCP_fixture\leaf.bin"


def unexpected(*args):
    raise AssertionError("SOFTWARE_ONLY forbidden leaf invoked: " + repr(args[:1]))


def sample_sd():
    """Real self-relative binary layout, synthetic content, never an OS readback."""
    owner, group = b._sid_bytes(b.SY), b._sid_bytes(b.BA)
    ace = struct.pack("<BBHI", 0, 0, 8 + len(owner), 0x1F01FF) + owner
    acl = struct.pack("<BBHHH", 2, 0, 8 + len(ace), 1, 0) + ace
    return (struct.pack("<BBHIIII", 1, 0, 0x9004, 20, 20 + len(owner), 0,
                        20 + len(owner) + len(group)) + owner + group + acl)


def file_sd_fixture(raw, *, winerror=0, write_slot=True, descriptor_length=None,
                    free_return=None, free_raises=False):
    """One synthetic HLOCAL behind the documented GetSecurityInfo sequence."""
    storage = C.create_string_buffer(raw, len(raw))
    address = C.addressof(storage)
    seen, freed, lengths = [], [], []

    def security_info(handle_arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out):
        seen.append((handle_arg.value, object_type, mask, owner_out, group_out, dacl_out, sacl_out))
        if write_slot:
            # Reference storage here so the original allocation outlives this fixture.
            C.cast(sd_out, C.POINTER(C.c_void_p))[0] = C.c_void_p(address)
        return winerror

    def descriptor_query(sd_arg):
        lengths.append(sd_arg.value)
        return len(raw) if descriptor_length is None else descriptor_length

    def free(pointer):
        freed.append(pointer.value)
        if free_raises:
            raise OSError("SOFTWARE_ONLY LocalFree raised after dispatch")
        # Only the first (original) free carries the scripted verdict; a proven
        # documented retry then answers the normal released NULL.
        return ((free_return(pointer.value) if callable(free_return) else free_return)
                if len(freed) == 1 else None)

    native = b._Windows._test({
        "CreateFileW": lambda path, access, share, security, creation, flags, template: 4100,
        "CloseHandle": lambda handle_arg: 1,
        "GetSecurityInfo": security_info,
        "GetSecurityDescriptorLength": descriptor_query,
        "LocalFree": free,
    }, lambda: 5, seal=b._TEST_SEAL)
    handle = native.owner.acquire("CreateFileW",
        (FILE_PATH, 0x80020000, 1, None, 3, 0x00200000 | 0x80, None), "CloseHandle")
    return native, handle, storage, address, seen, freed, lengths


def signature_table():
    """Re-evaluate the _Windows.__init__ signature dict without importing Windows."""
    body = ast.parse(textwrap.dedent(inspect.getsource(b._Windows.__init__))).body[0].body
    keeps = []
    for node in body:
        if not isinstance(node, ast.Assign):
            continue
        ids = []
        for target in node.targets:
            if isinstance(target, ast.Name):
                ids.append(target.id)
            elif isinstance(target, ast.Tuple):
                ids.extend(element.id for element in target.elts if isinstance(element, ast.Name))
        if "signatures" in ids or "P" in ids:
            keeps.append(node)
    assert len(keeps) == 2
    module = ast.Module(body=keeps, type_ignores=[])
    namespace = {"C": C, "HANDLE": b.HANDLE, "DWORD": b.DWORD, "BOOL": b.BOOL,
                 "self": SimpleNamespace(kernel=object(), advapi=object())}
    for node in ast.walk(module):  # resolve every referenced module-level helper
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                and node.id not in namespace and hasattr(b, node.id)):
            namespace[node.id] = getattr(b, node.id)
    exec(compile(module, "<signatures>", "exec"), namespace)
    return namespace["signatures"], namespace["self"]


def test_signature_table_binds_the_documented_file_sd_abi():
    signatures, libraries = signature_table()
    library, restype, argtypes = signatures["GetSecurityInfo"]
    assert library is libraries.advapi and restype is C.c_uint32
    # DWORD GetSecurityInfo(HANDLE, SE_OBJECT_TYPE, SECURITY_INFORMATION,
    #                       PSID*, PSID*, PACL*, PACL*, PSECURITY_DESCRIPTOR*)
    assert argtypes == [C.c_void_p, C.c_uint32, C.c_uint32, C.c_void_p, C.c_void_p, C.c_void_p,
                        C.c_void_p, C.POINTER(C.c_void_p)]
    library, restype, argtypes = signatures["GetSecurityDescriptorLength"]
    assert library is libraries.advapi and restype is C.c_uint32 and argtypes == [C.c_void_p]
    library, restype, argtypes = signatures["LocalFree"]
    assert library is libraries.kernel and restype is C.c_void_p and argtypes == [C.c_void_p]
    for name in ("GetKernelObjectSecurity", "QueryServiceObjectSecurity"):
        library, restype, argtypes = signatures[name]
        assert library is libraries.advapi and restype is C.c_int32
        assert argtypes == [C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]


def test_file_sd_readback_asks_for_se_file_object_and_frees_the_allocation_once():
    raw = sample_sd()
    native, handle, _storage, address, seen, freed, lengths = file_sd_fixture(raw)
    actual = native._raw_sd(handle)
    assert actual == raw and type(actual) is bytes
    # SE_FILE_OBJECT (1), OWNER|GROUP|DACL (7), and NULL in-pointers because
    # only the complete self-relative descriptor is wanted.
    assert seen == [(handle.value, 1, 7, None, None, None, None)]
    assert lengths == [address]  # the length query received the adopted pointer
    assert freed == [address]    # exactly one LocalFree for the one allocation
    calls = [call for call in native.owner.calls if call.name == "GetSecurityInfo"]
    assert len(calls) == 1
    call = calls[0]
    assert call.mode == "DWORD" and call.scalar == 0
    assert call.args[0] is handle.argument and all(arg is None for arg in call.args[3:7])
    assert call.args[7]._obj is call.outputs[0] and call.outputs[0].value == address
    assert len(native.owner.handles) == 2
    allocation = native.owner.handles[1]
    assert (allocation.opened is call and allocation.result_from_output is True
            and allocation.original_value == address and allocation.closed is True)
    assert allocation.close_call.state == "SUCCEEDED"
    assert [entry.name for entry in native.owner.calls] == [
        "CreateFileW", "GetSecurityInfo", "GetSecurityDescriptorLength", "LocalFree"]
    native.owner.close_all()
    assert freed == [address]  # close_all never re-frees an already closed allocation


def test_image_routes_file_handles_through_the_file_sd_query():
    raw, data = sample_sd(), b"leaf-bytes"
    storage = C.create_string_buffer(raw, len(raw))
    address, position = C.addressof(storage), [0]

    def information(handle_arg, output):
        row = C.cast(output, C.POINTER(b._FileInfo)).contents
        row.attributes, row.links, row.size_low = 0x80, 1, len(data)
        row.creation.low, row.write.low = 10, 20
        return 1

    def full_information(handle_arg, level, output, size):
        assert level == 18 and size == 24
        row = C.cast(output, C.POINTER(b._FileIdInfo)).contents
        row.volume = 7
        row.file_id[:] = (11).to_bytes(16, "little")
        return 1

    def final_path(handle_arg, buffer, capacity, flags):
        buffer.value = "\\\\?\\" + FILE_PATH
        return len(buffer.value)

    def read(handle_arg, buffer, requested, count_out, overlapped):
        if requested == 1 and position[0] >= len(data):
            C.cast(count_out, C.POINTER(b.DWORD))[0] = 0
            return 1
        block = data[position[0]:position[0] + requested]
        C.memmove(buffer, block, len(block))
        C.cast(count_out, C.POINTER(b.DWORD))[0] = len(block)
        position[0] += len(block)
        return 1

    def security_info(handle_arg, object_type, mask, owner_out, group_out, dacl_out, sacl_out, sd_out):
        assert (object_type, mask) == (1, 7)
        C.cast(sd_out, C.POINTER(C.c_void_p))[0] = C.c_void_p(address)
        return 0

    native = b._Windows._test({
        "CreateFileW": lambda path, access, share, security, creation, flags, template: 4100,
        "CloseHandle": lambda handle_arg: 1,
        "GetFileInformationByHandle": information, "GetFileInformationByHandleEx": full_information,
        "GetFinalPathNameByHandleW": final_path,
        "SetFilePointerEx": lambda handle_arg, distance, new_position, method: 1,
        "ReadFile": read, "GetSecurityInfo": security_info,
        "GetSecurityDescriptorLength": lambda sd_arg: len(raw), "LocalFree": lambda pointer: None,
    }, lambda: 0, seal=b._TEST_SEAL)
    handle = native.owner.acquire("CreateFileW",
        (FILE_PATH, 0x80020000, 1, None, 3, 0x00200000 | 0x80, None), "CloseHandle")
    image = native.image(handle, FILE_PATH, False)
    names = [call.name for call in native.owner.calls]
    assert image.raw_sd == raw and image.sha256 == b.digest(data)
    assert names.count("GetSecurityInfo") == 1 and names.count("LocalFree") == 1
    assert "GetKernelObjectSecurity" not in names and "QueryServiceObjectSecurity" not in names
    native.owner.close_all()
    assert names.count("LocalFree") == 1


def test_admission_event_readback_keeps_get_kernel_object_security():
    raw = sample_sd()

    def opening(security_attributes, manual_reset, initial_state, name):
        assert name is None
        return 5100

    def kernel_security(handle_arg, flags, buffer, capacity, needed):
        assert flags == 7 and capacity == b.MAX_SD
        C.memmove(buffer, raw, len(raw))
        C.cast(needed, C.POINTER(b.DWORD))[0] = len(raw)
        return 1

    native = b._Windows._test({
        "CreateEventW": opening, "CloseHandle": lambda handle_arg: 1,
        "GetKernelObjectSecurity": kernel_security,
        "GetSecurityInfo": unexpected, "GetSecurityDescriptorLength": unexpected,
        "LocalFree": unexpected,
    }, lambda: 0, seal=b._TEST_SEAL)
    handle = native.owner.acquire("CreateEventW", (None, True, False, None), "CloseHandle")
    assert native._raw_sd(handle) == raw
    assert [call.name for call in native.owner.calls] == ["CreateEventW", "GetKernelObjectSecurity"]
    native.owner.close_all()


def test_service_readback_keeps_query_service_object_security():
    raw = sample_sd()

    def service_security(handle_arg, flags, buffer, capacity, needed):
        assert flags == 7 and capacity == b.MAX_SCM_BUFFER
        C.memmove(buffer, raw, len(raw))
        C.cast(needed, C.POINTER(b.DWORD))[0] = len(raw)
        return 1

    native = b._Windows._test({
        "OpenSCManagerW": lambda machine, database, access: 6100,
        "OpenServiceW": lambda manager, name, access: 6200,
        "CloseServiceHandle": lambda handle_arg: 1,
        "QueryServiceObjectSecurity": service_security,
        "GetSecurityInfo": unexpected, "GetSecurityDescriptorLength": unexpected,
        "LocalFree": unexpected,
    }, lambda: 0, seal=b._TEST_SEAL)
    manager = native.owner.acquire("OpenSCManagerW", (None, None, 0xF003F), "CloseServiceHandle")
    service = native.owner.acquire("OpenServiceW", (manager.arg(), "svc", 0xF01FF),
                                   "CloseServiceHandle", manager)
    assert native._raw_sd(service, True) == raw
    assert [call.name for call in native.owner.calls] == [
        "OpenSCManagerW", "OpenServiceW", "QueryServiceObjectSecurity"]
    native.owner.close_all()


def test_oversized_descriptor_rejects_then_close_all_frees_the_one_allocation_once():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(
        raw, descriptor_length=b.MAX_SD + 1)
    with pytest.raises(b.BootstrapError) as raised:
        native._raw_sd(handle)
    assert raised.value.code == "SD_BOUNDS"
    allocation = native.owner.handles[1]
    assert not allocation.closed and freed == []  # the retained allocation stays open
    native.owner.close_all()
    assert allocation.closed and freed == [address]


def test_zero_descriptor_length_is_known_failure_with_allocation_retained():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, lengths = file_sd_fixture(
        raw, descriptor_length=0)
    with pytest.raises(b.KnownSdkFailure) as raised:
        native._raw_sd(handle)
    assert raised.value.function == "GetSecurityDescriptorLength"
    assert lengths == [address] and freed == []
    query = [call for call in native.owner.calls if call.name == "GetSecurityDescriptorLength"]
    assert len(query) == 1 and query[0].state == "KNOWN_FAILURE"
    assert not native.owner.handles[1].closed
    native.owner.close_all()
    assert freed == [address]


def test_malformed_descriptor_bytes_are_rejected_after_the_single_free():
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(b"\x00" * 40)
    with pytest.raises(b.BootstrapError) as raised:
        native._raw_sd(handle)
    assert raised.value.code == "SD_SHAPE"
    assert freed == [address]  # freed exactly once even though content was rejected
    assert native.owner.handles[1].closed
    native.owner.close_all()
    assert freed == [address]


def test_clean_refusal_without_written_pointer_is_known_and_frees_nothing():
    raw = sample_sd()
    native, handle, _storage, _address, seen, freed, _lengths = file_sd_fixture(
        raw, winerror=5, write_slot=False)
    with pytest.raises(b.KnownSdkFailure) as raised:
        native._raw_sd(handle)
    assert raised.value.function == "GetSecurityInfo" and raised.value.winerror == 5
    assert seen == [(handle.value, 1, 7, None, None, None, None)]
    call = [entry for entry in native.owner.calls if entry.name == "GetSecurityInfo"][0]
    assert call.state == "KNOWN_FAILURE" and call.outputs[0].value is None
    assert freed == [] and all(entry.opened.name != "GetSecurityInfo"
                               for entry in native.owner.handles)
    native.owner.close_all()


def test_null_slot_success_is_unknown_and_frees_nothing():
    raw = sample_sd()
    native, handle, _storage, _address, _seen, freed, _lengths = file_sd_fixture(
        raw, write_slot=False)
    with pytest.raises(b.BootstrapError) as raised:
        native._raw_sd(handle)
    assert raised.value.code == "SD_ALLOCATION_UNKNOWN"
    call = [entry for entry in native.owner.calls if entry.name == "GetSecurityInfo"][0]
    assert call.state == "UNKNOWN"
    assert freed == [] and all(entry.opened.name != "GetSecurityInfo"
                               for entry in native.owner.handles)


def test_refusal_with_written_slot_retains_the_pointer_and_fences_replay():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(
        raw, winerror=5, write_slot=True)
    with pytest.raises(b.KnownSdkFailure):
        native._raw_sd(handle)
    call = [entry for entry in native.owner.calls if entry.name == "GetSecurityInfo"][0]
    assert call.state == "UNKNOWN"
    # The partial pointer stays in the original holder: retained, never freed.
    assert call.outputs[0] is call.args[7]._obj and call.outputs[0].value == address
    assert freed == []
    with pytest.raises(b.BootstrapError) as replay:
        call.run()
    assert replay.value.code == "SDK_NO_REPEAT"
    with pytest.raises(b.BootstrapError) as fenced:
        native._raw_sd(handle)
    assert fenced.value.code == "SDK_UNKNOWN"
    with pytest.raises(b.BootstrapError) as closed:
        native.owner.close_all()
    assert closed.value.code == "SDK_UNKNOWN" and freed == []


def test_localfree_returning_the_allocation_permits_only_a_proven_retry():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(
        raw, free_return=lambda address: address)
    with pytest.raises(b.KnownSdkFailure) as raised:
        native._raw_sd(handle)
    assert raised.value.function == "LocalFree"
    allocation = native.owner.handles[1]
    assert not allocation.closed and allocation.close_call.state == "KNOWN_FAILURE"
    with pytest.raises(b.BootstrapError) as replay:
        allocation.close()
    assert replay.value.code == "SDK_NO_REPEAT" and len(freed) == 1
    # The documented still-allocated HLOCAL return is the only proven retry path.
    allocation.close(retry_known=True)
    assert allocation.closed and freed == [address, address]
    native.owner.close_all()
    assert freed == [address, address]


def test_localfree_returning_a_different_pointer_proves_no_retry():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(
        raw, free_return=lambda address: address + 8)
    with pytest.raises(b.KnownSdkFailure):
        native._raw_sd(handle)
    allocation = native.owner.handles[1]
    with pytest.raises(b.BootstrapError) as raised:
        allocation.close(retry_known=True)
    assert raised.value.code == "CLOSE_RETRY_UNPROVEN" and len(freed) == 1
    assert not allocation.closed


def test_localfree_raising_mid_call_is_unknown_and_retains_the_pointer():
    raw = sample_sd()
    native, handle, _storage, address, _seen, freed, _lengths = file_sd_fixture(
        raw, free_raises=True)
    with pytest.raises(OSError):
        native._raw_sd(handle)
    allocation = native.owner.handles[1]
    assert not allocation.closed and allocation.close_call.state == "UNKNOWN"
    assert allocation.close_call.args[0].value == address  # partial pointer retained
    with pytest.raises(b.BootstrapError) as raised:
        allocation.close(retry_known=True)
    assert raised.value.code == "SDK_UNKNOWN"
    assert len(freed) == 1  # an ambiguous free is never blindly re-attempted


@pytest.mark.parametrize(("name", "mode", "scalar", "adopt_value", "expected"), [
    ("GetSecurityInfo", "DWORD", 0, 0x4100, None),
    ("GetSecurityInfo", "DWORD", 5, 0x4100, "HANDLE_UNKNOWN"),
    ("GetSecurityInfo", "BOOL", 1, 0x4100, None),
    ("GetKernelObjectSecurity", "DWORD", 0, 0x4100, "HANDLE_UNKNOWN"),
    ("ConvertStringSecurityDescriptorToSecurityDescriptorW", "DWORD", 0, 0x4100, "HANDLE_UNKNOWN"),
    ("ConvertStringSecurityDescriptorToSecurityDescriptorW", "BOOL", 1, 0x4100, None),
    ("ConvertStringSecurityDescriptorToSecurityDescriptorW", "BOOL", 0, 0x4100, "HANDLE_UNKNOWN"),
    ("GetSecurityInfo", "DWORD", 0, 0x4200, "HANDLE_UNKNOWN"),
])
def test_adopt_grants_dword_zero_only_to_get_security_info(name, mode, scalar, adopt_value,
                                                           expected):
    closer = lambda pointer: None  # noqa: E731 - never invoked on these adapter paths
    slot = C.c_void_p(0x4100)
    native = b._Windows._test({"LocalFree": closer}, lambda: 0, seal=b._TEST_SEAL)
    call = b._Call(native.owner, name, lambda: scalar, (), mode, (slot,))
    call.state, call.scalar = "SUCCEEDED", scalar
    handle = b._Handle(native.owner, call, "LocalFree", closer, slot=slot,
                       result_from_output=True)
    if expected is None:
        assert handle.adopt(adopt_value) is handle
        assert handle.original_value == slot.value == adopt_value
    else:
        with pytest.raises(b.BootstrapError) as raised:
            handle.adopt(adopt_value)
        assert raised.value.code == expected and handle.state == "PENDING"


def test_adopt_non_slot_route_still_requires_the_exact_opened_scalar():
    closer = lambda handle_arg: 1  # noqa: E731 - software fake closer
    native = b._Windows._test({"CloseHandle": closer}, lambda: 0, seal=b._TEST_SEAL)
    call = b._Call(native.owner, "CreateFileW", lambda: 4100, (), "HANDLE", ())
    call.state, call.scalar = "SUCCEEDED", 4100
    handle = b._Handle(native.owner, call, "CloseHandle", closer)
    assert handle.adopt(4100).value == 4100
    second = b._Call(native.owner, "CreateFileW", lambda: 4100, (), "HANDLE", ())
    second.state, second.scalar = "SUCCEEDED", 4100
    rejected = b._Handle(native.owner, second, "CloseHandle", closer)
    with pytest.raises(b.BootstrapError) as raised:
        rejected.adopt(4101)
    assert raised.value.code == "HANDLE_UNKNOWN" and rejected.state == "PENDING"
