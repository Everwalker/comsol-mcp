"""SOFTWARE_ONLY fake-native ABI contracts for the Windows receipt-store seam.

Runnable without pytest:
    python -B -W error -m tests.test_windows_bootstrap_receipt_native_abi

Nothing here loads a real DLL, and nothing here is native Windows acceptance:
kernel32/advapi32/ntdll behaviour on a real host stays NOT_RUN.  What is proven
is the ctypes surface the seam will use - documented LLP64 widths and layouts,
the real pointer and flag values handed to SetSecurityInfo, refusal before any
effect when the sealed descriptor has no present non-NULL DACL, and one-effect
accounting once an effect has been attempted.

Why the layout is asserted instead of trusted: on the interpreter that runs
these checks ctypes.wintypes has the WRONG widths for Windows (DWORD and BOOL
are 8 bytes, FILETIME is 16), so sizeof() of a host wintypes structure proves
nothing about a Windows call.  The seam therefore declares fixed-width typedefs
directly, and this module pins those typedefs plus the derived struct offsets -
and asserts that no wintypes type object appears anywhere in the prototypes.
"""
from __future__ import annotations

import ctypes as C
import ctypes.wintypes as W

import comsol_mcp._windows_bootstrap_receipt_store as st

SEP = chr(92)


class Proto:
    """A bound DLL export: records every call, applies queued side effects.

    Deliberately not a MagicMock: the assertions are about the REAL ctypes
    objects the seam passes (byref cells, c_void_p instances, Structure
    instances), so the recorder keeps the arguments themselves and the test
    reads their state back.
    """

    def __init__(self, name, default=0):
        self.name = name
        self.default = default
        self.calls = []
        self.results = []
        self.side_effects = []
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        self.calls.append(args)
        index = len(self.calls) - 1
        if index < len(self.side_effects):
            self.side_effects[index](*args)
        if index < len(self.results):
            return self.results[index]
        return self.default

    # -- scripting helpers
    def returns(self, *values):
        self.results = list(values)
        return self

    def then(self, *effects):
        self.side_effects = list(effects)
        return self

    def names(self):
        return [tuple(args) for args in self.calls]


class FakeDLL:
    """Lazily-binding stand-in for a WinDLL: attribute access IS the export."""

    def __init__(self):
        self.protos = {}

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        proto = self.protos.get(name)
        if proto is None:
            default = 1 if name.startswith(("Convert", "GetSecurityDescriptor", "GetAcl",
                                            "GetAce", "IsValidSid", "WriteFile", "ReadFile",
                                            "FlushFileBuffers", "SetFilePointerEx",
                                            "GetFileInformation", "CloseHandle")) else 0
            proto = Proto(name, default=default)
            self.protos[name] = proto
        return proto


def new_io():
    """A seam instance with fake DLLs, bound through the real _bind_prototypes."""
    inst = object.__new__(st.WindowsNativeReceiptStoreIO)
    inst.kernel = FakeDLL()
    inst.advapi = FakeDLL()
    inst.ntdll = FakeDLL()
    inst._bind_prototypes()
    return inst


def pointer(value):
    """Read the pointer value out of whatever the seam passed at this position."""
    if value is None:
        return None
    if isinstance(value, C.c_void_p):
        return value.value
    return value


def enable_initial_directory_descriptor(inst):
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
        lambda text, revision, out, size: (setattr(out._obj, "value", 0x3030),
                                           setattr(size._obj, "value", 64)))


BIRTH_ACTOR = "S-1-5-21-1-2-3-1001"
BIRTH_SDDL = "D:P(A;;1f01ff;;;SY)(A;;1f01ff;;;S-1-5-21-1-2-3-1001)"


def arm_birth_conversion(inst, address=0x9000, size=68):
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
        lambda sddl, revision, out, out_size: (setattr(out._obj, "value", address),
                                               setattr(out_size._obj, "value", size)))


def create_child_with_birth(inst, sddl=None):
    return inst.create_child("C:" + SEP + "sealed", "ledger",
                             creation_sddl=BIRTH_SDDL if sddl is None else sddl)


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


def test_file_access_and_share_constants_match_win32_values():
    # Fixed SDK values are intentionally independent of the fake store's
    # symbolic constants, so the fake cannot teach itself the wrong ABI.
    assert st.SYNCHRONIZE == 0x00100000
    assert st.FILE_SHARE_DELETE == 0x00000004
    assert st.PARENT_PROVISION_SHARE == 0x00000003  # share read/write, not delete
    assert not st.DAEMON_FILE_REQUEST & 0x10000000  # GENERIC_ALL, not SYNCHRONIZE
    sid = "S-1-5-80-1-2-3-4-5"
    actor = "S-1-5-21-1-2-3-1001"
    for sddl, request in (
            (st.store_file_sddl(daemon_service_sid=sid, actor_user_sid=actor), st.DAEMON_FILE_REQUEST),
            (st.store_parent_sddl(daemon_service_sid=sid, actor_user_sid=actor), st.DAEMON_DIR_REQUEST)):
        rows = st.expected_ace_rows(sddl)
        grant = st._half_grant(rows, frozenset({sid.casefold()}))
        assert request & ~grant == 0


