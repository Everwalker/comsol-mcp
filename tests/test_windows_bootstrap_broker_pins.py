"""SOFTWARE_ONLY pin proofs for the runtime-mutable store handoff.

Focused evidence that the operations.sqlite3 owner pin is READ access at
exactly READ|WRITE sharing (no FILE_SHARE_DELETE), so the known SQLite-style
writer joins while every acquisition a rename, deletion or replacement needs
is refused against the live pin; that the transition's own handles never
carry WRITE and exactly one compared pin carries DELETE access; that both
services' stopped state is proven before the transition acquires any DELETE
pin; and that a name substitution performed through the sharing the bridge
permits, after the share=3 pin is known-closed, is caught by object identity
before ANY destructive call: the pass ends UNKNOWN, nothing is disposed, the
bridge stays as the sole remaining owner HANDLE on the original object, and
the transition is never replayed.  The ledger creation-proof policy itself is
evidenced in test_windows_bootstrap_broker_runtime.py.  No host SDK call, no
service start, no native Windows evidence.
"""
from __future__ import annotations

import ctypes as C
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from tests.test_windows_bootstrap_broker_materialization import BROKER_SERVICE
from tests.test_windows_bootstrap_broker_runtime import (
    DELETES, daemon_open, handoffed_with_companion, provision_proven,
    run_service, stop_service)
from tests.test_windows_scm_config_materialization import HOST


@pytest.fixture(autouse=True)
def no_native(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail("SOFTWARE_ONLY: actual SDK/process/network prohibited")
    monkeypatch.setattr(C, "WinDLL", refused, raising=False)
    monkeypatch.setattr(subprocess, "Popen", refused)
    monkeypatch.setattr(subprocess, "run", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(b, "_retained", [])
    monkeypatch.setattr(b, "_retained_companions", [])
    monkeypatch.setattr(n, "host_domains", lambda: dict(HOST))


def test_transition_handles_carry_only_the_pinned_access_and_share_masks():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"final committed rows")
    backend._close(C.c_void_p(writer))
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    # The live runtime pin: READ access, READ|WRITE sharing only.
    assert (store.runtime_handle.opened.args[1], store.runtime_handle.opened.args[2]) == (0x80020000, 3)
    mark = len(backend.calls)
    assert original.restore()["state"] == "RESTORED"
    store_opens = [row for row in backend.calls[mark:]
                   if row[0] == "CreateFileW" and row[1] == paths["store"]]
    # No owner acquisition in the whole transition carries WRITE.  Exactly one
    # carries DELETE: the compared pin that performs the disposition, opened
    # only after the runtime pin's known close and sharing READ|DELETE.
    assert not [row for row in store_opens if row[2] & 0x40000000]
    delete_rows = [row for row in store_opens if row[2] & 0x10000]
    assert len(delete_rows) == 1
    assert (delete_rows[0][2], delete_rows[0][3]) == (0x80030000, 5)
    # The bridge and every identity comparison carry READ access only: the
    # bridge itself can never dispose of the object, its sharing merely admits
    # the owner's later compared DELETE pin.
    assert [row for row in store_opens if row[2] == 0x80020000 and row[3] == 7]
    assert all(row[2] in (0x80020000, 0x80030000) for row in store_opens)


def test_stop_state_is_proven_before_the_transition_opens_any_delete_pin():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    run_service(backend, BROKER_SERVICE)
    mark = len(backend.calls)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "COMPANION_SERVICE_DRIFT"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # The full comparison proves both services stopped with no process BEFORE
    # any transition acquisition: the handoff bridge stays closed, no store
    # open attempted during the refused restore carries DELETE access, nothing
    # was disposed, and the share=3 runtime pin is still the live guard.
    assert store.bridge_handle is not None and store.bridge_handle.closed
    assert store.delete_handle is None
    assert store.runtime_handle is not None and not store.runtime_handle.closed
    assert store.runtime_handle.opened.args[2] == 3
    assert not [row for row in backend.calls[mark:] if row[0] == "CreateFileW"
                and row[1] == paths["store"] and row[2] & 0x10000]
    assert not [row for row in backend.calls[mark:] if row[0] == "SetFileInformationByHandle"]


def test_bridge_window_name_substitution_is_caught_before_any_destruction():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"final committed rows")
    backend._close(C.c_void_p(writer))
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    pinned_sd = store.image.raw_sd
    runtime_value = store.runtime_handle.value
    sdk_open = backend.sdk["CreateFileW"]
    swapped = {"done": False}

    def swapping_open(path, access, share, security, creation, flags, template):
        # The model admits this because it is true of the sharing rules: once
        # the share=3 pin is known-closed, only the bridge (share
        # READ|WRITE|DELETE) pins the object, the parent pin never locks the
        # child, and a DELETE-privileged same-name open plus rename/recreate
        # becomes possible.  The owner must still catch it before destroying.
        if (path == paths["store"] and access & 0x10000
                and store.runtime_handle.closed
                and store.bridge_handle is not None and not store.bridge_handle.closed):
            del backend.tree[path]
            backend.add(path, False, b"substitute database at the old name", sd=pinned_sd)
            swapped["done"] = True
        return sdk_open(path, access, share, security, creation, flags, template)

    backend.sdk["CreateFileW"] = swapping_open
    try:
        with pytest.raises(b.BootstrapError) as caught:
            original.restore()
    finally:
        backend.sdk["CreateFileW"] = sdk_open
    assert swapped["done"]
    assert caught.value.code == "RESTORE_UNKNOWN"
    # The compared pin bound the substitute at the old name; object identity
    # against the original pin refuses before any destructive call.
    assert "runtime-mutable identity" in str(caught.value)
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    # The bridge remains the only live owner HANDLE on the original object;
    # the runtime pin closed exactly once and was never retried; the DELETE
    # pin was acquired but never used.
    assert store.bridge_handle is not None and not store.bridge_handle.closed
    assert store.runtime_handle.closed
    assert store.delete_handle is not None and not store.delete_handle.closed
    assert sum(1 for row in backend.calls
               if row[0] == "close" and row[1] == runtime_value) == 1
    # The substitute is preserved, never auto-deleted, and the UNKNOWN pass is
    # never replayed.
    assert backend.tree[paths["store"]]["data"] == b"substitute database at the old name"
    with pytest.raises(b.BootstrapError):
        original.restore()
