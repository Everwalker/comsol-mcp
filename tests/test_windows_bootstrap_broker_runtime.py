"""SOFTWARE_ONLY runtime-mutable store/ledger lifecycle inside the original Bootstrap.

These units drive one original owner through install -> handoff -> companion install ->
audited original-owner ledger provisioning -> simulated live runtime (daemon WAL writes
plus broker ledger writes) -> known safe stop -> restore, and the refusal paths around
it.  The runtime pin on the mutable store shares only READ|WRITE (no FILE_SHARE_DELETE),
so against the live pin the model refuses every open that a rename, deletion or
replacement would need while the known SQLite-style writer (READ|WRITE sharing) is
admitted.  Restore transitions that object to a DELETE pin only through an ordered
original-owner bridge sequence that never leaves the object without an owner HANDLE.
A ledger child is deletable only when this owner created it through the audited
provision_runtime_child path and the same object identity survives observation and
deletion; a foreign same-name same-ACL child is preserved and restore refuses.  Store
substitution or DACL drift, SQLite sidecars surviving an unclean stop, a still-open
runtime writer, service/SID drift, an ambiguous SDK effect, and restore one-shotness all
stay fail-closed.  The owner never grants itself write access, never adopts foreign
objects, and never deletes by name or self-reported ACL.  No host SDK call, no service
start, no native evidence.
"""
from __future__ import annotations

import ctypes as C
import ntpath
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp._windows_t037_privileged_broker import BrokerEffectClaimJournal
from tests.test_windows_bootstrap_broker_materialization import (
    BROKER_SERVICE, BROKER_SID, materialized, plan_for_companion)
from tests.test_windows_host_bootstrap import SERVICE_SID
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


CHILD_SD = m._pack_principal_sd(((b.SY, m.BROKER_LEDGER_MASK, 0),
                                 (BROKER_SID, m.BROKER_LEDGER_MASK, 0)))
WAL = "operations.sqlite3-wal"
SHM = "operations.sqlite3-shm"
DELETES = lambda backend: [row for row in backend.calls if row[0] == "SetFileInformationByHandle"]
INVALID = C.c_void_p(-1).value


def runtime_paths(original):
    store = original.intent.destination(m.BROKER_STORE_RELATIVE)
    state_dir = original._configuration.broker["state_path"]
    return {"store": store, "state_dir": state_dir,
            "wal": ntpath.join(ntpath.dirname(store), WAL),
            "shm": ntpath.join(ntpath.dirname(store), SHM),
            "claim": ntpath.join(state_dir, BrokerEffectClaimJournal.CLAIM_FILE),
            "marker": ntpath.join(state_dir, BrokerEffectClaimJournal.PROVISION_FILE)}


def run_service(backend, name):
    row = backend.services[name]
    row["state"], row["pid"] = 2, 4321
    row["status"] = (row["status"][0], 2) + row["status"][2:7] + (4321, row["status"][8])


def stop_service(backend, name):
    row = backend.services[name]
    row["state"], row["pid"] = 1, 0
    row["status"] = (row["status"][0], 1) + row["status"][2:7] + (0, row["status"][8])


def daemon_open(backend, paths):
    """The known ControlDaemon writer opening the pinned store, as SQLite would."""
    writer = backend._open_node(paths["store"], 0xC0000000, 3, 0, 3, 0x80, None)
    assert writer != INVALID and backend.error == 0
    return writer


def provision_ledger(backend, paths, *, claim_sd=CHILD_SD, marker_sd=CHILD_SD):
    """A FOREIGN ledger pair: same predicted names and ACLs, foreign creation."""
    backend.add(paths["claim"], False, b"claim-table-bytes", sd=claim_sd)
    backend.add(paths["marker"], False, b'{"schema":"provision/1"}\n', sd=marker_sd)


def provision_proven(original, paths):
    """The owner's own audited CREATE_NEW of each approved ledger child."""
    state_relative = original._configuration.broker["state_relative"]
    for name in (BrokerEffectClaimJournal.CLAIM_FILE, BrokerEffectClaimJournal.PROVISION_FILE):
        receipt = original.provision_runtime_child(state_relative, name)
        assert receipt["identity_proven"] is True
    return state_relative