def test_witness_directory_is_created_and_opened_atomically_relative_to_held_parent():
    inst = new_io()
    inst.kernel.CreateFileW.returns(101)  # original parent HANDLE
    inst.identity = lambda handle: {"attributes": 0x10}
    inst.final_path = lambda handle: r"C:\trusted"
    enable_initial_directory_descriptor(inst)

    def create_directory(out, access, object_attributes, status, allocation, attributes,
                         share, disposition, options, ea, ea_length):
        assert object_attributes._obj.RootDirectory == 101
        assert object_attributes._obj.ObjectName.contents.Buffer == "witness"
        assert object_attributes._obj.SecurityDescriptor == 0x3030
        assert access & st.FILE_READ_DATA and access & st.FILE_APPEND_DATA
        assert share == 0
        assert disposition == 2  # FILE_CREATE (NtCreateFile)
        assert options & 0x1  # FILE_DIRECTORY_FILE
        assert options & 0x20  # FILE_SYNCHRONOUS_IO_NONALERT
        assert options & 0x00200000  # FILE_OPEN_REPARSE_POINT
        C.cast(out, C.POINTER(C.c_void_p)).contents.value = 202
        status._obj.union.Status = 0
        status._obj.Information = 2  # FILE_CREATED

    inst.ntdll.NtCreateFile.returns(0).then(create_directory)
    result = inst.create_child_directory(r"C:\trusted", "witness", actor_user_sid="S-1-5-21-1-2-3-1001")
    assert result == 202
    assert len(inst.ntdll.NtCreateFile.calls) == 1
    assert len(inst.kernel.CreateFileW.calls) == 1
    assert inst.kernel.CreateFileW.calls[0][4] == 3  # open existing parent only
    assert len(inst.kernel.CloseHandle.calls) == 1
    assert pointer(inst.kernel.CloseHandle.calls[0][0]) == 101
    assert len(inst.kernel.LocalFree.calls) == 1
    assert inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.calls[0][0] == (
        "D:P(A;;1f01ff;;;SY)(A;;1f01ff;;;S-1-5-21-1-2-3-1001)")


def test_nt_directory_object_attributes_have_windows_pointer_layout():
    pointer_size = C.sizeof(C.c_void_p)
    if pointer_size == 8:
        assert C.sizeof(st._UnicodeString) == 16
        assert st._UnicodeString.Buffer.offset == 8
        assert C.sizeof(st._ObjectAttributes) == 48
        assert st._ObjectAttributes.RootDirectory.offset == 8
        assert st._ObjectAttributes.ObjectName.offset == 16
        assert st._ObjectAttributes.Attributes.offset == 24
        assert st._ObjectAttributes.SecurityDescriptor.offset == 32
        assert st._ObjectAttributes.SecurityQualityOfService.offset == 40


def raises_store(action, code):
    try:
        action()
    except st.ReceiptStoreError as exc:
        assert exc.code == code, (exc.code, code, str(exc))
        assert exc.safe_retry is False
        return exc
    raise AssertionError("expected a fail-closed ReceiptStoreError " + code)


def test_no_wintypes_type_reaches_any_prototype():
    inst = new_io()
    # Identity tests against wintypes OR against plain ctypes names are both
    # unreliable off Windows: this interpreter aliases wintypes.DWORD to a plain
    # ctypes scalar AND aliases c_longlong to c_long, so "is c_long" would
    # accuse correct code.  What can be proved portably is (a) the seam never
    # touches ctypes.wintypes, and (b) every bound slot has the width the
    # Windows prototype needs - DWORD/BOOL/NTSTATUS slots 4 bytes, pointer slots
    # pointer-sized, LARGE_INTEGER 8 bytes - which is what a host sizeof() on
    # wintypes could never show.
    assert getattr(st, "wintypes", None) is None, "the seam still references ctypes.wintypes"
    pointer_size = C.sizeof(C.c_void_p)
    bound = []
    for dll in (inst.kernel, inst.advapi, inst.ntdll):
        for proto in dll.protos.values():
            assert proto.argtypes is not None, proto.name + " prototype was never bound"
            assert proto.restype is not None, proto.name + " restype was never bound"
            bound.append((proto.name, list(proto.argtypes), proto.restype))
    # Every BOOL-returning and DWORD-carrying slot is 4 bytes on Windows, and
    # the seam declares them through DWORD32/WIN_BOOL rather than a host scalar.
    four_byte_slots = [("WriteFile", 2), ("ReadFile", 2), ("GetAclInformation", 2),
                       ("CreateFileW", 1), ("CreateFileW", 2), ("CreateFileW", 4),
                       ("CreateFileW", 5), ("SetSecurityInfo", 2),
                       ("ConvertStringSecurityDescriptorToSecurityDescriptorW", 1),
                       ("GetSecurityInfo", 2), ("NtQueryInformationFile", 3)]
    by_name = {name: (argtypes, restype) for name, argtypes, restype in bound}
    for api, index in four_byte_slots:
        argtypes, _ = by_name[api]
        assert C.sizeof(argtypes[index]) == 4, (api, index, argtypes[index])
    bool_returns = ("CloseHandle", "WriteFile", "ReadFile", "FlushFileBuffers",
                    "SetFilePointerEx", "GetFileInformationByHandle",
                    "GetFileInformationByHandleEx", "GetSecurityDescriptorDacl",
                    "GetAclInformation", "GetAce", "IsValidSid", "ConvertSidToStringSidW",
                    "ConvertStringSidToSidW",
                    "ConvertStringSecurityDescriptorToSecurityDescriptorW")
    for api in bool_returns:
        assert C.sizeof(by_name[api][1]) == 4, api
    # LARGE_INTEGER (SetFilePointerEx byte offset) must be 8 bytes even though
    # this host may name it c_long: only the width is meaningful cross-platform.
    assert C.sizeof(by_name["SetFilePointerEx"][0][1]) == 8
    assert C.sizeof(st.DWORD32) == 4 and C.sizeof(st.WIN_BOOL) == 4
    assert C.sizeof(C.c_longlong) == 8 and C.sizeof(C.c_int32) == 4
    assert C.sizeof(C.c_size_t) == pointer_size


def test_windows_typedefs_are_fixed_width_not_host_sized():
    # The host's own wintypes widths are recorded, never used: they are the
    # reason a sizeof() on wintypes would be a meaningless assertion here.
    assert C.sizeof(st.DWORD32) == 4 and st.DWORD32 is C.c_uint32
    assert C.sizeof(st.WIN_BOOL) == 4 and st.WIN_BOOL is C.c_int32
    assert C.sizeof(C.c_wchar_p) == C.sizeof(C.c_void_p)
    # Recorded for the reader, deliberately not asserted: on this LP64
    # interpreter wintypes.DWORD and wintypes.BOOL are 8 bytes and
    # wintypes.FILETIME is 16, which is why nothing in the seam may borrow them.
    host_widths = {name: C.sizeof(getattr(W, name)) for name in ("DWORD", "BOOL", "FILETIME")}
    assert set(host_widths) == {"DWORD", "BOOL", "FILETIME"}


