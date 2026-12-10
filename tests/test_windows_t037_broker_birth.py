"""Durable per-birth launch admission: mint guards, store lifecycle, broker lineage.

Every check drives the production OperationStore, broker server, claim ledger
and admission authority.  Only the OS identity/handle queries and the
in-process Session-0 desktop backend are the shared stand-ins from
test_windows_t037_privileged_broker; no birth authority is simulated - each
one is a committed OperationStore row the broker reads back on its own.
Close is fail closed by design: the store never trusts caller-supplied exit
evidence, and only a DONE desktop.settle claim in the broker claim journal -
written by the broker after it proved the child exit on its own retained
handle - can authorize a superseding birth.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import sqlite3
import subprocess
from pathlib import Path

import pytest

from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import (LAUNCH_BIRTH_ABANDONED_EVENT,
                                         LAUNCH_BIRTH_CLOSED_EVENT, OperationStore)
from comsol_mcp._w26_os_resources import ResourcePolicyError
from comsol_mcp._windows_t037_broker_birth import (
    OperationStoreLaunchAdmissionAuthority, argv_sha256, command_line_sha256)
from comsol_mcp._windows_t037_privileged_broker import (
    BrokerEffectClaimJournal, LOCAL_SYSTEM_SID, SoftwareBrokerTransport,
    BrokerEffectUnknown, WindowsHostBrokerClient, WindowsHostBrokerServer,
    WindowsBrokerError, launch_birth_admission_sha256)
from comsol_mcp._windows_t037_primary import OriginalBirthPreparation
from tests.test_windows_host_change import SERVER_PATH, SERVICE_SID
from tests.test_windows_t037_privileged_broker import (
    BROKER_BIRTH, BROKER_BIRTH_HEX, BROKER_NAME, BROKER_PID, BROKER_SID, CLIENT_PID, LEDGER_WRITERS,
    STATE_PIN, STORE_PIN, FakeAclIdentity, FakeBackend, _profile_with_broker)

PROFILE = _profile_with_broker()
PROFILE_SHA = PROFILE.sha256
PROJECT_ID = PROFILE.project_id
HOST_ID = PROFILE.host_id
QUALIFICATION_ADMISSION = "adm-qualification"
QUALIFICATION_PLAN = "e" * 64
START_HASH = "a" * 64
CONNECT_HASH = "b" * 64
APPLY_HASH = "d" * 64
SERVER_ARGV = [SERVER_PATH, "-port", "2040"]
SERVER_FLAGS = 0x4 | 0x400 | 0x80000


def _image(role: str) -> str:
    return next(item.path for item in PROFILE.launch_images if item.role == role)


WORKER_ARGV = [_image("worker"), "-worker"]
ERROR_CODES = (ResourcePolicyError, WindowsBrokerError, ExecutionContractError)


def _refused(action, code: str) -> None:
    with pytest.raises(ERROR_CODES) as caught:
        action()
    assert getattr(caught.value, "code", None) == code, str(caught.value)


@pytest.fixture
def birth_store(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    try:
        yield store
    finally:
        store.close()


def _operations(store, operation_id, operation, status, metadata, request_hash):
    store.db.execute(
        "INSERT INTO operations(operation_id,request_id,idempotency_key,request_hash,"
        "operation,status,metadata) VALUES(?,?,?,?,?,?,?)",
        (operation_id, "req-" + operation_id, "idem-" + operation_id, request_hash,
         operation, status, json.dumps(metadata)))
    store.db.execute("INSERT INTO jobs(job_id,operation_id,status) VALUES(?,?,?)",
                     ("job-" + operation_id, operation_id, status))
    return "job-" + operation_id


def _admission(store, admission_id, operation_id, job_id, plan_sha256, state,
               profile_sha256=PROFILE_SHA):
    store.db.execute(
        "INSERT INTO host_control_admissions(admission_id,operation_id,job_id,project_id,"
        "host_id,root_identity_json,profile_sha256,plan_sha256,phase,"
        "authorization_ref_sha256,scope_sha256,baseline_json,baseline_sha256,state)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (admission_id, operation_id, job_id, PROJECT_ID, HOST_ID,
         json.dumps(PROFILE.root.as_dict()), profile_sha256, plan_sha256, "APPLY",
         hashlib.sha256(("authz:" + admission_id).encode("utf-8")).hexdigest(),
         "1" * 64, "{}", "2" * 64, state))


def _qualification(store, *, plan_sha256=QUALIFICATION_PLAN, state="APPLIED",
                   status="RUNNING", metadata=None, operation_id="op-apply",
                   admission_id=QUALIFICATION_ADMISSION):
    """One committed host.change.apply operation/job plus its APPLY admission."""
    if metadata is None:
        metadata = {"host_control": {"admission_id": admission_id,
                                     "plan_sha256": plan_sha256}}
    job_id = _operations(store, operation_id, "host.change.apply", status, metadata,
                         APPLY_HASH)
    _admission(store, admission_id, operation_id, job_id, plan_sha256, state)
    return job_id


def _start(store, *, session_id="session-1", runtime_id="runtime-1", status="RUNNING",
           qualification_admission=QUALIFICATION_ADMISSION, operation_id="op-start"):
    metadata = {"project_id": PROJECT_ID, "session_id": session_id,
                "runtime_id": runtime_id}
    if qualification_admission is not None:
        metadata["qualification_admission_id"] = qualification_admission
    return _operations(store, operation_id, "session.start", status, metadata, START_HASH)


def _connect(store, *, session_id="session-1", runtime_id="runtime-1", status="RUNNING",
             operation_id="op-connect"):
    metadata = {"project_id": PROJECT_ID, "session_id": session_id,
                "runtime_id": runtime_id, "endpoint": {"host": "127.0.0.1", "port": 2040}}
    return _operations(store, operation_id, "session.connect", status, metadata, CONNECT_HASH)


def _record(store, *, purpose="PROJECT", operation_id="op-start", job_id="job-op-start",
            session_id="session-1", runtime_id="runtime-1", role="server",
            command=None, authorization_operation_id=None, authorization_job_id=None):
    return store.record_launch_birth_admission(
        purpose=purpose, operation_id=operation_id, job_id=job_id,
        profile_sha256=PROFILE_SHA, project_id=PROJECT_ID, host_id=HOST_ID,
        session_id=session_id, runtime_id=runtime_id, role=role,
        command=(list(SERVER_ARGV) if command is None else command),
        authorization_operation_id=authorization_operation_id,
        authorization_job_id=authorization_job_id)


def _authority(store, *, profile=PROFILE, settlement_journal=None):
    identity = FakeAclIdentity(profile)
    authority = OperationStoreLaunchAdmissionAuthority(
        profile, store_path=str(store.path),
        store_security_descriptor_sha256=STORE_PIN,
        allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
        forbidden_writer_sids=(BROKER_SID,), identity_api=identity,
        settlement_journal=settlement_journal)
    return identity, authority


def _verify(authority, birth, *, op="desktop.create", payload=None):
    return authority.verify_launch_admission(
        admission_id="birth:" + birth["birth_sha256"][:32], phase="LAUNCH",
        plan_sha256=PROFILE.sha256, profile_sha256=PROFILE.sha256, op=op,
        payload={"birth_binding_sha256": birth["birth_sha256"]}
        if payload is None else payload,
        session={"client_pid": CLIENT_PID})


def _launch_payload(command=None, *, desktop_id="d" * 24, application_path=None,
                    working_directory=None):
    command = list(SERVER_ARGV if command is None else command)
    line = subprocess.list2cmdline(command)
    return {"desktop_id": desktop_id,
            "application_path": command[0] if application_path is None else application_path,
            "command_line": line,
            "command_line_sha256": hashlib.sha256(line.encode("utf-16-le")).hexdigest(),
            "environment": [], "creation_flags": SERVER_FLAGS,
            "working_directory": (ntpath.dirname(SERVER_PATH) if working_directory is None
                                  else working_directory),
            "stdio_handles": [], "token_handle": 777}


def test_store_mints_one_single_use_digest_per_birth(birth_store):
    _qualification(birth_store)
    _start(birth_store)
    first = _record(birth_store)
    assert first["birth_sequence"] == 1
    assert first["root_operation"] == "session.start"
    assert first["request_hash"] == START_HASH
    assert first["plan_sha256"] == QUALIFICATION_PLAN
    assert first["host_admission_id"] == QUALIFICATION_ADMISSION
    assert first["birth_state"] == "PENDING"
    assert first["birth_sha256"] == launch_birth_admission_sha256(
        operation_id="op-start", job_id="job-op-start", request_hash=START_HASH,
        birth_sequence=1, role="server", argv_sha256=argv_sha256(SERVER_ARGV),
        profile_sha256=PROFILE_SHA)
    assert first["command_line_sha256"] == command_line_sha256(SERVER_ARGV)
    second = _record(birth_store, role="worker", command=WORKER_ARGV)
    assert second["birth_sequence"] == 2
    assert second["birth_sha256"] != first["birth_sha256"]
    row = birth_store.db.execute(
        "SELECT * FROM launch_birth_admissions WHERE birth_sha256=?",
        (first["birth_sha256"],)).fetchone()
    assert row["birth_state"] == "PENDING" and row["close_event_id"] is None
    assert row["application_path"] == SERVER_PATH
    _refused(lambda: _record(birth_store), "LAUNCH_BIRTH_PENDING_UNRESOLVED")
    _refused(lambda: _record(birth_store, role="launcher"), "LAUNCH_BIRTH_INVALID")
    _refused(lambda: _record(birth_store, purpose="PROJECT", operation_id="op-missing"),
             "LAUNCH_BIRTH_ORIGIN_UNCOMMITTED")
    _refused(lambda: _record(birth_store, purpose="BOGUS"), "LAUNCH_BIRTH_INVALID")
    _refused(lambda: _record(birth_store, command="not-an-argv"),
             "HOST_BROKER_BIRTH_COMMAND_INVALID")


def test_project_birth_needs_a_durable_plan_behind_the_start(birth_store):
    cases = (
        ("no-link",
         {"project_id": PROJECT_ID, "session_id": "session-1", "runtime_id": "runtime-1"},
         "LAUNCH_BIRTH_PLAN_UNBOUND"),
        ("absent-admission",
         {"project_id": PROJECT_ID, "session_id": "session-1", "runtime_id": "runtime-1",
          "qualification_admission_id": "adm-absent"},
         "LAUNCH_BIRTH_PLAN_UNBOUND"),
    )
    for suffix, metadata, code in cases:
        operation_id = "op-" + suffix
        _operations(birth_store, operation_id, "session.start", "RUNNING", metadata,
                    START_HASH)
        _refused(lambda operation_id=operation_id, code=code: _record(
            birth_store, operation_id=operation_id, job_id="job-" + operation_id), code)
    _qualification(birth_store, plan_sha256=PROFILE_SHA)
    _start(birth_store)
    _refused(lambda: _record(birth_store), "LAUNCH_BIRTH_PLAN_UNBOUND")
    _qualification(birth_store, admission_id="adm-other", state="RECOVERY_REQUIRED",
                   operation_id="op-apply-fenced")
    _start(birth_store, operation_id="op-fenced", qualification_admission="adm-other")
    _refused(lambda: _record(birth_store, operation_id="op-fenced",
                             job_id="job-op-fenced"),
             "LAUNCH_BIRTH_ORIGIN_RECOVERY_REQUIRED")
    _qualification(birth_store, admission_id="adm-terminal", status="FAILED",
                   operation_id="op-apply-terminal")
    _start(birth_store, operation_id="op-terminal", qualification_admission="adm-terminal")
    _refused(lambda: _record(birth_store, operation_id="op-terminal",
                             job_id="job-op-terminal"), "LAUNCH_BIRTH_ORIGIN_NOT_ACTIVE")
    _qualification(birth_store, admission_id="adm-lost", operation_id="op-apply-lost",
                   metadata={"host_control": {"admission_id": "adm-lost",
                                              "plan_sha256": "9" * 64}})
    _start(birth_store, operation_id="op-lost", qualification_admission="adm-lost")
    _refused(lambda: _record(birth_store, operation_id="op-lost", job_id="job-op-lost"),
             "LAUNCH_BIRTH_ORIGIN_MISMATCH")


def test_qualification_births_bind_their_own_apply_admission(birth_store):
    _qualification(birth_store, status="RUNNING")
    for purpose in ("QUALIFY_OS", "QUALIFY_VENDOR"):
        birth = _record(birth_store, purpose=purpose, operation_id="op-apply",
                        job_id="job-op-apply", session_id="qual-" + purpose,
                        runtime_id="runtime-1")
        assert birth["plan_sha256"] == QUALIFICATION_PLAN
        assert birth["host_admission_id"] == QUALIFICATION_ADMISSION
        assert birth["plan_sha256"] != PROFILE_SHA
    # a PROJECT start is committed but is the wrong purpose root for a qualification birth
    _start(birth_store)
    _refused(lambda: _record(birth_store, purpose="QUALIFY_OS", operation_id="op-start",
                             job_id="job-op-start"), "LAUNCH_BIRTH_ORIGIN_MISMATCH")
    birth_store.db.execute("UPDATE host_control_admissions SET state='RECOVERY_REQUIRED'"
                           " WHERE admission_id=?", (QUALIFICATION_ADMISSION,))
    _refused(lambda: _record(birth_store, purpose="QUALIFY_VENDOR", operation_id="op-apply",
                             job_id="job-op-apply", session_id="qual-fenced"),
             "LAUNCH_BIRTH_ORIGIN_RECOVERY_REQUIRED")


def _journal_for(store):
    """Provision the broker-protected claim ledger beside the pinned store."""
    state_directory = Path(store.path).parent / "broker-state"
    state_directory.mkdir(mode=0o700)
    identity = FakeAclIdentity(PROFILE)
    identity.values["state_descriptor"] = STATE_PIN
    return BrokerEffectClaimJournal.provision(
        state_directory=str(state_directory),
        state_directory_security_descriptor_sha256=STATE_PIN,
        identity_api=identity, profile_sha256=PROFILE_SHA,
        allowed_writer_sids=LEDGER_WRITERS[0], forbidden_writer_sids=LEDGER_WRITERS[1])


def _forge_closed(store, birth, job_id="job-op-start"):
    """Daemon-side bookkeeping only: a CLOSED row plus its bound event.

    Production close_launch_birth_admission refuses every close, so any
    CLOSED row is either a future settlement-backed close or a tampered
    daemon database.  Tests forge the tamper shape directly; the broker must
    still refuse it unless its own journal proves the settle.
    """
    event_id = store.db.execute(
        "INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)",
        (job_id, LAUNCH_BIRTH_CLOSED_EVENT,
         json.dumps({"schema": "t037_launch_birth_closed_v1",
                     "birth_sha256": birth["birth_sha256"],
                     "birth_sequence": birth["birth_sequence"],
                     "termination": {"child_exit_attested": True}}))).lastrowid
    store.db.execute("UPDATE launch_birth_admissions SET birth_state='CLOSED',"
                     " close_event_id=? WHERE birth_sha256=?",
                     (event_id, birth["birth_sha256"]))


def _succession_digest(operation_id, job_id, birth_sequence, role, command):
    return launch_birth_admission_sha256(
        operation_id=operation_id, job_id=job_id, request_hash=START_HASH,
        birth_sequence=birth_sequence, role=role, argv_sha256=argv_sha256(command),
        profile_sha256=PROFILE_SHA)


def _insert_birth_row(store, *, birth_sha256, birth_sequence, operation_id="op-start",
                      job_id="job-op-start", session_id="session-1", role="server",
                      command=None, supersedes_birth_sha256=None,
                      authorization_operation_id=None, authorization_job_id=None):
    """Insert a superseding birth row directly: the store API refuses to mint it."""
    command = list(SERVER_ARGV if command is None else command)
    store.db.execute(
        "INSERT INTO launch_birth_admissions(birth_sha256,birth_sequence,purpose,"
        "root_operation,operation_id,job_id,host_admission_id,request_hash,project_id,"
        "host_id,profile_sha256,plan_sha256,session_id,runtime_id,role,application_path,"
        "argv_sha256,command_line_sha256,birth_state,supersedes_birth_sha256,"
        "authorization_operation_id,authorization_job_id)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?,?,?)",
        (birth_sha256, birth_sequence, "PROJECT", "session.start", operation_id, job_id,
         QUALIFICATION_ADMISSION, START_HASH, PROJECT_ID, HOST_ID, PROFILE_SHA,
         QUALIFICATION_PLAN, session_id, "runtime-1", role, command[0],
         argv_sha256(command), command_line_sha256(command), supersedes_birth_sha256,
         authorization_operation_id, authorization_job_id))


def test_no_caller_supplied_evidence_closes_a_birth(birth_store):
    """Every close attempt - bare boolean or receipt-shaped - fails closed."""
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    forged = (
        {"child_exit_attested": False},
        {"child_exit_attested": True},
        {"child_exit_attested": True, "exit_code": 0},
        {"child_exit_attested": True, "broker_pid": BROKER_PID,
         "broker_process_start_epoch_ms": BROKER_BIRTH, "desktop_id": "d" * 24,
         "child_pid": 4321, "child_birth_filetime_100ns": 1, "exit_code": 0,
         "settlement_claim_sha256": "0" * 64},
        "child exit attested, honestly",
    )
    for evidence in forged:
        _refused(lambda evidence=evidence: birth_store.close_launch_birth_admission(
            birth["birth_sha256"], termination_evidence=evidence),
            "LAUNCH_BIRTH_CLOSE_RECEIPT_REQUIRED")
    _refused(lambda: birth_store.close_launch_birth_admission(
        "not-a-digest", termination_evidence={"child_exit_attested": True}),
        "LAUNCH_BIRTH_INVALID")
    row = birth_store.db.execute(
        "SELECT birth_state,close_event_id FROM launch_birth_admissions"
        " WHERE birth_sha256=?", (birth["birth_sha256"],)).fetchone()
    assert row["birth_state"] == "PENDING" and row["close_event_id"] is None
    assert not birth_store.db.execute(
        "SELECT id FROM job_events WHERE event=?",
        (LAUNCH_BIRTH_CLOSED_EVENT,)).fetchall()
    _connect(birth_store)
    _refused(lambda: _record(birth_store, authorization_operation_id="op-connect",
                             authorization_job_id="job-op-connect"),
             "LAUNCH_BIRTH_PENDING_UNRESOLVED")
    birth_store.abandon_launch_birth_admission(birth["birth_sha256"],
                                               reason="dispatch_unverified")
    _refused(lambda: birth_store.close_launch_birth_admission(
        birth["birth_sha256"], termination_evidence={"child_exit_attested": True}),
        "LAUNCH_BIRTH_CLOSE_RECEIPT_REQUIRED")
    _refused(lambda: _record(birth_store, authorization_operation_id="op-connect",
                             authorization_job_id="job-op-connect"),
             "LAUNCH_BIRTH_PENDING_UNRESOLVED")


def test_even_a_bound_close_event_cannot_authorize_a_store_succession(birth_store):
    """CLOSED plus a perfectly bound durable event is still store bookkeeping."""
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    _forge_closed(birth_store, birth)
    _connect(birth_store)
    _refused(lambda: _record(birth_store, authorization_operation_id="op-connect",
                             authorization_job_id="job-op-connect"),
             "LAUNCH_BIRTH_CLOSE_RECEIPT_REQUIRED")


def test_forged_close_without_a_durable_event_cannot_be_superseded(birth_store):
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    birth_store.db.execute("UPDATE launch_birth_admissions SET birth_state='CLOSED'"
                           " WHERE birth_sha256=?", (birth["birth_sha256"],))
    _connect(birth_store)
    _refused(lambda: _record(birth_store, authorization_operation_id="op-connect",
                             authorization_job_id="job-op-connect"),
             "LAUNCH_BIRTH_CLOSE_UNPROVEN")


def test_abandoned_birth_blocks_its_triple_without_retry(birth_store):
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    assert birth_store.abandon_launch_birth_admission(
        birth["birth_sha256"], reason="dispatch_unverified")["birth_state"] == "UNKNOWN"
    _refused(lambda: birth_store.abandon_launch_birth_admission(
        birth["birth_sha256"], reason="again"), "LAUNCH_BIRTH_STATE_UNKNOWN")
    _refused(lambda: birth_store.close_launch_birth_admission(
        birth["birth_sha256"], termination_evidence={"child_exit_attested": True}),
        "LAUNCH_BIRTH_CLOSE_RECEIPT_REQUIRED")
    _connect(birth_store)
    _refused(lambda: _record(birth_store, authorization_operation_id="op-connect",
                             authorization_job_id="job-op-connect"),
             "LAUNCH_BIRTH_PENDING_UNRESOLVED")
    events = birth_store.db.execute("SELECT event FROM job_events WHERE job_id=?",
                                    ("job-op-start",)).fetchall()
    assert LAUNCH_BIRTH_ABANDONED_EVENT in [row["event"] for row in events]
    _refused(lambda: birth_store.abandon_launch_birth_admission(
        birth["birth_sha256"], reason="bad reason"), "LAUNCH_BIRTH_INVALID")


def test_broker_executes_each_desktop_step_once_per_birth(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    try:
        _qualification(store)
        _start(store)
        birth = _record(store)
        identity = FakeAclIdentity(PROFILE)
        identity.values["state_descriptor"] = STATE_PIN
        authority = OperationStoreLaunchAdmissionAuthority(
            PROFILE, store_path=str(store.path),
            store_security_descriptor_sha256=STORE_PIN,
            allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
            forbidden_writer_sids=(BROKER_SID,), identity_api=identity)
        state_directory = tmp_path / "broker-state"
        state_directory.mkdir(mode=0o700)
        journal = BrokerEffectClaimJournal.provision(
            state_directory=str(state_directory),
            state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
            profile_sha256=PROFILE_SHA, allowed_writer_sids=LEDGER_WRITERS[0],
            forbidden_writer_sids=LEDGER_WRITERS[1])
        server = WindowsHostBrokerServer(
            PROFILE, backend=FakeBackend(PROFILE), identity_api=identity,
            verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                           "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                           "process_start_filetime_hex": BROKER_BIRTH_HEX},
            authority=None, journal=journal, launch_authority=authority)
        client = WindowsHostBrokerClient(
            PROFILE, identity_api=identity,
            transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
        client.open()
        client.record_launch_authority(birth["birth_sha256"])
        created = client.desktop_create(birth_admission_sha256=birth["birth_sha256"])
        assert set(created) == {"desktop_id", "station_name", "lp_desktop",
                                "lp_desktop_sha256"}
        launched = client.launch_api().create_suspended(
            desktop_id=created["desktop_id"], application_path=SERVER_PATH,
            command_line=subprocess.list2cmdline(SERVER_ARGV), environment=[],
            creation_flags=SERVER_FLAGS, stdio_handles=[], token_handle=777,
            working_directory=ntpath.dirname(SERVER_PATH))
        assert launched["pid"] == 4321
        settled = client.call("desktop.settle", {"desktop_id": created["desktop_id"],
                                                 "child_exit_attested": True})
        assert settled["state"] == "SETTLED"
        client2 = WindowsHostBrokerClient(
            PROFILE, identity_api=identity,
            transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
        client2.open()
        client2.record_launch_authority(birth["birth_sha256"])
        for label, action in (
                ("desktop.create", lambda: client2.desktop_create(
                    birth_admission_sha256=birth["birth_sha256"])),
                ("desktop.launch_create", lambda: client2.launch_api().create_suspended(
                    desktop_id=created["desktop_id"], application_path=SERVER_PATH,
                    command_line=subprocess.list2cmdline(SERVER_ARGV), environment=[],
                    creation_flags=SERVER_FLAGS, stdio_handles=[], token_handle=777,
                    working_directory=ntpath.dirname(SERVER_PATH))),
                ("desktop.settle", lambda: client2.call(
                    "desktop.settle", {"desktop_id": created["desktop_id"],
                                       "child_exit_attested": True}))):
            _refused(action, "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED")
        _refused(lambda: client2.desktop_create(
            birth_admission_sha256=PROFILE_SHA), "HOST_BROKER_LAUNCH_BIRTH_UNBOUND")
        client.close()
        client2.close()
        journal.close()
    finally:
        store.close()


def test_broker_refuses_drift_in_every_wire_and_stored_binding(birth_store):
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    _identity, authority = _authority(birth_store)

    def drift(sql):
        def call():
            birth_store.db.execute(sql)
            return _verify(authority, birth)
        return call

    assert _verify(authority, birth)["step_index"] == 1
    _refused(lambda: _verify(authority, birth, payload={"birth_binding_sha256": "7" * 64}),
             "HOST_BROKER_BIRTH_BINDING_MISMATCH")
    _refused(lambda: _verify(authority, birth, op="desktop.launch_create",
                             payload=_launch_payload(command=WORKER_ARGV)),
             "HOST_BROKER_BIRTH_ARGV_MISMATCH")
    _refused(lambda: _verify(authority, birth, op="desktop.launch_create",
                             payload={**_launch_payload(),
                                      "command_line_sha256": "5" * 64}),
             "HOST_BROKER_BIRTH_ARGV_MISMATCH")
    _refused(lambda: _verify(authority, birth, op="desktop.launch_create",
                             payload=_launch_payload(application_path=_image("launcher"))),
             "HOST_BROKER_BIRTH_ARGV_MISMATCH")
    _refused(lambda: _verify(authority, birth, op="desktop.launch_create",
                             payload={**_launch_payload(),
                                      "creation_flags": SERVER_FLAGS | 0x10}),
             "HOST_BROKER_FLAGS_UNPINNED")
    # The handle integers are pull locators, never authority, and a malformed
    # or missing one is refused before any handoff could be attempted.
    for patched in (
            {k: v for k, v in _launch_payload().items() if k != "token_handle"},
            {**_launch_payload(), "token_handle": 0},
            {**_launch_payload(), "token_handle": "777"},
            {**_launch_payload(), "stdio_handles": [0]},
            {**_launch_payload(), "stdio_handles": [1, 2, 3, 4]}):
        _refused(lambda patched=patched: _verify(
            authority, birth, op="desktop.launch_create", payload=patched),
            "HOST_BROKER_PAYLOAD_INVALID")
    _refused(lambda: _verify(authority, birth, op="desktop.settle",
                             payload={"desktop_id": "d" * 24}),
             "HOST_BROKER_PAYLOAD_INVALID")
    _refused(lambda: authority.verify_launch_admission(
        admission_id="adm-1", phase="LAUNCH", plan_sha256=PROFILE_SHA,
        profile_sha256=PROFILE_SHA, op="desktop.create",
        payload={"birth_binding_sha256": birth["birth_sha256"]},
        session={"client_pid": CLIENT_PID}), "HOST_BROKER_BINDING_INVALID")
    _refused(lambda: authority.verify_launch_admission(
        admission_id="birth:" + birth["birth_sha256"][:32], phase="APPLY",
        plan_sha256=PROFILE_SHA, profile_sha256=PROFILE_SHA, op="desktop.create",
        payload={"birth_binding_sha256": birth["birth_sha256"]},
        session={"client_pid": CLIENT_PID}), "HOST_BROKER_BINDING_INVALID")
    _refused(lambda: authority.verify_launch_admission(
        admission_id="birth:" + birth["birth_sha256"][:32], phase="LAUNCH",
        plan_sha256="9" * 64, profile_sha256=PROFILE_SHA, op="desktop.create",
        payload={"birth_binding_sha256": birth["birth_sha256"]},
        session={"client_pid": CLIENT_PID}), "HOST_BROKER_ADMISSION_BINDING_MISMATCH")
    _refused(lambda: _verify(authority, {"birth_sha256": "9" * 64}),
             "HOST_BROKER_BIRTH_UNRECORDED")
    tampering = (
        ("origin status", "UPDATE operations SET status='FAILED'"
         " WHERE operation_id='op-start'", "HOST_BROKER_BIRTH_ORIGIN_NOT_ACTIVE"),
        ("origin request hash", "UPDATE operations SET request_hash=" + chr(39) + "9" * 64
         + chr(39) + " WHERE operation_id='op-start'", "HOST_BROKER_BIRTH_ORIGIN_MISMATCH"),
        ("origin job link", "UPDATE jobs SET operation_id='op-x' WHERE job_id='job-op-start'",
         "HOST_BROKER_BIRTH_ORIGIN_UNCOMMITTED"),
        ("origin job status", "UPDATE jobs SET status='UNKNOWN' WHERE job_id='job-op-start'",
         "HOST_BROKER_BIRTH_ORIGIN_NOT_ACTIVE"),
        ("plan link lost",
         "UPDATE operations SET metadata=" + chr(39) + json.dumps(
             {"project_id": PROJECT_ID, "session_id": "session-1",
              "runtime_id": "runtime-1"}) + chr(39) + " WHERE operation_id='op-start'",
         "HOST_BROKER_BIRTH_PLAN_UNBOUND"),
        ("stored argv digest",
         "UPDATE launch_birth_admissions SET argv_sha256=" + chr(39) + "3" * 64 + chr(39),
         "HOST_BROKER_BIRTH_BINDING_MISMATCH"),
        ("stored scope", "UPDATE launch_birth_admissions SET project_id='x'",
         "HOST_BROKER_ADMISSION_SCOPE_MISMATCH"),
        ("stored role/image",
         "UPDATE launch_birth_admissions SET role=" + chr(39) + "worker" + chr(39),
         "HOST_BROKER_BIRTH_ROLE_MISMATCH"),
        ("stored plan equals profile",
         "UPDATE launch_birth_admissions SET plan_sha256=" + chr(39) + PROFILE_SHA + chr(39),
         "HOST_BROKER_BIRTH_PLAN_UNBOUND"),
    )
    for label, sql, code in tampering:
        _refused(drift(sql), code)
        _restore(birth_store)
        assert _verify(authority, birth)["step_index"] == 1
    authority.close()


def _restore(store):
    store.db.execute("UPDATE operations SET status='RUNNING', request_hash=?,"
                     " metadata=? WHERE operation_id='op-start'",
                     (START_HASH, json.dumps({
                         "project_id": PROJECT_ID, "session_id": "session-1",
                         "runtime_id": "runtime-1",
                         "qualification_admission_id": QUALIFICATION_ADMISSION})))
    store.db.execute("UPDATE jobs SET status='RUNNING', operation_id='op-start'"
                     " WHERE job_id='job-op-start'")
    store.db.execute("UPDATE launch_birth_admissions SET argv_sha256=?, role='server',"
                     " project_id=?, plan_sha256=?",
                     (argv_sha256(SERVER_ARGV), PROJECT_ID, QUALIFICATION_PLAN))


class RecordBoundBackend(FakeBackend):
    """Desktop effects gated per backend instance like the production backend.

    The production Session-0 backend keeps each desktop's retained child
    handles only in its own process: settle is possible only on a record the
    running process still holds, and it proves the exit by polling the exit
    code on the original handle and re-checking the creation birth there
    before releasing anything.  This fake reproduces that record gating - a
    fresh instance has lost every handle - while the native handle and exit
    queries remain the shared test stand-ins.
    """

    def __init__(self, profile, *, crash_settle_for=None):
        super().__init__(profile)
        self.records = {}
        self.crash_settle_for = set(crash_settle_for or ())

    def desktop_create(self, birth_binding_sha256, session, *, launch_proof):
        descriptor = super().desktop_create(birth_binding_sha256, session, launch_proof=launch_proof)
        self.records[descriptor["desktop_id"]] = {
            "state": "OPEN", "birth": birth_binding_sha256,
            "sequence": launch_proof["step_index"],
        }
        return descriptor

    def desktop_launch_create(self, payload, session, *, launch_proof):
        desktop_id = str(payload["desktop_id"])
        record = self.records.get(desktop_id)
        if (record is None or record["state"] != "OPEN"
                or record["birth"] != launch_proof["intent_record_sha256"]
                or record["sequence"] != launch_proof["step_index"]):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_STATE_INVALID",
                "this broker process holds no open desktop record to bind",
                safe_retry=False, stage="validation")
        record["state"] = "BOUND"
        return super().desktop_launch_create(payload, session, launch_proof=launch_proof)

    def desktop_settle(self, desktop_id, child_exit_attested, session, *, launch_proof):
        record = self.records.get(desktop_id)
        if (record is None or record["state"] != "BOUND"
                or record["birth"] != launch_proof["intent_record_sha256"]
                or record["sequence"] != launch_proof["step_index"]):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_UNKNOWN_ID",
                "this broker process holds no same-birth bound child record",
                safe_retry=False, stage="validation")
        if desktop_id in self.crash_settle_for:
            raise BrokerEffectUnknown("HOST_BROKER_DESKTOP_SETTLE_UNKNOWN")
        return super().desktop_settle(desktop_id, child_exit_attested, session,
                                      launch_proof=launch_proof)


def test_forged_supersession_lineage_is_refused_with_the_journal_wired(birth_store):
    """Journal wired but never settled: lineage faults and no proven exit."""
    _qualification(birth_store)
    _start(birth_store)
    first = _record(birth_store)
    _forge_closed(birth_store, first)
    _connect(birth_store)
    second_sha = _succession_digest("op-start", "job-op-start", 2, "server", SERVER_ARGV)
    _insert_birth_row(birth_store, birth_sha256=second_sha, birth_sequence=2,
                      supersedes_birth_sha256=first["birth_sha256"],
                      authorization_operation_id="op-connect",
                      authorization_job_id="job-op-connect")
    journal = _journal_for(birth_store)
    _identity, authority = _authority(birth_store, settlement_journal=journal)
    second = {"birth_sha256": second_sha}
    try:
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        birth_store.db.execute("DELETE FROM job_events WHERE event=?",
                               (LAUNCH_BIRTH_CLOSED_EVENT,))
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_TERMINATION_UNPROVEN")
        _forge_closed(birth_store, first)
        # An out-of-order predecessor sequence fails the supersession link;
        # flipping the predecessor to UNKNOWN while the successor row is
        # open would violate the store's partial unique index instead.
        birth_store.db.execute(
            "UPDATE launch_birth_admissions SET birth_sequence=99"
            " WHERE birth_sha256=?", (first["birth_sha256"],))
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SUPERSEDE_UNBOUND")
        birth_store.db.execute(
            "UPDATE launch_birth_admissions SET birth_sequence=1"
            " WHERE birth_sha256=?", (first["birth_sha256"],))
        birth_store.db.execute("UPDATE operations SET status='SUCCEEDED'"
                               " WHERE operation_id='op-connect'")
        birth_store.db.execute("UPDATE jobs SET status='SUCCEEDED'"
                               " WHERE operation_id='op-connect'")
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_AUTHORIZATION_NOT_ACTIVE")
        birth_store.db.execute("UPDATE operations SET status='RUNNING'"
                               " WHERE operation_id='op-connect'")
        birth_store.db.execute("UPDATE jobs SET status='RUNNING'"
                               " WHERE operation_id='op-connect'")
        birth_store.add_event("job-op-start", LAUNCH_BIRTH_ABANDONED_EVENT,
                              {"birth_sha256": second_sha})
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_STATE_UNKNOWN")
    finally:
        authority.close()
        journal.close()


def test_broker_refuses_supersession_when_settlement_is_unknown(birth_store):
    """Unrelated and UNKNOWN settlements cannot be promoted to proven exit."""
    _qualification(birth_store)
    _start(birth_store)
    first = _record(birth_store)
    _forge_closed(birth_store, first)
    _connect(birth_store)
    second_sha = _succession_digest("op-start", "job-op-start", 2, "server", SERVER_ARGV)
    _insert_birth_row(birth_store, birth_sha256=second_sha, birth_sequence=2,
                      supersedes_birth_sha256=first["birth_sha256"],
                      authorization_operation_id="op-connect",
                      authorization_job_id="job-op-connect")
    second = {"birth_sha256": second_sha}
    _identity, without_journal = _authority(birth_store)
    try:
        _refused(lambda: _verify(without_journal, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_JOURNAL_UNBOUND")
    finally:
        without_journal.close()
    _refused(lambda: OperationStoreLaunchAdmissionAuthority(
        PROFILE, store_path=str(birth_store.path),
        store_security_descriptor_sha256=STORE_PIN,
        allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
        forbidden_writer_sids=(BROKER_SID,), identity_api=FakeAclIdentity(PROFILE),
        settlement_journal=object()), "HOST_BROKER_BIRTH_SETTLEMENT_JOURNAL_UNBOUND")
    journal = _journal_for(birth_store)
    _identity, authority = _authority(birth_store, settlement_journal=journal)
    birth_prefix = "birth:" + first["birth_sha256"][:32]
    settle_key = journal.claim_key(birth_prefix, "desktop.settle",
                                   first["birth_sequence"], first["birth_sha256"])
    try:
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        wrong_key = journal.claim_key(birth_prefix, "desktop.settle", 99,
                                      first["birth_sha256"])
        assert journal.claim(wrong_key, admission_id=birth_prefix,
                             op="desktop.settle", step_index=99)
        journal.finish(wrong_key, "DONE")
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        assert journal.claim(settle_key, admission_id=birth_prefix,
                             op="desktop.settle",
                             step_index=first["birth_sequence"])
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        journal.finish(settle_key, "UNKNOWN")
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        _refused(lambda: journal.finish(settle_key, "REFUSED"),
                 "HOST_BROKER_JOURNAL_STATE_CONFLICT")
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        _refused(lambda: journal.finish(settle_key, "DONE"),
                 "HOST_BROKER_JOURNAL_STATE_CONFLICT")
        assert journal.state_of(settle_key) == "UNKNOWN"
        _refused(lambda: _verify(authority, second),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
    finally:
        authority.close()
        journal.close()


def test_only_a_completed_settle_survives_restart_to_authorize_the_next_birth(tmp_path):
    """Real dispatch: a DONE settle authorizes; crashed or lost-handle never does."""
    store = OperationStore(tmp_path / "operations.sqlite3")
    journal = None
    authority = None
    try:
        _qualification(store)
        _start(store)
        _start(store, session_id="session-2", operation_id="op-start-2")
        settled_birth = _record(store)
        crashed_birth = _record(store, role="worker", command=WORKER_ARGV)
        lost_birth = _record(store, role="worker", command=WORKER_ARGV,
                             operation_id="op-start-2", job_id="job-op-start-2",
                             session_id="session-2")
        state_directory = tmp_path / "broker-state"
        state_directory.mkdir(mode=0o700)
        identity = FakeAclIdentity(PROFILE)
        identity.values["state_descriptor"] = STATE_PIN
        journal = BrokerEffectClaimJournal.provision(
            state_directory=str(state_directory),
            state_directory_security_descriptor_sha256=STATE_PIN,
            identity_api=identity, profile_sha256=PROFILE_SHA,
            allowed_writer_sids=LEDGER_WRITERS[0], forbidden_writer_sids=LEDGER_WRITERS[1])
        authority = OperationStoreLaunchAdmissionAuthority(
            PROFILE, store_path=str(store.path),
            store_security_descriptor_sha256=STORE_PIN,
            allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
            forbidden_writer_sids=(BROKER_SID,), identity_api=identity,
            settlement_journal=journal)
        verified_self = {"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                         "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                         "process_start_filetime_hex": BROKER_BIRTH_HEX}
        backend1 = RecordBoundBackend(PROFILE)
        server1 = WindowsHostBrokerServer(
            PROFILE, backend=backend1, identity_api=identity,
            verified_self=verified_self, authority=None, journal=journal,
            launch_authority=authority)

        def connect(server):
            client = WindowsHostBrokerClient(
                PROFILE, identity_api=identity,
                transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID,
                                                                  CLIENT_PID))
            client.open()
            return client

        def prepare(client, birth, command):
            client.record_launch_authority(birth["birth_sha256"])
            desktop_id = client.desktop_create(
                birth_admission_sha256=birth["birth_sha256"])["desktop_id"]
            launched = client.launch_api().create_suspended(
                desktop_id=desktop_id, application_path=command[0],
                command_line=subprocess.list2cmdline(command), environment=[],
                creation_flags=SERVER_FLAGS, stdio_handles=[], token_handle=777,
                working_directory=ntpath.dirname(command[0]))
            return desktop_id, launched

        client1 = connect(server1)
        desktop1, born1 = prepare(client1, settled_birth, SERVER_ARGV)
        assert born1["pid"] == 4321
        assert client1.call("desktop.settle", {"desktop_id": desktop1,
                                               "child_exit_attested": True}) \
            == {"state": "SETTLED"}
        # The settle wire carries the client's current admission note, so
        # each birth's own admission must be recorded before its effects.
        desktop2, _born2 = prepare(client1, crashed_birth, WORKER_ARGV)
        desktop3, _born3 = prepare(client1, lost_birth, WORKER_ARGV)
        client1.close()

        # The second birth's settle is dispatched by the broker that still
        # holds its desktop, then that dispatch ends effect-unknown.
        backend1.crash_settle_for.add(desktop2)
        client2 = connect(server1)
        client2.record_launch_authority(crashed_birth["birth_sha256"])
        _refused(lambda: client2.call(
            "desktop.settle", {"desktop_id": desktop2,
                               "child_exit_attested": True}),
            "HOST_BROKER_DESKTOP_SETTLE_UNKNOWN")
        client2.close()

        # A brand-new broker process: the durable journal survives, but every
        # retained desktop and child handle of the old process is gone.
        server2 = WindowsHostBrokerServer(
            PROFILE, backend=RecordBoundBackend(PROFILE), identity_api=identity,
            verified_self=verified_self, authority=None, journal=journal,
            launch_authority=authority)
        client3 = connect(server2)
        client3.record_launch_authority(crashed_birth["birth_sha256"])
        _refused(lambda: client3.call(
            "desktop.settle", {"desktop_id": desktop2,
                               "child_exit_attested": True}),
            "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED")
        client3.close()
        client4 = connect(server2)
        client4.record_launch_authority(lost_birth["birth_sha256"])
        _refused(lambda: client4.call(
            "desktop.settle", {"desktop_id": desktop3,
                               "child_exit_attested": True}),
            "HOST_BROKER_DESKTOP_UNKNOWN_ID")
        client4.close()

        # Bookkeeping as a future settlement-backed close - or a tampered
        # daemon - would leave it: CLOSED rows the store API itself refuses
        # to write, plus fresh durable connects.  The journal alone decides.
        _forge_closed(store, settled_birth)
        _forge_closed(store, crashed_birth)
        _forge_closed(store, lost_birth, job_id="job-op-start-2")
        _connect(store, operation_id="op-connect-1")
        _connect(store, operation_id="op-connect-2")
        _connect(store, session_id="session-2", operation_id="op-connect-3")
        # Even the genuinely settled birth cannot be closed through the
        # store API: a DONE journal claim is broker-side proof, not a
        # store-verifiable close receipt.
        _refused(lambda: store.record_launch_birth_admission(
            purpose="PROJECT", operation_id="op-start", job_id="job-op-start",
            profile_sha256=PROFILE_SHA, project_id=PROJECT_ID, host_id=HOST_ID,
            session_id="session-1", runtime_id="runtime-1", role="server",
            command=SERVER_ARGV, authorization_operation_id="op-connect-1",
            authorization_job_id="job-op-connect-1"),
            "LAUNCH_BIRTH_CLOSE_RECEIPT_REQUIRED")
        successor1 = _succession_digest("op-start", "job-op-start", 4, "server",
                                        SERVER_ARGV)
        _insert_birth_row(store, birth_sha256=successor1, birth_sequence=4,
                          supersedes_birth_sha256=settled_birth["birth_sha256"],
                          authorization_operation_id="op-connect-1",
                          authorization_job_id="job-op-connect-1")
        successor2 = _succession_digest("op-start", "job-op-start", 5, "worker",
                                        WORKER_ARGV)
        _insert_birth_row(store, birth_sha256=successor2, birth_sequence=5,
                          role="worker", command=WORKER_ARGV,
                          supersedes_birth_sha256=crashed_birth["birth_sha256"],
                          authorization_operation_id="op-connect-2",
                          authorization_job_id="job-op-connect-2")
        successor3 = _succession_digest("op-start-2", "job-op-start-2", 6, "worker",
                                        WORKER_ARGV)
        _insert_birth_row(store, birth_sha256=successor3, birth_sequence=6,
                          operation_id="op-start-2", job_id="job-op-start-2",
                          session_id="session-2", role="worker", command=WORKER_ARGV,
                          supersedes_birth_sha256=lost_birth["birth_sha256"],
                          authorization_operation_id="op-connect-3",
                          authorization_job_id="job-op-connect-3")
        assert _verify(authority, {"birth_sha256": successor1})["step_index"] == 4
        _refused(lambda: _verify(authority, {"birth_sha256": successor2}),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        _refused(lambda: _verify(authority, {"birth_sha256": successor3}),
                 "HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN")
        # The authorized successor may actually be dispatched by the restarted
        # broker: the DONE settlement outlives the process that made it.
        client5 = connect(server2)
        client5.record_launch_authority(successor1)
        created_succ = client5.desktop_create(birth_admission_sha256=successor1)
        assert set(created_succ) == {"desktop_id", "station_name", "lp_desktop",
                                     "lp_desktop_sha256"}
        client5.close()
    finally:
        if authority is not None:
            authority.close()
        if journal is not None:
            journal.close()
        store.close()


def test_broker_fences_when_the_pinned_store_object_moves(birth_store):
    _qualification(birth_store)
    _start(birth_store)
    birth = _record(birth_store)
    identity = FakeAclIdentity(PROFILE)
    identity.values["store_descriptor"] = "9" * 64

    def build():
        return OperationStoreLaunchAdmissionAuthority(
            PROFILE, store_path=str(birth_store.path),
            store_security_descriptor_sha256=STORE_PIN,
            allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
            forbidden_writer_sids=(BROKER_SID,), identity_api=identity)

    _refused(build, "HOST_BROKER_AUTHORITY_DESCRIPTOR_MISMATCH")


def test_mint_guards_run_before_any_durable_write():
    preparation = OriginalBirthPreparation.__new__(OriginalBirthPreparation)
    preparation.launch_admission_sha256 = "f" * 64
    _refused(lambda: preparation.mint_launch_admission(role="server",
                                                       command=SERVER_ARGV),
             "B_BIRTH_ADMISSION_REPLAYED")
    fresh = OriginalBirthPreparation.__new__(OriginalBirthPreparation)
    _refused(lambda: fresh.mint_launch_admission(role="launcher", command=SERVER_ARGV),
             "B_BIRTH_ADMISSION_UNBOUND")
    _refused(lambda: fresh.mint_launch_admission(role="server", command=[]),
             "HOST_BROKER_BIRTH_COMMAND_INVALID")
    _refused(lambda: fresh.mint_launch_admission(role="server", command="argv-as-string"),
             "HOST_BROKER_BIRTH_COMMAND_INVALID")
    fresh.factory = None
    _refused(lambda: fresh.mint_launch_admission(role="server", command=SERVER_ARGV),
             "B_PRIMARY_ORIGINAL_OWNER_REQUIRED")


def test_minted_birth_attributes_cannot_be_swapped():
    class StubApi:
        pass

    class StubWrapperProfile:
        host_resource_profile = PROFILE

    def prepared(digest, record_value):
        preparation = OriginalBirthPreparation.__new__(OriginalBirthPreparation)
        preparation.state = "READY"
        preparation.error = None
        preparation.pending = None
        preparation.api = StubApi()
        preparation.profile = StubWrapperProfile()
        preparation.launch_admission_sha256 = digest
        if record_value is not None:
            preparation.launch_birth_record = record_value
        return preparation

    fixed = prepared("f" * 64, {"birth_sha256": "f" * 64, "birth_sequence": 1,
                                "role": "server"})
    with pytest.raises(AttributeError):
        fixed.launch_admission_sha256 = "e" * 64
    with pytest.raises(AttributeError):
        fixed.launch_birth_record = {"birth_sha256": "e" * 64, "birth_sequence": 9,
                                     "role": "worker"}
    assert fixed._check_launch_admission_binding() == "f" * 64
    for digest, record_value in (
            ("f" * 64, {"birth_sha256": "e" * 64, "birth_sequence": 1, "role": "server"}),
            (PROFILE_SHA, None),
            ("f" * 64, {"birth_sha256": "f" * 64, "birth_sequence": 0, "role": "server"}),
            ("f" * 64, {"birth_sha256": "f" * 64, "birth_sequence": 1, "role": "driver"}),
    ):
        _refused(lambda digest=digest, record_value=record_value: prepared(
            digest, record_value)._check_launch_admission_binding(),
            "B_PRIMARY_CONTEXT_UNKNOWN")


def test_migration_recreates_the_birth_table_and_both_unique_indexes(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    store.db.execute("DROP INDEX launch_birth_origin_unique")
    store.db.execute("DROP TABLE launch_birth_admissions")
    store.close()
    reopened = OperationStore(tmp_path / "operations.sqlite3")
    try:
        columns = [row[1] for row in reopened.db.execute(
            "PRAGMA table_info(launch_birth_admissions)").fetchall()]
        for column in ("birth_sha256", "birth_sequence", "request_hash",
                       "host_admission_id", "plan_sha256", "birth_state", "close_event_id",
                       "supersedes_birth_sha256", "authorization_operation_id",
                       "authorization_job_id"):
            assert column in columns, column
        indexes = {}
        for index in reopened.db.execute(
                "PRAGMA index_list(launch_birth_admissions)").fetchall():
            if index[2] != 1:
                continue
            names = tuple(row[2] for row in reopened.db.execute(
                "PRAGMA index_info(" + chr(39) + str(index[1]) + chr(39) + ")").fetchall())
            indexes[names] = int(index[4])
        assert indexes.get(("birth_sequence",)) == 0, indexes
        assert indexes.get(("operation_id", "role", "argv_sha256", "session_id")) == 1, indexes
    finally:
        reopened.close()


def test_migration_refuses_a_malformed_birth_table(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    store.db.execute("ALTER TABLE launch_birth_admissions ADD COLUMN extra TEXT")
    store.close()
    with pytest.raises(RuntimeError, match="invalid launch_birth_admissions schema"):
        OperationStore(tmp_path / "operations.sqlite3")
