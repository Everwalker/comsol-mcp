"""SOFTWARE_ONLY original-owner broker claim-ledger provisioning chain (W30).

One real Bootstrap owner installs the V3 broker namespace, then runs the closed
chain in comsol_mcp/_windows_bootstrap_ledger_provision.py: it exclusively
CREATE_NEWs the broker journal's exact claim/provisioning pair under the sealed
ledger DACL, keeps the ORIGINAL HANDLE open across the broker unit's own schema
primitive, writes the binding through that HANDLE only, re-proves object
identity + parent + security before and after the SQLite writes, and the chain
completes only when an unmodified BrokerEffectClaimJournal open of the same
objects accepts them.  The fixture then opens that journal normally, takes and
settles a durable claim, re-opens it in a second session (anti-replay), and
restores, which removes exactly the two objects this owner created -- through its
own retained HANDLEs.

The ledger directory and its two children also exist as real objects, so
CREATE_NEW exclusivity, the SQLite schema writes, the binding bytes and the final
removal are actual syscalls against the same names the frozen broker config
pins.  Everything else (SDK, SCM, services, identity/ACL reads) stays a model.
No native Windows evidence is claimed, and the lifecycle-free scenarios start no
service at all.
"""
from __future__ import annotations

import ctypes as C
import json
import ntpath
import os
import socket
import subprocess

import pytest

from comsol_mcp import _windows_bootstrap_service_lifecycle as lc
from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_t037_privileged_broker as broker
from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
from tests.test_windows_bootstrap_broker_materialization import (
    BROKER_SERVICE, BROKER_SID, BrokerWindows, broker_doc, parsed_profile, plan_for_companion)
from tests.test_windows_bootstrap_service_lifecycle import (
    LifecycleScm, host_effect_probe, model_admission_channel, pair, runtime_owner)
from tests.test_windows_host_bootstrap_companion import COMPANION
from tests.test_windows_host_bootstrap import SERVICE_SID, sharing_conflict
from tests.test_windows_scm_config_materialization import HOST

JOURNAL = broker.BrokerEffectClaimJournal
CLAIM, MARKER = JOURNAL.CLAIM_FILE, JOURNAL.PROVISION_FILE
STATE_RELATIVE = "broker-state"
BROADER_CHILD_SD = m._pack_principal_sd(((b.SY, m.BROKER_LEDGER_MASK, 0),
                                         (BROKER_SID, m.BROKER_LEDGER_MASK, 0),
                                         (b.BA, m.BROKER_LEDGER_MASK, 0)))
INVALID = C.c_void_p(-1).value
DELETES = lambda backend: [row for row in backend.calls if row[0] == "SetFileInformationByHandle"]
CREATE_NEW = lambda backend, path: [row for row in backend.calls
                                    if row[0] == "CREATE_NEW" and row[1] == path]
STARTS = lambda backend: [row[1] for row in backend.calls if row[0] == "StartServiceW"]


class Shim:
    """monkeypatch stand-in so these units also run under a plain interpreter."""

    _MISSING = object()

    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value, raising=True):
        self._undo.append((target, name, getattr(target, name, self._MISSING)))
        setattr(target, name, value)

    def undo(self):
        for target, name, previous in reversed(self._undo):
            if previous is self._MISSING:
                delattr(target, name)
            else:
                setattr(target, name, previous)
        self._undo.clear()


def guarded(patch):
    """No host SDK, process, socket or module retention list may be touched."""
    def refused(*args, **kwargs):
        raise AssertionError("SOFTWARE_ONLY: actual SDK/process/network prohibited")
    patch.setattr(C, "WinDLL", refused, raising=False)
    patch.setattr(subprocess, "Popen", refused)
    patch.setattr(subprocess, "run", refused)
    patch.setattr(socket, "create_connection", refused)
    patch.setattr(b, "_retained", [])
    patch.setattr(b, "_retained_companions", [])
    patch.setattr(n, "host_domains", lambda: dict(HOST))
    patch.setattr(lc, "_lifecycle_wait", lambda seconds: None)