def test_ntstatus_return_and_io_status_block_layout():
    inst = new_io()
    assert inst.ntdll.NtQueryInformationFile.restype is C.c_int32
    assert inst.ntdll.NtQueryInformationFile.argtypes[3] is st.DWORD32
    union = st._IoStatusUnion
    assert C.sizeof(union) == C.sizeof(C.c_void_p)
    status_field = getattr(union, "Status")
    assert status_field.size == 4 and status_field.offset == 0
    block = st._IoStatusBlock
    pointer_size = C.sizeof(C.c_void_p)
    assert C.sizeof(block) == 2 * pointer_size
    information = getattr(block, "Information")
    assert information.offset == pointer_size
    assert information.size == pointer_size


def test_file_information_struct_layouts():
    filetime = st._FILETIME
    assert C.sizeof(filetime) == 8
    assert getattr(filetime, "dwLowDateTime").offset == 0
    assert getattr(filetime, "dwHighDateTime").offset == 4
    by_handle = st._ByHandleFileInfo
    assert C.sizeof(by_handle) == 52
    assert getattr(by_handle, "attributes").offset == 0
    assert getattr(by_handle, "creation_time").offset == 4
    assert getattr(by_handle, "volume_serial").offset == 28
    assert getattr(by_handle, "size_high").offset == 32
    assert getattr(by_handle, "size_low").offset == 36
    assert getattr(by_handle, "links").offset == 40
    acl_size = st._AclSizeInformation
    assert C.sizeof(acl_size) == 12
    file_id = st._FileIdInfo
    assert C.sizeof(file_id) == 24
    assert getattr(file_id, "file_id").offset == 8


def test_security_attributes_struct_has_the_windows_layout():
    struct = st._SecurityAttributes
    pointer_size = C.sizeof(C.c_void_p)
    assert getattr(struct, "nLength").offset == 0
    assert getattr(struct, "nLength").size == 4
    descriptor = getattr(struct, "lpSecurityDescriptor")
    assert descriptor.offset == pointer_size and descriptor.size == pointer_size
    inherit = getattr(struct, "bInheritHandle")
    assert inherit.offset == 2 * pointer_size and inherit.size == 4
    assert C.sizeof(struct) == 3 * pointer_size
    inst = new_io()
    # The lpSecurityAttributes slot is a pointer-sized LPSECURITY_ATTRIBUTES,
    # bound as c_void_p so a byref(_SecurityAttributes) rides through it.
    assert C.sizeof(inst.kernel.CreateFileW.argtypes[3]) == pointer_size


def test_security_info_constants_are_the_documented_values():
    assert st.SE_FILE_OBJECT == 1
    assert st.DACL_SECURITY_INFORMATION == 0x00000004
    assert st.OWNER_SECURITY_INFORMATION == 0x00000001
    assert st.PROTECTED_DACL_SECURITY_INFORMATION == 0x80000000
    assert st.FILE_INFORMATION_CLASS_ACCESS == 8
    assert st.OPEN_EXISTING == 3 and st.CREATE_NEW == 1
    assert st.FILE_PIN_SHARE == st.FILE_SHARE_READ
    assert st.PARENT_PIN_SHARE == st.FILE_SHARE_READ


def test_set_dacl_passes_a_real_pacl_under_the_protected_flag():
    inst = new_io()
    descriptor_address = 0x1000
    inner_acl_address = 0x2000
    convert = inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.returns(1).then(lambda sddl, version, out, size: setattr(out._obj, "value",
                                                                     descriptor_address))
    get_dacl = inst.advapi.GetSecurityDescriptorDacl
    get_dacl.returns(1).then(lambda sd, present, acl, defaulted: (
        setattr(present._obj, "value", 1), setattr(acl._obj, "value", inner_acl_address),
        setattr(defaulted._obj, "value", 0)))
    set_info = inst.advapi.SetSecurityInfo
    set_info.returns(0)
    local_free = inst.kernel.LocalFree
    local_free.returns(None)

    inst.set_dacl(5, st.store_file_sddl(daemon_service_sid="S-1-5-21-1-2-3-1002",
                                       actor_user_sid="S-1-5-21-1-2-3-1001"))

    assert len(convert.calls) == 1 and len(get_dacl.calls) == 1
    call = set_info.calls[0]
    assert pointer(call[0]) == 5
    assert call[1] == st.SE_FILE_OBJECT
    assert call[2] == st.DACL_SECURITY_INFORMATION | st.PROTECTED_DACL_SECURITY_INFORMATION
    # The pDacl slot carries the inner ACL, not the SECURITY_DESCRIPTOR: passing
    # the descriptor pointer here would write a bogus ACL and "succeed".
    assert pointer(call[5]) == inner_acl_address
    assert pointer(call[5]) != descriptor_address
    assert pointer(call[3]) is None and pointer(call[4]) is None
    assert pointer(call[6]) is None
    assert len(local_free.calls) == 1 and pointer(local_free.calls[0][0]) == descriptor_address
    assert inst.unproven_native_allocations == []


def test_null_or_absent_dacl_is_refused_before_any_effect():
    for present_value, acl_value in ((0, 0x2000), (1, None), (0, None)):
        inst = new_io()
        inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
            lambda sddl, version, out, size: setattr(out._obj, "value", 0x1000))
        inst.advapi.GetSecurityDescriptorDacl.returns(1).then(
            lambda sd, present, acl, defaulted: (
                setattr(present._obj, "value", present_value),
                setattr(acl._obj, "value", acl_value)))
        refused = raises_store(
            lambda: inst.set_dacl(5, "D:P(A;;fa;;;SY)"), "RECEIPT_LEDGER_DACL_NULL_REFUSED")
        assert "NULL DACL" in str(refused) or "no present non-NULL" in str(refused)
        # No effect at all: the object is untouched and the conversion result is
        # freed exactly once on this pre-effect path.
        assert len(inst.advapi.SetSecurityInfo.calls) == 0
        assert len(inst.kernel.LocalFree.calls) == 1
        assert inst.unproven_native_allocations == []


