"""W15 ordered SCM bootstrap sequence: separately approved steps, one live SCM lifetime.

Covers the confirmed integration gap: a single isolated loopback APPLY/RESTORE
is not the requested full lifecycle. The loopback exemption plan and the
WFP/qualification-bearing CREATE plans stay separate plans with separate
provider grants, but they must run in a declared order inside one live SCM
service lifetime, and the restore sequence must run in the exact reverse order
bound to the original durable receipts. All lifecycle cases run through the
real SCM broker, the trusted in-process issuer, the ControlDaemon sequence and
single-request routes, the OperationStore journal, and the loopback/WFP leaves
against a SOFTWARE_ONLY executor. Nothing here is native Windows acceptance.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp import _windows_t037_bootstrap as bootstrap
from comsol_mcp import _windows_t037_qualification_recipe as recipe
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_broker import (SERVICE_CONTROL_STOP, WindowsScmError,
                                             WindowsScmServiceBroker, _SCM_TEST_API_TOKEN)
from tests.test_windows_host_change import (FakeWfp, _apply_grant, _grant, _plan, _profile,
                                            _restore_sha, _write_provider)
from tests.test_windows_t037_broker import _ScmApi
from tests.test_windows_w15_loopback import BASELINE, loopback_manifest, loopback_plan, restore_grant

_SHA_RE = re.compile(r"\A[0-9a-f]{64}\Z")


_OPEN_OPERATION_STORES: list[OperationStore] = []


@pytest.fixture(autouse=True)
def _close_operation_stores():
    """Close every OperationStore created during the test after teardown begins.

    environment() keeps the store usable for post-run assertions; closing it here
    prevents the sqlite connection from being finalized by the garbage collector,
    which raises ResourceWarning under -W error.
    """
    yield
    while _OPEN_OPERATION_STORES:
        _OPEN_OPERATION_STORES.pop().close()


class CompositeHost(FakeWfp):
    """One software API serving both the WFP filter leaf and the loopback list."""

    def __init__(self, profile, action, baseline):
        super().__init__(profile, action)
        self.loopback_state = [dict(item) for item in baseline]
        self.loopback_sets = []

    def _loopback_get(self):
        return [dict(item) for item in self.loopback_state]

    def _loopback_set(self, entries):
        self.loopback_sets.append({"entries": [dict(item) for item in entries],
                                   "wfp_filters": len(self.filters)})
        self.loopback_state = [dict(item) for item in entries]


def environment(tmp_path, monkeypatch, plans, refs):
    profile = _profile()
    store = OperationStore(tmp_path / "operations.sqlite")
    _OPEN_OPERATION_STORES.append(store)
    _, wfp_action = changes._normalize_supported_plan(_plan(profile), profile)
    host = CompositeHost(profile, wfp_action, BASELINE)
    grants = [_apply_grant(profile, plan, ref) for plan, ref in zip(plans, refs, strict=True)]
    provider = _write_provider(tmp_path / "provider", profile, grants)
    authority = ProjectAuthority(store, workspace_root=tmp_path,
                                 permission_provider=lambda: {"host_control", "inspect"},
                                 grant_ceiling={"host_control", "inspect"},
                                 authorization_verifier=provider)
    monkeypatch.setattr(authority, "authorize_operation",
                        lambda project_id, permission: {
                            "project_id": project_id, "workspace": profile.root.path,
                            "policy": {"permissions": [permission]}})
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=host,
        token=changes._SOFTWARE_TEST_TOKEN)
    daemon = ControlDaemon.__new__(ControlDaemon)
    daemon.store = store
    daemon.project_authority = authority
    wrapper = WindowsT037ProfileV2(profile, "a" * 64, {"device": 1, "inode": 2},
                                   "SOFTWARE_FIXTURE_ONLY")
    daemon._windows_t037_profile = wrapper
    daemon._windows_t037_profile_path = "public-profile"
    daemon._retained_host_control_executors = {}
    daemon._scoped_host_provider = provider
    monkeypatch.setattr("comsol_mcp._windows_t037.load_trusted_profile", lambda path: wrapper)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        classmethod(lambda cls, **kw: executor))
    daemon.queue = ThreadPoolExecutor(max_workers=1)
    daemon._dispatch_condition = threading.Condition()
    daemon._closing = False
    daemon._control_dispatch_inflight = 0
    return SimpleNamespace(profile=profile, store=store, host=host, provider=provider,
                           authority=authority, executor=executor, daemon=daemon, wrapper=wrapper)


def broker_run(name, service_main, scm):
    WindowsScmServiceBroker._for_software_test(
        name, service_main, api=scm, token=_SCM_TEST_API_TOKEN).run()


def step_envelope(index, phase, plan, ref, receipt=None):
    return {"step_index": index, "phase": phase, "authorization_ref": ref,
            "plan": {"payload_json": plan.payload_json, "sha256": plan.sha256},
            "receipt": receipt}


def sequence_document(wrapper, profile, phase, steps, apply_plan_order=None):
    return json.dumps({
        "schema": bootstrap.SEQUENCE_SCHEMA, "service_name": wrapper.service_name,
        "profile_source_sha256": wrapper.source_sha256, "host_profile_sha256": profile.sha256,
        "project_id": profile.project_id, "phase": phase,
        "apply_plan_order": apply_plan_order, "steps": steps}, sort_keys=True).encode()


def v1_document(wrapper, profile, plan, phase, ref, receipt=None):
    return json.dumps({
        "schema": bootstrap.SCHEMA, "service_name": wrapper.service_name,
        "profile_source_sha256": wrapper.source_sha256, "host_profile_sha256": profile.sha256,
        "project_id": profile.project_id, "phase": phase, "authorization_ref": ref,
        "plan": {"payload_json": plan.payload_json, "sha256": plan.sha256},
        "receipt": receipt_envelope(receipt) if receipt is not None else None},
        sort_keys=True).encode()


def receipt_envelope(receipt):
    return {"plan_sha256": receipt.plan_sha256, "host_id": receipt.host_id,
            "platform": receipt.platform,
            "actions": [dict(item) for item in receipt.actions],
            "receipt_sha256": receipt.receipt_sha256}


def durable_receipts(store):
    rows = store.db.execute(
        "SELECT o.result FROM host_control_admissions a "
        "JOIN operations o ON o.operation_id=a.operation_id "
        "WHERE a.phase='APPLY' AND o.status='SUCCEEDED' ORDER BY a.rowid").fetchall()
    out = []
    for row in rows:
        body = json.loads(row["result"])["applied_receipt"]
        out.append(resources.AppliedHostChangeReceipt(
            body["plan_sha256"], body["host_id"], body["platform"],
            tuple(body["actions"]), body["receipt_sha256"]))
    return out


def fake_loopback_receipt(profile, plan):
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    target = loopback.target_entry(profile.windows_isolation)
    rows = [{"action_id": action["action_id"], "resource_kind": "windows_loopback_exemption",
             "resource_key": action["resource_key"],
             "created_resource_sha256": loopback.config_sha(BASELINE + [target]),
             "prior_resource_sha256": loopback.config_sha(BASELINE), "prior_backup_path": None}]
    body = loopback.receipt_body(plan, profile, rows)
    return {"plan_sha256": plan.sha256, "host_id": profile.host_id, "platform": "windows",
            "actions": rows, "receipt_sha256": loopback.digest(body)}


def fake_wfp_receipt(profile, plan):
    action = changes._normalize_supported_actions(plan, profile)[1][0]
    rows = [{"action_id": action["action_id"], "created_resource_sha256": "a" * 64,
             "prior_resource_sha256": None, "prior_backup_path": None}]
    body = changes._receipt_payload(plan, profile, tuple(rows))
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {"plan_sha256": plan.sha256, "host_id": profile.host_id, "platform": "windows",
            "actions": rows, "receipt_sha256": hashlib.sha256(canonical.encode()).hexdigest()}


def review_fields(manifest):
    keys = ("action_id", "resource_kind", "resource_name", "operation", "desired",
            "baseline_identity", "baseline_sha256", "backup_path", "backup_sha256")
    return [{key: action.get(key) for key in keys} for action in manifest]


def admission_rows(store):
    return [dict(row) for row in store.db.execute(
        "SELECT phase,state,plan_sha256,source_plan_sha256,source_receipt_sha256 "
        "FROM host_control_admissions ORDER BY rowid")]


def test_apply_sequence_reaches_terminal_success_for_loopback_before_wfp_effect(tmp_path, monkeypatch):
    """The WFP step is dispatched only after the loopback step confirmed terminal success."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_plan = _plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan, wfp_plan],
                      ["loopback-apply-once", "wfp-apply-once"])
    doc = sequence_document(env.wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", wfp_plan, "wfp-apply-once")])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    observed, runtime_box, boundary, outcomes = [], {}, {}, {}
    original_submit = env.daemon._submit_scm_host_control

    def observing(runtime, **kwargs):
        rows = env.store.db.execute(
            "SELECT phase,state FROM host_control_admissions ORDER BY rowid").fetchall()
        observed.append({
            "plan_sha256": kwargs["plan"].sha256,
            "runtime_is_live_original": runtime is runtime_box["runtime"] and runtime.is_active,
            "admissions_before": [(row["phase"], row["state"]) for row in rows],
            "loopback_sids": [entry["sid_string"] for entry in env.host.loopback_state]})
        return original_submit(runtime, **kwargs)

    monkeypatch.setattr(env.daemon, "_submit_scm_host_control", observing)
    env.host.before_create = lambda: boundary.update(
        {"loopback_sets_at_wfp_effect": len(env.host.loopback_sets),
         "exempted_at_wfp_effect": loopback.target_entry(profile.windows_isolation)["sid_string"]
                                   in [entry["sid_string"] for entry in env.host.loopback_state]})

    def service_main(runtime):
        runtime.mark_running()
        runtime_box["runtime"] = runtime
        outcomes["value"] = bootstrap.submit_bootstrap(
            env.daemon, runtime, "sequence-apply").result(timeout=15)
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    value = outcomes["value"]
    target = loopback.target_entry(profile.windows_isolation)
    assert value["schema"] == bootstrap.SEQUENCE_OUTCOME_SCHEMA
    assert value["sequence_state"] == "SUCCEEDED" and value["phase"] == "APPLY"
    assert value["source_sha256"] == hashlib.sha256(doc).hexdigest()
    assert [(item["step_index"], item["plan_sha256"]) for item in value["completed_steps"]] == [
        (0, lb_plan.sha256), (1, wfp_plan.sha256)]
    assert all(_SHA_RE.fullmatch(item["step_source_sha256"]) for item in value["completed_steps"])
    assert observed[0]["admissions_before"] == []
    assert observed[1]["admissions_before"] == [("APPLY", "APPLIED")]
    assert observed[1]["plan_sha256"] == wfp_plan.sha256
    assert target["sid_string"] in observed[1]["loopback_sids"]
    assert all(entry["runtime_is_live_original"] for entry in observed)
    assert boundary == {"loopback_sets_at_wfp_effect": 1, "exempted_at_wfp_effect": True}
    assert env.host.loopback_state == BASELINE + [target]
    assert len(env.host.filters) == 1 and env.host.calls == ["create"]
    rows = admission_rows(env.store)
    assert [(row["phase"], row["state"]) for row in rows] == [("APPLY", "APPLIED")] * 2
    assert env.store.db.execute(
        "SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
    assert not env.daemon._retained_host_control_executors
    assert scm.dispatch_count == 1  # both steps ran inside one live SCM service run


def test_restore_sequence_reverses_apply_order_and_binds_original_receipts(tmp_path, monkeypatch):
    """RESTORE runs WFP first and loopback last, each bound to its durable receipt."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_plan = _plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan, wfp_plan],
                      ["loopback-apply-once", "wfp-apply-once"])
    apply_doc = sequence_document(env.wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", wfp_plan, "wfp-apply-once")])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: apply_doc)
    outcomes = {}

    def apply_main(runtime):
        runtime.mark_running()
        outcomes["apply"] = bootstrap.submit_bootstrap(
            env.daemon, runtime, "sequence-apply").result(timeout=15)
        assert apply_scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    def restore_main(runtime):
        runtime.mark_running()
        outcomes["restore"] = bootstrap.submit_bootstrap(
            env.daemon, runtime, "sequence-restore").result(timeout=15)
        assert restore_scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    try:
        apply_scm = _ScmApi()
        broker_run(profile.windows_isolation.service_name, apply_main, apply_scm)
        applied = durable_receipts(env.store)
        assert [receipt.plan_sha256 for receipt in applied] == [lb_plan.sha256, wfp_plan.sha256]
        lb_receipt, wfp_receipt = applied
        wfp_restore_sha = _restore_sha(profile, wfp_plan, wfp_receipt,
                                       wfp_receipt.actions[0]["created_resource_sha256"])
        env.provider.close()
        restore_provider = _write_provider(tmp_path / "restore-provider", profile, [
            _grant(profile, "host.change.restore", "wfp-restore-once", wfp_restore_sha,
                   phase="RESTORE", source_plan=wfp_plan.sha256,
                   source_receipt=wfp_receipt.receipt_sha256),
            restore_grant(profile, lb_plan, lb_receipt, BASELINE, ref="loopback-restore-once")])
        env.daemon._scoped_host_provider = restore_provider
        env.authority.authorization_verifier = restore_provider
        env.executor.provider = restore_provider
        restore_doc = sequence_document(env.wrapper, profile, "RESTORE", [
            step_envelope(0, "RESTORE", wfp_plan, "wfp-restore-once",
                          receipt_envelope(wfp_receipt)),
            step_envelope(1, "RESTORE", lb_plan, "loopback-restore-once",
                          receipt_envelope(lb_receipt))],
            apply_plan_order=[lb_plan.sha256, wfp_plan.sha256])
        monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: restore_doc)
        restore_scm = _ScmApi()
        broker_run(profile.windows_isolation.service_name, restore_main, restore_scm)
        restore_provider.close()
    finally:
        env.daemon.queue.shutdown(wait=True)
    assert outcomes["apply"]["sequence_state"] == "SUCCEEDED"
    assert outcomes["restore"]["sequence_state"] == "SUCCEEDED"
    rows = admission_rows(env.store)
    assert [row["phase"] for row in rows] == ["APPLY", "APPLY", "RESTORE", "RESTORE"]
    assert [(row["phase"], row["state"]) for row in rows] == [
        ("APPLY", "APPLIED"), ("APPLY", "APPLIED"),
        ("RESTORE", "RESTORED"), ("RESTORE", "RESTORED")]
    assert rows[0]["plan_sha256"] == lb_plan.sha256 and rows[1]["plan_sha256"] == wfp_plan.sha256
    assert rows[2]["source_plan_sha256"] == wfp_plan.sha256
    assert rows[2]["source_receipt_sha256"] == wfp_receipt.receipt_sha256
    assert rows[3]["source_plan_sha256"] == lb_plan.sha256
    assert rows[3]["source_receipt_sha256"] == lb_receipt.receipt_sha256
    target = loopback.target_entry(profile.windows_isolation)
    assert env.host.loopback_state == BASELINE and env.host.filters == {}
    assert env.host.calls == ["create", "delete"]
    assert env.host.loopback_sets[1]["wfp_filters"] == 0  # loopback restored after WFP removal
    assert env.store.db.execute(
        "SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 4
    assert not env.daemon._retained_host_control_executors
    assert apply_scm.dispatch_count == 1 and restore_scm.dispatch_count == 1


@pytest.mark.parametrize("code,details", [
    ("HOST_CHANGE_BROKER_SESSION_UNKNOWN",
     {"execution_state": "UNKNOWN", "host_change_state": "RECOVERY_REQUIRED"}),
    ("HOST_CHANGE_RECOVERY_REQUIRED", {"admission_id": "original"}),
    ("SCM_BOOTSTRAP_STEP_TERMINAL_UNCONFIRMED", None),
])
def test_sequence_preserves_unknown_broker_recovery_and_stops(code, details):
    calls = []

    def submit(_runtime, **kwargs):
        calls.append(kwargs["authorization_ref"])
        pending = Future()
        if details is None:
            pending.set_result({"success": True})  # not the required typed APPLY receipt
        else:
            pending.set_exception(changes.WindowsHostChangeError(
                code, "injected broker uncertainty", safe_retry=False,
                stage="execution", details=details))
        return pending

    steps = tuple(bootstrap.BootstrapStep(
        index, "APPLY", "reference-" + str(index), SimpleNamespace(sha256="1" * 64),
        None, "2" * 64) for index in range(2))
    sequence = bootstrap.BootstrapSequenceRequest("APPLY", steps, None, "3" * 64)
    owner = SimpleNamespace(_submit_scm_host_control=submit)
    with pytest.raises(WindowsScmError) as stopped:
        ControlDaemon._submit_scm_host_control_sequence(owner, object(), sequence).result(timeout=5)
    assert stopped.value.code == "SCM_BOOTSTRAP_SEQUENCE_STOPPED"
    assert stopped.value.safe_retry is False
    assert stopped.value.details["execution_state"] == "UNKNOWN"
    assert stopped.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert stopped.value.details["reason_code"] == code
    assert calls == ["reference-0"]


def test_sequence_internal_exception_reports_unknown_and_never_replays():
    calls = []

    def submit(_runtime, **kwargs):
        calls.append(kwargs["authorization_ref"])
        pending = Future()
        pending.set_result(resources.AppliedHostChangeReceipt(
            "1" * 64, "host", "windows", (), "2" * 64))
        return pending

    # The synthetic step produces a typed receipt but loses its plan identity
    # when the orchestrator records completion; that exception is outside the
    # inner dispatch try and must still be reported as an unknown outcome.
    step = bootstrap.BootstrapStep(0, "APPLY", "reference", object(), None, "3" * 64)
    sequence = bootstrap.BootstrapSequenceRequest("APPLY", (step,), None, "4" * 64)
    owner = SimpleNamespace(_submit_scm_host_control=submit)
    with pytest.raises(WindowsScmError) as stopped:
        ControlDaemon._submit_scm_host_control_sequence(owner, object(), sequence).result(timeout=5)
    assert stopped.value.code == "SCM_BOOTSTRAP_SEQUENCE_INTERNAL"
    assert stopped.value.safe_retry is False
    assert stopped.value.details["execution_state"] == "UNKNOWN"
    assert stopped.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert calls == ["reference"]


def test_sequence_stops_when_qualification_bearing_step_cannot_enroll(tmp_path, monkeypatch):
    """A qualification-bearing WFP APPLY stays gated: enroll failure stops, owners retained."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_manifest = review_fields(_plan(profile).as_dict()["change_manifest"])
    qual_plan = resources.build_host_change_plan(
        profile, change_manifest=wfp_manifest,
        operator_inputs={recipe.KEY: recipe.QualificationRecipe(
            "9" * 64, "fixture-runtime", "6.4.0.293", ("server", "worker")).as_dict()})
    env = environment(tmp_path, monkeypatch, [lb_plan, qual_plan],
                      ["loopback-apply-once", "qual-wfp-apply-once"])
    doc = sequence_document(env.wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", qual_plan, "qual-wfp-apply-once")])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        try:
            bootstrap.submit_bootstrap(env.daemon, runtime, "sequence-qual").result(timeout=15)
        except BaseException as exc:
            holder["error"] = exc
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    error = holder["error"]
    assert isinstance(error, WindowsScmError) and error.code == "SCM_BOOTSTRAP_SEQUENCE_STOPPED"
    assert error.details["reason_code"] == "T037_QUALIFICATION_OWNER_REQUIRED"
    assert error.details["stopped_at_step"] == 1
    assert error.details["completed_step_count"] == 1
    assert error.details["dispatched_after_stop"] is False
    assert error.details["cancelled"] is False and error.details["replayed"] is False
    rows = admission_rows(env.store)
    assert [(row["phase"], row["plan_sha256"]) for row in rows] == [("APPLY", lb_plan.sha256)]
    target = loopback.target_entry(profile.windows_isolation)
    assert env.host.loopback_state == BASELINE + [target]  # completed step keeps its effect
    assert env.host.filters == {} and env.host.calls == []
    retained = list(env.daemon._retained_host_control_executors.values())
    assert len(retained) == 1
    assert getattr(retained[0]["first_cause"], "code", None) == "T037_QUALIFICATION_OWNER_REQUIRED"


def test_sequence_requires_each_step_to_have_its_own_approved_grant(tmp_path, monkeypatch):
    """The second plan without its own provider grant stops the sequence; the first stays applied."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_plan = _plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan], ["loopback-apply-once"])
    doc = sequence_document(env.wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", wfp_plan, "wfp-apply-once")])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        try:
            bootstrap.submit_bootstrap(env.daemon, runtime, "sequence-unapproved").result(timeout=15)
        except BaseException as exc:
            holder["error"] = exc
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    error = holder["error"]
    assert error.code == "SCM_BOOTSTRAP_SEQUENCE_STOPPED"
    assert error.details["reason_code"] == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
    assert error.details["stopped_at_step"] == 1 and error.details["completed_step_count"] == 1
    rows = admission_rows(env.store)
    assert [(row["phase"], row["plan_sha256"]) for row in rows] == [("APPLY", lb_plan.sha256)]
    assert env.host.filters == {} and env.host.calls == []


def test_sequence_stops_without_admission_when_the_daemon_is_closing(tmp_path, monkeypatch):
    """A closing daemon admits nothing: zero admissions, zero host effects, no dispatch."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_plan = _plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan, wfp_plan],
                      ["loopback-apply-once", "wfp-apply-once"])
    doc = sequence_document(env.wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", wfp_plan, "wfp-apply-once")])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        env.daemon._closing = True
        try:
            bootstrap.submit_bootstrap(env.daemon, runtime, "sequence-closing").result(timeout=15)
        except BaseException as exc:
            holder["error"] = exc
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    error = holder["error"]
    assert error.code == "SCM_BOOTSTRAP_SEQUENCE_STOPPED"
    assert error.details["reason_code"] == "CONTROL_DAEMON_CLOSING"
    assert error.details["stopped_at_step"] == 0 and error.details["completed_step_count"] == 0
    assert admission_rows(env.store) == []
    assert env.host.loopback_state == BASELINE and env.host.loopback_sets == []
    assert env.host.calls == []
    assert env.daemon._control_dispatch_inflight == 0


def test_v1_single_request_route_keeps_its_original_lane_future(tmp_path, monkeypatch):
    """V1 documents keep the original single-request parse and direct lane behavior."""
    profile = _profile()
    lb_plan = loopback_plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan], ["apply-once"])
    doc = v1_document(env.wrapper, profile, lb_plan, "APPLY", "apply-once")
    parsed = bootstrap.parse_bootstrap(doc, env.wrapper)
    assert parsed.phase == "APPLY" and parsed.receipt is None and parsed.plan == lb_plan
    assert parsed.source_sha256 == hashlib.sha256(doc).hexdigest()
    with pytest.raises(Exception):
        parsed.phase = "RESTORE"
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        future = bootstrap.submit_bootstrap(env.daemon, runtime, "v1-apply")
        holder["result"] = future.result(timeout=15)
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    assert type(holder["result"]) is resources.AppliedHostChangeReceipt
    assert env.host.loopback_state == BASELINE + [loopback.target_entry(profile.windows_isolation)]


def test_malformed_sequence_is_refused_at_submit_before_any_dispatch(tmp_path, monkeypatch):
    profile = _profile()
    lb_plan = loopback_plan(profile)
    wfp_plan = _plan(profile)
    env = environment(tmp_path, monkeypatch, [lb_plan, wfp_plan],
                      ["loopback-apply-once", "wfp-apply-once"])
    doc = sequence_document(env.wrapper, profile, "APPLY", [])
    monkeypatch.setattr(bootstrap, "read_private_bootstrap", lambda _path: doc)
    holder = {}

    def service_main(runtime):
        runtime.mark_running()
        try:
            bootstrap.submit_bootstrap(env.daemon, runtime, "sequence-empty")
        except BaseException as exc:
            holder["error"] = exc
        assert scm.handler(SERVICE_CONTROL_STOP, 0, None, None) == 0

    scm = _ScmApi()
    try:
        broker_run(profile.windows_isolation.service_name, service_main, scm)
    finally:
        env.daemon.queue.shutdown(wait=True)
    assert holder["error"].code == "SCM_BOOTSTRAP_STEPS_INVALID"
    assert admission_rows(env.store) == []
    assert env.host.loopback_state == BASELINE and env.host.loopback_sets == []
    assert env.host.calls == []


def _parse_context():
    profile = _profile()
    wrapper = WindowsT037ProfileV2(profile, "a" * 64, {"device": 1, "inode": 2},
                                   "SOFTWARE_FIXTURE_ONLY")
    return profile, wrapper, loopback_plan(profile), _plan(profile)


def _apply_document(profile, wrapper, lb_plan, wfp_plan):
    return json.loads(sequence_document(wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once"),
        step_envelope(1, "APPLY", wfp_plan, "wfp-apply-once")]))