class LedgerWindows(LifecycleScm, BrokerWindows):
    """Broker materialization whose ledger subtree is also a real directory.

    Only the broker state directory and its two approved children are real
    objects; the rest of the install tree stays virtual.  The journal names them
    with the frozen broker-config string the running service will use, so each
    scenario runs inside a private root where that string resolves, and this
    backend keeps the model row and the real bytes equal in both directions.
    """

    def __init__(self, source, server_bytes, sids, real_root, state_model):
        super().__init__(source, server_bytes, sids)
        self.real_root, self.state_model = real_root, state_model

    def real_path(self, model_path):
        if model_path == self.state_model:
            return os.path.join(self.real_root, model_path)
        head, _sep, name = model_path.rpartition("\\")
        if head == self.state_model:
            return os.path.join(self.real_root, self.state_model, name)
        return None

    def _sync_row_from_real(self, model_path):
        row = self.tree.get(model_path)
        if row is None or row["directory"]:
            return
        real = self.real_path(model_path)
        if real is None:
            return
        with open(real, "rb") as handle:
            row["data"] = handle.read()

    def _mkdir(self, path, sd):
        result = super()._mkdir(path, sd)
        if result and path == self.state_model:
            os.mkdir(self.real_path(path))
        return result

    def _create_or_open(self, path, access, share, security, creation, flags, template):
        real = self.real_path(path)
        if creation == 1 and real is not None:
            if getattr(self, "race_into", None) == path:
                # Fixture-only race injection: another creator places its object
                # after the owner's parent inventory proof and before its create.
                with open(real, "wb") as handle:
                    handle.write(self.race_bytes)
                self.calls.append(("REAL_RACE_INJECTED", path))
            # Occupied in either view is occupied: a foreign or racing creator is
            # refused by CREATE_NEW and leaves nothing behind in either view.
            if path in self.tree or os.path.exists(real):
                self.error = 183
                return INVALID
            try:
                descriptor = os.open(real, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                self.calls.append(("REAL_CREATE_NEW_RACE", path))
                self.error = 183
                return INVALID
            os.close(descriptor)
        return super()._create_or_open(path, access, share, security, creation, flags, template)

    def _flush(self, arg):
        result = super()._flush(arg)
        path = self.target(arg)
        real = self.real_path(path)
        if real is not None and not self.tree[path]["directory"]:
            with open(real, "wb") as handle:
                handle.write(self.tree[path]["data"])
                handle.flush()
                os.fsync(handle.fileno())
        return result

    def _close(self, arg):
        kind, value, _closed, *tail = self.handles[arg.value]
        file_handle = kind == "file" and isinstance(value, str)
        real = self.real_path(value) if file_handle else None
        was_directory = bool(self.tree.get(value, {}).get("directory")) if real else False
        result = super()._close(arg)
        if real is not None and "delete_pending" in tail:
            (os.rmdir if was_directory else os.unlink)(real)
        return result

    def image(self, handle, path, directory):
        if directory is False:
            self._sync_row_from_real(path)
        return super().image(handle, path, directory)

    def read(self, handle, size):
        self._sync_row_from_real(self.target(handle.arg()))
        return super().read(handle, size)

    def names(self, path):
        """A real-backed directory also reports what really sits inside it.

        Every inventory proof (the chain's parent proof, the runtime-child
        observation, the extra-child refusal) then sees another creator's object
        even when this Bootstrap never recorded it, the way FindFirstFileW does.
        """
        found = super().names(path)
        real = self.real_path(path)
        if real is not None and os.path.isdir(real):
            found = found | set(os.listdir(real))
        return found


class LedgerIdentity:
    """The journal's identity/ACL seams, answered from the audited model rows.

    The native identity API is refused offline (WinDLL is blocked), so the
    fixture answers with the FILE_ID_INFO pair, descriptor and DACL that the
    original owner created and re-proved, for the same objects the journal names.
    No identity tuple is invented here: each value is read back from the object.
    """

    def __init__(self, backend):
        self.backend = backend
        self.closed = []

    def _row(self, path):
        key = str(path).replace("/", "\\")
        row = self.backend.tree.get(key)
        if row is None:
            raise LookupError("no audited ledger object behind " + key)
        return key, row

    def _identity(self, key, row):
        return (row["identity"][0], row["identity"][1], 0x80, key)

    def open_pinned_handle(self, path):
        key, row = self._row(path)
        return ("pin", key), self._identity(key, row)

    def identity_from_handle(self, handle):
        return self._identity(handle[1], self.backend.tree[handle[1]])

    def file_identity(self, path):
        key, row = self._row(path)
        return self._identity(key, row)

    def file_security_sha256(self, path):
        return canonical_security_descriptor_sha256(self._row(path)[1]["sd"])

    def security_acl(self, path):
        decoded = b.decode_sd(self._row(path)[1]["sd"])
        return {"owner": decoded["owner"], "group": decoded["group"], "dacl_present": True,
                "aces": [[kind, mask, flags, sid] for kind, flags, mask, sid in decoded["aces"]]}

    def close_pinned_handle(self, handle):
        self.closed.append(handle)


def journal_arguments(original):
    """Exactly what service_main_for passes for this materialized profile."""
    document = json.loads(dict(original._configuration.resolved.files)[m.BROKER_CONFIG_PATH])
    profile = parsed_profile(original).host_resource_profile
    assert original._configuration.broker_profile_sha256 == profile.sha256
    return {"state_directory": document["state_directory"],
            "state_directory_security_descriptor_sha256":
                document["state_directory_security_descriptor_sha256"],
            "profile_sha256": profile.sha256,
            "allowed_writer_sids": (broker.LOCAL_SYSTEM_SID,
                                    original._configuration.broker["identity_sid"]),
            "forbidden_writer_sids": (original._configuration.service_sid,)}


def open_journal(original, backend):
    return JOURNAL(identity_api=LedgerIdentity(backend), **journal_arguments(original))


def bootstrap_code(action, code):
    try:
        action()
    except b.BootstrapError as exc:
        assert exc.code == code, (exc.code, code)
        return exc
    raise AssertionError("expected BootstrapError " + code)


def broker_code(action, code):
    try:
        action()
    except broker.WindowsBrokerError as exc:
        assert exc.code == code, (exc.code, code)
        return exc
    raise AssertionError("expected WindowsBrokerError " + code)


def installed(patch, root):
    """install -> handoff -> companion install; nothing started, stop route modeled.

    The native identity API is refused offline, so the fixture substitutes its
    model-backed reader for the whole unit.
    """
    doc, source, server = broker_doc(state_relative=STATE_RELATIVE)
    plan = b.parse_plan(b.canonical(doc))
    state_model = ntpath.join(plan.prefix, STATE_RELATIVE)
    backend = LedgerWindows(source, server, {plan.service_name: SERVICE_SID,
                                             BROKER_SERVICE: BROKER_SID}, root, state_model)
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    raw, _doc = plan_for_companion(original)
    original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    runtime_owner(backend)
    model_admission_channel(original, backend)  # models ordering, not authenticated IPC
    patch.setattr(broker, "CtypesBrokerIdentityApi", lambda: LedgerIdentity(backend))
    return original, plan, backend, raw, state_model


def run_service(backend, name):
    """SOFTWARE_ONLY SCM report: running, with a real process id."""
    row = backend.services[name]
    backend._set_status(row, 4, row["status"][2], 0, 0, 0, 0, 4321)


def stop_service(backend, name):
    row = backend.services[name]
    backend._set_status(row, 1, row["status"][2], 0, 7, 0, 0, 0)


def stopped_with_accept_stop(backend, name):
    """Microsoft's ServiceMain sample still reports SERVICE_ACCEPT_STOP once stopped."""
    row = backend.services[name]
    backend._set_status(row, 1, 5, 0, 7, 0, 0, 0)


def real_of(backend, model_path):
    return backend.real_path(model_path)


def read_real(root, backend, model_path):
    with open(real_of(backend, model_path), "rb") as handle:
        return handle.read()


def case(patch, workspace, body):
    guarded(patch)
    root = os.path.join(str(workspace), "real")
    os.makedirs(root)
    previous = os.getcwd()
    os.chdir(root)
    try:
        body(root)
    finally:
        os.chdir(previous)


def first_index(backend, predicate):
    return next(index for index, row in enumerate(backend.calls) if predicate(row))


def bootstrap_any(action, codes):
    """Refusal only as a set when the owner state decides which gate answers first."""
    try:
        action()
    except b.BootstrapError as exc:
        assert exc.code in codes, (exc.code, sorted(codes))
        return exc
    raise AssertionError("expected one of " + ", ".join(sorted(codes)))


def sc_creation_evidence_with_fail_closed_completion(patch, root):
    """A failed completion proof retains the actual created objects without replay."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    claim_model, marker_model = ntpath.join(state_model, CLAIM), ntpath.join(state_model, MARKER)
    assert os.listdir(real_of(backend, state_model)) == []

    def failed_open(_journal):
        raise broker.WindowsBrokerError("HOST_BROKER_JOURNAL_UNAVAILABLE",
                                        "fixture: normal verification open failed",
                                        safe_retry=False, stage="execution")
    patch.setattr(JOURNAL, "_open", failed_open)
    exc = bootstrap_code(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), "LEDGER_VERIFY_OPEN_FAILED")
    assert isinstance(exc.__cause__, broker.WindowsBrokerError)
    assert exc.__cause__.code == "HOST_BROKER_JOURNAL_UNAVAILABLE"
    assert original.state == "UNKNOWN" and original.owner.uncertain
    # Creation is real and exclusive, and it is the object the schema landed in.
    assert len(CREATE_NEW(backend, claim_model)) == 1 and len(CREATE_NEW(backend, marker_model)) == 1
    assert read_real(root, backend, claim_model)[:16] == b"SQLite format 3\x00"
    assert len(read_real(root, backend, claim_model)) > 0
    binding = json.loads(read_real(root, backend, marker_model).decode("utf-8"))
    assert binding["schema"] == JOURNAL.PROVISION_SCHEMA and binding["claim_file"] == CLAIM
    assert (binding["volume_serial"], binding["file_id"]) == tuple(backend.tree[claim_model]["identity"])
    assert binding["profile_sha256"] == original._configuration.broker_profile_sha256
    assert binding["provision_generation"] == 1
    handles = original._runtime_child_handles
    assert not handles[(STATE_RELATIVE, CLAIM)].closed and not handles[(STATE_RELATIVE, MARKER)].closed
    assert list(original._runtime_child_proofs) == [(STATE_RELATIVE, CLAIM), (STATE_RELATIVE, MARKER)]
    # An incomplete owner never re-provisions and never starts a broker.
    bootstrap_any(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), {"LEDGER_PARTIAL", "OWNER_UNKNOWN", "ORIGINAL_OWNER"})
    bootstrap_any(lambda: original.start_installed_services(
        approved_plan_sha256=plan.sha256,
        approved_companion_plan_sha256=b.digest(companion_raw)),
        {"LEDGER_PARTIAL", "OWNER_UNKNOWN", "ORIGINAL_OWNER"})
    assert STARTS(backend) == []
    bootstrap_any(original.restore, {"ORIGINAL_OWNER", "OWNER_UNKNOWN"})
    assert not DELETES(backend)
    for path in (claim_model, marker_model, state_model):
        assert os.path.exists(real_of(backend, path)) and path in backend.tree


def sc_start_gate_runs_the_chain_before_any_broker_start(patch, root):
    """Production call site: Bootstrap.start_installed_services reaches the chain."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    host_effect_probe(original, backend)  # explicit software-only host witness
    claim_model = ntpath.join(state_model, CLAIM)
    assert original._ledger_provision is None
    report = original.start_installed_services(
        approved_plan_sha256=plan.sha256,
        approved_companion_plan_sha256=b.digest(companion_raw))
    assert report["lifecycle"] == "RUNNING"
    assert original._ledger_provision is not None
    # The audited create ran inside the start route, ahead of any service handle.
    assert len(CREATE_NEW(backend, claim_model)) == 1
    assert created_before_start(backend, claim_model)
    assert STARTS(backend) == [BROKER_SERVICE, plan.service_name] and not DELETES(backend)
    assert os.path.exists(real_of(backend, claim_model))


def created_before_start(backend, claim_model):
    try:
        created = first_index(backend, lambda row: row[0] == "CREATE_NEW" and row[1] == claim_model)
    except StopIteration:
        return False
    try:
        started = first_index(backend, lambda row: row[0] == "StartServiceW")
    except StopIteration:
        return True
    return created < started


def sc_occupied_ledger_directory_refused(patch, root):
    """A foreign pair with exactly the approved names and DACLs is never adopted."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    claim_model, marker_model = ntpath.join(state_model, CLAIM), ntpath.join(state_model, MARKER)
    approved = original._configuration.runtime_mutable[STATE_RELATIVE]["children"]
    for model_path, data in ((claim_model, b"foreign claim table"),
                             (marker_model, b'{"schema":"foreign/1"}\n')):
        backend.add(model_path, False, data, sd=approved[ntpath.basename(model_path)])
        with open(real_of(backend, model_path), "wb") as handle:
            handle.write(data)
    bootstrap_code(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), "LEDGER_CHILD_INVENTORY")
    assert original._runtime_child_proofs == {} and original.owner.uncertain is False
    assert not CREATE_NEW(backend, claim_model) and not DELETES(backend)
    assert backend.tree[claim_model]["data"] == b"foreign claim table"
    assert read_real(root, backend, claim_model) == b"foreign claim table"
    bootstrap_code(lambda: original.start_installed_services(
        approved_plan_sha256=plan.sha256,
        approved_companion_plan_sha256=b.digest(companion_raw)), "RUNTIME_CHILD_UNPROVEN")
    assert STARTS(backend) == []
    bootstrap_code(original.restore, "RUNTIME_CHILD_UNPROVEN")
    assert not DELETES(backend)
    for model_path in (claim_model, marker_model):
        assert model_path in backend.tree and os.path.exists(real_of(backend, model_path))


def sc_creation_race_by_another_creator(patch, root):
    """Real CREATE_NEW loses to another creator: refusal, no adoption, no effect."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    claim_model = ntpath.join(state_model, CLAIM)
    backend.race_into, backend.race_bytes = claim_model, b"another creator won"
    bootstrap_code(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), "SDK_KNOWN_FAILURE")
    assert original._runtime_child_proofs == {}
    assert read_real(root, backend, claim_model) == b"another creator won"
    assert claim_model not in backend.tree and not DELETES(backend)
    bootstrap_code(lambda: original.start_installed_services(
        approved_plan_sha256=plan.sha256,
        approved_companion_plan_sha256=b.digest(companion_raw)), "RUNTIME_CHILD_UNPROVEN")
    assert STARTS(backend) == []
    # The object the race left behind is not this owner's, so its parent directory
    # cannot be cleaned: the inventory proof names a child with no creation proof
    # and refuse-before-destructive keeps every object in place.
    bootstrap_code(original.restore, "RUNTIME_CHILD_UNPROVEN")
    assert os.path.exists(real_of(backend, claim_model)) and not DELETES(backend)