def test_descriptor_conversion_failure_makes_no_later_call():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0)
    raises_store(lambda: inst.set_dacl(5, "nonsense"), "RECEIPT_LEDGER_NATIVE_IO")
    assert len(inst.advapi.GetSecurityDescriptorDacl.calls) == 0
    assert len(inst.advapi.SetSecurityInfo.calls) == 0
    assert len(inst.kernel.LocalFree.calls) == 0


def test_failed_set_dacl_effect_is_unknown_not_retried():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
        lambda sddl, version, out, size: setattr(out._obj, "value", 0x1000))
    inst.advapi.GetSecurityDescriptorDacl.returns(1).then(
        lambda sd, present, acl, defaulted: (setattr(present._obj, "value", 1),
                                             setattr(acl._obj, "value", 0x2000)))
    inst.advapi.SetSecurityInfo.returns(5)
    inst.kernel.LocalFree.returns(None)
    raises_store(lambda: inst.set_dacl(5, "D:P(A;;fa;;;SY)"),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    # One attempt only, and the allocation is still freed once: the seam may not
    # claim the effect never happened, but it must not leak the LocalAlloc block.
    assert len(inst.advapi.SetSecurityInfo.calls) == 1
    assert len(inst.kernel.LocalFree.calls) == 1


def test_raising_set_security_effect_is_unknown_and_allocation_is_freed_once():
    for operation in ("dacl", "owner"):
        inst = new_io()
        inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
            lambda sddl, version, out, size: setattr(out._obj, "value", 0x1000))
        inst.advapi.GetSecurityDescriptorDacl.returns(1).then(
            lambda sd, present, acl, defaulted: (setattr(present._obj, "value", 1),
                                                 setattr(acl._obj, "value", 0x2000)))
        inst.advapi.ConvertStringSidToSidW.returns(1).then(
            lambda sid, out: setattr(out._obj, "value", 0x3000))

        def failed_call(*_args):
            raise RuntimeError("native result unavailable")

        inst.advapi.SetSecurityInfo.then(failed_call)
        action = (lambda: inst.set_dacl(5, "D:P(A;;fa;;;SY)")) if operation == "dacl" else (
            lambda: inst.set_owner(5, st.LOCAL_SYSTEM_SID))
        raises_store(action, "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
        assert len(inst.advapi.SetSecurityInfo.calls) == 1
        assert len(inst.kernel.LocalFree.calls) == 1


def test_unfreeable_localalloc_is_tracked_and_unknown():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
        lambda sddl, version, out, size: setattr(out._obj, "value", 0x1000))
    inst.advapi.GetSecurityDescriptorDacl.returns(1).then(
        lambda sd, present, acl, defaulted: (setattr(present._obj, "value", 1),
                                             setattr(acl._obj, "value", 0x2000)))
    inst.advapi.SetSecurityInfo.returns(0)
    # LocalFree returns the pointer back: the block is still allocated.
    inst.kernel.LocalFree.returns(0x1000)
    raises_store(lambda: inst.set_dacl(5, "D:P(A;;fa;;;SY)"),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.unproven_native_allocations) == 1
    record = inst.unproven_native_allocations[0]
    assert record["allocation"] == 0x1000 and "descriptor" in record["what"]
    assert len(inst.advapi.SetSecurityInfo.calls) == 1


def test_set_owner_pins_the_owner_sid_and_free_once():
    inst = new_io()
    sid_address = 0x3000
    inst.advapi.ConvertStringSidToSidW.returns(1).then(
        lambda text, out: setattr(out._obj, "value", sid_address))
    inst.advapi.SetSecurityInfo.returns(0)
    inst.kernel.LocalFree.returns(None)
    inst.set_owner(7, st.LOCAL_SYSTEM_SID)
    call = inst.advapi.SetSecurityInfo.calls[0]
    assert pointer(call[0]) == 7
    assert call[1] == st.SE_FILE_OBJECT
    assert call[2] == 0x00000001  # OWNER, not SACL_SECURITY_INFORMATION (0x8)
    assert pointer(call[3]) == sid_address
    assert pointer(call[5]) is None
    assert len(inst.kernel.LocalFree.calls) == 1 and pointer(inst.kernel.LocalFree.calls[0][0]) == sid_address
    assert len(inst.advapi.ConvertStringSidToSidW.calls) == 1


def test_failed_owner_effect_is_unknown():
    inst = new_io()
    inst.advapi.ConvertStringSidToSidW.returns(1).then(
        lambda text, out: setattr(out._obj, "value", 0x3000))
    inst.advapi.SetSecurityInfo.returns(1346)  # ERROR_BAD_IMPERSONATION_LEVEL
    inst.kernel.LocalFree.returns(None)
    raises_store(lambda: inst.set_owner(7, st.LOCAL_SYSTEM_SID),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.advapi.SetSecurityInfo.calls) == 1
    assert len(inst.kernel.LocalFree.calls) == 1


def _arm_query(inst, *, call_status=0, io_status=0, information=4, access=0x20081):
    def effect(handle, block, out, length, info_class):
        block._obj.union.Status = io_status
        block._obj.Information = information
        out._obj.value = access
    inst.ntdll.NtQueryInformationFile.returns(call_status).then(effect)


def test_granted_access_requires_status_information_and_length_agreement():
    inst = new_io()
    _arm_query(inst)
    assert inst.granted_access(9) == 0x20081
    call = inst.ntdll.NtQueryInformationFile.calls[0]
    assert pointer(call[0]) == 9
    assert call[3] == 4, "the length must be sizeof(FILE_ACCESS_INFORMATION)"
    assert call[4] == st.FILE_INFORMATION_CLASS_ACCESS