def test_sequence_document_refusals():
    profile, wrapper, lb_plan, wfp_plan = _parse_context()
    second_loopback = resources.build_host_change_plan(
        profile, change_manifest=[dict(loopback_manifest(profile), action_id="loopback-exempt-b")],
        operator_inputs={})

    def unknown_top(document):
        document["surprise"] = 1

    def v1_schema(document):
        document["schema"] = bootstrap.SCHEMA

    def empty_steps(document):
        document["steps"] = []

    def too_many_steps(document):
        document["steps"] = [{} for _ in range(bootstrap.MAX_SEQUENCE_STEPS + 1)]

    def bad_step_index(document):
        document["steps"][0]["step_index"] = 1
        document["steps"][1]["step_index"] = 0

    def unknown_step_field(document):
        document["steps"][0]["surprise"] = 1

    def apply_step_receipt(document):
        document["steps"][0]["receipt"] = {}

    def step_phase_differs(document):
        document["steps"][1]["phase"] = "RESTORE"

    def shared_approval_reference(document):
        document["steps"][1]["authorization_ref"] = "loopback-apply-once"

    def repeated_plan(document):
        document["steps"][1]["plan"] = dict(document["steps"][0]["plan"])

    def overlapping_loopback_scopes(document):
        document["steps"][1] = step_envelope(1, "APPLY", second_loopback, "wfp-apply-once")

    def order_declared_on_apply(document):
        document["apply_plan_order"] = [lb_plan.sha256, wfp_plan.sha256]

    def tampered_plan_payload(document):
        payload = json.loads(document["steps"][1]["plan"]["payload_json"])
        payload["plan_id"] = "00000000-0000-4000-8000-000000000000"
        document["steps"][1]["plan"]["payload_json"] = json.dumps(payload, sort_keys=True)

    def mixed_scope_in_one_step(document):
        mixed = resources.build_host_change_plan(
            profile,
            change_manifest=[loopback_manifest(profile)] + review_fields(
                _plan(profile).as_dict()["change_manifest"]),
            operator_inputs={})
        document["steps"][0] = step_envelope(0, "APPLY", mixed, "loopback-apply-once")

    def wrong_service_binding(document):
        document["service_name"] = "OtherService"

    cases = [
        (unknown_top, "SCM_BOOTSTRAP_SCHEMA_INVALID"),
        (v1_schema, "SCM_BOOTSTRAP_SCHEMA_INVALID"),
        (empty_steps, "SCM_BOOTSTRAP_STEPS_INVALID"),
        (too_many_steps, "SCM_BOOTSTRAP_STEPS_INVALID"),
        (bad_step_index, "SCM_BOOTSTRAP_STEPS_INVALID"),
        (unknown_step_field, "SCM_BOOTSTRAP_STEPS_INVALID"),
        (apply_step_receipt, "SCM_BOOTSTRAP_RECEIPT_INVALID"),
        (step_phase_differs, "SCM_BOOTSTRAP_PHASE_MISMATCH"),
        (shared_approval_reference, "SCM_BOOTSTRAP_AUTHORIZATION_DUPLICATE"),
        (repeated_plan, "SCM_BOOTSTRAP_PLAN_DUPLICATE"),
        (overlapping_loopback_scopes, "SCM_BOOTSTRAP_SCOPE_DUPLICATE"),
        (order_declared_on_apply, "SCM_BOOTSTRAP_APPLY_ORDER_INVALID"),
        (tampered_plan_payload, "HOST_PLAN_TAMPERED"),
        (mixed_scope_in_one_step, "HOST_CHANGE_LOOPBACK_MIXED_PLAN"),
        (wrong_service_binding, "SCM_BOOTSTRAP_PROFILE_MISMATCH"),
    ]
    for mutate, expected_code in cases:
        document = _apply_document(profile, wrapper, lb_plan, wfp_plan)
        mutate(document)
        with pytest.raises(Exception) as captured:
            bootstrap.parse_sequence(json.dumps(document, sort_keys=True).encode(), wrapper)
        assert getattr(captured.value, "code", None) == expected_code, expected_code


