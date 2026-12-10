"""Broker session-scope integration: host APPLY/RESTORE versus child launches.

SOFTWARE_ONLY evidence.  These tests run offline on macOS and reuse the
in-memory broker server, identity and transport stand-ins from
tests/test_windows_host_broker_integration.py.  What decides is production
code: WindowsHostBrokerClient's session-scope ownership and the single host
scope takeover, ControlDaemon's claim-owned host-control session and durable
launch-lineage verifier, the executor's admission plus close-before-terminal
boundary, the broker wire server, and the durable OperationStore.  Nothing
here is Windows or product acceptance.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp import _windows_t037, _windows_t037_qualification, _windows_wfp_mutation_owner
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._windows_host_change import WindowsHostChangeError
from comsol_mcp._windows_loopback_exemption import target_entry
from comsol_mcp._windows_t037_privileged_broker import (
    MUTATION_OPS, SoftwareBrokerTransport, WindowsBrokerEffectUnknownError,
    WindowsBrokerError, install_host_broker_client)
from tests.test_windows_host_broker_integration import (
    BROKER_PID, CLIENT_PID, _OPEN_HARNESSES, _daemon_authority, _grant, _harness,
    _ledger_probe_broken, _native_executor, _pinned_profile)
from tests.test_windows_w15_loopback import BASELINE, loopback_plan, restore_grant


@pytest.fixture(autouse=True)
def _clean_installed_client():
    install_host_broker_client(None)
    yield
    try:
        for harness in reversed(_OPEN_HARNESSES):
            try:
                harness["client"].close()
            except BaseException:
                # A deliberately fenced client must not error the teardown;
                # the fence itself is asserted inside the tests that set it.
                pass
            harness["server"].stop()
            harness["admission_authority"].close()
            if harness["journal"] is not None:
                harness["journal"].close()
            harness["store"].close()
    finally:
        _OPEN_HARNESSES.clear()
        install_host_broker_client(None)


@pytest.fixture
def ledger_gate():
    assert not _ledger_probe_broken(), "the broker claim ledger cannot be provisioned"


class FrameLogTransport(SoftwareBrokerTransport):
    """Counts HELLO sessions and records every request op on one transport."""

    def __init__(self, server, log):
        super().__init__(server, BROKER_PID, CLIENT_PID)
        self._log = log

    def request(self, frame):
        message = json.loads(frame[4:].decode("utf-8"))
        if message.get("type") == "HELLO":
            self._log["hellos"] += 1
        elif message.get("type") == "REQ":
            self._log["ops"].append(message["op"])
        return super().request(frame)


class FailingCloseTransport(FrameLogTransport):
    """The transport close itself fails, like an indeterminate pipe close."""

    def close(self):
        self._log["close_attempts"] += 1
        raise ConnectionError("injected indeterminate pipe close")


def _scoped_harness(tmp_path, log, *, failing_close: bool = False):
    transport_class = FailingCloseTransport if failing_close else FrameLogTransport
    # No pre-opened session: the scope under test owns the first open/close, so
    # every HELLO in the log belongs to a scope lifecycle (and a failing close
    # cannot fence the client before the test even starts).
    harness = _harness(tmp_path, transport_factory=lambda server: transport_class(server, log),
                       open_session=False)
    log.setdefault("close_attempts", 0)
    return harness


def _new_log():
    return {"hellos": 0, "ops": [], "close_attempts": 0}


def _foreign_birth_outcome(client, birth_owner):
    """Attempt one foreign birth scope from a second thread; return its code.

    The join is bounded: a scope arbitration that ever blocks on state held
    across pipe I/O (the historical deadlock) surfaces here as NOT_RESOLVED
    instead of hanging the suite.
    """
    outcome = []

    def worker():
        try:
            with client.session_scope(birth_owner):
                outcome.append("ENTERED")
        except WindowsBrokerError as exc:
            outcome.append(exc.code)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=10.0)
    if thread.is_alive():
        return ["NOT_RESOLVED"]
    return outcome


def test_host_scope_locks_out_unrelated_birth_until_it_releases(tmp_path):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    client = harness["client"]
    client.SESSION_SCOPE_WAIT_S = 0.2
    scope = client.session_scope("preflight-row-op-1")
    scope.__enter__()
    assert client._transport is not None
    assert log["hellos"] == 1
    # A concurrent unrelated Session-0 child launch is refused before any
    # request leaves: it neither interleaves nor opens a second session.
    assert _foreign_birth_outcome(client, "birth:" + "b" * 32) == ["HOST_BROKER_SESSION_BUSY"]
    assert log["hellos"] == 1 and log["ops"] == []
    scope.release()
    scope.release()  # close-once: the second release is a no-op, never a re-close
    assert client._transport is None
    assert client._session_owner is None
    assert client._host_scope_takeover is None
    # With the host claim gone the unrelated birth runs on its own session:
    # serialized after the host scope, never racing it.
    with client.session_scope("birth:" + "b" * 32):
        assert client._transport is not None
    assert log["hellos"] == 2


def test_live_scope_denies_foreign_open_close_and_call(tmp_path):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    client = harness["client"]

    def foreign(action):
        outcome = []

        def worker():
            try:
                action()
                outcome.append("ALLOWED")
            except WindowsBrokerError as exc:
                outcome.append(exc.code)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10.0)
        return ["NOT_RESOLVED"] if thread.is_alive() else outcome

    scope = client.session_scope("preflight-row-op-guard")
    scope.__enter__()
    # While a scope claims the session its lifecycle belongs to the claiming
    # thread alone: a foreign open, close, or raw call is refused before any
    # transport or frame is touched, bounded, and without poisoning anything.
    assert foreign(lambda: client.open()) == ["HOST_BROKER_SCOPE_REQUIRED"]
    assert foreign(lambda: client.close()) == ["HOST_BROKER_SCOPE_REQUIRED"]
    assert foreign(lambda: client.call("loopback.read", {})) == ["HOST_BROKER_SCOPE_REQUIRED"]
    assert client._transport is not None and client._poisoned is False
    assert log["hellos"] == 1 and log["ops"] == []
    # The owning thread still drives its own claimed session.
    client.call("loopback.read", {})
    assert log["ops"] == ["loopback.read"]
    scope.release()
    assert client._transport is None
    # The legacy unscoped raw path is available again once no claim is live.
    client.open()
    assert log["hellos"] == 2
    client.close()


def test_host_scope_takeover_only_names_the_durable_noted_admission(tmp_path):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    client = harness["client"]
    profile = harness["profile"]
    claim = "preflight-row-op-1"
    scope = client.session_scope(claim)
    scope.__enter__()
    # A forged takeover before any admission was noted on this session: refused.
    with pytest.raises(WindowsBrokerError) as early:
        client.host_scope_takeover(claim, "admission-forged", phase="APPLY",
                                   nested_verifier=lambda _owner: True)
    assert early.value.code == "HOST_BROKER_SCOPE_TAKEOVER_REFUSED"
    assert client._session_owner == claim
    # Once the executor notes the committed admission on this session, the
    # takeover may only name exactly that id, under the noted phase, with the
    # claimed previous owner, from the scope's own thread, exactly once.
    client.note_admission(phase="APPLY", plan_sha256=profile.sha256,
                          admission_id="admission-committed")
    with pytest.raises(WindowsBrokerError) as wrong:
        client.host_scope_takeover(claim, "admission-different", phase="APPLY",
                                   nested_verifier=lambda _owner: True)
    assert wrong.value.code == "HOST_BROKER_SCOPE_TAKEOVER_REFUSED"
    with pytest.raises(WindowsBrokerError) as prev:
        client.host_scope_takeover("preflight-row-op-2", "admission-committed",
                                   phase="APPLY", nested_verifier=lambda _owner: True)
    assert prev.value.code == "HOST_BROKER_SCOPE_TAKEOVER_REFUSED"
    off_thread = []

    def from_other_thread():
        try:
            client.host_scope_takeover(claim, "admission-committed", phase="APPLY",
                                       nested_verifier=lambda _owner: True)
        except WindowsBrokerError as exc:
            off_thread.append(exc.code)

    thread = threading.Thread(target=from_other_thread)
    thread.start()
    thread.join()
    assert off_thread == ["HOST_BROKER_SCOPE_TAKEOVER_REFUSED"]
    with pytest.raises(WindowsBrokerError) as nover:
        client.host_scope_takeover(claim, "admission-committed", phase="APPLY")
    assert nover.value.code == "HOST_BROKER_BINDING_INVALID"
    client.host_scope_takeover(claim, "admission-committed", phase="APPLY",
                               nested_verifier=lambda _owner: True)
    assert client._session_owner == "admission-committed"
    with pytest.raises(WindowsBrokerError) as twice:
        client.host_scope_takeover("admission-committed", "admission-committed",
                                   phase="APPLY", nested_verifier=lambda _owner: True)
    assert twice.value.code == "HOST_BROKER_SCOPE_TAKEOVER_REFUSED"
    scope.release()
    assert client._transport is None
    assert client._host_scope_takeover is None and client._host_launch_authorized == set()


def test_nested_qualified_birth_scope_requires_proven_lineage(tmp_path):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    client = harness["client"]
    profile = harness["profile"]
    proven = "birth:" + "1" * 32
    denied = "birth:" + "2" * 32
    claim = "preflight-row-op-9"
    scope = client.session_scope(claim)
    scope.__enter__()
    client.note_admission(phase="APPLY", plan_sha256=profile.sha256,
                          admission_id="host-admission-1")
    calls = []

    def verifier(owner):
        calls.append(owner)
        if owner == denied:
            raise RuntimeError("injected store readback failure")  # ambiguity refuses
        return owner == proven

    client.host_scope_takeover(claim, "host-admission-1", phase="APPLY",
                               nested_verifier=verifier)
    with client.session_scope(proven):
        # The nested step never owns or closes the host session.
        assert client._transport is not None
        # A qualified birth step re-notes the session for its own LAUNCH wire
        # binding, exactly as the desktop.create/launch/settle route does.
        client.note_admission(phase="LAUNCH", plan_sha256=profile.sha256,
                              admission_id=proven)
    assert client._transport is not None
    # Leaving the nested scope restores the enclosing host binding, so any
    # later request over this session still names the original admission.
    assert client._note["admission_id"] == "host-admission-1"
    with client.session_scope(proven):
        pass
    assert calls == [proven]  # the durable proof is memoized for this host scope
    with pytest.raises(WindowsBrokerError) as foreign:
        with client.session_scope(denied):
            pass
    assert foreign.value.code == "HOST_BROKER_SESSION_BUSY"
    with pytest.raises(WindowsBrokerError) as plain:
        with client.session_scope("not-a-birth-owner"):
            pass
    assert plain.value.code == "HOST_BROKER_SESSION_BUSY"
    assert client._session_owner == "host-admission-1"
    # Two outermost host claims can never coexist: this RESTORE claim is opened
    # only after the APPLY scope released the single pipe, and while the APPLY
    # was live a same-thread second claim was refused (asserted above by the
    # foreign-owner BUSY cases riding that same scope entry path).
    scope.release()
    assert client._transport is None
    # A RESTORE host scope admits no children: every cross-owner nesting on
    # its thread is refused even for the birth id an APPLY would have proven.
    claim2 = "preflight-row-op-10"
    scope2 = client.session_scope(claim2)
    scope2.__enter__()
    client.note_admission(phase="RESTORE", plan_sha256=profile.sha256,
                          admission_id="restore-admission-1")
    client.host_scope_takeover(claim2, "restore-admission-1", phase="RESTORE")
    with pytest.raises(WindowsBrokerError) as under_restore:
        with client.session_scope(proven):
            pass
    assert under_restore.value.code == "HOST_BROKER_SESSION_BUSY"
    scope2.release()
    scope.release()  # close-once: the already-completed APPLY scope is a no-op
    assert client._transport is None
    assert client._host_launch_authorized == set()


def _host_row(store, admission_id, *, phase="APPLY", state="ADMITTED",
              plan_sha="a" * 64, profile_sha="b" * 64, project_id="p", host_id="h"):
    store.db.execute(
        "INSERT INTO host_control_admissions(admission_id,operation_id,job_id,project_id,"
        "host_id,root_identity_json,profile_sha256,plan_sha256,phase,authorization_ref_sha256,"
        "scope_sha256,baseline_json,baseline_sha256,state) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (admission_id, "op-" + admission_id, "job-" + admission_id, project_id, host_id,
         "{}", profile_sha, plan_sha, phase, "auth-" + admission_id + "-" + phase,
         "c" * 64, "{}", "d" * 64, state))
    store.db.commit()


def _birth_row(store, birth_sha, host_admission_id, *, sequence, birth_state="PENDING",
               plan_sha="a" * 64, profile_sha="b" * 64, project_id="p", host_id="h",
               session_id=None):
    session = session_id or ("session-" + str(sequence))
    store.db.execute(
        "INSERT INTO launch_birth_admissions(birth_sha256,birth_sequence,purpose,"
        "root_operation,operation_id,job_id,host_admission_id,request_hash,project_id,"
        "host_id,profile_sha256,plan_sha256,session_id,runtime_id,role,application_path,"
        "argv_sha256,command_line_sha256,birth_state) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (birth_sha, sequence, "qualify", "host.change.apply", "op-birth-" + str(sequence),
         "job-birth-" + str(sequence), host_admission_id, "e" * 64, project_id, host_id,
         profile_sha, plan_sha, session, "runtime-" + str(sequence), "java",
         "C:\\probe\\java.exe", "f" * 64, "0" * 64, birth_state))
    store.db.commit()


def test_daemon_lineage_verifier_reads_only_durable_store_state(tmp_path):
    store = OperationStore(tmp_path / "lineage.sqlite3")
    _host_row(store, "adm-1")
    _birth_row(store, "c" * 64, "adm-1", sequence=1)
    owner = SimpleNamespace(store=store)
    prove = ControlDaemon._qualified_launch_scope_verifier(
        owner, SimpleNamespace(admission_id="adm-1"))
    assert prove("birth:" + "c" * 32) is True
    assert prove("birth:" + "d" * 32) is False      # no stored birth row
    assert prove("not-a-birth") is False            # owner string shape
    assert prove("birth:" + "c" * 31 + "z") is False
    assert prove(None) is False and prove(7) is False
    # Two stored rows sharing the 32-hex admission-id prefix prove nothing.
    _birth_row(store, "c" * 32 + "d" * 32, "adm-1", sequence=2)
    assert prove("birth:" + "c" * 32) is False
    # A closed child, a foreign host admission, or a drifted/dormant APPLY all
    # refuse; the broker still re-verifies everything server-side regardless.
    _birth_row(store, "e" * 64, "adm-1", sequence=3, birth_state="CLOSED")
    assert prove("birth:" + "e" * 32) is False
    _host_row(store, "adm-2")
    _birth_row(store, "f" * 64, "adm-2", sequence=4)
    assert prove("birth:" + "f" * 32) is False
    _host_row(store, "adm-3", phase="RESTORE")
    _birth_row(store, "9" * 64, "adm-3", sequence=5)
    assert ControlDaemon._qualified_launch_scope_verifier(
        owner, SimpleNamespace(admission_id="adm-3"))("birth:" + "9" * 32) is False
    store.db.execute("UPDATE host_control_admissions SET state='RECOVERY_REQUIRED'"
                     " WHERE admission_id='adm-1'")
    store.db.commit()
    assert prove("birth:" + "c" * 32) is False
    store.close()


def _daemon_owner(tmp_path, store, authority, client):
    profile = _pinned_profile()
    wrapper = _windows_t037.WindowsT037ProfileV2(
        profile, "d" * 64, {"device": profile.root.volume_id, "inode": profile.root.file_id},
        "windows-read-control-owner-dacl-persistent-acls")
    owner = SimpleNamespace(
        _windows_t037_profile=wrapper,
        _windows_t037_profile_path=str(tmp_path / "trusted-profile.json"),
        project_authority=authority, store=store,
        _retained_host_control_executors={},
        _host_change_plan_uses_broker=ControlDaemon._host_change_plan_uses_broker,
        _ensure_host_broker_client=lambda _profile: client,
    )
    owner._qualified_launch_scope_verifier = lambda admission: (
        ControlDaemon._qualified_launch_scope_verifier(owner, admission))
    # The registered host-control route calls these as instance methods; the
    # stand-in daemon binds the production implementations explicitly.
    owner._open_host_broker_scope = lambda client, scope_owner: (
        ControlDaemon._open_host_broker_scope(owner, client, scope_owner))
    owner._close_host_broker_scope = lambda scope: (
        ControlDaemon._close_host_broker_scope(owner, scope))
    return owner, wrapper


def test_scoped_host_apply_owns_one_session_and_survives_birth_contention(
        tmp_path, monkeypatch, ledger_gate):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    client = harness["client"]
    client.SESSION_SCOPE_WAIT_S = 0.2
    baseline = [dict(entry) for entry in BASELINE]
    backend.entries = [dict(entry) for entry in baseline]
    plan = loopback_plan(profile)
    apply_ref = "scoped-apply-1"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-scoped-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)

    # While the host operation holds its session, an unrelated Session-0 child
    # launch attempt (a different admission id, a second thread) must be
    # refused before any request; the APPLY itself proceeds.
    probe = []
    original_read = backend.loopback_read

    def probing_read():
        probe.extend(_foreign_birth_outcome(client, "birth:" + "f" * 32))
        return original_read()

    backend.loopback_read = probing_read
    owner, wrapper = _daemon_owner(tmp_path, store, authority, client)
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_t037_qualification, "enroll_executor", lambda *_args: None)
    monkeypatch.setattr(_windows_t037_qualification, "bind_admission", lambda *_args: None)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=plan, phase="APPLY", receipt=None,
        authorization_ref=apply_ref, approval=resources.HostChangeApproval(plan.sha256, apply_ref),
        provider=executor.provider, authority=executor.authority)
    record = {"executor": None, "key": ("route", "w30-apply")}
    receipt = ControlDaemon._execute_registered_host_control(owner, request, record)
    assert [item["resource_kind"] for item in receipt.actions] == ["windows_loopback_exemption"]
    # Every observation read that rode the claimed session (the baseline plus
    # the readback verifications) was probed from a second thread: each
    # concurrent unrelated birth was refused with the same bounded BUSY and
    # none of them entered or sent a request.
    assert probe and all(code == "HOST_BROKER_SESSION_BUSY" for code in probe)
    assert backend.entries == baseline + [target_entry(profile.windows_isolation)]
    apply_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    assert apply_row["state"] == "APPLIED"
    assert store.get_operation(apply_row["operation_id"])["status"] == "SUCCEEDED"
    preflight = store.db.execute(
        "SELECT status,result FROM operations WHERE operation='host.broker.preflight'").fetchone()
    assert preflight["status"] == "SUCCEEDED"
    # Exactly one authenticated session carried the whole operation: the
    # preflight read rode the claim-owned session before any admission id
    # existed, and the mutation rode the same session after the takeover.
    assert log["hellos"] == 1
    assert [op for op in log["ops"] if op in MUTATION_OPS] == ["loopback.write"]
    assert log["ops"].count("loopback.read") >= 1
    # The operation left no ownership behind and released the single lock.
    assert client._transport is None
    assert client._session_owner is None
    assert client._scope_thread is None
    assert client._host_scope_takeover is None
    assert not client._scope_lock.locked()
    # The consumed one-use authorization cannot reopen the pipe: the replay
    # is refused before any new session or request.
    with pytest.raises(ExecutionContractError) as replay:
        ControlDaemon._execute_registered_host_control(
            owner, request, {"executor": None, "key": ("route", "w30-replay")})
    assert replay.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"
    assert log["hellos"] == 1
    provider.close()


def test_ambiguous_close_before_commit_stays_unknown_and_closes_once(
        tmp_path, monkeypatch, ledger_gate):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log, failing_close=True)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    client = harness["client"]
    baseline = [dict(entry) for entry in BASELINE]
    backend.entries = [dict(entry) for entry in baseline]
    plan = loopback_plan(profile)
    apply_ref = "scoped-apply-close-fail"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-scoped-close")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    owner, wrapper = _daemon_owner(tmp_path, store, authority, client)
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_t037_qualification, "enroll_executor", lambda *_args: None)
    monkeypatch.setattr(_windows_t037_qualification, "bind_admission", lambda *_args: None)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=plan, phase="APPLY", receipt=None,
        authorization_ref=apply_ref, approval=resources.HostChangeApproval(plan.sha256, apply_ref),
        provider=executor.provider, authority=executor.authority)
    # The unresolved terminal close surfaces through the loopback owner route
    # as that route's own recovery code, with the broker-session UNKNOWN
    # preserved as the cause: the danger signal stays "effect state uncertain,
    # no replay".
    with pytest.raises(ExecutionContractError) as failure:
        ControlDaemon._execute_registered_host_control(
            owner, request, {"executor": None, "key": ("route", "w30-close")})
    assert failure.value.code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert failure.value.safe_retry is False
    assert failure.value.details["cause_code"] == "HOST_CHANGE_BROKER_SESSION_UNKNOWN"
    assert failure.value.details["write_attempted"] is True
    # The mutation itself completed before the close boundary, and nothing is
    # compensated or undone: recovery must reconcile against this post-image.
    assert backend.entries == baseline + [target_entry(profile.windows_isolation)]
    # The close was attempted exactly once: close-before-terminal failed, the
    # finally block could not re-close, and the durable terminal success was
    # never committed behind the unresolved close.
    assert log["close_attempts"] == 1
    assert log["hellos"] == 1
    admission_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    operation = store.get_operation(admission_row["operation_id"])
    # The operation stays UNKNOWN with RECOVERY_REQUIRED as its durable result:
    # the terminal success was never committed behind the unresolved close, and
    # nothing about the completed mutation is relabeled safe to retry.
    assert operation["status"] == "UNKNOWN"
    assert operation["result"]["execution_state"] == "UNKNOWN"
    assert operation["result"]["host_change_state"] == "RECOVERY_REQUIRED"
    assert operation["result"]["cause_code"] == "HOST_CHANGE_BROKER_SESSION_UNKNOWN"
    assert operation["result"]["safe_retry"] is False
    # The admission state is carried by the durable readback step event, which
    # really happened before the close boundary: the mutation itself is proven,
    # and the recovery duty lives in the UNKNOWN operation result above.  The
    # journal deliberately refuses a RECOVERY_REQUIRED event once every step is
    # readback-verified (no active intent), and the executor swallows that
    # refusal rather than corrupting a fully verified sequence.
    assert admission_row["state"] == "APPLIED"
    events = [json.loads(row["metadata"])["event"] for row in store.db.execute(
        "SELECT metadata FROM job_events WHERE job_id=? AND event=?"
        " ORDER BY id", (admission_row["job_id"],
                         "HostControlMutationJournalV2")).fetchall()]
    assert events == ["APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED"], events
    # And no durable APPLY success exists for anyone to replay against.
    succeeded = store.db.execute(
        "SELECT 1 FROM host_control_admissions a JOIN operations o"
        " ON o.operation_id=a.operation_id"
        " WHERE a.phase='APPLY' AND o.status='SUCCEEDED'").fetchone()
    assert succeeded is None
    preflight = store.db.execute(
        "SELECT status FROM operations WHERE operation='host.broker.preflight'").fetchone()
    assert preflight["status"] == "UNKNOWN"
    # The unresolved close fences the client: no reconnect, no auto-replay.
    with pytest.raises(WindowsBrokerError) as fenced:
        client.session_scope("birth:" + "0" * 32).__enter__()
    assert fenced.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN"
    assert log["close_attempts"] == 1 and log["hellos"] == 1
    with pytest.raises(ExecutionContractError) as replay:
        ControlDaemon._claim_host_broker_preflight(
            SimpleNamespace(store=store), request)
    assert replay.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"
    provider.close()


def test_scoped_host_restore_refuses_nested_and_foreign_births(tmp_path, monkeypatch, ledger_gate):
    log = _new_log()
    harness = _scoped_harness(tmp_path, log)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    client = harness["client"]
    client.SESSION_SCOPE_WAIT_S = 0.2
    baseline = [dict(entry) for entry in BASELINE]
    backend.entries = [dict(entry) for entry in baseline]
    plan = loopback_plan(profile)
    apply_ref, restore_ref = "scoped-restore-apply", "scoped-restore-once"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-scoped-restore")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    # The APPLY here runs over its own explicit scope (not the daemon route);
    # the RESTORE below is what goes through the scoped daemon path.
    with client.session_scope("pre-apply-reference"):
        receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert client._transport is None
    provider.close()
    provider = _write_provider_for_restore(tmp_path, profile, plan, receipt, baseline, restore_ref)
    authority.authorization_verifier = provider
    executor.provider = provider

    probe = []
    original_read = backend.loopback_read

    def probing_read():
        probe.extend(_foreign_birth_outcome(client, "birth:" + "a" * 32))
        return original_read()

    backend.loopback_read = probing_read
    owner, wrapper = _daemon_owner(tmp_path, store, authority, client)
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_t037_qualification, "enroll_executor", lambda *_args: None)
    monkeypatch.setattr(_windows_t037_qualification, "bind_admission", lambda *_args: None)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=plan, phase="RESTORE", receipt=receipt,
        authorization_ref=restore_ref, approval=None,
        provider=executor.provider, authority=executor.authority)
    result = ControlDaemon._execute_registered_host_control(
        owner, request, {"executor": None, "key": ("route", "w30-restore")})
    assert result["execution_state"] == "SUCCEEDED"
    # As with APPLY, every RESTORE observation read rode the claimed session;
    # every concurrent foreign birth hit the same bounded BUSY.
    assert probe and all(code == "HOST_BROKER_SESSION_BUSY" for code in probe)
    assert backend.entries == baseline
    restore_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='RESTORE'").fetchone()
    assert restore_row["state"] == "RESTORED"
    preflight = store.db.execute(
        "SELECT status FROM operations WHERE operation='host.broker.preflight'").fetchone()
    assert preflight["status"] == "SUCCEEDED"
    assert client._transport is None and client._host_scope_takeover is None
    assert not client._scope_lock.locked()
    provider.close()


def _write_provider_for_restore(tmp_path, profile, plan, receipt, baseline, restore_ref):
    from tests.test_windows_host_change import _write_provider
    return _write_provider(Path(tmp_path) / "provider-scoped-restore-2", profile, [
        restore_grant(profile, plan, receipt, baseline, ref=restore_ref)])


class _LostAfterSendTransport(SoftwareBrokerTransport):
    """The bytes left this process; the answer can then never be known."""

    def __init__(self, server, log):
        super().__init__(server, BROKER_PID, CLIENT_PID)
        self._log = log

    def request(self, frame):
        message = json.loads(frame[4:].decode("utf-8"))
        if message.get("type") == "REQ":
            self._log["ops"].append(message["op"])
            raise ConnectionError("injected transport loss after dispatch")
        return super().request(frame)


def test_a_lost_read_transport_is_unknown_and_fences_the_session(tmp_path):
    """A read is not a definite negative when its transport disappears.

    The request already travelled, so the broker may have answered or acted;
    the client must classify the observation as unestablished and refuse to
    keep using the session, instead of handing the caller a plain "refused"
    that reads as a proven absence.  One close, one fence, no implicit retry.
    """
    log = _new_log()
    harness = _harness(tmp_path, transport_factory=lambda server:
                       _LostAfterSendTransport(server, log), open_session=True)
    client = harness["client"]
    with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
        client.call("loopback.read", {})
    assert caught.value.code == "HOST_BROKER_IPC_UNKNOWN"
    assert caught.value.safe_retry is False
    assert caught.value.details["effect_attempted"] is False
    assert caught.value.details["read_state"] == "UNKNOWN"
    assert caught.value.details["replayed"] is False
    assert log["ops"] == ["loopback.read"]
    # The session is fenced: nothing is re-read on the stale connection, and no
    # second close is attempted for a transport this process already gave up.
    with pytest.raises(WindowsBrokerError) as fenced:
        client.call("loopback.read", {})
    assert fenced.value.code == "HOST_BROKER_SESSION_REQUIRED"
    assert log["ops"] == ["loopback.read"]
    assert client._transport is None