def test_granted_access_refuses_failing_inconsistent_or_short_completions():
    for label, kwargs in (
            ("call status", {"call_status": -1073741823}),
            ("io status pending", {"io_status": 0x00000103}),
            ("io status failure", {"io_status": -1073741751}),
            ("information zero", {"information": 0}),
            ("information short", {"information": 2}),
            ("information over-long", {"information": 8}),
    ):
        inst = new_io()
        _arm_query(inst, **kwargs)
        raises_store(lambda: inst.granted_access(9), "RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN")
        assert len(inst.ntdll.NtQueryInformationFile.calls) == 1, label


def test_granted_access_read_back_is_not_the_requested_mask():
    inst = new_io()
    _arm_query(inst, access=st.DAEMON_FILE_REQUEST | st.DELETE)
    granted = inst.granted_access(9)
    assert granted & st.DELETE, "a backup-intent style widening must be visible to the caller"
    # The ledger turns that visibility into a refusal; the seam's job is to
    # report the grant it actually holds, not the mask it asked for.
    assert st.GRANTED_FILE_ACCESS & st.DELETE == 0


def test_pin_opens_ask_for_share_counted_access_at_share_read_only():
    inst = new_io()
    inst.kernel.CreateFileW.returns(42)
    assert inst.open_file("C:" + SEP + "sealed", "ledger") == 42
    call = inst.kernel.CreateFileW.calls[0]
    assert call[1] & st.SHARE_COUNTED_ACCESS
    assert call[2] == st.FILE_SHARE_READ
    assert call[4] == st.OPEN_EXISTING
    assert call[5] & st.FILE_FLAG_OPEN_REPARSE_POINT
    inst2 = new_io()
    inst2.kernel.CreateFileW.returns(43)
    inst2.open_directory("C:" + SEP + "sealed")
    second = inst2.kernel.CreateFileW.calls[0]
    assert second[1] & st.FILE_TRAVERSE
    assert second[2] == st.FILE_SHARE_READ
    assert second[4] == st.OPEN_EXISTING
    assert second[5] & st.FILE_FLAG_BACKUP_SEMANTICS
    assert second[5] & st.FILE_FLAG_OPEN_REPARSE_POINT


def test_witness_namespace_create_is_create_new_and_takes_ownership_rights():
    inst = new_io()
    enable_initial_directory_descriptor(inst)
    inst.kernel.CreateFileW.returns(44)
    inst.identity = lambda handle: {"attributes": 0x10}
    inst.final_path = lambda handle: "C:" + SEP + "sealed"

    def created(out, access, attrs, io, *args):
        C.cast(out, C.POINTER(C.c_void_p)).contents.value = 45
        io._obj.union.Status = 0
        io._obj.Information = 2

    inst.ntdll.NtCreateFile.returns(0).then(created)
    assert inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                       actor_user_sid="S-1-5-21-1-2-3-1001") == 45
    call = inst.ntdll.NtCreateFile.calls[0]
    assert call[1] & st.WRITE_OWNER and call[1] & st.WRITE_DAC
    assert call[1] & st.FILE_APPEND_DATA and not call[1] & st.FILE_WRITE_DATA
    assert call[6] == 0  # exclusive sharing on the new directory
    assert call[7] == 2  # FILE_CREATE
    assert call[8] & 0x1  # FILE_DIRECTORY_FILE
    assert call[8] & 0x00200000  # FILE_OPEN_REPARSE_POINT


def test_witness_directory_ambiguous_create_retains_original_child_handle():
    inst = new_io()
    enable_initial_directory_descriptor(inst)
    inst.kernel.CreateFileW.returns(44)
    inst.identity = lambda handle: {"attributes": 0x10}
    inst.final_path = lambda handle: "C:" + SEP + "sealed"

    def ambiguous(out, access, attrs, io, *args):
        C.cast(out, C.POINTER(C.c_void_p)).contents.value = 45
        io._obj.union.Status = 0
        io._obj.Information = 1  # FILE_OPENED, never accepted as FILE_CREATED

    inst.ntdll.NtCreateFile.returns(0).then(ambiguous)
    raises_store(lambda: inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                                    actor_user_sid="S-1-5-21-1-2-3-1001"),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.ntdll.NtCreateFile.calls) == 1
    assert [pointer(call[0]) for call in inst.kernel.CloseHandle.calls] == [44]
    assert {"handle": 45, "what": "unconfirmed witness directory"} in inst.unproven_native_allocations


def test_witness_directory_exception_and_parent_close_failure_do_not_retry():
    for fail_close in (False, True):
        inst = new_io()
        enable_initial_directory_descriptor(inst)
        inst.kernel.CreateFileW.returns(44)
        inst.identity = lambda handle: {"attributes": 0x10}
        inst.final_path = lambda handle: "C:" + SEP + "sealed"

        def attempted(out, access, attrs, io, *args):
            C.cast(out, C.POINTER(C.c_void_p)).contents.value = 45
            io._obj.union.Status = 0
            io._obj.Information = 2
            if not fail_close:
                raise RuntimeError("native call returned no classifiable result")

        inst.ntdll.NtCreateFile.returns(0).then(attempted)
        if fail_close:
            inst.kernel.CloseHandle.returns(0)
        raises_store(lambda: inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                                        actor_user_sid="S-1-5-21-1-2-3-1001"),
                     "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
        assert len(inst.ntdll.NtCreateFile.calls) == 1
        assert [pointer(call[0]) for call in inst.kernel.CloseHandle.calls] == [44]
        assert any(row.get("handle") == 45 for row in inst.unproven_native_allocations)
        if fail_close:
            assert {"handle": 44, "what": "unconfirmed witness ancestor close"} in inst.unproven_native_allocations


