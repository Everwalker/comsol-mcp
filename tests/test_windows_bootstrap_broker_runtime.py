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

The last section drives the same owner through the bounded W30 service lifecycle: a
broker-enabled pair this owner really starts and cleanly stops, with every retained
process HANDLE proven terminated.  That daemon home (``service-state``, the ControlDaemon
``--home``) may then hold exactly the four runtime artifacts the daemon and the SCM
publisher are known to create there — ``control.lock`` under its own explicit descriptor
plus the docs index and the two control-daemon identity snapshots under the state
directory's propagated descriptor.  Each is security-checked and removed before its
parent, while the registered runtime-mutable class never grows.  Any other extra child
(any store's ``-wal``/``-shm``, an atomic-snapshot temp file, ``control.json``, an unknown
name or a subdirectory), a foreign trustee/owner, a deny ACE or a second hardlink, and
every unstarted or exit-unproven lifecycle stay fail-closed with the objects retained.
"""
from __future__ import annotations

import ctypes as C
import ntpath
import socket
import subprocess

import pytest

from comsol_mcp import _windows_bootstrap_ledger_provision as ledger_provision
from comsol_mcp import _windows_bootstrap_service_lifecycle as lc
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp._windows_t037_privileged_broker import BrokerEffectClaimJournal
from tests.test_windows_bootstrap_broker_materialization import (
    BROKER_SERVICE, BROKER_SID, materialized, plan_for_companion)
from tests.test_windows_bootstrap_broker_materialization import broker_doc
from tests.test_windows_bootstrap_broker_materialization import BrokerWindows
from tests.test_windows_bootstrap_service_lifecycle import (
    installed_pair, installed_v3, model_admission_channel, runtime_owner)
from tests.test_windows_host_bootstrap import SERVICE_SID, policy_sd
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
    monkeypatch.setattr(lc, "_lifecycle_wait", lambda seconds: None)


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


# ---------------------------------------------------------------------------
# The daemon home (``service-state`` = the ControlDaemon ``--home``) after a real
# bounded start/stop.  The pair is now driven by the W30 lifecycle itself, so the
# claimed stop carries a proven process exit and the owned children are proven
# drained: the only thing that can still block the install-tree restore is the
# runtime the daemon left inside its own home.  Exactly four names are known there
# (``control.lock`` created explicitly by the SCM publisher, the docs index and the
# two control-daemon identity snapshots created under the state directory's own
# inheritable DACL); every other extra child, every foreign trustee/owner, every
# deny ACE, every hardlink, every directory and every lifecycle that never proved a
# start/stop stays refused with the object retained.  The lifecycle witnesses here
# are the same SOFTWARE_ONLY models tests/test_windows_bootstrap_service_lifecycle.py
# uses to reach the ordering at all: no SDK, no service, no native acceptance.
# ---------------------------------------------------------------------------

HOME_RELATIVE = "service-state"
HOME_CHILDREN = ("control.lock", "docs_index.sqlite3",
                 "control-daemon-identity.json", "control_daemon_identity.json")
HOME_SERVICE_MASK = 0x1301BF  # exactly this recipe's state_policy service_access_mask
HOME_UNLISTED = ("docs_index.sqlite3-wal", "docs_index.sqlite3-shm",
                 "operations.sqlite3-wal", ".atomic-json-snapshot-1.tmp",
                 "control.json", "runtime-stray.dat")
CLIENT_SID = "S-1-5-21-1000-2000-3000-4000"
# All unlisted or unsafe daemon-home children must use the closed refusal code.
SECURITY_REFUSAL = {"EXTRA_CHILDREN"}


def home_child(original, name):
    return ntpath.join(original.intent.destination(HOME_RELATIVE), name)


def explicit_home_sd():
    """The observed control.lock shape: explicit SY/BA full control plus service modify."""
    return m._pack_principal_sd(((b.SY, 0x1F01FF, 0), (b.BA, 0x1F01FF, 0),
                                 (SERVICE_SID, HOME_SERVICE_MASK, 0)))


def inherited_home_sd(original):
    """SOFTWARE_ONLY model of NTFS propagating the home's own DACL onto a new file.

    The state directory's descriptor is the installer's own ``_state_sd`` output:
    SYSTEM/Administrators full control plus this install's service SID at the
    approved data-modify mask, all inheritable.  On a created child the inherit
    flags are consumed and the readback carries SE_DACL_AUTO_INHERITED.
    """
    parent = b.decode_sd(original.nodes[HOME_RELATIVE].image.raw_sd)
    return policy_sd(parent["owner"], parent["group"],
                     [(kind, flags & ~0x3, mask, sid)
                      for kind, flags, mask, sid in parent["aces"]],
                     control=parent["control"] | 0x0400)


def place_home_children(backend, original, names, *, sd, directory=False, data=b"runtime bytes"):
    """Runtime creation inside the home by the daemon/publisher, never by this owner."""
    for name in names:
        backend.add(home_child(original, name), directory, data, sd=sd)


def _proven_fence_witness(backend):
    """Let the fixture fence report the chain proof the real fence would have to earn.

    The restore path under test only opens once the owned-children diagnostic is
    proven drained, which requires THIS owner's bound witness to report a retired
    limit-free chain.  The fence's own semantics are checked against a modelled
    kernel in tests/test_windows_bootstrap_service_quiescence.py, never here.
    """
    bound = backend.service_child_witness_bind

    def bind(name, pid, birth):
        fence = bound(name, pid, birth)
        fence.proven_retired = lambda: True
        return fence

    backend.service_child_witness_bind = bind


def _run_clean_lifecycle(original, plan, backend, companion_raw):
    approval = {"approved_plan_sha256": plan.sha256,
                "approved_companion_plan_sha256": b.digest(companion_raw)}
    assert original.start_installed_services(**approval)["lifecycle"] == "RUNNING"
    assert original.stop_installed_services(**approval)["lifecycle"] == "STOPPED"
    assert original._lifecycle["phase"] == "STOPPED"
    assert original._lifecycle_exit_proven() is True
    assert original.children_state == "QUIESCENT_PROVEN"
    return original, backend


def clean_stopped_pair(monkeypatch):
    """Broker-enabled install whose pair really started and cleanly stopped."""
    original, plan, backend, companion_raw = installed_v3()
    runtime_owner(backend, live_children=())
    _proven_fence_witness(backend)
    model_admission_channel(original, backend)
    # This SCM-only lifecycle fixture has no native ledger identity API; the
    # broker-ledger units own that contract, so the lifecycle's provisioning hook
    # is stilled and no ledger child ever appears under broker-state.
    monkeypatch.setattr(ledger_provision, "ensure_broker_claim_ledger_provisioned",
                        lambda owner: None)
    return _run_clean_lifecycle(original, plan, backend, companion_raw)


def clean_stopped_legacy_pair(monkeypatch):
    """Same lifecycle route for an install with NO pinned broker companion."""
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, live_children=())
    _proven_fence_witness(backend)
    return _run_clean_lifecycle(original, plan, backend, companion_raw)


def assert_retained_home(backend, original, names=HOME_CHILDREN):
    assert not DELETES(backend)
    for name in names:
        assert home_child(original, name) in backend.tree
    assert original.intent.service_name in backend.services


def test_the_daemon_home_cleanup_class_is_closed_and_exact():
    assert b._DAEMON_HOME_RELATIVE == HOME_RELATIVE
    assert isinstance(b._DAEMON_HOME_CLEANUP_FILES, frozenset)
    assert set(b._DAEMON_HOME_CLEANUP_FILES) == set(HOME_CHILDREN)
    # Every name is one single NT leaf inside the home, never a path or a sidecar.
    for name in b._DAEMON_HOME_CLEANUP_FILES:
        assert b.ntpath.basename(name) == name and "/" not in name and "\\" not in name
    # The grant a daemon-home child may carry for the service is this plan's own
    # pinned state grant, not a mask this file invented.
    doc, _source, _server = broker_doc()
    assert doc["provisioning"]["state_policy"]["service_access_mask"] == HOME_SERVICE_MASK
    assert doc["provisioning"]["state_policy"]["client"] is None


def test_the_two_daemon_home_descriptor_shapes_agree_on_the_same_owner_trustees():
    """The explicit and inherited forms differ only in inheritance, never in trustees."""
    original, _backend, _paths = handoffed_with_companion()
    explicit, inherited = explicit_home_sd(), inherited_home_sd(original)
    explicit_sd, inherited_sd = b.decode_sd(explicit), b.decode_sd(inherited)
    assert not explicit_sd["control"] & 0x0400
    assert inherited_sd["control"] & 0x0400
    assert all(not flags & 0x3 for _, flags, _, _ in explicit_sd["aces"])
    assert all(not flags & 0x3 for _, flags, _, _ in inherited_sd["aces"])
    assert {sid for _, _, _, sid in inherited_sd["aces"]} == {b.SY, b.BA, SERVICE_SID}
    assert {sid for _, _, _, sid in explicit_sd["aces"]} == {b.SY, b.BA, SERVICE_SID}
    assert (inherited_sd["owner"], inherited_sd["group"]) == (b.SY, b.BA)
    assert all(kind == 0 for kind, _, _, _ in inherited_sd["aces"] + explicit_sd["aces"])


def test_a_proven_clean_stop_restores_the_four_known_daemon_home_artifacts(monkeypatch):
    original, backend = clean_stopped_pair(monkeypatch)
    home = original.intent.destination(HOME_RELATIVE)
    place_home_children(backend, original, HOME_CHILDREN[:1], sd=explicit_home_sd())
    place_home_children(backend, original, HOME_CHILDREN[1:], sd=inherited_home_sd(original))
    node_count = len(original.nodes)
    assert DELETES(backend) == []  # the lifecycle itself disposed of no file
    result = original.restore()
    assert result["state"] == "RESTORED" and original.state == "RESTORED"
    assert original.owner.uncertain is False
    # Nothing foreign survives the restore: the tree is byte-for-byte the pre-install tree.
    assert backend.tree == backend.original and home not in backend.tree
    targets = [row[1] for row in DELETES(backend)]
    children = [home_child(original, name) for name in HOME_CHILDREN]
    assert len(targets) == node_count + len(HOME_CHILDREN)
    assert all(child in targets for child in children)
    # Each runtime artifact is disposed of through its own handle before its parent.
    assert max(targets.index(child) for child in children) < targets.index(home)
    # The runtime-mutable class is untouched: the cleanup class is a separate,
    # never-adopted policy, so no existing assertion on those keys shifts.
    state_relative = original._configuration.broker["state_relative"]
    assert set(original.runtime_mutable) == {m.BROKER_STORE_RELATIVE, state_relative}
    assert all(name not in original.runtime_mutable for name in HOME_CHILDREN)


@pytest.mark.parametrize("name", HOME_UNLISTED)
def test_one_unlisted_runtime_artifact_in_the_daemon_home_is_preserved(monkeypatch, name):
    """The approved four never license the rest of the home, even beside them."""
    original, backend = clean_stopped_pair(monkeypatch)
    sd = inherited_home_sd(original)
    place_home_children(backend, original, HOME_CHILDREN, sd=sd)
    path = home_child(original, name)
    place_home_children(backend, original, (name,), sd=sd, data=b"runtime bytes that must survive")
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert_retained_home(backend, original, tuple(HOME_CHILDREN) + (name,))
    assert backend.tree[path]["data"] == b"runtime bytes that must survive"
    assert BROKER_SERVICE in backend.services
    with pytest.raises(b.BootstrapError):
        original.restore()  # UNKNOWN never replays the transition


def test_a_new_directory_under_the_daemon_home_is_preserved(monkeypatch):
    original, backend = clean_stopped_pair(monkeypatch)
    place_home_children(backend, original, HOME_CHILDREN, sd=inherited_home_sd(original))
    stray = home_child(original, "runtime-scratch")
    place_home_children(backend, original, ("runtime-scratch",), sd=inherited_home_sd(original),
                        directory=True)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code in SECURITY_REFUSAL
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert backend.tree[stray]["directory"] is True
    assert_retained_home(backend, original)


@pytest.mark.parametrize("drift", ["foreign_service_trustee", "world_trustee", "client_trustee",
                                   "foreign_owner", "deny_ace", "hardlink", "reparse"])
def test_a_drifted_daemon_home_runtime_file_is_refused_and_preserved(monkeypatch, drift):
    """Name approval is never trust: the DACL, owner, kind and link count still decide."""
    original, backend = clean_stopped_pair(monkeypatch)
    approved = inherited_home_sd(original)
    place_home_children(backend, original, HOME_CHILDREN, sd=approved)
    path = home_child(original, "docs_index.sqlite3")
    sd = b.decode_sd(approved)
    rows = list(sd["aces"])
    if drift == "foreign_service_trustee":
        rows.append((0, 0, 0x1200A9, BROKER_SID))       # the broker, not this daemon
    elif drift == "world_trustee":
        rows.append((0, 0, 0x1F01FF, "S-1-1-0"))        # Everyone
    elif drift == "client_trustee":
        rows.append((0, 0, 0x1200A0, CLIENT_SID))       # an un-configurable user client
    elif drift == "deny_ace":
        rows.insert(0, (1, 0, 0x1F01FF, b.BA))          # only Allow ACEs are modelled here

    if drift == "hardlink":
        backend.tree[path]["links"] = 2                 # a second hardlink is another name
    elif drift == "reparse":
        backend.tree[path]["reparse"] = True            # a link/substitute, not the file
    else:
        owner = CLIENT_SID if drift == "foreign_owner" else sd["owner"]
        backend.tree[path]["sd"] = policy_sd(owner, sd["group"], rows, control=sd["control"])
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code in SECURITY_REFUSAL
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert_retained_home(backend, original)


def test_a_narrower_in_scope_service_grant_on_a_daemon_home_child_stays_cleanable(monkeypatch):
    """A smaller grant to the authorized service remains in scope."""
    original, backend = clean_stopped_pair(monkeypatch)
    sd = b.decode_sd(inherited_home_sd(original))
    rows = [(kind, flags, mask & ~0x2 if sid == SERVICE_SID else mask, sid)
            for kind, flags, mask, sid in sd["aces"]]
    narrowed = policy_sd(sd["owner"], sd["group"], rows, control=sd["control"])
    assert narrowed != inherited_home_sd(original)
    place_home_children(backend, original, HOME_CHILDREN, sd=narrowed)
    assert original.restore()["state"] == "RESTORED"
    assert backend.tree == backend.original


@pytest.mark.parametrize("owner,group", [
    (b.SY, b.SY), (b.BA, b.BA), (SERVICE_SID, SERVICE_SID), (b.SY, None),
])
def test_approved_daemon_home_owner_and_group_are_cleanable(monkeypatch, owner, group):
    original, backend = clean_stopped_pair(monkeypatch)
    sd = b.decode_sd(inherited_home_sd(original))
    raw = policy_sd(owner, group or b.BA, sd["aces"], control=sd["control"])
    if group is None:
        raw = raw[:8] + b"\x00\x00\x00\x00" + raw[12:]
    place_home_children(backend, original, HOME_CHILDREN, sd=raw)
    assert original.restore()["state"] == "RESTORED"


@pytest.mark.parametrize("mask,allowed", [(0x1200A9, True), (0x1200A0, True), (0x1200AB, False)])
def test_configured_client_daemon_home_mask_is_read_only(monkeypatch, mask, allowed):
    # Exercise the ACL helper with a configured client directly; the current
    # broker install actor rules independently reject that installation recipe.
    from types import SimpleNamespace
    original, _backend, _paths = handoffed_with_companion()
    monkeypatch.setitem(original._configuration.recipe["state_policy"], "client",
                        {"sid": CLIENT_SID, "directory_access_mask": 0x1200A0})
    sd = b.decode_sd(explicit_home_sd())
    raw = policy_sd(sd["owner"], sd["group"],
                    list(sd["aces"]) + [(0, 0, mask, CLIENT_SID)])
    image = SimpleNamespace(directory=False, links=1, attributes=0, raw_sd=raw)
    if allowed:
        original._check_daemon_home_child(HOME_RELATIVE, "control.lock", image)
    else:
        with pytest.raises(b.BootstrapError) as caught:
            original._check_daemon_home_child(HOME_RELATIVE, "control.lock", image)
        assert caught.value.code == "EXTRA_CHILDREN"


def test_a_daemon_home_child_swapped_after_pre_destructive_compare_is_preserved(monkeypatch):
    original, backend = clean_stopped_pair(monkeypatch)
    approved = inherited_home_sd(original)
    place_home_children(backend, original, HOME_CHILDREN, sd=approved)
    path = home_child(original, "control.lock")
    delete_service = backend.delete_service
    swapped = []

    def swap_after_compare(handle):
        if original._restore_phase == "DESTRUCTIVE":
            del backend.tree[path]
            backend.add(path, False, b"substitute", sd=approved)
            swapped.append(path)
        return delete_service(handle)

    monkeypatch.setattr(backend, "delete_service", swap_after_compare)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "RESTORE_UNKNOWN"
    assert caught.value.__cause__.code == "EXTRA_CHILDREN"
    assert swapped == [path] and backend.tree[path]["data"] == b"substitute"
    assert path not in [row[1] for row in DELETES(backend)]


def test_a_daemon_home_child_swapped_after_observation_is_preserved_not_deleted(monkeypatch):
    """Cleanup binds the observed object, never the name it was seen under."""
    original, backend = clean_stopped_pair(monkeypatch)
    approved = inherited_home_sd(original)
    place_home_children(backend, original, HOME_CHILDREN, sd=approved)
    path = home_child(original, "control.lock")
    substitute = b"a substitute wearing the same approved name and ACL"
    swapped = {"done": False}
    restore_node = backend.restore_node

    def swap_then_open(target, directory):
        if target == path and not swapped["done"]:
            swapped["done"] = True
            del backend.tree[path]
            backend.add(path, False, substitute, sd=approved)
        return restore_node(target, directory)

    monkeypatch.setattr(backend, "restore_node", swap_then_open)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    # Deletion had already begun elsewhere in the tree, so this is a settled
    # UNKNOWN whose named cause is still the identity refusal: the pass never
    # degrades to "the name matched, so keep deleting".
    assert caught.value.code == "RESTORE_UNKNOWN"
    assert caught.value.__cause__.code == "EXTRA_CHILDREN"
    assert swapped["done"] and original.state == "UNKNOWN" and original.owner.uncertain
    assert backend.tree[path]["data"] == substitute
    assert [row[1] for row in DELETES(backend)].count(path) == 0



def test_daemon_home_artifacts_refuse_restore_before_any_service_was_started():
    """No start, no stop, no cleanup route: the pre-start compare stays exact."""
    original, backend, _paths = handoffed_with_companion()
    assert original._lifecycle["phase"] == "NEVER"
    place_home_children(backend, original, HOME_CHILDREN, sd=explicit_home_sd())
    with pytest.raises(b.BootstrapError) as caught:
        original._compare()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert_retained_home(backend, original)


def test_a_stopped_pair_without_a_proven_process_exit_never_gets_the_daemon_home_route(monkeypatch):
    original, backend = clean_stopped_pair(monkeypatch)
    place_home_children(backend, original, HOME_CHILDREN, sd=inherited_home_sd(original))
    original._lifecycle["exit"] = {}  # a claimed stop with no HANDLE exit witness proves nothing
    assert original._lifecycle_exit_proven() is False
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    # This refuses at the lifecycle gate itself, so the owner stays a settled
    # stopped pair rather than becoming UNKNOWN: nothing was cleaned and nothing
    # was destroyed, and the same claim may be re-attempted only with real proof.
    assert caught.value.code == "LIFECYCLE_EXIT_UNPROVEN"
    assert original.state == "SERVICE_LIFECYCLE_STOPPED"
    assert_retained_home(backend, original)


def test_the_daemon_home_route_is_bound_to_the_broker_and_to_the_proven_stop(monkeypatch):
    original, backend = clean_stopped_pair(monkeypatch)
    assert original._daemon_home_cleanup_allowed(HOME_RELATIVE) is True
    assert original._daemon_home_cleanup_allowed("broker-state") is False
    # Every unsettled lifecycle removes the route, and the file is then preserved.
    for phase in ("RUNNING", "AMBIGUOUS", "NEVER"):
        original._lifecycle["phase"] = phase
        assert original._daemon_home_cleanup_allowed(HOME_RELATIVE) is False
    original._lifecycle["phase"] = "STOPPED"
    original._lifecycle["exit"] = {}  # a claimed stop without the HANDLE witness proves nothing
    assert original._daemon_home_cleanup_allowed(HOME_RELATIVE) is False
    place_home_children(backend, original, HOME_CHILDREN, sd=inherited_home_sd(original))
    with pytest.raises(b.BootstrapError) as caught:
        original._compare()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert_retained_home(backend, original)


def test_without_the_pinned_broker_no_daemon_home_artifact_is_ever_cleaned(monkeypatch):
    original, backend = clean_stopped_legacy_pair(monkeypatch)
    assert getattr(original._configuration, "broker", None) is None
    place_home_children(backend, original, HOME_CHILDREN, sd=explicit_home_sd())
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "EXTRA_CHILDREN"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert_retained_home(backend, original)


@pytest.mark.parametrize("actor", ["system_actor", "client_actor"])
def test_the_state_policy_client_allowlist_cannot_be_carried_by_a_broker_install(actor):
    """The one allowlisted extra state trustee can never reach the broker daemon home.

    ``state_policy.client`` accepts only an explicit ``S-1-5-21-`` User at exactly the
    read-only directory mask, and only when that SID IS this original's observed Token
    User; a broker-enabled install requires the actual SYSTEM installer actor.  The two
    requirements are unsatisfiable together, so the daemon-home trustee set can never be
    widened by a configured client, and the client ACE asserted above stays foreign.
    """
    doc, source, server = broker_doc()
    doc["provisioning"]["state_policy"]["client"] = {"sid": CLIENT_SID,
                                                     "directory_access_mask": 0x1200A0}
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID,
                                             BROKER_SERVICE: BROKER_SID})
    backend.token_user = b.SY if actor == "system_actor" else CLIENT_SID
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    if actor == "system_actor":
        with pytest.raises(b.BootstrapError) as caught:
            original.prepare()
        assert caught.value.code == "INCOMPLETE_INPUT"
    else:
        original.prepare()
        with pytest.raises(b.BootstrapError) as caught:
            original.apply(approved_plan_sha256=plan.sha256)
        assert caught.value.code == "CONFIG_BROKER_ACTOR"
        assert original.state == "PREPARED_READONLY" and not original.apply_started
    assert backend.services == {} and backend.tree == backend.original
