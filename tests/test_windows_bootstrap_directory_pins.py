"""SOFTWARE_ONLY proof that the production handoff pins runtime directories.

These units follow the route the installer really takes: apply, then
handoff_runtime(), which gives every owned object a runtime pin.  The point
under test is the DIRECTORY class of that route: the runtime-mutable ledger
directory and every owned ancestor above it must be pinned with share-counted
directory access and no FILE_SHARE_DELETE, so an open that wants DELETE on the
pinned directory -- a rename, a deletion, a replacement -- cannot even start
while the pin lives, while the approved work inside it (CREATE_NEW ledger
children, the broker journal's SQLite-style READ|WRITE opens) still proceeds.
A static directory keeps the older READ|DELETE pin, and the two classes must
not collapse into each other.

Restoring the same protected directory has to leave a compared DELETE-successor
owner HANDLE behind: an object with no owner handle across the window is a
PIN_GAP refusal, never a silent pass.  All of this is a software model of the
MS-FSA share rules; the native Windows behavior is NOT_RUN.
"""
from __future__ import annotations

import ntpath
import sys

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from tests.test_windows_host_bootstrap import fixture_bootstrap, sharing_conflict
from tests.test_windows_bootstrap_ledger_provision import (
    CLAIM, DELETES, MARKER, STATE_RELATIVE, LedgerIdentity, Shim, case, installed,
    open_journal)

LIST_DIRECTORY, FILE_TRAVERSE, DELETE = 0x1, 0x20, 0x10000
# A handle that holds only metadata bits (FILE_READ_ATTRIBUTES 0x80, READ_CONTROL
# 0x20000) is exempt from the data/delete share checks, so it cannot deny a rename.
# The pin must carry at least one share-counted access bit: for a directory that is
# FILE_LIST_DIRECTORY, whose share-class partner is FILE_SHARE_READ.
SHARE_COUNTED_DIRECTORY_ACCESS = LIST_DIRECTORY | FILE_TRAVERSE
ADD_FILE, ADD_SUBDIRECTORY = 0x2, 0x4
SHARE_READ, SHARE_WRITE, SHARE_DELETE = 1, 2, 4
STATIC_RUNTIME_SHARE = 5


def opened(node):
    args = node.runtime_handle.opened.args
    return int(args[1]), int(args[2])


def test_prepare_retains_share_counted_ancestor_pins_without_delete_share():
    original, _backend, _doc = fixture_bootstrap()
    assert original.anchors
    for path, (handle, image) in original.anchors.items():
        assert image.directory, path
        args = handle.opened.args
        access, share = int(args[1]), int(args[2])
        assert access & LIST_DIRECTORY, path
        assert not access & DELETE, path
        assert share == SHARE_READ | SHARE_WRITE, path
        assert sharing_conflict(DELETE, 7, access, share), path


def test_the_handoff_route_pins_runtime_directories_with_no_delete_share(monkeypatch, tmp_path):
    def body(root):
        original, _plan, _backend, _raw, _state = installed(monkeypatch, root)
        protected = [node for node in original.nodes.values()
                     if node.image.directory and original._runtime_namespace_protected(node)]
        assert STATE_RELATIVE in {node.relative for node in protected}
        assert "service-state" in {node.relative for node in protected}
        for node in protected:
            access, share = opened(node)
            assert access & SHARE_COUNTED_DIRECTORY_ACCESS, (
                "an attributes-only directory handle is exempt from the data/delete share"
                " checks and cannot deny a rename; the pin must hold share-counted"
                " FILE_LIST_DIRECTORY or FILE_TRAVERSE access")
            assert access & LIST_DIRECTORY, (
                "the production namespace pin reads the directory it pins, which is the"
                " share-counted access that makes the share contract bite")
            assert not access & DELETE, "the pin itself never holds DELETE access"
            assert not access & 0x50000000, "a namespace pin acquires no write authority"
            assert share == SHARE_READ | SHARE_WRITE, (
                "the namespace pin shares exactly READ|WRITE: WRITE sharing is what admits"
                " the approved child creates and the SQLite-style opens inside it")
            assert not share & SHARE_DELETE, (
                "FILE_SHARE_DELETE is the hole this class exists to close: it lets any"
                " DELETE-privileged open move the pinned object out from under the pin")
        static = [node for node in original.nodes.values()
                  if node.image.directory and not original._runtime_namespace_protected(node)]
        assert static and all(opened(node)[1] == STATIC_RUNTIME_SHARE for node in static), (
            "a directory outside the runtime namespace must keep the READ|DELETE static pin")
    case(monkeypatch, tmp_path, body)