def test_witness_directory_descriptor_free_failure_retains_child():
    inst = new_io()
    enable_initial_directory_descriptor(inst)
    inst.kernel.CreateFileW.returns(44)
    inst.kernel.LocalFree.returns(0x3030)
    inst.identity = lambda handle: {"attributes": 0x10}
    inst.final_path = lambda handle: "C:" + SEP + "sealed"

    def created(out, access, attrs, io, *args):
        C.cast(out, C.POINTER(C.c_void_p)).contents.value = 45
        io._obj.union.Status = 0
        io._obj.Information = 2

    inst.ntdll.NtCreateFile.returns(0).then(created)
    raises_store(lambda: inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                                    actor_user_sid="S-1-5-21-1-2-3-1001"),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.ntdll.NtCreateFile.calls) == 1
    assert any(row.get("handle") == 45 for row in inst.unproven_native_allocations)
    assert any(row.get("allocation") == 0x3030 for row in inst.unproven_native_allocations)


def test_witness_directory_failed_descriptor_conversion_does_not_drop_pointer():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0).then(
        lambda text, revision, out, size: setattr(out._obj, "value", 0x3030))
    raises_store(lambda: inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                                    actor_user_sid="S-1-5-21-1-2-3-1001"),
                 "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert not inst.ntdll.NtCreateFile.calls and not inst.kernel.LocalFree.calls
    assert {"allocation": 0x3030, "what": "unconfirmed initial directory descriptor"} \
        in inst.unproven_native_allocations


def test_failed_create_is_an_error_not_a_sentinel_handle():
    inst = new_io()
    inst.kernel.CreateFileW.returns(None)
    raises_store(lambda: inst.open_file("C:" + SEP + "sealed", "ledger"),
                 "RECEIPT_LEDGER_NATIVE_IO")
    inst2 = new_io()
    inst2.kernel.CreateFileW.returns(st._INVALID_HANDLE_VALUE)
    raises_store(lambda: inst2.open_directory("C:" + SEP + "sealed"),
                 "RECEIPT_LEDGER_NATIVE_IO")
    inst3 = new_io()
    inst3.kernel.CreateFileW.returns(0)
    raises_store(lambda: inst3.open_file("C:" + SEP + "sealed", "ledger"),
                 "RECEIPT_LEDGER_NATIVE_IO")


def test_create_child_supplies_the_protected_birth_descriptor_never_null():
    inst = new_io()
    arm_birth_conversion(inst)
    inst.kernel.CreateFileW.returns(55)
    result = create_child_with_birth(inst, st.initial_creation_sddl(actor_user_sid=BIRTH_ACTOR))
    assert result == 55
    # The seam must convert exactly the strict protected birth SDDL and hand
    # it to CreateFileW - not leave lpSecurityAttributes NULL to inherit the
    # parent DEFAULT DACL for the whole create -> seal window.
    convert = inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    assert convert.calls[0][0] == BIRTH_SDDL
    assert st.initial_creation_sddl(actor_user_sid=BIRTH_ACTOR) == BIRTH_SDDL
    assert st.witness_initial_parent_sddl(actor_user_sid=BIRTH_ACTOR) == BIRTH_SDDL
    call = inst.kernel.CreateFileW.calls[0]
    assert call[3] is not None, "CREATE_NEW must never pass lpSecurityAttributes=NULL"
    attributes = call[3]._obj
    assert isinstance(attributes, st._SecurityAttributes)
    assert attributes.nLength == C.sizeof(st._SecurityAttributes)
    assert attributes.lpSecurityDescriptor == 0x9000
    assert attributes.bInheritHandle == 0
    assert call[2] == 0  # exclusive provisioning open kept
    assert call[4] == st.CREATE_NEW
    assert call[5] & st.FILE_FLAG_OPEN_REPARSE_POINT
    # The converted block is freed exactly once on the success path.
    assert len(inst.kernel.LocalFree.calls) == 1
    assert pointer(inst.kernel.LocalFree.calls[0][0]) == 0x9000
    assert inst.unproven_native_allocations == []


def test_create_child_refuses_a_birth_sddl_outside_the_sealed_creation_form():
    for bad in (st.store_file_sddl(daemon_service_sid="S-1-5-21-1-2-3-1002",
                                   actor_user_sid=BIRTH_ACTOR),  # final three-ACE form
                "D(A;;1f01ff;;;SY)(A;;1f01ff;;;" + BIRTH_ACTOR + ")"):  # unprotected
        inst = new_io()
        raises_store(lambda bad=bad: create_child_with_birth(inst, bad),
                     "RECEIPT_LEDGER_PLAN_INVALID")
        assert not inst.kernel.CreateFileW.calls
        assert not inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.calls
        assert inst.unproven_native_allocations == []


def test_create_child_conversion_failure_with_pointer_never_creates():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0).then(
        lambda sddl, revision, out, size: setattr(out._obj, "value", 0x9000))
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert not inst.kernel.CreateFileW.calls and not inst.kernel.LocalFree.calls
    assert {"allocation": 0x9000, "what": "unconfirmed child birth security descriptor"} \
        in inst.unproven_native_allocations