def hostile_opens(backend, paths, *, expect_blocked=True):
    """Every modelled rename/delete/replace acquisition against the live store pin.

    The share model rejects them only while the runtime pin grants no
    FILE_SHARE_DELETE: a DELETE-access open (what rename, deletion and a
    swap-back all require) plus a same-name CREATE_NEW recreation attempt.
    """
    delete_style = backend._open_node(paths["store"], 0x10080, 7, None, 3, 0x80, None)
    delete_blocked = (delete_style == INVALID and backend.error == 32)
    recreate = backend._create_or_open(paths["store"], 0xC0000000, 1, None, 1, 0x80, None)
    recreate_blocked = (recreate == INVALID and backend.error == 183)
    return (delete_blocked and recreate_blocked) if expect_blocked else (
        not delete_blocked and not recreate_blocked)


def handoffed_with_companion():
    original, backend, _result = materialized()
    original.handoff_runtime()
    raw, _doc = plan_for_companion(original)
    original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    return original, backend, runtime_paths(original)


def test_owner_runtime_pin_on_the_store_shares_write_but_never_deletes_or_substitutes():
    original, backend, _result = materialized()
    original.handoff_runtime()
    paths = runtime_paths(original)
    store_node = original.nodes[m.BROKER_STORE_RELATIVE]
    # The runtime acquisition is exactly READ access at READ|WRITE sharing: the
    # share admits the SQLite-style writer, the pin itself carries no
    # WRITE/DELETE access, and it grants no FILE_SHARE_DELETE at all.
    assert store_node.runtime_handle.opened.args[1] == 0x80020000
    assert store_node.runtime_handle.opened.args[2] == 3
    assert [row for row in backend.file_opens.values() if row[0] == paths["store"]] == [
        (paths["store"], 0x80020000, 3)]
    # Against that pin the model refuses every acquisition a rename, deletion or
    # replacement would need; a share=7 pin would have admitted them and allowed
    # swap-back even between two fresh comparisons.
    assert hostile_opens(backend, paths)
    # The mutable ledger directory and service-state ancestor both use a
    # share-counted directory read pin, sharing READ|WRITE but never DELETE.
    # This admits approved children while denying a competing rename/delete.
    ledger = original.nodes[original._configuration.broker["state_relative"]]
    state = original.nodes["service-state"]
    for node in (ledger, state):
        assert (node.runtime_handle.opened.args[1], node.runtime_handle.opened.args[2]) == (0x20081, 3)
        attempted = backend._open_node(node.path, 0x10081, 7, None, 3, 0x02000000, None)
        assert attempted == INVALID and backend.error == 32


def test_live_run_known_safe_stop_and_restore_close_the_runtime_objects():
    original, backend, paths = handoffed_with_companion()
    state_relative = provision_proven(original, paths)
    child_ids = {name: original._runtime_child_proofs[(state_relative, name)]
                 for name in (BrokerEffectClaimJournal.CLAIM_FILE,
                              BrokerEffectClaimJournal.PROVISION_FILE)}
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"\x53\x51\x4c\x69\x74\x65 WAL db after daemon writes")
    backend.add(paths["wal"], False, b"wal-frames")
    backend.add(paths["shm"], False, b"shm-index")
    # The broker writes its journal: bytes change, the proven object identity does not.
    backend.tree[paths["claim"]]["data"] = b"claim rows committed by the broker"
    backend.tree[paths["marker"]]["data"] = b'{"schema":"provision/1","file_id":1}\n'
    run_service(backend, original.intent.service_name)
    run_service(backend, BROKER_SERVICE)
    # Known safe stop: both services report stopped with no process, and SQLite has
    # checkpointed and removed its sidecars on close.
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    backend._close(C.c_void_p(writer))
    del backend.tree[paths["wal"]]
    del backend.tree[paths["shm"]]
    node_count = len(original.nodes)
    result = original.restore()
    assert result["state"] == "RESTORED"
    assert backend.tree == backend.original and backend.services == {}
    # Every owned node plus exactly the two audited-provisioned ledger children were
    # deleted; nothing else ever received a disposition call.
    assert len(DELETES(backend)) == node_count + 2
    cleaned = {(row[0], row[1]) for row in original._runtime_children_cleaned}
    assert cleaned == {(state_relative, BrokerEffectClaimJournal.CLAIM_FILE),
                       (state_relative, BrokerEffectClaimJournal.PROVISION_FILE)}
    for row in original._runtime_children_cleaned:
        assert row[2] == child_ids[row[1]]
    assert original._runtime_child_proofs and original.owner.uncertain is False