def sc_incomplete_schema_initialization(patch, root):
    """A pinned-schema failure keeps the created child and never completes the chain."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    claim_model = ntpath.join(state_model, CLAIM)

    def refused(self, marker):
        raise RuntimeError("fixture: pinned broker schema initialization refused")
    patch.setattr(JOURNAL, "_open_db", refused)
    bootstrap_code(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), "LEDGER_SCHEMA_INIT_FAILED")
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert list(original._runtime_child_proofs) == [(STATE_RELATIVE, CLAIM)]
    assert os.path.getsize(real_of(backend, claim_model)) == 0
    assert os.listdir(real_of(backend, state_model)) == [CLAIM]
    bootstrap_any(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), {"LEDGER_PARTIAL", "OWNER_UNKNOWN", "ORIGINAL_OWNER"})
    bootstrap_any(lambda: original.start_installed_services(
        approved_plan_sha256=plan.sha256,
        approved_companion_plan_sha256=b.digest(companion_raw)),
        {"LEDGER_PARTIAL", "OWNER_UNKNOWN", "ORIGINAL_OWNER"})
    assert STARTS(backend) == [] and not DELETES(backend)
    bootstrap_any(original.restore, {"ORIGINAL_OWNER", "OWNER_UNKNOWN"})
    assert os.path.exists(real_of(backend, claim_model))


def sc_state_descriptor_pin_drift_refuses_before_any_create(patch, root):
    original, _plan, backend, _raw, state_model = installed(patch, root)
    claim_model = ntpath.join(state_model, CLAIM)
    backend.tree[state_model]["sd"] = BROADER_CHILD_SD
    exc = bootstrap_any(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), {"LEDGER_STATE_PIN", "TREE_DRIFT"})
    assert not CREATE_NEW(backend, claim_model) and not DELETES(backend)
    assert not os.path.exists(real_of(backend, claim_model))


def sc_ledger_child_acl_gate_refuses_a_broadened_binding(patch, root):
    """The created pair passes; a binding DACL admitting Administrators does not."""
    original, _plan, backend, _raw, state_model = installed(patch, root)
    marker_model = ntpath.join(state_model, MARKER)
    original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
    arguments = journal_arguments(original)
    def gate(model_path):
        acl = LedgerIdentity(backend).security_acl(model_path)
        broker.verify_ledger_acl(acl, allowed_writers=arguments["allowed_writer_sids"],
                                 forbidden_writers=arguments["forbidden_writer_sids"])
    gate(ntpath.join(state_model, CLAIM))
    gate(marker_model)
    backend.tree[marker_model]["sd"] = BROADER_CHILD_SD
    broker_code(lambda: gate(marker_model), "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED")


def sc_journal_opens_only_with_appropriate_container_acl(patch, root):
    """Approved inherited ACEs are allowed on the directory, never on files."""
    original, _plan, backend, _raw, state_model = installed(patch, root)
    original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
    journal = open_journal(original, backend)
    journal.close()
    acl = LedgerIdentity(backend).security_acl(state_model)
    arguments = journal_arguments(original)
    broker.verify_ledger_acl(acl, allowed_writers=arguments["allowed_writer_sids"],
                             forbidden_writers=arguments["forbidden_writer_sids"], container=True)
    broker_code(lambda: broker.verify_ledger_acl(
        acl, allowed_writers=arguments["allowed_writer_sids"],
        forbidden_writers=arguments["forbidden_writer_sids"], container=False),
        "HOST_BROKER_ACE_FLAGS_UNVERIFIED")


def sc_swapped_claim_after_completion(patch, root):
    """Same name and same approved DACL, different object: the creation proof refuses."""
    original, _plan, backend, _raw, state_model = installed(patch, root)
    claim_model = ntpath.join(state_model, CLAIM)
    approved = original._configuration.runtime_mutable[STATE_RELATIVE]["children"][CLAIM]
    original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
    proof = original._runtime_child_proofs[(STATE_RELATIVE, CLAIM)]
    del backend.tree[claim_model]
    backend.add(claim_model, False, b"swapped-in foreign ledger", sd=approved)
    with open(real_of(backend, claim_model), "wb") as handle:
        handle.write(b"swapped-in foreign ledger")
    bootstrap_code(original.restore, "RUNTIME_CHILD_DRIFT")
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert not DELETES(backend)
    assert backend.tree[claim_model]["identity"] != proof
    assert os.path.exists(real_of(backend, claim_model))


def sc_full_ledger_acceptance_flow(patch, root):
    """Provisioning -> normal journal use -> stopped restore, software fixture only."""
    original, plan, backend, companion_raw, state_model = installed(patch, root)
    claim_model, marker_model = ntpath.join(state_model, CLAIM), ntpath.join(state_model, MARKER)
    node_count = len(original.nodes)
    original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
    assert original._ledger_provision is not None

    journal = open_journal(original, backend)
    key = journal.claim_key("admission-1", "loopback.write", 0, "a" * 64)
    assert journal.claim(key, admission_id="admission-1", op="loopback.write", step_index=0) is True
    assert journal.claim(key, admission_id="admission-1", op="loopback.write", step_index=0) is False
    journal.finish(key, "DONE", observed_resource_sha256="b" * 64)
    assert journal.observed_resource(key) == ("DONE", "b" * 64)
    journal.close()
    reopened = open_journal(original, backend)
    assert reopened.state_of(key) == "DONE"
    assert reopened.claim(key, admission_id="admission-1", op="loopback.write", step_index=0) is False
    reopened.close()
    bootstrap_code(lambda: original.provision_broker_claim_ledger(
        identity_api=LedgerIdentity(backend)), "LEDGER_NO_REPEAT")

    run_service(backend, plan.service_name)
    run_service(backend, BROKER_SERVICE)
    stop_service(backend, plan.service_name)
    stop_service(backend, BROKER_SERVICE)
    assert original.restore()["state"] == "RESTORED"
    assert len(DELETES(backend)) == node_count + 2
    assert {row[1] for row in DELETES(backend)} >= {claim_model, marker_model}
    assert {(row[0], row[1]) for row in original._runtime_children_cleaned} == {
        (STATE_RELATIVE, CLAIM), (STATE_RELATIVE, MARKER)}
    for row in original._runtime_children_cleaned:
        assert row[2] == original._runtime_child_proofs[(row[0], row[1])]
    for path in (claim_model, marker_model, state_model):
        assert not os.path.exists(real_of(backend, path)) and path not in backend.tree
    assert os.listdir(root) == []
    broker_code(lambda: open_journal(original, backend), "HOST_BROKER_JOURNAL_UNAVAILABLE")
    assert len(CREATE_NEW(backend, claim_model)) == 1


# The protected-directory pin property is asserted on the route that actually
# installs and hands off, not by calling one backend helper: see
# tests/test_windows_bootstrap_directory_pins.py.  A direct call here would keep
# green a branch no production transition ever takes.


def test_ledger_bootstrap_and_broker_pins_obey_bidirectional_windows_sharing(monkeypatch, tmp_path):
    """Broker pins must actually deny rename and coexist with the owner handle.

    Under MS-FSA, a metadata-only open is exempt from the data/delete share
    checks and cannot be used as a delete-denying pin. Capture the production
    CreateFileW arguments first; only then apply the existing bidirectional
    model to a share-counted open. This remains SOFTWARE_ONLY evidence.
    """
    observed = {}
    native = object.__new__(broker.CtypesBrokerIdentityApi)

    def capture_create(_path, access, share, *_rest):
        observed.update(access=access, share=share)
        return 123

    native._fn = {"CreateFileW": capture_create}
    native._ancestor_chain_is_plain = lambda _path: None
    native.identity_from_handle = lambda _handle: (1, 2, 0x80, "pinned")
    native.open_pinned_handle(r"C:\fixture\claim.sqlite3")
    # Read/execute data are share-counted; GENERIC_* are mapped by Windows.
    assert observed["access"] & (0xA0000000 | 0x21), (
        "FILE_READ_ATTRIBUTES alone does not participate in Windows share checks; "
        "it cannot deny rename/delete")
    assert not observed["access"] & (0x50000000 | 0x00010006), (
        "an identity pin must not acquire write or delete authority")
    assert not observed["share"] & broker.FILE_SHARE_DELETE
    original_open = LedgerIdentity.open_pinned_handle

    def open_with_share_contract(self, path):
        key, _row = self._row(path)
        for old_path, old_access, old_share in self.backend.file_opens.values():
            if old_path == key and sharing_conflict(
                    observed["access"], observed["share"], old_access, old_share):
                raise OSError("SOFTWARE_ONLY: ERROR_SHARING_VIOLATION on broker pin")
        return original_open(self, path)

    monkeypatch.setattr(LedgerIdentity, "open_pinned_handle", open_with_share_contract)

    def body(root):
        original, _plan, backend, _raw, _state = installed(monkeypatch, root)
        original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
        journal = open_journal(original, backend)
        journal.close()

    case(monkeypatch, tmp_path, body)


def test_ledger_schema_init_coexists_with_sqlite_windows_vfs_sharing(monkeypatch, tmp_path):
    """Model standard SQLite Win32 rw open against the owner's retained handles.

    SQLite's standard Windows VFS uses GENERIC_READ|GENERIC_WRITE and
    FILE_SHARE_READ|FILE_SHARE_WRITE for its main database. The target Windows
    build's exact VFS and native behavior remain unverified here.
    """
    import sqlite3
    real_connect = sqlite3.connect

    def body(root):
        original, _plan, backend, _raw, state_model = installed(monkeypatch, root)
        claim_path = ntpath.join(state_model, CLAIM)
        sqlite_open_attempts = []

        def modeled_sqlite_open(*args, **kwargs):
            sqlite_open_attempts.append(1)
            for old_path, old_access, old_share in backend.file_opens.values():
                if old_path == claim_path and sharing_conflict(
                        0xC0000000, 3, old_access, old_share):
                    raise sqlite3.OperationalError("SOFTWARE_ONLY: Windows VFS sharing conflict")
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", modeled_sqlite_open)
        original.provision_broker_claim_ledger(identity_api=LedgerIdentity(backend))
        assert sqlite_open_attempts

    case(monkeypatch, tmp_path, body)


def lifecycle_pair_case(patch, root, body):
    """Lifecycle pair with no broker profile: the ledger gate is honestly absent."""
    original, plan, backend, companion_raw = pair()
    body(original, plan, backend, companion_raw)


def sc_stopped_report_with_accept_stop_after_a_proven_run(patch, root):
    """Owner-proven start+stop: a stopped report that keeps SERVICE_ACCEPT_STOP set is drift-free.

    The lifecycle projection binds state/pid to the recorded liveness and tolerates
    the runtime counters Windows itself changes (controls included); the pinned-only
    projection still reports the difference, so the tolerance comes from the owner's
    run/stop witness and not from a relaxed pin.
    """
    def body(original, plan, backend, companion_raw):
        original.start_installed_services(approved_plan_sha256=plan.sha256,
                                          approved_companion_plan_sha256=b.digest(companion_raw))
        original.stop_installed_services(approved_plan_sha256=plan.sha256,
                                         approved_companion_plan_sha256=b.digest(companion_raw))
        for name in (plan.service_name, COMPANION):
            stopped_with_accept_stop(backend, name)
        assert original._lifecycle["phase"] == "STOPPED" and original._lifecycle_exit_proven()
        primary = backend.service_image(original.service)
        assert (primary["state"], primary["pid"]) == (1, 0)
        assert b.service_image_pinned_drift(primary, original.service_image) == ["status"]
        assert b.liveness_drift(primary, original.service_image,
                                original._lifecycle["primary"]) == []
        assert original.compare_installed_services()["operation"] == "VERIFIED"
        # The stopped broker service itself restores under the same comparison:
        # a controls-only report difference never becomes SERVICE_DRIFT once this
        # owner proved the run and the exit.
        assert original._companion.restore()["state"] == "RESTORED"
        assert COMPANION not in backend.services
    lifecycle_pair_case(patch, root, body)


def sc_never_started_accept_stop_is_a_foreign_start_witness(patch, root):
    """Without an owner run/stop witness the same report stays refused, fail-closed."""
    def body(original, plan, backend, companion_raw):
        for name in (plan.service_name, COMPANION):
            stopped_with_accept_stop(backend, name)
        assert original._lifecycle["phase"] == "NEVER"
        bootstrap_code(original.restore, "SERVICE_DRIFT")
        assert original.state == "UNKNOWN" and not DELETES(backend)
        assert plan.service_name in backend.services and COMPANION in backend.services
    lifecycle_pair_case(patch, root, body)


ACTIVE_SCENARIOS = {
    "creation_evidence": sc_creation_evidence_with_fail_closed_completion,
    "start_gate_reaches_chain": sc_start_gate_runs_the_chain_before_any_broker_start,
    "occupied_ledger": sc_occupied_ledger_directory_refused,
    "creation_race": sc_creation_race_by_another_creator,
    "incomplete_schema": sc_incomplete_schema_initialization,
    "state_pin_drift": sc_state_descriptor_pin_drift_refuses_before_any_create,
    "child_acl_gate": sc_ledger_child_acl_gate_refuses_a_broadened_binding,
    "journal_container_acl": sc_journal_opens_only_with_appropriate_container_acl,
    "stopped_accept_stop": sc_stopped_report_with_accept_stop_after_a_proven_run,
    "never_started_accept_stop": sc_never_started_accept_stop_is_a_foreign_start_witness}

@pytest.mark.parametrize("name", sorted(ACTIVE_SCENARIOS))
def test_broker_ledger_provisioning_chain(name, monkeypatch, tmp_path):
    case(monkeypatch, tmp_path, lambda root: ACTIVE_SCENARIOS[name](monkeypatch, root))


COMPLETION_SCENARIOS = {"full_acceptance_flow": sc_full_ledger_acceptance_flow,
                        "swapped_claim_after_completion": sc_swapped_claim_after_completion}


@pytest.mark.parametrize("name", sorted(COMPLETION_SCENARIOS))
def test_ledger_chain_completion_and_tamper_refusal(name, monkeypatch, tmp_path):
    case(monkeypatch, tmp_path, lambda root: COMPLETION_SCENARIOS[name](monkeypatch, root))


SCENARIOS = dict(ACTIVE_SCENARIOS)
SCENARIOS.update(COMPLETION_SCENARIOS)