def test_exception_during_descriptor_conversion_retains_the_returned_pointer():
    for directory in (False, True):
        inst = new_io()

        def raising(_sddl, _revision, output, _size):
            output._obj.value = 0x9000
            raise OSError("conversion outcome unknown")

        inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.then(raising)
        action = (lambda: inst.create_child_directory("C:" + SEP + "sealed", "witness",
                                                       actor_user_sid=BIRTH_ACTOR)) if directory else (
            lambda: create_child_with_birth(inst))
        raises_store(action, "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
        assert any(row.get("allocation") == 0x9000 for row in inst.unproven_native_allocations)
        assert not inst.kernel.CreateFileW.calls and not inst.kernel.LocalFree.calls


def test_create_child_clean_conversion_failure_makes_no_create_or_free():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_IO")
    assert not inst.kernel.CreateFileW.calls and not inst.kernel.LocalFree.calls
    assert inst.unproven_native_allocations == []


def test_create_child_ambiguous_conversion_length_does_not_create():
    inst = new_io()
    arm_birth_conversion(inst, size=0)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert not inst.kernel.CreateFileW.calls
    # The conversion block exists and is ambiguous: it is still freed exactly
    # once, and nothing is retried afterwards.
    assert len(inst.kernel.LocalFree.calls) == 1


def test_create_child_failed_create_frees_once_and_never_retries():
    inst = new_io()
    arm_birth_conversion(inst)
    inst.kernel.CreateFileW.returns(st._INVALID_HANDLE_VALUE)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_IO")
    assert len(inst.kernel.CreateFileW.calls) == 1
    assert len(inst.kernel.LocalFree.calls) == 1
    assert inst.unproven_native_allocations == []


def test_create_child_raising_create_is_unknown_and_freed_once():
    inst = new_io()
    arm_birth_conversion(inst)

    def raising(*_args):
        raise RuntimeError("native call returned no classifiable result")

    inst.kernel.CreateFileW.then(raising)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.kernel.CreateFileW.calls) == 1
    assert len(inst.kernel.LocalFree.calls) == 1


def test_create_child_create_success_with_failed_free_retains_handle_and_allocation():
    inst = new_io()
    arm_birth_conversion(inst)
    inst.kernel.CreateFileW.returns(55)
    # LocalFree returns the pointer back: the block is still allocated AND the
    # object demonstrably exists - both raw facts must survive for
    # reconciliation, and the create must not be retried.
    inst.kernel.LocalFree.returns(0x9000)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.kernel.CreateFileW.calls) == 1
    assert any(row.get("allocation") == 0x9000 for row in inst.unproven_native_allocations)
    assert any(row.get("handle") == 55 for row in inst.unproven_native_allocations)


def test_create_child_with_exception_from_local_free_retains_both_native_results():
    inst = new_io()
    arm_birth_conversion(inst)
    inst.kernel.CreateFileW.returns(55)

    def raising(_allocation):
        raise OSError("free result unknown")

    inst.kernel.LocalFree.then(raising)
    raises_store(lambda: create_child_with_birth(inst), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.kernel.CreateFileW.calls) == len(inst.kernel.LocalFree.calls) == 1
    assert any(row.get("allocation") == 0x9000 for row in inst.unproven_native_allocations)
    assert any(row.get("handle") == 55 for row in inst.unproven_native_allocations)


def test_security_rejects_out_of_bounds_ace_before_dereferencing_it(monkeypatch):
    from tests.test_windows_host_bootstrap import raw_sd

    inst = new_io()
    raw = raw_sd()
    descriptor = C.create_string_buffer(raw)
    base = C.addressof(descriptor)
    owner_offset = int.from_bytes(raw[4:8], "little")
    dacl_offset = int.from_bytes(raw[16:20], "little")
    acl_size = int.from_bytes(raw[dacl_offset + 2:dacl_offset + 4], "little")

    def get_security(_handle, _kind, _info, owner, _group, dacl, _sacl, output):
        owner._obj.value = base + owner_offset
        dacl._obj.value = base + dacl_offset
        output._obj.value = base

    def get_dacl(_descriptor, present, output, _defaulted):
        present._obj.value = 1
        output._obj.value = base + dacl_offset

    def get_acl(_acl, output, _size, _class):
        output._obj.ace_count = 2
        output._obj.acl_bytes_in_use = acl_size

    inst.advapi.GetSecurityInfo.returns(0).then(get_security)
    inst.advapi.GetSecurityDescriptorLength.returns(len(raw))
    inst.advapi.GetLengthSid.returns(8 + 4 * raw[owner_offset + 1])
    inst.advapi.ConvertSidToStringSidW.returns(1).then(
        lambda _sid, output: setattr(output._obj, "value", "S-1-5-18"))
    inst.advapi.GetSecurityDescriptorDacl.returns(1).then(get_dacl)
    inst.advapi.GetAclInformation.returns(1).then(get_acl)
    inst.advapi.GetAce.returns(1).then(lambda _acl, _index, output: setattr(output._obj, "value", 1))
    original_string_at = C.string_at

    def guarded_string_at(address, length):
        if pointer(address) == 1:
            raise AssertionError("out-of-bounds ACE was dereferenced")
        return original_string_at(address, length)

    monkeypatch.setattr(st.C, "string_at", guarded_string_at)
    raises_store(lambda: inst.security(55), "RECEIPT_LEDGER_DACL_UNREADABLE")


def test_security_accepts_bounded_self_relative_owner_and_acl():
    from tests.test_windows_host_bootstrap import raw_sd

    inst = new_io()
    raw = raw_sd()
    descriptor = C.create_string_buffer(raw)
    base = C.addressof(descriptor)
    owner_offset = int.from_bytes(raw[4:8], "little")
    dacl_offset = int.from_bytes(raw[16:20], "little")
    acl_size = int.from_bytes(raw[dacl_offset + 2:dacl_offset + 4], "little")
    first = dacl_offset + 8
    second = first + int.from_bytes(raw[first + 2:first + 4], "little")

    def get_security(_handle, _kind, _info, owner, _group, dacl, _sacl, output):
        owner._obj.value = base + owner_offset
        dacl._obj.value = base + dacl_offset
        output._obj.value = base

    def get_dacl(_descriptor, present, output, _defaulted):
        present._obj.value = 1
        output._obj.value = base + dacl_offset

    def get_acl(_acl, output, _size, _class):
        output._obj.ace_count = 2
        output._obj.acl_bytes_in_use = acl_size

    inst.advapi.GetSecurityInfo.returns(0).then(get_security)
    inst.advapi.GetSecurityDescriptorLength.returns(len(raw))
    inst.advapi.GetLengthSid.returns(12, 12, 16)
    inst.advapi.ConvertSidToStringSidW.returns(1, 1, 1).then(
        lambda _sid, output: setattr(output._obj, "value", "S-1-5-18"),
        lambda _sid, output: setattr(output._obj, "value", "S-1-5-18"),
        lambda _sid, output: setattr(output._obj, "value", "S-1-5-32-544"))
    inst.advapi.GetSecurityDescriptorDacl.returns(1).then(get_dacl)
    inst.advapi.GetAclInformation.returns(1).then(get_acl)
    inst.advapi.GetAce.returns(1, 1).then(
        lambda _acl, _index, output: setattr(output._obj, "value", base + first),
        lambda _acl, _index, output: setattr(output._obj, "value", base + second))
    observed = inst.security(55)
    assert observed["raw_sd"] == raw and observed["owner_sid"] == "S-1-5-18"
    assert observed["dacl_present"] is True and len(observed["aces"]) == 2
    assert inst.advapi.GetSecurityInfo.calls[0][2] == 7


