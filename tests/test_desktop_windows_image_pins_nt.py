"""Fake-native image pin store: the real gateway ctypes path against a Win32 model.

WindowsGuiNativeGateway.open_image_ancestor_pins, open_image_relative_to_pin,
_pin_open and close_image_pins run for real here: the fake kernel32/ntdll
objects receive the gateway's genuine ctypes structures (real
ctypes.pointer/POINTER conversions, real UnicodeString/ObjectAttributes/
IoStatusBlock memory) and enforce object identity, share access, reparse
refusal, and rename blocking the way the Windows share-access table does.
The mid-launch ancestor-swap race is exercised explicitly.  This is a
software boundary only: native Windows acceptance stays NOT_RUN.
"""
from __future__ import annotations

import ctypes
import ntpath
import sys
import types
from ctypes import wintypes

import pytest

from comsol_mcp._desktop_windows_launch import (
    IMAGE_ANCESTOR_PIN_ACCESS,
    IMAGE_ANCESTOR_PIN_OPTIONS,
    IMAGE_ANCESTOR_PIN_SHARE,
    IMAGE_LEAF_PIN_ACCESS,
    IMAGE_LEAF_PIN_OPTIONS,
    DesktopNativeCallUnknown,
    WindowsGuiNativeGateway,
)
from tests.test_desktop_windows_launch_security_abi import (
    AbiFunction,
    WINDOWS_WIDTHS,
    _write_ptr,
)

BACKSLASH = chr(92)
STATUS_SUCCESS = 0
STATUS_INVALID_HANDLE = 0xC0000008
STATUS_OBJECT_NAME_NOT_FOUND = 0xC0000034
STATUS_SHARING_VIOLATION = 0xC0000043
STATUS_INVALID_PARAMETER = 0xC000000C
STATUS_REPARSE_POINT_ENCOUNTERED = 0xC000050B
OBJ_DONT_REPARSE = 0x00001000
FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE = 1, 2, 4