def test_restore_transitions_the_store_through_the_ordered_bridge_without_a_gap():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"final committed runtime rows")
    backend._close(C.c_void_p(writer))
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    runtime_value = store.runtime_handle.value
    mark = len(backend.calls)
    assert original.restore()["state"] == "RESTORED"
    # The recorded transition order for the store object is: bridge open beside the
    # runtime pin, known close of the runtime pin, DELETE pin acquisition beside the
    # bridge, known close of the bridge.  The object is never left without an
    # original owner HANDLE between the runtime pin and the DELETE pin.
    rows = backend.calls[mark:]
    def first(pred):
        return next(i for i, row in enumerate(rows) if pred(row))
    bridge_open = first(lambda r: r[0] == "CreateFileW" and r[1] == paths["store"]
                        and r[2] == 0x80020000 and r[3] == 7)
    runtime_close = first(lambda r: r[0] == "close" and r[1] == runtime_value)
    delete_open = first(lambda r: r[0] == "CreateFileW" and r[1] == paths["store"]
                        and r[2] == 0x80030000 and r[3] == 5)
    bridge_close = first(lambda r: r[0] == "close" and r[1] == store.bridge_handle.value)
    assert bridge_open < runtime_close < delete_open < bridge_close
    # Between bridge-open and delete-open the only further store acquisitions are
    # the owner's own read-only identity comparisons: no open in the transition
    # window ever carries WRITE or DELETE access, so nothing (owner or other)
    # holds a substituting or writer-quality handle on the object at handover.
    store_opens_between = [r for r in rows[bridge_open + 1:delete_open]
                           if r[0] == "CreateFileW" and r[1] == paths["store"]]
    assert store_opens_between and all(r[2] == 0x80020000 for r in store_opens_between)


def test_restore_refuses_while_an_owned_service_is_running():
    original, backend, paths = handoffed_with_companion()
    daemon_open(backend, paths)
    provision_proven(original, paths)
    run_service(backend, original.intent.service_name)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "SERVICE_DRIFT"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # Fail-closed and retained: both services, the written store and both ledger
    # children survive untouched, and no disposition ever ran.
    assert original.intent.service_name in backend.services and BROKER_SERVICE in backend.services
    assert paths["claim"] in backend.tree and paths["marker"] in backend.tree
    assert not DELETES(backend)


def test_restore_refuses_while_the_runtime_writer_is_still_open():
    original, backend, paths = handoffed_with_companion()
    writer = daemon_open(backend, paths)  # never closed: the writer process never exited
    backend._write(C.c_void_p(writer), b"rows written by a live daemon")
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RESTORE_UNKNOWN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # The bridge beside the live writer is permitted, but the DELETE acquisition
    # IS the proof that no writer remains: sharing violation, no disposition,
    # no retry, and the store keeps its runtime bytes under the owner's bridge.
    assert not DELETES(backend)
    assert backend.tree[paths["store"]]["data"] == b"rows written by a live daemon"
    with pytest.raises(b.BootstrapError):
        original.restore()  # UNKNOWN never replays the transition


@pytest.mark.parametrize("mutation", ["replace", "acl_drift"])
def test_store_substitution_or_acl_drift_refuses_and_preserves(mutation):
    original, backend, paths = handoffed_with_companion()
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"runtime rows")
    backend._close(C.c_void_p(writer))
    pinned_sd = original.nodes[m.BROKER_STORE_RELATIVE].image.raw_sd
    if mutation == "replace":
        # Same path and same DACL, different object.  Against the share=3 runtime
        # pin the model cannot even open the object with DELETE access, so the
        # deletion the substitution needs is refused outright, not merely caught
        # afterwards: the tree keeps the original bytes.
        assert hostile_opens(backend, paths)
        assert backend.tree[paths["store"]]["data"] == b"runtime rows"
        # Bypassing the pin only by simulating an already-swapped object still
        # fails every identity re-prove; the fresh postimage never rescues it.
        del backend.tree[paths["store"]]
        backend.add(paths["store"], False, b"forged replacement db", sd=pinned_sd)
    else:
        backend.tree[paths["store"]]["sd"] = m._pack_principal_sd(
            ((b.SY, 0x1F01FF, 0), (SERVICE_SID, m.BROKER_STORE_MASK, 0), (b.BA, 0x1F01FF, 0)))
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "TREE_DRIFT"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert original.intent.service_name in backend.services and BROKER_SERVICE in backend.services
    assert backend.tree[paths["store"]]["sd"] != pinned_sd or mutation == "replace"