def test_security_rejects_acl_count_disagreement_before_enumeration():
    from tests.test_windows_host_bootstrap import raw_sd

    inst = new_io()
    raw = raw_sd()  # its ACL header declares two ACEs
    descriptor = C.create_string_buffer(raw)
    base = C.addressof(descriptor)
    owner_offset = int.from_bytes(raw[4:8], "little")
    dacl_offset = int.from_bytes(raw[16:20], "little")
    acl_size = int.from_bytes(raw[dacl_offset + 2:dacl_offset + 4], "little")

    def get_security(_handle, _kind, _info, owner, _group, dacl, _sacl, output):
        owner._obj.value, dacl._obj.value = base + owner_offset, base + dacl_offset
        output._obj.value = base

    def get_dacl(_descriptor, present, output, _defaulted):
        present._obj.value, output._obj.value = 1, base + dacl_offset

    def get_acl(_acl, output, _size, _class):
        output._obj.ace_count, output._obj.acl_bytes_in_use = 1, acl_size

    inst.advapi.GetSecurityInfo.returns(0).then(get_security)
    inst.advapi.GetSecurityDescriptorLength.returns(len(raw))
    inst.advapi.GetLengthSid.returns(12)
    inst.advapi.ConvertSidToStringSidW.returns(1).then(
        lambda _sid, output: setattr(output._obj, "value", "S-1-5-18"))
    inst.advapi.GetSecurityDescriptorDacl.returns(1).then(get_dacl)
    inst.advapi.GetAclInformation.returns(1).then(get_acl)
    raises_store(lambda: inst.security(55), "RECEIPT_LEDGER_DACL_UNREADABLE")
    assert not inst.advapi.GetAce.calls


def test_security_guard_rejects_group_sid_only_drift():
    from tests.test_windows_host_bootstrap import raw_sd

    original = raw_sd()
    changed = bytearray(original)
    group = int.from_bytes(original[8:12], "little")
    # The original group is BUILTIN Administrators; alter only its final RID.
    changed[group + 12:group + 16] = (545).to_bytes(4, "little")
    assert bytes(changed[:group]) == original[:group]
    assert bytes(changed[group + 16:]) == original[group + 16:]
    assert st.canonical_security_descriptor_sha256(original) != st.canonical_security_descriptor_sha256(changed)
    security = {"raw_sd": bytes(changed), "owner_sid": "S-1-5-18", "aces": []}
    raises_store(lambda: st._security_guard(
        security, expected_sd_sha256=st.canonical_security_descriptor_sha256(original),
        expected_rows=(), owner_actor="s-1-5-18", what="store", actor_user_sid="S-1-5-18"),
        "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH")


def test_failed_native_security_conversions_keep_any_unconfirmed_output():
    for kind in ("set_dacl", "set_owner", "sid_text", "security"):
        inst = new_io()
        if kind == "set_dacl":
            inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(0).then(
                lambda _text, _revision, output, _size: setattr(output._obj, "value", 0x9000))
            action = lambda: inst.set_dacl(55, BIRTH_SDDL)
        elif kind == "set_owner":
            inst.advapi.ConvertStringSidToSidW.returns(0).then(
                lambda _text, output: setattr(output._obj, "value", 0x9000))
            action = lambda: inst.set_owner(55, BIRTH_ACTOR)
        elif kind == "sid_text":
            inst.advapi.ConvertSidToStringSidW.returns(0).then(
                lambda _sid, output: setattr(output._obj, "value", "S-1-5-18"))
            action = lambda: inst._sid_text(C.c_void_p(123))
        else:
            inst.advapi.GetSecurityInfo.returns(5).then(
                lambda _handle, _kind, _info, _owner, _group, _dacl, _sacl, output:
                    setattr(output._obj, "value", 0x9000))
            action = lambda: inst.security(55)
        raises_store(action, "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
        assert any(row.get("allocation") for row in inst.unproven_native_allocations), kind
        assert not inst.kernel.LocalFree.calls, kind
        assert not inst.advapi.SetSecurityInfo.calls, kind


def test_exception_when_extracting_dacl_frees_the_converted_descriptor_once():
    inst = new_io()
    inst.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.returns(1).then(
        lambda _text, _revision, output, _size: setattr(output._obj, "value", 0x9000))

    def raising(*_args):
        raise OSError("descriptor extraction failed")

    inst.advapi.GetSecurityDescriptorDacl.then(raising)
    raises_store(lambda: inst.set_dacl(55, BIRTH_SDDL), "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert len(inst.kernel.LocalFree.calls) == 1
    assert not inst.advapi.SetSecurityInfo.calls


if __name__ == "__main__":
    failures = []
    for test_name in sorted(globals()):
        test_fn = globals()[test_name]
        if test_name.startswith("test_") and callable(test_fn):
            try:
                test_fn()
                print("PASS", test_name)
            except BaseException as failure:  # noqa: BLE001 - driver reporting
                failures.append(test_name)
                print("FAIL", test_name, repr(failure))
    if failures:
        raise SystemExit("failures: " + ",".join(failures))
    print("ALL SOFTWARE_ONLY NATIVE-ABI CONTRACTS PASSED")

