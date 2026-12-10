"""Offline Win64 ABI regression for the original owner's fence Toolhelp pass.

_windows_host_bootstrap._Windows.process_snapshot() is what the original
Bootstrap owner runs at fence bind and at the child-quiescence gate that must
pass before the companion (broker) can be stopped and restored.  The struct it
hands to Process32FirstW/Process32NextW must match the documented
PROCESSENTRY32W exactly, and the documented dwSize input must equal
sizeof(PROCESSENTRY32W).  The previously declared phantom trailing WCHAR[256]
"process_name" member (real PROCESSENTRY32W ENDS at szExeFile[MAX_PATH]) made
the owner pass an oversized dwSize and violated that documented contract.
Whether a particular Windows build rejects an oversized dwSize, and with
which error, is native behavior this offline suite has NOT_RUN and does not
claim; the fake kernel below only models the documented requirement so the
software-side ABI precondition stays pinned.

The expected layout below is derived from the documented field types
(https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w)
under MSVC x64 alignment rules and then compared field-by-field against the
shipped struct, never from the shipped struct's own sizeof.
"""
from __future__ import annotations

import ctypes as C

import pytest

from comsol_mcp import _windows_host_bootstrap as b

ERROR_BAD_LENGTH = 122
ERROR_NO_MORE_FILES = 18
DOCUMENTED_SIZE = 568  # Win64 sizeof(PROCESSENTRY32W)
DOCUMENTED_ALIGNMENT = 8

# (field, byte size, natural alignment) exactly as documented for Win64:
# DWORD x3, ULONG_PTR, DWORD x4, LONG, WCHAR szExeFile[MAX_PATH].
DOC_FIELDS = (
    ("size", 4, 4),                    # DWORD dwSize
    ("usage", 4, 4),                   # DWORD cntUsage
    ("pid", 4, 4),                     # DWORD th32ProcessID
    ("default_heap", 8, 8),            # ULONG_PTR th32DefaultHeapID
    ("module_count", 4, 4),            # DWORD th32ModuleID
    ("thread_count", 4, 4),            # DWORD cntThreads
    ("parent_pid", 4, 4),              # DWORD th32ParentProcessID
    ("priority_class_base", 4, 4),     # LONG pcPriClassBase
    ("flags", 4, 4),                   # DWORD dwFlags
    ("exe_file", 520, 2),              # WCHAR szExeFile[260] -- last member
)