@pytest.mark.parametrize("mutation", ["sd_drift", "object_swap", "directory", "reparse"])
def test_proven_ledger_child_drift_refuses_before_any_destructive_call(mutation):
    original, backend, paths = handoffed_with_companion()
    state_relative = provision_proven(original, paths)
    # The broker writes journal bytes: the proven identity plus policy must still
    # be the gate, never the (changed) content.
    backend.tree[paths["claim"]]["data"] = b"claim rows committed by the broker"
    if mutation == "sd_drift":
        backend.tree[paths["claim"]]["sd"] = m._pack_principal_sd(
            ((b.SY, m.BROKER_LEDGER_MASK, 0), (b.BA, m.BROKER_LEDGER_MASK, 0)))
    elif mutation == "object_swap":
        # Same name and same approved SD, but not the object this owner created.
        del backend.tree[paths["claim"]]
        backend.add(paths["claim"], False, b"", sd=CHILD_SD)
    elif mutation == "directory":
        del backend.tree[paths["claim"]]
        backend.add(paths["claim"], True, b"", sd=CHILD_SD)
    else:
        backend.tree[paths["claim"]]["reparse"] = True
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code in {"RUNTIME_CHILD_DRIFT", "FILE_KIND"}
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert paths["claim"] in backend.tree and paths["marker"] in backend.tree


def test_foreign_same_name_same_acl_ledger_pair_is_preserved_and_restore_refuses():
    original, backend, paths = handoffed_with_companion()
    # Another principal's journal pair: exactly the predicted names and exactly
    # the approved child SD.  The owner never created these objects, so nothing
    # here may delete them and restore refuses outright.
    provision_ledger(backend, paths)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RUNTIME_CHILD_UNPROVEN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert backend.tree[paths["claim"]]["data"] == b"claim-table-bytes"
    assert backend.tree[paths["marker"]]["data"] == b'{"schema":"provision/1"}\n'
    # Refusal is one-shot too: UNKNOWN forbids a second destructive attempt.
    with pytest.raises(b.BootstrapError):
        original.restore()


def test_partly_proven_ledger_pair_refuses_and_keeps_both_objects():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    # Replace the proven marker object with a foreign one of the same approved SD.
    del backend.tree[paths["marker"]]
    backend.add(paths["marker"], False, b"foreign binding", sd=CHILD_SD)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RUNTIME_CHILD_DRIFT"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert paths["claim"] in backend.tree and paths["marker"] in backend.tree


def test_provision_hook_refuses_foreign_names_duplicates_and_pre_creation_objects():
    original, backend, paths = handoffed_with_companion()
    state_relative = original._configuration.broker["state_relative"]
    with pytest.raises(b.BootstrapError) as caught:
        original.provision_runtime_child(state_relative, "not-an-approved-child")
    assert caught.value.code == "RUNTIME_CHILD_UNKNOWN"
    assert original.provision_runtime_child(
        state_relative, BrokerEffectClaimJournal.CLAIM_FILE)["identity_proven"] is True
    with pytest.raises(b.BootstrapError) as caught:
        original.provision_runtime_child(
            state_relative, BrokerEffectClaimJournal.CLAIM_FILE)
    assert caught.value.code == "RUNTIME_CHILD_NO_REPEAT"
    # A foreign object already sitting at the approved name is never adopted:
    # CREATE_NEW refuses and the object stays foreign and unproven.
    backend.add(paths["marker"], False, b"pre-existing foreign ledger", sd=CHILD_SD)
    with pytest.raises(b.BootstrapError) as caught:
        original.provision_runtime_child(
            state_relative, BrokerEffectClaimJournal.PROVISION_FILE)
    assert caught.value.code == "SDK_KNOWN_FAILURE"
    assert paths["marker"] in backend.tree
    assert (state_relative, BrokerEffectClaimJournal.PROVISION_FILE) not in original._runtime_child_proofs
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RUNTIME_CHILD_UNPROVEN"
    assert backend.tree[paths["marker"]]["data"] == b"pre-existing foreign ledger"
    assert not DELETES(backend)