def test_the_live_namespace_pin_denies_rename_delete_and_replace(monkeypatch, tmp_path):
    def body(root):
        original, _plan, _backend, _raw, _state = installed(monkeypatch, root)
        for relative in (STATE_RELATIVE, "service-state"):
            access, share = opened(original.nodes[relative])
            for wants, why in ((DELETE, "deletion"),
                               (DELETE | 0x200000, "rename (DELETE + WRITE_DAC)"),
                               (DELETE | 0x100, "replace via synchronous delete")):
                assert sharing_conflict(wants, 7, access, share), (
                    "an open that wants " + why + " must be refused against the live pin")
            assert not sharing_conflict(LIST_DIRECTORY | FILE_TRAVERSE, 7, access, share), (
                "the pin still permits read-only traversal: protection here is a share"
                " contract, not a denial of ordinary inspection")
            assert not sharing_conflict(ADD_FILE | ADD_SUBDIRECTORY | LIST_DIRECTORY,
                                        SHARE_READ | SHARE_WRITE, access, share), (
                "the access the approved child creations need must coexist with the pin")
    case(monkeypatch, tmp_path, body)


def test_the_protected_directory_still_admits_the_approved_ledger_work(monkeypatch, tmp_path):
    def body(root):
        original, _plan, backend, _raw, state_model = installed(monkeypatch, root)
        original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
        journal = open_journal(original, backend)
        journal.close()
        for name in (CLAIM, MARKER):
            assert ntpath.join(state_model, name) in backend.tree, (
                "the namespace pin must not block the approved CREATE_NEW children")
        pin = original.nodes[STATE_RELATIVE].runtime_handle
        assert not pin.closed, "the namespace pin stays live through the approved work"
    case(monkeypatch, tmp_path, body)


def test_restore_transitions_the_protected_directory_with_no_gap(monkeypatch, tmp_path):
    def body(root):
        original, _plan, backend, _raw, _state = installed(monkeypatch, root)
        node = original.nodes[STATE_RELATIVE]
        pin_opened_at = len(backend.calls)
        assert original.restore()["state"] == "RESTORED"
        delete_open = [row for row in backend.calls[pin_opened_at:]
                       if row[0] == "CreateFileW" and row[1] == node.path
                       and int(row[2]) & DELETE]
        assert len(delete_open) == 1, (
            "the protected directory needs exactly one compared DELETE successor")
        assert int(delete_open[0][2]) & 0x50000000 == 0, "the successor gains no write authority"
        assert int(delete_open[0][3]) == 7 or int(delete_open[0][3]) == 5
        removed = [row for row in DELETES(backend) if row[1] == node.path]
        assert removed, "the directory is disposed only through the compared pin"
    case(monkeypatch, tmp_path, body)


def test_a_protected_directory_left_without_any_owner_handle_is_a_pin_gap(monkeypatch, tmp_path):
    def body(root):
        original, _plan, backend, _raw, _state = installed(monkeypatch, root)
        node = original.nodes[STATE_RELATIVE]
        node.runtime_handle.close()
        node.bridge_handle.close()
        with pytest.raises(b.BootstrapError) as caught:
            original.restore()
        assert caught.value.code in {"PIN_GAP", "RESTORE_COMPARE_UNKNOWN"}
        assert not DELETES(backend), "a gap must refuse before anything is disposed"
        assert original.state == "UNKNOWN"
    case(monkeypatch, tmp_path, body)


if __name__ == "__main__":
    # Direct offline runner: no pytest CLI, no shared --basetemp, no native SDK.
    import inspect
    import os
    import tempfile

    names = [name for name in sorted(globals()) if name.startswith("test_")]
    failed = []
    for name in names:
        function = globals()[name]
        shim = Shim()
        with tempfile.TemporaryDirectory() as workspace:
            try:
                function(shim, workspace)
                print("PASS", name, flush=True)
            except BaseException as exc:
                failed.append(name)
                print("FAIL", name, repr(exc), flush=True)
                import traceback
                traceback.print_exc(file=sys.stdout)
            finally:
                shim.undo()
    print("DIRECTORY_PIN_CHECKS", len(names), "FAILED", len(failed), "NATIVE=NOT_RUN", flush=True)
    raise SystemExit(1 if failed else 0)