class FakeImagePinNative:
    """Objects, handles, share-access, and rename semantics for the pins."""

    def __init__(self):
        self.volume = 1234
        self.objects = {}       # obj id -> {"path","dir","symlink","parent"}
        self.children = {}      # obj id -> {folded leaf: obj id}
        self.handles = {}       # handle -> {"obj","share","access"}
        self.nt_opens = []      # one record per NtCreateFile call
        self.create_file_calls = []
        self.close_log = []
        self.violations = []
        self.last_error = {"value": 0}
        self.next_obj = 0
        self.next_handle = 0x3000
        self.information_override = None   # IO_STATUS_BLOCK.Information on success
        self.error_with_output = False     # error status that still returns a handle
        self.close_fails_next = False
        self.structs = None

    def install_structs(self):
        # Mirrors of the gateway's call-local layouts, built after the
        # Windows-width patch so the byte layouts are identical.
        class UnicodeString(ctypes.Structure):
            _fields_ = [("length", wintypes.WORD), ("maximum_length", wintypes.WORD),
                        ("buffer", ctypes.POINTER(ctypes.c_wchar))]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [("length", wintypes.ULONG), ("root_directory", ctypes.c_void_p),
                        ("object_name", ctypes.POINTER(UnicodeString)),
                        ("attributes", wintypes.ULONG), ("security_descriptor", ctypes.c_void_p),
                        ("security_quality_of_service", ctypes.c_void_p)]

        class IoStatusBlock(ctypes.Structure):
            _fields_ = [("status", ctypes.c_long), ("information", ctypes.c_void_p)]

        class FileInfo(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("creation", wintypes.FILETIME),
                        ("access", wintypes.FILETIME), ("write", wintypes.FILETIME),
                        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        self.structs = (UnicodeString, ObjectAttributes, IoStatusBlock, FileInfo)

    def add_object(self, path, *, directory=True, symlink=False):
        self.next_obj += 1
        obj = self.next_obj
        self.objects[obj] = {"path": path, "dir": directory, "symlink": symlink,
                             "parent": self._parent_object(path)}
        parent = self.objects[obj]["parent"]
        if parent is not None:
            self.children.setdefault(parent, {})[self._leaf(path).casefold()] = obj
        return obj

    @staticmethod
    def _leaf(path):
        return path.rstrip(BACKSLASH).rsplit(BACKSLASH, 1)[-1]

    def _parent_object(self, path):
        parent_path = ntpath.dirname(path.rstrip(BACKSLASH))
        if not parent_path:
            return None
        found = self.by_path(parent_path)
        return None if found is None else found[0]

    def by_path(self, path):
        folded = path.rstrip(BACKSLASH).casefold()
        for obj, record in self.objects.items():
            if record["path"].rstrip(BACKSLASH).casefold() == folded:
                return obj, record
        return None

    def pre_handle(self, path, share, access=0):
        """A foreign handle already open on the object (attacker or shell)."""
        obj = self.by_path(path)[0]
        self.next_handle += 1
        self.handles[self.next_handle] = {"obj": obj, "share": share, "access": access}
        return self.next_handle

    def attempt_rename(self, path, new_leaf):
        """The DELETE-open a rename requires, checked against the share table."""
        found = self.by_path(path)
        assert found is not None
        obj = found[0]
        for entry in self.handles.values():
            if entry["obj"] == obj and not entry["share"] & FILE_SHARE_DELETE:
                return STATUS_SHARING_VIOLATION
        parent = self.objects[obj]["parent"]
        old_leaf = self._leaf(self.objects[obj]["path"])
        new_path = ntpath.join(ntpath.dirname(self.objects[obj]["path"]), new_leaf)
        if parent is not None:
            del self.children[parent][old_leaf.casefold()]
            self.children[parent][new_leaf.casefold()] = obj
        self.objects[obj]["path"] = new_path
        return STATUS_SUCCESS

    # -- kernel32 ----------------------------------------------------------------

    def _create_file_w(self, path, access, share, security, disposition, flags, template):
        self.create_file_calls.append({"path": path, "access": int(access), "share": int(share),
                                       "disposition": int(disposition), "flags": int(flags)})
        found = self.by_path(path)
        if found is None or not found[1]["dir"]:
            self.last_error["value"] = 2
            return ctypes.c_void_p(-1)
        conflict = self._share_conflict(found[0], int(access), int(share))
        if conflict:
            self.last_error["value"] = 32
            return ctypes.c_void_p(-1)
        return self._allocate(found[0], int(share), int(access))

    def _share_conflict(self, target_obj, desired_access, new_share):
        # The new open must be compatible with every existing handle's share
        # mode, and it registers the rights it requests for later checks.
        for entry in self.handles.values():
            if entry["obj"] != target_obj:
                continue
            held = entry["share"]
            if desired_access & 0x1 and not held & FILE_SHARE_READ:
                return STATUS_SHARING_VIOLATION
            if desired_access & 0x20 and not held & FILE_SHARE_READ:
                return STATUS_SHARING_VIOLATION
            if desired_access & 0x6 and not held & FILE_SHARE_WRITE:
                return STATUS_SHARING_VIOLATION
        return None

    def _get_file_information_by_handle(self, handle, pointer):
        entry = self.handles.get(int(handle))
        if entry is None:
            self.last_error["value"] = 6
            return 0
        record = self.objects[entry["obj"]]
        info = ctypes.cast(pointer, ctypes.POINTER(self.structs[3])).contents
        info.attributes = (0x10 if record["dir"] else 0x20) | (0x400 if record["symlink"] else 0)
        info.volume = self.volume
        info.index_high = 0
        info.index_low = entry["obj"]
        info.size_high, info.size_low = 0, 0
        info.links = 1
        return 1

    def _close_handle(self, handle):
        handle = int(handle)
        self.close_log.append(handle)
        if self.close_fails_next:
            self.close_fails_next = False
            return 0
        if handle not in self.handles:
            self.violations.append("close_of_unknown_or_closed_handle:%d" % handle)
            return 0
        del self.handles[handle]
        return 1

    # -- ntdll -------------------------------------------------------------------

    def _nt_create_file(self, out, desired_access, attributes_ptr, io_ptr, allocation_size,
                        allocation_security, share, disposition, options, ea, sha):
        unicode_string, object_attributes, io_block, _ = self.structs
        attributes = ctypes.cast(attributes_ptr, ctypes.POINTER(object_attributes)).contents
        name_ref = attributes.object_name.contents
        name_address = ctypes.cast(name_ref.buffer, ctypes.c_void_p).value
        name = ctypes.wstring_at(name_address, name_ref.length // 2)
        root = int(attributes.root_directory or 0)
        self.nt_opens.append({"name": name, "root": root, "access": int(desired_access),
                              "share": int(share), "disposition": int(disposition),
                              "options": int(options), "object_flags": int(attributes.attributes),
                              "declared_length": int(attributes.length)})
        if int(attributes.length) != ctypes.sizeof(object_attributes):
            self.violations.append("object_attributes_length")
        if int(attributes.attributes) & (0x2 | 0x8):  # OBJ_INHERIT / OBJ_OPENIF
            self.violations.append("unexpected_object_attributes")
        if root:
            entry = self.handles.get(root)
            if entry is None:
                self._set_io(io_ptr, io_block, STATUS_INVALID_HANDLE, 0)
                return STATUS_INVALID_HANDLE
            parent_obj = entry["obj"]
            target = self.children.get(parent_obj, {}).get(name.casefold())
        else:
            self.violations.append("pin_open_without_root_directory")
            self._set_io(io_ptr, io_block, STATUS_OBJECT_NAME_NOT_FOUND, 0)
            return STATUS_OBJECT_NAME_NOT_FOUND
        if target is None:
            self._set_io(io_ptr, io_block, STATUS_OBJECT_NAME_NOT_FOUND, 0)
            return STATUS_OBJECT_NAME_NOT_FOUND
        record = self.objects[target]
        if record["symlink"] and int(attributes.attributes) & OBJ_DONT_REPARSE:
            self._set_io(io_ptr, io_block, STATUS_REPARSE_POINT_ENCOUNTERED, 0)
            return STATUS_REPARSE_POINT_ENCOUNTERED
        conflict = self._share_conflict(target, int(desired_access), int(share))
        if conflict:
            self._set_io(io_ptr, io_block, conflict, 0)
            return conflict
        if self.error_with_output:
            self.error_with_output = False
            handle = self._allocate(target, int(share), int(desired_access))
            _write_ptr(out, ctypes.c_void_p, handle)
            self._set_io(io_ptr, io_block, STATUS_INVALID_PARAMETER, 0)
            return STATUS_INVALID_PARAMETER
        handle = self._allocate(target, int(share), int(desired_access))
        _write_ptr(out, ctypes.c_void_p, handle)
        information = 1 if self.information_override is None else self.information_override
        self._set_io(io_ptr, io_block, STATUS_SUCCESS, information)
        return STATUS_SUCCESS

    def _set_io(self, io_ptr, io_block, status, information):
        block = ctypes.cast(io_ptr, ctypes.POINTER(io_block)).contents
        block.status = ctypes.c_long(status).value
        block.information = ctypes.c_void_p(information).value

    def _allocate(self, obj, share, access):
        self.next_handle += 1
        self.handles[self.next_handle] = {"obj": obj, "share": share, "access": access}
        return self.next_handle

    def library(self, names):
        handlers = {"CreateFileW": self._create_file_w,
                    "GetFileInformationByHandle": self._get_file_information_by_handle,
                    "CloseHandle": self._close_handle,
                    # NTSTATUS is a signed 32-bit LONG on Windows. Python fake
                    # callables do not apply ctypes restype conversion for us.
                    "NtCreateFile": lambda *args: ctypes.c_int32(self._nt_create_file(*args)).value}
        return type("FakeNativeLibrary", (),
                    {name: AbiFunction(handlers[name]) for name in names})()


@pytest.fixture
def pins_nt(monkeypatch):
    fake = FakeImagePinNative()
    fake.libraries = {"kernel32": fake.library(("CreateFileW", "GetFileInformationByHandle",
                                                "CloseHandle")),
                      "ntdll": fake.library(("NtCreateFile",))}
    monkeypatch.setattr(ctypes, "WinDLL",
                        lambda name, **_kwargs: fake.libraries[name], raising=False)
    monkeypatch.setattr(ctypes, "set_last_error",
                        lambda value: fake.last_error.__setitem__("value", int(value)),
                        raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: fake.last_error["value"], raising=False)
    for name, width in WINDOWS_WIDTHS.items():
        monkeypatch.setattr(wintypes, name, width)
    fake.install_structs()

    def close_through_win32api(handle):
        # The real gateway close path is win32api.CloseHandle; the stub
        # reproduces pywin32 raising on a FALSE CloseHandle return.
        if not fake._close_handle(int(handle)):
            raise OSError(6, "CloseHandle rejected the handle")

    monkeypatch.setitem(sys.modules, "win32api",
                        types.SimpleNamespace(CloseHandle=close_through_win32api))
    fake.add_object("C:" + BACKSLASH)
    fake.add_object("C:" + BACKSLASH + "Program Files")
    fake.add_object("C:" + BACKSLASH + "Program Files" + BACKSLASH + "COMSOL")
    fake.add_object("C:" + BACKSLASH + "Program Files" + BACKSLASH + "COMSOL" + BACKSLASH
                    + "comsol.exe", directory=False)
    return fake


IMAGE = "C:" + BACKSLASH + "Program Files" + BACKSLASH + "COMSOL" + BACKSLASH + "comsol.exe"
COMSOL_DIR = "C:" + BACKSLASH + "Program Files" + BACKSLASH + "COMSOL"
PROGRAM_FILES = "C:" + BACKSLASH + "Program Files"


def test_ancestor_pins_are_relative_no_reparse_traverse_only_and_delete_denying(pins_nt):
    handles, identities = WindowsGuiNativeGateway().open_image_ancestor_pins(IMAGE)
    assert len(handles) == 3  # drive root + both intermediate directories
    assert [pins_nt.objects[pins_nt.handles[h]["obj"]]["path"] for h in handles] == [
        "C:\\", PROGRAM_FILES, COMSOL_DIR]
    (root_call,) = pins_nt.create_file_calls
    assert root_call == {"path": "C:\\", "access": IMAGE_ANCESTOR_PIN_ACCESS,
                         "share": IMAGE_ANCESTOR_PIN_SHARE, "disposition": 3, "flags": 0x02000000}
    assert all(op["object_flags"] & 0x1000 for op in pins_nt.nt_opens)  # OBJ_DONT_REPARSE
    assert pins_nt.violations == []
    # Every filesystem component is opened relative to the retained parent.
    parent_of = {op["name"]: op["root"] for op in pins_nt.nt_opens}
    assert parent_of["Program Files"] == handles[0]
    assert parent_of["COMSOL"] == handles[1]
    for op in pins_nt.nt_opens:
        assert op["access"] & 0x20                      # share-checked FILE_TRAVERSE
        assert op["access"] & 0x40000000 == 0           # GENERIC_READ never requested
        assert op["share"] == IMAGE_ANCESTOR_PIN_SHARE  # no FILE_SHARE_DELETE
        assert op["disposition"] == 1 and op["options"] == IMAGE_ANCESTOR_PIN_OPTIONS
    for identity in identities:
        assert identity["volume_serial"] == pins_nt.volume
        assert identity["attributes"] & 0x10 and not identity["reparse_point"]
    WindowsGuiNativeGateway().close_image_pins(handles)
    assert len(pins_nt.close_log) == 3 and pins_nt.violations == []


def test_pinned_ancestors_cannot_be_renamed_while_the_pins_are_held(pins_nt):
    gateway = WindowsGuiNativeGateway()
    handles, _identities = gateway.open_image_ancestor_pins(IMAGE)
    leaf = gateway.open_image_relative_to_pin(handles[-1], "comsol.exe")
    # The concrete TOCTOU: rename the deepest ancestor (or any ancestor) to
    # swap the launch path for CreateProcess and swap it back.  The share
    # table refuses the required DELETE open while each pin lives.
    assert pins_nt.attempt_rename(COMSOL_DIR, "COMSOL_evil") == STATUS_SHARING_VIOLATION
    assert pins_nt.attempt_rename(PROGRAM_FILES, "evil") == STATUS_SHARING_VIOLATION
    # The identity probe through the same pin still names the pinned object.
    probe = gateway.open_image_relative_to_pin(handles[-1], "comsol.exe")
    pinned = WindowsGuiNativeGateway().file_identity(leaf)
    assert WindowsGuiNativeGateway().file_identity(probe) == pinned
    gateway.close_image_pins(handles)
    gateway.close_file_handle(leaf)
    gateway.close_file_handle(probe)
    # With every handle closed, the same rename succeeds (the block is the
    # pins, not a permanent lock).
    assert pins_nt.attempt_rename(COMSOL_DIR, "COMSOL_evil") == STATUS_SUCCESS
    assert pins_nt.violations == []


def test_leaf_open_is_relative_non_directory_and_read_share_only(pins_nt):
    gateway = WindowsGuiNativeGateway()
    handles, _ = gateway.open_image_ancestor_pins(IMAGE)
    leaf = gateway.open_image_relative_to_pin(handles[-1], "comsol.exe")
    open_call = pins_nt.nt_opens[-1]
    assert open_call["name"] == "comsol.exe" and open_call["root"] == handles[-1]
    assert open_call["access"] == IMAGE_LEAF_PIN_ACCESS
    assert open_call["share"] == FILE_SHARE_READ          # no write, no delete sharing
    assert open_call["options"] == IMAGE_LEAF_PIN_OPTIONS  # FILE_NON_DIRECTORY_FILE
    # The leaf pin also blocks a delete-recreate of the image itself.
    assert pins_nt.attempt_rename(IMAGE, "evil.exe") == STATUS_SHARING_VIOLATION


def test_junction_ancestor_refuses_and_unwinds_prior_pins_exactly_once(pins_nt):
    fake_obj = pins_nt.by_path(COMSOL_DIR)[0]
    pins_nt.objects[fake_obj]["symlink"] = True
    gateway = WindowsGuiNativeGateway()
    with pytest.raises(OSError, match="0xC000050B"):
        gateway.open_image_ancestor_pins(IMAGE)
    assert len(pins_nt.close_log) == 2  # root and Program Files pins, exactly once each
    assert len(set(pins_nt.close_log)) == 2
    assert pins_nt.handles == {}
    assert pins_nt.violations == []


def test_reparse_leaf_is_refused_not_followed(pins_nt):
    gateway = WindowsGuiNativeGateway()
    handles, _ = gateway.open_image_ancestor_pins(IMAGE)
    file_obj = pins_nt.by_path(IMAGE)[0]
    pins_nt.objects[file_obj]["symlink"] = True
    with pytest.raises(OSError, match="0xC000050B"):
        gateway.open_image_relative_to_pin(handles[-1], "comsol.exe")
    assert all(op["object_flags"] & 0x1000 for op in pins_nt.nt_opens)


def test_existing_delete_denying_conflict_refuses_the_pin_open_fail_closed(pins_nt):
    # A foreign handle that does not share READ blocks our traverse open; the
    # earlier pins are unwound exactly once and the launch decision is made
    # from a refusal, never a partial chain.
    pins_nt.pre_handle(COMSOL_DIR, share=FILE_SHARE_WRITE | FILE_SHARE_DELETE)
    gateway = WindowsGuiNativeGateway()
    with pytest.raises(OSError, match="0xC0000043"):
        gateway.open_image_ancestor_pins(IMAGE)
    assert len(pins_nt.close_log) == 2
    assert pins_nt.violations == []


def test_error_status_with_output_handle_is_unknown_and_retained(pins_nt):
    pins_nt.error_with_output = True
    gateway = WindowsGuiNativeGateway()
    with pytest.raises(DesktopNativeCallUnknown) as raised:
        gateway.open_image_ancestor_pins(IMAGE)
    retained = [value for _label, value in raised.value.allocations]
    assert len(retained) == 1  # the ambiguous completion handle
    assert pins_nt.close_log and len(set(pins_nt.close_log)) == len(pins_nt.close_log)
    # The ambiguous handle is deliberately never closed.
    assert retained[0] in pins_nt.handles


def test_non_file_opened_completion_closes_once_through_bound_prototypes(pins_nt):
    pins_nt.information_override = 0
    gateway = WindowsGuiNativeGateway()
    with pytest.raises(OSError, match="FILE_OPENED"):
        gateway.open_image_ancestor_pins(IMAGE)
    close_fn = pins_nt.libraries["kernel32"].CloseHandle
    assert close_fn.argtypes == [wintypes.HANDLE]   # no Win64 HANDLE truncation
    assert close_fn.restype is wintypes.BOOL
    assert pins_nt.close_log  # the unverified handle and prior pins all closed
    assert len(set(pins_nt.close_log)) == len(pins_nt.close_log)


def test_failed_close_of_non_file_opened_completion_retains_the_handle(pins_nt):
    pins_nt.information_override = 0
    pins_nt.close_fails_next = True
    gateway = WindowsGuiNativeGateway()
    with pytest.raises(DesktopNativeCallUnknown) as raised:
        gateway.open_image_ancestor_pins(IMAGE)
    retained = [value for _label, value in raised.value.allocations]
    assert retained and retained[0] in pins_nt.handles
    assert pins_nt.violations == []


def test_close_image_pins_stops_at_the_first_unconfirmed_close(pins_nt):
    gateway = WindowsGuiNativeGateway()
    handles, _ = gateway.open_image_ancestor_pins(IMAGE)
    pins_nt.close_fails_next = True
    with pytest.raises(Exception):
        gateway.close_image_pins(handles)
    assert handles, "remaining original handles stay with the caller"
    assert len(pins_nt.close_log) == 1 and pins_nt.violations == []