def test_sidecar_left_after_stop_is_preserved_and_refuses_restore():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"committed rows awaiting checkpoint")
    backend.add(paths["wal"], False, b"wal-frames")
    backend.add(paths["shm"], False, b"shm-index")
    del backend.file_opens[writer]  # the daemon process died without closing SQLite
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # An unclean shutdown is not a known safe stop: the WAL sidecars and their bytes
    # are retained, never blindly deleted.
    assert not DELETES(backend)
    assert backend.tree[paths["wal"]]["data"] == b"wal-frames"
    assert backend.tree[paths["shm"]]["data"] == b"shm-index"
    assert backend.tree[paths["store"]]["data"] == b"committed rows awaiting checkpoint"


def test_unknown_child_beside_the_ledger_pair_is_preserved():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    stray = ntpath.join(paths["state_dir"],
                        BrokerEffectClaimJournal.CLAIM_FILE + "-journal")
    backend.add(stray, False, b"unclean delete-mode journal")
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert stray in backend.tree and paths["claim"] in backend.tree and paths["marker"] in backend.tree


@pytest.mark.parametrize("mutation", ["running", "sid_drift"])
def test_companion_service_or_sid_drift_refuses_restore(mutation):
    original, backend, _paths = handoffed_with_companion()
    if mutation == "running":
        run_service(backend, BROKER_SERVICE)
        expected = "COMPANION_SERVICE_DRIFT"
    else:
        backend.sids[BROKER_SERVICE] = "S-1-5-80-101-102-103-104"
        expected = "COMPANION_SERVICE_SID"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == expected
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)


def test_ambiguous_sdk_effect_stays_unknown_and_retains_the_runtime_objects():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    backend.faults["SetFileInformationByHandle"] = "raise"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RESTORE_UNKNOWN"
    # The ambiguous disposition is never retried or reinterpreted: the owner stays
    # UNKNOWN with the ledger pair and every remaining object retained.
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert paths["claim"] in backend.tree and paths["marker"] in backend.tree


def test_ambiguous_runtime_pin_close_during_restore_stays_unknown_and_pinned():
    original, backend, paths = handoffed_with_companion()
    provision_proven(original, paths)
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    backend.close_values[store.runtime_handle.value] = 0  # CloseHandle returns FALSE
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RESTORE_UNKNOWN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # The BOOL failure does not prove the pin released, so nothing after it runs:
    # the DELETE pin was never acquired or replayed, the close was attempted
    # exactly once, the bridge is kept as the only remaining owner handle, and
    # nothing was disposed.
    assert not DELETES(backend)
    assert store.runtime_handle in backend.owner.handles and not store.runtime_handle.closed
    assert store.delete_handle is None
    assert store.bridge_handle is not None and not store.bridge_handle.closed
    rows = backend.calls[len(backend.calls) - 40:]
    assert sum(1 for r in rows if r[0] == "close" and r[1] == store.runtime_handle.value) == 1
    with pytest.raises(b.BootstrapError):
        original.restore()  # UNKNOWN forbids repeating the transition or closes


def test_restore_is_one_shot_after_the_runtime_closed():
    original, backend, paths = handoffed_with_companion()
    writer = daemon_open(backend, paths)
    backend._write(C.c_void_p(writer), b"final runtime rows")
    backend._close(C.c_void_p(writer))
    provision_proven(original, paths)
    stop_service(backend, original.intent.service_name)
    stop_service(backend, BROKER_SERVICE)
    assert original.restore()["state"] == "RESTORED"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "ORIGINAL_OWNER"
    assert original.state == "RESTORED"
    assert backend.file_opens == {}