def _msvc_x64_layout(fields):
    offset = 0
    rows = []
    for name, size, alignment in fields:
        offset = -(-offset // alignment) * alignment
        rows.append((name, offset, size))
        offset += size
    alignment = max(item[2] for item in fields)
    return rows, alignment, -(-offset // alignment) * alignment


def test_documented_layout_is_pinned_independently():
    # The model must reproduce the literal documented values before it is
    # allowed to check anything about the shipped struct.
    rows, alignment, total = _msvc_x64_layout(DOC_FIELDS)
    assert rows == [("size", 0, 4), ("usage", 4, 4), ("pid", 8, 4),
                    ("default_heap", 16, 8), ("module_count", 24, 4), ("thread_count", 28, 4),
                    ("parent_pid", 32, 4), ("priority_class_base", 36, 4), ("flags", 40, 4),
                    ("exe_file", 44, 520)]
    assert (alignment, total) == (DOCUMENTED_ALIGNMENT, DOCUMENTED_SIZE)


def test_shipped_struct_matches_documented_win64_layout_field_by_field():
    # Both target runtimes are 64-bit; the host models Win64 pointers.
    assert C.sizeof(C.c_size_t) == 8
    rows, alignment, total = _msvc_x64_layout(DOC_FIELDS)
    shipped = [name for name, _ in b._ProcessEntry32W._fields_]
    assert shipped == [name for name, _, _ in rows]  # closed set and order; nothing after exe_file
    for name, offset, size in rows:
        field = getattr(b._ProcessEntry32W, name)
        assert field.offset == offset, name
        assert field.size == size, name
    assert C.alignment(b._ProcessEntry32W) == alignment
    assert C.sizeof(b._ProcessEntry32W) == total


def test_process_snapshot_satisfies_the_documented_dwSize_contract_through_fake_kernel():
    rows_in = ((4001, 3900), (4002, 4001))
    fake = _ToolhelpFake(rows_in)
    backend = b._Windows._test(sdk=fake.sdk, get_last_error=lambda: fake.error,
                               seal=b._TEST_SEAL)
    assert backend.process_snapshot() == rows_in
    # Every Process32FirstW/NextW call the owner issued carried exactly the
    # documented PROCESSENTRY32W size (First, one Next per remaining row, and
    # the NO_MORE_FILES terminator).
    assert fake.observed_sizes == [DOCUMENTED_SIZE] * (len(rows_in) + 1)
    assert all(size == C.sizeof(b._ProcessEntry32W) for size in fake.observed_sizes)


def test_legacy_phantom_trailing_member_is_rejected_by_the_same_contract():
    # Win64-faithful model of the removed shape: the documented fields plus a
    # phantom WCHAR[256] (512 bytes) after szExeFile.  The old code passed that
    # struct's own size as dwSize (44 + 520 + 512 = 1076, rounded to 1080).
    class _LegacyBuggyEntry(C.Structure):
        _fields_ = [("size", C.c_uint32), ("usage", C.c_uint32), ("pid", C.c_uint32),
                    ("default_heap", C.c_uint64), ("module_count", C.c_uint32),
                    ("thread_count", C.c_uint32), ("parent_pid", C.c_uint32),
                    ("priority_class_base", C.c_int32), ("flags", C.c_uint32),
                    ("exe_file", C.c_uint16 * 260), ("process_name", C.c_uint16 * 256)]
    assert C.sizeof(_LegacyBuggyEntry) == 1080

    fake = _ToolhelpFake(((1, 0),))
    backend = b._Windows._test(sdk=fake.sdk, get_last_error=lambda: fake.error,
                               seal=b._TEST_SEAL)
    snapshot = backend.owner.acquire("CreateToolhelp32Snapshot", (0x00000002, 0), "CloseHandle")
    try:
        entry = _LegacyBuggyEntry()
        entry.size = C.sizeof(_LegacyBuggyEntry)
        with pytest.raises(b.KnownSdkFailure) as caught:
            backend.owner.call("Process32FirstW", (snapshot.arg(), C.byref(entry)),
                               "BOOL", outputs=(entry,))
        assert caught.value.function == "Process32FirstW"
        assert caught.value.winerror == ERROR_BAD_LENGTH
    finally:
        snapshot.close()
    assert fake.observed_sizes == [1080]


class _ToolhelpFake:
    """Fake Toolhelp kernel enforcing the documented dwSize validation."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.error = 0
        self.observed_sizes = []
        self.index = -1
        self._next_handle = 1001
        self.sdk = {"CreateToolhelp32Snapshot": self.snapshot,
                    "Process32FirstW": self.first, "Process32NextW": self.nex_,
                    "CloseHandle": self.close}

    def snapshot(self, flags, pid):
        assert flags == 0x00000002 and pid == 0  # TH32CS_SNAPPROCESS, whole table
        self.error = 0
        handle = self._next_handle
        self._next_handle += 1
        return handle

    def _row(self, entry_ptr):
        entry = C.cast(entry_ptr, C.POINTER(b._ProcessEntry32W))[0]
        self.observed_sizes.append(int(entry.size))
        if entry.size != DOCUMENTED_SIZE:
            # Fake-kernel contract modeling the documented dwSize rule: an
            # oversized dwSize is refused here with ERROR_BAD_LENGTH.  This is
            # the test's model, not a claim about the target's native
            # rejection behavior, which remains NOT_RUN.
            self.error = ERROR_BAD_LENGTH
            return 0
        self.index += 1
        if self.index >= len(self.rows):
            self.error = ERROR_NO_MORE_FILES
            return 0
        entry.pid, entry.parent_pid = self.rows[self.index]
        self.error = 0
        return 1

    def first(self, snapshot_arg, entry_ptr):
        assert self._handle_value(snapshot_arg) >= 1001
        self.index = -1
        return self._row(entry_ptr)

    def nex_(self, snapshot_arg, entry_ptr):
        return self._row(entry_ptr)

    def close(self, handle):
        self.error = 0
        return 1

    @staticmethod
    def _handle_value(handle):
        # The owner passes _Handle.arg(), which carries the value as c_void_p.
        return int(getattr(handle, "value", handle) or 0)