def test_restore_sequence_parses_only_the_exact_reverse_order_with_original_receipts():
    profile, wrapper, lb_plan, wfp_plan = _parse_context()
    correct = sequence_document(wrapper, profile, "RESTORE", [
        step_envelope(0, "RESTORE", wfp_plan, "wfp-restore-once", fake_wfp_receipt(profile, wfp_plan)),
        step_envelope(1, "RESTORE", lb_plan, "loopback-restore-once",
                      fake_loopback_receipt(profile, lb_plan))],
        apply_plan_order=[lb_plan.sha256, wfp_plan.sha256])
    parsed = bootstrap.parse_sequence(correct, wrapper)
    assert parsed.phase == "RESTORE"
    assert [step.plan.sha256 for step in parsed.steps] == [wfp_plan.sha256, lb_plan.sha256]
    assert parsed.apply_plan_order == (lb_plan.sha256, wfp_plan.sha256)
    assert parsed.steps[1].receipt.receipt_sha256 and len(parsed.steps[0].source_sha256) == 64
    assert parsed.steps[0].source_sha256 != parsed.steps[1].source_sha256
    assert parsed.source_sha256 == hashlib.sha256(correct).hexdigest()
    with pytest.raises(Exception):
        parsed.phase = "APPLY"

    wrong_order = json.loads(sequence_document(wrapper, profile, "RESTORE", [
        step_envelope(0, "RESTORE", lb_plan, "loopback-restore-once",
                      fake_loopback_receipt(profile, lb_plan)),
        step_envelope(1, "RESTORE", wfp_plan, "wfp-restore-once",
                      fake_wfp_receipt(profile, wfp_plan))],
        apply_plan_order=[lb_plan.sha256, wfp_plan.sha256]))
    with pytest.raises(Exception) as refused:
        bootstrap.parse_sequence(json.dumps(wrong_order, sort_keys=True).encode(), wrapper)
    assert refused.value.code == "SCM_BOOTSTRAP_APPLY_ORDER_INVALID"

    missing_order = json.loads(sequence_document(wrapper, profile, "RESTORE", [
        step_envelope(0, "RESTORE", wfp_plan, "wfp-restore-once"),
        step_envelope(1, "RESTORE", lb_plan, "loopback-restore-once")]))
    with pytest.raises(Exception) as missing:
        bootstrap.parse_sequence(json.dumps(missing_order, sort_keys=True).encode(), wrapper)
    assert missing.value.code == "SCM_BOOTSTRAP_APPLY_ORDER_INVALID"

    bad_order_entry = dict(missing_order)
    bad_order_entry["apply_plan_order"] = ["zz", lb_plan.sha256]
    with pytest.raises(Exception) as bad_entry:
        bootstrap.parse_sequence(json.dumps(bad_order_entry, sort_keys=True).encode(), wrapper)
    assert bad_entry.value.code == "SCM_BOOTSTRAP_APPLY_ORDER_INVALID"


def test_v1_and_sequence_document_shapes_refuse_each_other():
    profile, wrapper, lb_plan, wfp_plan = _parse_context()
    v1_doc = v1_document(wrapper, profile, lb_plan, "APPLY", "apply-once")
    sequence_doc = sequence_document(wrapper, profile, "APPLY", [
        step_envelope(0, "APPLY", lb_plan, "loopback-apply-once")])
    with pytest.raises(Exception) as sequence_via_v1:
        bootstrap.parse_bootstrap(sequence_doc, wrapper)
    assert sequence_via_v1.value.code == "SCM_BOOTSTRAP_SCHEMA_INVALID"
    with pytest.raises(Exception) as v1_via_sequence:
        bootstrap.parse_sequence(v1_doc, wrapper)
    assert v1_via_sequence.value.code == "SCM_BOOTSTRAP_SCHEMA_INVALID"
