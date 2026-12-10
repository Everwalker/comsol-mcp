"""SOFTWARE_ONLY W30 bounded service lifecycle for the original Bootstrap owner.

Offline checks for the two exact plan digests as the only authority, start
(companion SID1 then primary SID3) only behind the complete static
install-tree/ACL/identity comparison and a verified clean stop route, stop
(primary then companion) only behind the exact original runtime resource owner's
child-quiescence witness, liveness bound to the real SCM state plus the pid and
the creation time read on the ORIGINAL retained process HANDLE, proven process
termination before a stop is claimed, restore refusal while running, ambiguous
or unproven, and the absence of false drift from runtime SCM status counters.
Every SDK call and every quiescence witness here is a software model: the
shipped backend refuses the child-quiescence observation, so native start/stop
is BLOCKED and NOT_RUN, never claimed as working.
"""
from __future__ import annotations

import ctypes as C
import copy
import hashlib
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_bootstrap_service_lifecycle as lc
from comsol_mcp import _windows_scm_config_native as n
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID, intent_doc
from tests.test_windows_host_bootstrap_companion import (
    COMPANION, COMPANION_SID, CONFIG_BYTES, CONFIG_RELATIVE, companion_doc)
from tests.test_windows_host_bootstrap_companion_lifecycle import DualServiceFake
from tests.test_windows_bootstrap_broker_materialization import (
    BROKER_SERVICE, BROKER_SID, BrokerWindows, broker_doc, plan_for_companion)
from tests.test_windows_scm_config_materialization import HOST

PROCESS_RIGHTS = 0x1000 | 0x100000  # QUERY_LIMITED_INFORMATION + SYNCHRONIZE


class LifecycleScm:
    """SDK-level Start/Control/QueryStatus/OpenProcess/GetProcessTimes/wait model.

    The real production backend methods run unchanged against the modeled SDK
    entries below; only the ctypes-visible layer is synthetic here.
    """

    service_lifecycle_handle = b._Windows.service_lifecycle_handle
    start_service = b._Windows.start_service
    stop_service = b._Windows.stop_service
    service_status = b._Windows.service_status
    compare_service_name_liveness = b._Windows.compare_service_name_liveness
    open_service_process = b._Windows.open_service_process
    process_birth = b._Windows.process_birth
    process_termination = b._Windows.process_termination
    # Inherited unchanged: the shipped backend cannot produce either child
    # quiescence observation, so a fixture must opt in deliberately.
    service_child_quiescence = b._Windows.service_child_quiescence
    service_child_quiescence_capability = b._Windows.service_child_quiescence_capability

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.next_pid, self.births = 4000, {}
        self.start_fault = self.control_fault = 0
        self.stuck_pending = set()
        # pids whose retained process object never signals, plus each process's
        # reported exit code once it does.
        self.live_processes, self.exit_codes = set(), {}
        self.sdk.update({
            "StartServiceW": self._start_service, "ControlServiceW": self._control_service,
            "QueryServiceStatusEx": self._query_status, "OpenProcess": self._open_process,
            "GetProcessTimes": self._process_times, "WaitForSingleObject": self._wait,
            "GetExitCodeProcess": self._exit_code})

    def _service_row(self, arg):
        kind, row, closed, *_ = self.handles[arg.value]
        assert kind == "service" and not closed
        return self.handle_name[arg.value], row

    def _process_row(self, arg):
        kind, pid, closed, *_ = self.handles[arg.value]
        assert kind == "process" and not closed
        return pid

    def _set_status(self, row, state, controls, win32, specific, checkpoint, wait, pid):
        row["state"], row["pid"] = state, pid
        row["status"] = (row["service_type"], state, controls, win32, specific,
                         checkpoint, wait, pid, 0)

    def _start_service(self, arg, argc, argv_ptr):
        name, row = self._service_row(arg)
        self.calls.append(("StartServiceW", name))
        assert argc == 0 and argv_ptr is None
        if self.start_fault:
            self.error = self.start_fault
            return self.fault("StartServiceW", 0)
        assert row["state"] == 1 and row["pid"] == 0
        self.next_pid += 1
        self.births[self.next_pid] = 132_500_000_000_000_000 + 10_000_000 * self.next_pid
        if name in self.stuck_pending:
            self._set_status(row, 2, 0, 0, 0, 1, 30000, 0)  # START_PENDING forever
        else:
            self._set_status(row, 4, 5, 0, 0, 0, 0, self.next_pid)
        return self.fault("StartServiceW", 1)

    def _control_service(self, arg, control, status):
        name, row = self._service_row(arg)
        self.calls.append(("ControlServiceW", name, control))
        assert control == 1
        if self.control_fault:
            self.error = self.control_fault
            return self.fault("ControlServiceW", 0)
        assert row["state"] == 4 and row["pid"] > 0
        # Stopped again, but with a service-specific exit code that was not
        # present at install: one of the runtime counters Windows legitimately
        # changes across a start/stop cycle.
        self._set_status(row, 1, 0, 0, 7, 0, 0, 0)
        return self.fault("ControlServiceW", 1)

    def _query_status(self, arg, level, buffer, size, needed):
        name, row = self._service_row(arg)
        self.calls.append(("QueryServiceStatusEx", name))
        assert level == 0 and size == C.sizeof(b._ServiceStatus)
        status = C.cast(buffer, C.POINTER(b._ServiceStatus))[0]
        for (field, _), value in zip(status._fields_, row["status"]):
            setattr(status, field, value)
        C.cast(needed, C.POINTER(b.DWORD))[0] = C.sizeof(status)
        return self.fault("QueryServiceStatusEx", 1)

    def _open_process(self, access, inherit, pid):
        self.calls.append(("OpenProcess", access, pid))
        assert access == PROCESS_RIGHTS and inherit is False
        if pid not in self.births:
            self.error = 87
            return 0
        self.error = 0
        return self.handle("process", pid)

    def _process_times(self, arg, created, exited, kernel, user):
        pid = self._process_row(arg)
        birth = self.births[pid]
        for target in (created, exited, kernel, user):
            stamp = C.cast(target, C.POINTER(b._FileTime))[0]
            stamp.low, stamp.high = birth & 0xFFFFFFFF, birth >> 32
        return self.fault("GetProcessTimes", 1)

    def _wait(self, arg, timeout_ms):
        pid = self._process_row(arg)
        self.calls.append(("WaitForSingleObject", pid, timeout_ms))
        return 258 if pid in self.live_processes else 0

    def _exit_code(self, arg, out):
        pid = self._process_row(arg)
        self.calls.append(("GetExitCodeProcess", pid))
        code = 259 if pid in self.live_processes else self.exit_codes.get(pid, 0)
        C.cast(out, C.POINTER(b.DWORD))[0] = code
        return self.fault("GetExitCodeProcess", 1)


class LifecycleDual(LifecycleScm, DualServiceFake):
    pass


class LifecycleBrokerWindows(LifecycleScm, BrokerWindows):
    pass


CAPABILITY_COVERAGE = "PINNED_BINPATH_FLAG_AND_BOUND_HANDSHAKE_AND_OWNED_JOB_CENSUS"


class UnprovenFence:
    """Stand-in for a bound fence witness that never completed its proof.

    The real witness answers from an owner-created Job object; nothing here owns
    one, so this reports False forever.  That is what keeps the lifecycle's
    children diagnostic at UNKNOWN in these fixtures and keeps the full
    install-tree restore refused, exactly as it must be when no native chain
    proof exists.
    """

    def proven_retired(self):
        return False


def runtime_owner(backend, *, live_children=None, witness=True, capability_ok=True,
                  provenance=lc.QUIESCENCE_PROVENANCE, barrier=True):
    """SOFTWARE_ONLY stand-ins so the lifecycle ORDERING can be checked at all.

    Two separate things are modelled here, and they are deliberately separable:

    * the clean-stop CAPABILITY answer, which the shipped backend never grants
      on its own; and
    * with barrier=True, the whole admission-barrier route (provision ->
      handoff -> report -> admit -> close -> drained -> prove -> retire).  These
      stubs are not the fence: they hold no Job, create no event and duplicate
      no handle, and they refuse any call that arrives out of the documented
      order, which is what pins the lifecycle's sequence.  The fence's own
      semantics -- owner-only unnamed gates, birth-proven bind, right-split
      DuplicateHandle handoff, limit-free Job census -- are checked against a
      modelled kernel in tests/test_windows_bootstrap_service_quiescence.py,
      never here.  With barrier=False the fixture grants only the capability
      answer, and the start must refuse before any SCM effect: a capability
      string without a bound barrier is not a route.
    """
    stages = {}

    def stage(name):
        return stages.setdefault(name, {"provisioned": False, "bound": False,
                                        "handed": False, "reported": False,
                                        "admitted": False, "closed": False})

    def refused(name, code, why):
        raise b.BootstrapError(code, "fixture barrier: " + name + " " + why)

    def capability(name, service_image):
        backend.calls.append(("service_child_quiescence_capability", name))
        return {"service_name": name, "child_quiescence_available": bool(capability_ok),
                "process_termination_observable": bool(capability_ok), "proven_by": provenance,
                "barrier_coverage": CAPABILITY_COVERAGE}

    def observe(name, pid):
        backend.calls.append(("service_child_quiescence", name))
        if not witness:
            raise b.BootstrapError("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
                                   "fixture models an owner with no owned Job HANDLE")
        return {"service_name": name, "pid": pid,
                "live_child_pids": tuple(live_children or ()), "proven_by": provenance}

    def provision(name):
        backend.calls.append(("service_child_admission_provision", name))
        stage(name)["provisioned"] = True

    def unprovision(name):
        backend.calls.append(("service_child_admission_unprovision", name))
        stages.pop(name, None)

    def bind(name, pid, birth):
        backend.calls.append(("service_child_witness_bind", name))
        row = stage(name)
        if not row["provisioned"]:
            refused(name, "FENCE_GATE_UNPROVISIONED", "bound before its gate was provisioned")
        if row["admitted"]:
            refused(name, "FENCE_BOUND_AFTER_ADMISSION", "bound after admission opened")
        row["bound"] = True
        return UnprovenFence()

    def handoff(name):
        backend.calls.append(("service_child_admission_handoff", name))
        row = stage(name)
        if not row["bound"]:
            refused(name, "FENCE_NOT_BOUND", "received handles before its fence bound the process")
        row["handed"] = True
        return {}

    def report(name):
        backend.calls.append(("service_child_admission_report", name))
        row = stage(name)
        if not row["handed"]:
            refused(name, "FENCE_GATE_NOT_HANDED_OFF", "reported before any handle arrived")
        row["reported"] = True
        return True

    def admit(name):
        backend.calls.append(("service_child_admission_admit", name))
        row = stage(name)
        if not row["reported"]:
            refused(name, "FENCE_GATE_NO_REPORT", "admitted without the service's own assertion")
        row["admitted"] = True
        return True

    def close(name):
        backend.calls.append(("service_child_admission_close", name))
        stage(name)["closed"] = True

    def drained(name):
        backend.calls.append(("service_child_admission_drained", name))
        if not stage(name)["closed"]:
            refused(name, "FENCE_GATE_NOT_CLOSED", "drained before admission closed")
        return True

    def readmit(name):
        backend.calls.append(("service_child_admission_readmit", name))
        stage(name)["closed"] = False

    def retire(name):
        backend.calls.append(("service_child_witness_retire", name))
        return True

    backend.service_child_quiescence_capability = capability
    backend.service_child_quiescence = observe
    if barrier:
        for attribute, function in (("service_child_admission_provision", provision),
                                    ("service_child_admission_unprovision", unprovision),
                                    ("service_child_witness_bind", bind),
                                    ("service_child_admission_handoff", handoff),
                                    ("service_child_admission_report", report),
                                    ("service_child_admission_admit", admit),
                                    ("service_child_admission_close", close),
                                    ("service_child_admission_drained", drained),
                                    ("service_child_admission_readmit", readmit),
                                    ("service_child_witness_retire", retire)):
            setattr(backend, attribute, function)


def installed_pair():
    """V1 plan: install -> handoff -> companion install, both services stopped."""
    doc, source = intent_doc()
    source[CONFIG_RELATIVE] = CONFIG_BYTES
    doc["files"] = list(doc["files"]) + [
        {"path": CONFIG_RELATIVE, "size": len(CONFIG_BYTES),
         "sha256": b.digest(CONFIG_BYTES), "role": "runtime"}]
    plan = b.parse_plan(b.canonical(doc))
    backend = LifecycleDual(source, {plan.service_name: SERVICE_SID, COMPANION: COMPANION_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    companion_raw = b.canonical(companion_doc(plan))
    original.install_companion(companion_raw, approved_companion_sha256=b.digest(companion_raw))
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    original.host_effect_model = host_effect_probe(original, backend)
    return original, plan, backend, companion_raw


def installed_v3():
    """V3 materialized plan with the pinned broker profile/config/ACL chain."""
    doc, source, server = broker_doc()
    plan = b.parse_plan(b.canonical(doc))
    backend = LifecycleBrokerWindows(source, server,
                                     {plan.service_name: SERVICE_SID, BROKER_SERVICE: BROKER_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    companion_raw, _doc = plan_for_companion(original)
    original.install_companion(companion_raw, approved_companion_sha256=b.digest(companion_raw))
    original.host_effect_model = host_effect_probe(original, backend)
    return original, plan, backend, companion_raw


def installed_v3_request():
    """Full SOFTWARE_ONLY V3 barrier/request install and companion handoff."""
    from tests.test_windows_prepared_launch import (
        SOURCE_ROOT, SERVER_SOURCE, CONFIG_SOURCE, VERSION_SOURCE, CLASSPATH_SOURCE,
        _wire_compiler_sdk, v3_barrier_request_plan)

    doc, source, server = v3_barrier_request_plan()
    plan = b.parse_plan(b.canonical(doc))
    backend = LifecycleBrokerWindows(source, server,
                                     {plan.service_name: SERVICE_SID, BROKER_SERVICE: BROKER_SID})
    vendor_bytes = {
        "bin/win64/comsol.exe": SERVER_SOURCE,
        "bin/win64/server.xml": CONFIG_SOURCE,
        "bin/win64/version.txt": VERSION_SOURCE,
        "plugins/COMSOL.jar": CLASSPATH_SOURCE,
        "ext/graphicsmagick/win64/CORE_RL_magick_.dll": b"IMAGE DLL FIXTURE",
    }
    for relative, raw in vendor_bytes.items():
        path = b.ntpath.join(SOURCE_ROOT, *relative.split("/"))
        parent = b.ntpath.dirname(path)
        pending = []
        while parent != SOURCE_ROOT and parent not in backend.tree:
            pending.append(parent)
            parent = b.ntpath.dirname(parent)
        for directory in reversed(pending):
            backend.add(directory, True)
        backend.add(path, False, raw)
    backend.original = copy.deepcopy(backend.tree)
    _wire_compiler_sdk(backend)
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    companion_raw, _companion_doc = plan_for_companion(original)
    original.install_companion(companion_raw, approved_companion_sha256=b.digest(companion_raw))
    original.host_effect_model = host_effect_probe(original, backend)
    return original, plan, backend, companion_raw


def test_native_admission_factory_uses_original_independent_service_pins(monkeypatch):
    from comsol_mcp import _windows_bootstrap_admission_channel as native_channel
    from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256

    original, plan, _backend, _raw = installed_v3()
    records = lc._admission_records(original)
    seen = {}
    binding = {"delivery": lambda *_a: None, "provenance": "model",
               "attester": lambda *_a: None, "attester_source": {}}

    class Channel:
        def lifecycle_channel(self):
            return dict(binding)

    channel = Channel()

    def create(*, integration_records, service_admission_pins):
        seen.update(records=integration_records, pins=service_admission_pins)
        return channel

    def verify(actual, owner):
        assert actual == binding and owner is channel

    monkeypatch.setattr(native_channel, "create_owner_admission_channel", create)
    monkeypatch.setattr(native_channel, "verify_owner_channel_binding", verify)
    original._seal = b._SEAL  # only the original-owner call site is modeled here
    try:
        assert lc._create_native_admission_channel(original, records) == binding
        assert original._owned_admission_channel is channel
        assert seen["records"] == records
        image = next(row for row in plan.files if row.role == "python")
        primary = seen["pins"][plan.service_name]
        companion = seen["pins"][BROKER_SERVICE]
        assert primary == {"role": native_channel.ROLE_PRIMARY,
                           "image_path": plan.argv[0], "image_sha256": image.sha256,
                           "image_sd_sha256": canonical_security_descriptor_sha256(
                               original.nodes[image.path].image.raw_sd)}
        assert companion == {"role": native_channel.ROLE_COMPANION,
                             "image_path": original._companion.intent.binary_path,
                             "image_sha256": original._companion.intent.binary_sha256,
                             "image_sd_sha256": original._companion.intent.binary_security_sha256}
        with pytest.raises(b.BootstrapError) as repeated:
            lc._create_native_admission_channel(original, records)
        assert repeated.value.code == "ADMISSION_CHANNEL_ORIGINAL_OWNER_REQUIRED"
    finally:
        original._seal = b._TEST_SEAL


def test_v3_primary_request_pin_materializes_and_rechecks_as_static_owner_data():
    original, plan, backend, _raw = installed_v3_request()
    request_relative = plan.bootstrap_request_relative
    request_row = next(row for row in plan.files if row.path == request_relative)
    request_node = original.nodes[request_relative]
    admission = original._configuration.broker["admission"]
    assert admission["bootstrap_request_path"] == plan.bootstrap_request
    assert admission["bootstrap_request_sha256"] == request_row.sha256
    assert request_node.path == plan.bootstrap_request
    assert request_node.image.size == request_row.size
    assert request_node.image.sha256 == request_row.sha256
    assert request_relative not in original.runtime_mutable
    assert b.digest(backend.tree[plan.bootstrap_request]["data"]) == request_row.sha256
    original._compare()

    records = lc._admission_records(original)
    companion_record, primary_record = records
    assert companion_record["service_role"] == "companion"
    assert companion_record["bootstrap_request_path"] is None
    assert companion_record["bootstrap_request_sha256"] is None
    assert primary_record["service_role"] == "primary"
    assert primary_record["primary_service_name"] == plan.service_name
    assert primary_record["bootstrap_request_path"] == plan.bootstrap_request
    assert primary_record["bootstrap_request_sha256"] == request_row.sha256

    backend.tree[plan.bootstrap_request]["data"] = b"tampered request bytes"
    with pytest.raises(b.BootstrapError) as drift:
        original._compare()
    assert drift.value.code == "TREE_DRIFT"


def test_lifecycle_accepts_the_exact_pinned_primary_request_only(monkeypatch):
    from comsol_mcp import _windows_bootstrap_ledger_provision as ledger

    monkeypatch.setattr(ledger, "ensure_broker_claim_ledger_provisioned",
                        lambda _bootstrap: {"state": "SOFTWARE_ONLY"})
    original, plan, backend, companion_raw = installed_v3_request()
    runtime_owner(backend)
    model_admission_channel(original, backend)
    report = start(original, plan, companion_raw)
    assert report["operation"] == "STARTED"
    assert starts(backend) == [BROKER_SERVICE, plan.service_name]
    request_switch = "--windows-scm-bootstrap-request"
    assert backend.services[plan.service_name]["binary"].count(request_switch) == 1
    assert request_switch not in backend.services[BROKER_SERVICE]["binary"]


def test_lifecycle_refuses_substituted_live_request_path_before_service_start():
    original, plan, backend, companion_raw = installed_v3_request()
    runtime_owner(backend)
    model_admission_channel(original, backend)
    primary = backend.services[plan.service_name]
    primary["binary"] = primary["binary"].replace(
        plan.bootstrap_request, plan.bootstrap_request + ".substituted")
    with pytest.raises(b.BootstrapError) as refused:
        start(original, plan, companion_raw)
    assert refused.value.code == "LIFECYCLE_AUTOSTART_REQUEST_REFUSED"
    assert starts(backend) == []


@pytest.mark.parametrize("field", ["bootstrap_request_path", "bootstrap_request_sha256"])
def test_lifecycle_refuses_tampered_materialized_request_pin(field):
    original, _plan, _backend, _companion_raw = installed_v3_request()
    block = original._configuration.broker["admission"]
    block[field] = (block[field] + ".substituted" if field.endswith("path") else "0" * 64)
    with pytest.raises(b.BootstrapError) as refused:
        lc._admission_records(original)
    assert refused.value.code == "ADMISSION_INTEGRATION_MISMATCH"


def test_lifecycle_post_ledger_compare_rechecks_request_bytes_before_start(monkeypatch):
    from comsol_mcp import _windows_bootstrap_ledger_provision as ledger

    original, plan, backend, companion_raw = installed_v3_request()
    runtime_owner(backend)
    model_admission_channel(original, backend)

    def tamper_after_first_compare(_bootstrap):
        backend.tree[plan.bootstrap_request]["data"] = b"post-compare substituted request"
        return {"state": "SOFTWARE_ONLY"}

    monkeypatch.setattr(ledger, "ensure_broker_claim_ledger_provisioned",
                        tamper_after_first_compare)
    with pytest.raises(b.BootstrapError) as refused:
        start(original, plan, companion_raw)
    assert refused.value.code == "TREE_DRIFT"
    assert starts(backend) == []


def model_admission_channel(original, backend):
    """Model only the lifecycle's injection points, not authenticated IPC."""
    def integration(record):
        backend.calls.append(("service_child_admission_integration", record["service_name"]))

    def delivery(name, _delivery, **_pins):
        backend.calls.append(("service_child_admission_delivery", name))

    backend.service_child_admission_integration = integration
    backend.service_child_admission_delivery = delivery
    original.admission_channel = {"delivery": object(), "provenance": object(),
                                  "attester": object(), "attester_source": object()}


def model_receipt_apply(monkeypatch, session):
    """Model accepted APPLY for lifecycle ordering tests only."""
    def transfer(owner_session):
        assert owner_session is session
        record = {"receipt_sha256": session.installer._apply_receipt.receipt_sha256}
        session._apply_record = record
        return dict(record)

    monkeypatch.setattr(type(session), "transfer_apply", transfer)


# --- modelled host-effect reads (the guard's SOFTWARE_ONLY probe seam) -----

MODEL_LOOPBACK_OTHER = "S-1-5-21-1000-2000-3000"
MODEL_APPCONTAINER = "S-1-15-3-100"
MODEL_WFP_PROVIDER_KEY = "{11111111-1111-1111-1111-111111111111}"
MODEL_WFP_SUBLAYER_KEY = "{22222222-2222-2222-2222-222222222222}"
MODEL_WFP_FILTER_KEY = "{33333333-3333-3333-3333-333333333333}"


def model_wfp_snapshot(providers=(), sublayers=(), filters=()):
    """A COMPLETE_READ_ONLY snapshot whose digest binds exactly its rows."""
    from comsol_mcp import _windows_t037_native as tnative
    from comsol_mcp._windows_host_change import _canonical
    arrays = {"providers": list(providers), "sublayers": list(sublayers),
              "filters": list(filters), "provider_contexts": []}
    canonical = {
        "providers": sorted(arrays["providers"], key=lambda row: row.get("provider_key", "")),
        "sublayers": sorted(arrays["sublayers"], key=lambda row: row.get("sublayer_key", "")),
        "filters": sorted(arrays["filters"], key=lambda row: (row.get("layer_key", ""),
                                                               row.get("filter_id", -1))),
        "provider_contexts": arrays["provider_contexts"],
    }
    raw = _canonical(canonical).encode("utf-8")
    total = sum(len(rows) for rows in arrays.values())
    limits = {"max_page_size": tnative.MAX_ENUM_PAGE, "max_pages_per_kind": tnative.MAX_ENUM_PAGES,
              "max_total_pages": tnative.MAX_ENUM_PAGES * 4, "max_total_records": tnative.MAX_ENUM_ROWS,
              "max_total_bytes": tnative.MAX_ENUM_TOTAL_BYTES,
              "max_elapsed_ms": tnative.MAX_ENUM_SECONDS * 1000}
    counts = {"providers": len(arrays["providers"]), "sublayers": len(arrays["sublayers"]),
              "filters": len(arrays["filters"]), "provider_contexts": 0, "conditions": 0,
              "pages": 4, "pages_by_kind": {"Provider": 1, "SubLayer": 1, "Filter": 1,
                                            "ProviderContext": 1},
              "total_records": total, "total_bytes": len(raw), "elapsed_ms": 5}
    return {"state": "COMPLETE_READ_ONLY", "limits": limits, "counts": counts, **arrays,
            "snapshot_sha256": hashlib.sha256(raw).hexdigest()}


def model_loopback_entry(sid_text):
    from comsol_mcp._windows_loopback_exemption import sid_bytes_from_text
    return {"sid_string": sid_text, "sid_hex": sid_bytes_from_text(sid_text).hex(),
            "attributes": 0}


def host_effect_probe(original, backend):
    """Attach the explicit model the TEST_SEAL lifecycle guard requires.

    The model's policy names exactly the live-pinned identities, and every read
    appends to backend.calls so the witness ORDER around the barrier and the
    SCM controls is asserted, never assumed.  State is mutable so a test can
    flip effects back on (or break a read) between the pre-close and
    post-close witness.
    """
    from types import SimpleNamespace
    policy = SimpleNamespace(
        service_name=original.intent.service_name, service_sid=original.service_sid,
        appcontainer_sid=MODEL_APPCONTAINER,
        wfp_provider_key=MODEL_WFP_PROVIDER_KEY, wfp_sublayer_key=MODEL_WFP_SUBLAYER_KEY,
        wfp_filter_keys=(MODEL_WFP_FILTER_KEY,),
        broker=SimpleNamespace(service_name=original._companion.intent.service_name,
                               service_sid=original._companion.service_sid))
    state = {"loopback_error": None, "wfp_error": None,
             "loopback_entries": [model_loopback_entry(MODEL_LOOPBACK_OTHER)],
             "snapshot": model_wfp_snapshot()}

    class Loopback:
        def read(self):
            backend.calls.append(("host_restore_loopback_read", ""))
            if state["loopback_error"] is not None:
                raise state["loopback_error"]
            return [dict(row) for row in state["loopback_entries"]]

    class Wfp:
        def observe_snapshot(self):
            backend.calls.append(("host_restore_wfp_snapshot", ""))
            if state["wfp_error"] is not None:
                raise state["wfp_error"]
            return state["snapshot"]

    original.host_restore_probe = {"policy": policy, "loopback_api": Loopback(),
                                   "wfp_api": Wfp()}
    return state


def pair():
    """Installed pair whose fixture owner already authorizes a clean stop."""
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    return original, plan, backend, companion_raw


def start(original, plan, companion_raw):
    return original.start_installed_services(
        approved_plan_sha256=plan.sha256, approved_companion_plan_sha256=b.digest(companion_raw))


def stop(original, plan, companion_raw):
    return original.stop_installed_services(
        approved_plan_sha256=plan.sha256, approved_companion_plan_sha256=b.digest(companion_raw))


def calls(backend, name):
    return [row for row in backend.calls if row[0] == name]


def starts(backend):
    return [row[1] for row in calls(backend, "StartServiceW")]


def stops(backend):
    return [row[1] for row in calls(backend, "ControlServiceW")]


def destructive(backend):
    return [row for row in backend.calls if row[0] in {"DeleteService", "SetFileInformationByHandle"}]


@pytest.fixture(autouse=True)
def offline_and_retention(monkeypatch):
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


def test_lifecycle_requires_both_exact_plan_digests_and_causes_no_effect():
    original, plan, backend, companion_raw = pair()
    good_companion = b.digest(companion_raw)
    for plan_digest, companion_digest in (("0" * 64, good_companion), (plan.sha256, "0" * 64),
                                          (None, good_companion), (plan.sha256, good_companion[:63])):
        with pytest.raises(b.BootstrapError) as caught:
            original.start_installed_services(approved_plan_sha256=plan_digest,
                                              approved_companion_plan_sha256=companion_digest)
        assert caught.value.code == "LIFECYCLE_APPROVAL_REQUIRED"
    with pytest.raises(b.BootstrapError) as stop_refused:
        original.stop_installed_services(approved_plan_sha256=plan.sha256,
                                         approved_companion_plan_sha256=good_companion)
    assert stop_refused.value.code == "LIFECYCLE_NOT_RUNNING"
    assert starts(backend) == [] and stops(backend) == []
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"


def test_start_refuses_without_the_original_resource_owner_clean_stop_route():
    # The shipped backend cannot prove a later stop safe, so it must not start:
    # starting would strand a live pair with no authorized stop or restore path.
    original, plan, backend, companion_raw = installed_pair()
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_NO_CLEAN_STOP_ROUTE"
    assert "LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE" in str(caught.value)
    assert starts(backend) == [] and stops(backend) == []
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    assert original._lifecycle == {"phase": "NEVER", "primary": None, "companion": None,
                                   "processes": {}, "exit": {}}
    assert original.children_state == "NEVER_STARTED"


def test_an_unverified_clean_stop_route_capability_refuses_start_before_any_effect():
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, capability_ok=False)
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_NO_CLEAN_STOP_ROUTE"
    assert starts(backend) == []
    runtime_owner(backend, provenance="SELF_REPORTED_DAEMON_MESSAGE")
    with pytest.raises(b.BootstrapError) as claimed:
        start(original, plan, companion_raw)
    assert claimed.value.code == "LIFECYCLE_NO_CLEAN_STOP_ROUTE"
    assert starts(backend) == []


def test_the_shipped_backend_exposes_neither_the_witness_nor_the_capability():
    # Native start and stop are BLOCKED, not implemented: the real backend
    # refuses both child-quiescence observations outright.
    native = object.__new__(b._Windows)
    for call in (lambda: native.service_child_quiescence(COMPANION, 4242),
                 lambda: native.service_child_quiescence_capability(
                     COMPANION, {"binary": "python.exe daemon.py", "state": 1, "pid": 0}),
                 lambda: native.service_child_admission_provision(COMPANION),
                 lambda: native.service_child_admission_handoff(COMPANION)):
        with pytest.raises(b.BootstrapError) as caught:
            call()
        assert caught.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE"


def test_owner_starts_broker_then_primary_and_stops_primary_then_broker():
    original, plan, backend, companion_raw = pair()
    companion_sd_before = backend.services[COMPANION]["raw_sd"]
    primary_sd_before = backend.services[plan.service_name]["raw_sd"]
    report = start(original, plan, companion_raw)
    assert (report["lifecycle"], report["operation"]) == ("RUNNING", "STARTED")
    assert report["start_order"] == ["companion", "primary"]
    assert starts(backend) == [COMPANION, plan.service_name]
    assert original.state == "SERVICE_LIFECYCLE_RUNNING" and original._companion.state == "SERVICES_RUNNING"
    # Two service processes this owner opened now live, so the owned-children
    # diagnostic says LIVE: it never claims an empty child set the owner has not
    # actually proven, and it keeps the full install-tree restore refused.
    assert original.children_state == "LIVE"
    assert original.preview()["services_lifecycle"] == "RUNNING"
    for service, name in ((original.service, plan.service_name), (original._companion.service, COMPANION)):
        image = backend.service_image(service)
        key = "companion" if name == COMPANION else "primary"
        record = original._lifecycle[key]
        assert image["state"] == 4 and image["pid"] > 0
        assert record["pid"] == image["pid"] and backend.births[image["pid"]] == record["birth"]
        # Each running service stays bound to the original HANDLE opened at its
        # own start; no later witness re-opens a pid.
        assert not original._lifecycle["processes"][key].closed
    opened_after_start = len(calls(backend, "OpenProcess"))
    assert opened_after_start == 2
    stopped = stop(original, plan, companion_raw)
    assert (stopped["lifecycle"], stops(backend)) == ("STOPPED", [plan.service_name, COMPANION])
    assert original.state == "SERVICE_LIFECYCLE_STOPPED" and original._companion.state == "SERVICES_STOPPED"
    for row in (backend.services[COMPANION], backend.services[plan.service_name]):
        assert row["state"] == 1 and row["pid"] == 0
    assert original.compare_installed_services()["lifecycle"] == "STOPPED"
    # No SCM right or service SID pin was widened at any point, and the only
    # process right ever requested is query-plus-synchronize.
    assert backend.services[COMPANION]["raw_sd"] == companion_sd_before
    assert backend.services[plan.service_name]["raw_sd"] == primary_sd_before
    assert {row[2] for row in backend.calls if row[0] == "OpenServiceW"} <= {0x20005, 0x2000D, 0xF000F, 0x14, 0x24}
    assert {row[1] for row in calls(backend, "OpenProcess")} == {PROCESS_RIGHTS}
    assert len(calls(backend, "OpenProcess")) == opened_after_start


def test_the_barrier_runs_in_the_documented_order_around_the_scm_effects():
    """The effect order is the security property, so it is pinned end to end.

    Both gates exist before the first StartServiceW; for each service the fence
    binds the birth-proven process BEFORE the gate handles are handed over, and
    admission opens only after that service asserted on its handed handle; and on
    stop, admission closes and drains before any ControlServiceW.  A lifecycle
    that reordered these steps would reopen the pre-birth window, so the whole
    sequence is asserted rather than the existence of each call.
    """
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    stop(original, plan, companion_raw)
    barrier = {"service_child_admission_provision", "service_child_witness_bind",
               "service_child_admission_handoff", "service_child_admission_report",
               "service_child_admission_admit", "service_child_admission_close",
               "service_child_admission_drained", "service_child_quiescence",
               "service_child_witness_retire", "host_restore_loopback_read",
               "host_restore_wfp_snapshot"}
    order = [row[0] for row in backend.calls
             if row[0] in barrier or row[0] in {"StartServiceW", "ControlServiceW"}]
    assert order == [
        "host_restore_loopback_read",  # baseline while the broker is stopped
        "service_child_admission_provision", "service_child_admission_provision",
        "StartServiceW", "service_child_witness_bind", "service_child_admission_handoff",
        "service_child_admission_report", "service_child_admission_admit",
        "StartServiceW", "service_child_witness_bind", "service_child_admission_handoff",
        "service_child_admission_report", "service_child_admission_admit",
        "host_restore_loopback_read", "host_restore_wfp_snapshot",
        "service_child_admission_close", "service_child_admission_drained",
        "service_child_quiescence", "service_child_admission_close",
        "service_child_admission_drained", "service_child_quiescence",
        "host_restore_loopback_read", "host_restore_wfp_snapshot",
        "ControlServiceW", "ControlServiceW",
        "service_child_witness_retire", "service_child_witness_retire",
    ]
    # Every fence bound the service this owner just started, in start order, and
    # nothing was handed a handle before its own bind.
    assert [row[1] for row in backend.calls
            if row[0] in {"service_child_witness_bind", "StartServiceW"}] == [
        COMPANION, COMPANION, plan.service_name, plan.service_name]
    assert [row[1] for row in backend.calls if row[0] == "service_child_witness_retire"] == [
        plan.service_name, COMPANION]


@pytest.mark.parametrize("live_children", [(), (5001,)])
def test_running_stop_guard_reaches_child_drain_without_weakening_restore(live_children):
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, live_children=live_children)
    start(original, plan, companion_raw)
    assert original.children_state == "LIVE"
    # Restore's full comparison must continue to reject live children.  Stop
    # must use its running-safe guard and reach the separate drain witness.
    with pytest.raises(b.BootstrapError) as refused:
        original._compare()
    assert refused.value.code == "CHILDREN_UNKNOWN"
    if live_children:
        with pytest.raises(b.BootstrapError) as blocked:
            stop(original, plan, companion_raw)
        assert blocked.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN"
        assert stops(backend) == []
    else:
        assert stop(original, plan, companion_raw)["lifecycle"] == "STOPPED"
        assert stops(backend) == [plan.service_name, COMPANION]
    assert calls(backend, "service_child_quiescence")


def test_stop_proves_termination_on_the_retained_process_handle():
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    pids = {key: original._lifecycle[key]["pid"] for key in ("primary", "companion")}
    births = {key: original._lifecycle[key]["birth"] for key in ("primary", "companion")}
    backend.exit_codes = {pid: 7 for pid in pids.values()}
    report = stop(original, plan, companion_raw)
    # The SCM stopped/pid-zero report alone never claims a stop: the recorded
    # process object must signal and report a real exit code first.
    assert [row[1] for row in calls(backend, "WaitForSingleObject")] == [pids["primary"], pids["companion"]]
    assert [row[2] for row in calls(backend, "WaitForSingleObject")] == [
        lc.LIFECYCLE_TERMINATION_LIMIT_MS] * 2
    assert [row[1] for row in calls(backend, "GetExitCodeProcess")] == [pids["primary"], pids["companion"]]
    assert original._lifecycle["exit"] == {
        key: {"pid": pids[key], "birth": births[key], "exit_code": 7, "handle_closed": True}
        for key in ("primary", "companion")}
    assert all(original._lifecycle["processes"][key].closed for key in pids)
    assert original._lifecycle_exit_proven() is True
    assert report["process_exit_proven"] is True


def test_runtime_status_counters_cause_no_false_drift_across_the_lifecycle():
    original, plan, backend, companion_raw = pair()
    pinned = original.service_image
    start(original, plan, companion_raw)
    running = backend.service_image(original.service)
    assert b.service_image_pinned_drift(running, pinned)  # a stopped-only pin would falsely drift here
    assert b.liveness_drift(running, pinned, original._lifecycle["primary"]) == []
    stop(original, plan, companion_raw)
    after = backend.service_image(original.service)
    assert after["status"] != pinned["status"]  # the exit counter legitimately differs from install
    assert b.liveness_drift(after, pinned, original._lifecycle["primary"]) == []
    assert original.compare_installed_services()["operation"] == "VERIFIED"


def test_second_start_refuses_while_owned_children_stay_unproven():
    # The start gate is the full static comparison, which cannot prove an
    # unaccounted owned child absent once a service has run, so the pair is not
    # started twice under this owner.
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    stop(original, plan, companion_raw)
    with pytest.raises(b.BootstrapError) as refused:
        original.start_installed_services(approved_plan_sha256=plan.sha256,
                                          approved_companion_plan_sha256="0" * 64)
    assert refused.value.code == "LIFECYCLE_APPROVAL_REQUIRED"
    with pytest.raises(b.BootstrapError) as again:
        start(original, plan, companion_raw)
    assert again.value.code == "CHILDREN_UNKNOWN"
    assert starts(backend) == [COMPANION, plan.service_name]
    assert original.state == "SERVICE_LIFECYCLE_STOPPED"


def test_start_requires_the_full_static_tree_comparison():
    # The interpreter pin alone is not enough: the installed module tree must
    # still match the original pinned identity/ACL bytes immediately before start.
    original, plan, backend, companion_raw = pair()
    runtime_owner(backend)
    victim = next(node for relative, node in original.nodes.items()
                  if not node.image.directory and "site-packages" in relative)
    backend.tree[victim.path]["data"] = b"SOFTWARE_ONLY mutated installed module bytes"
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "TREE_DRIFT"
    assert starts(backend) == []
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    assert original._lifecycle["phase"] == "NEVER" and original._lifecycle["processes"] == {}


@pytest.mark.parametrize("mutation", ["companion", "primary"])
def test_out_of_band_running_service_refuses_start_before_any_effect(mutation):
    original, plan, backend, companion_raw = pair()
    name = COMPANION if mutation == "companion" else plan.service_name
    backend._set_status(backend.services[name], 4, 5, 0, 0, 0, 0, 4242)
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code in {"COMPANION_SERVICE_DRIFT", "SERVICE_DRIFT"}
    assert starts(backend) == [] and original.state == "COMPANION_INSTALLED_START_BLOCKED"


def test_known_start_failure_has_no_retry_and_closes_the_lifecycle():
    original, plan, backend, companion_raw = pair()
    backend.start_fault = 1056
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "SDK_KNOWN_FAILURE"
    assert starts(backend) == [COMPANION]  # exactly one attempt, never replayed
    assert stops(backend) == []
    assert original.state == "SERVICE_LIFECYCLE_AMBIGUOUS"
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    for operation in ("start", "stop"):
        with pytest.raises(b.BootstrapError) as again:
            (start if operation == "start" else stop)(original, plan, companion_raw)
        assert again.value.code == "LIFECYCLE_AMBIGUOUS"
    with pytest.raises(b.BootstrapError) as compare_refused:
        original.compare_installed_services()
    assert compare_refused.value.code == "LIFECYCLE_AMBIGUOUS"
    with pytest.raises(b.BootstrapError) as restore_refused:
        original.restore()
    assert restore_refused.value.code == "LIFECYCLE_RUNNING_RESTORE_REFUSED"
    assert destructive(backend) == []
    assert COMPANION in backend.services and plan.service_name in backend.services


def test_unresolved_pending_start_fails_closed_inside_the_bounded_window(monkeypatch):
    original, plan, backend, companion_raw = pair()
    runtime_owner(backend)
    backend.stuck_pending = {COMPANION}
    ticks = [0]

    def clock():
        ticks[0] += 1
        return float(ticks[0])

    monkeypatch.setattr(lc, "_lifecycle_clock", clock)
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_OBSERVATION_AMBIGUOUS"
    assert starts(backend) == [COMPANION]  # one attempt only; the primary was never touched
    assert len(calls(backend, "QueryServiceStatusEx")) >= 3
    assert original.state == "SERVICE_LIFECYCLE_AMBIGUOUS"
    with pytest.raises(b.BootstrapError) as restore_refused:
        original.restore()
    assert restore_refused.value.code == "LIFECYCLE_RUNNING_RESTORE_REFUSED"
    assert destructive(backend) == []


@pytest.mark.parametrize("mutation", ["pid", "birth"])
def test_running_comparison_binds_the_real_state_pid_and_birth(mutation):
    original, plan, backend, companion_raw = pair()
    runtime_owner(backend)
    start(original, plan, companion_raw)
    row = backend.services[COMPANION]
    opens_before = len(calls(backend, "OpenProcess"))
    if mutation == "pid":
        backend.births[90909] = backend.births[row["pid"]]
        backend._set_status(row, 4, 5, 0, 0, 0, 0, 90909)
    else:
        backend.births[row["pid"]] += 10_000_000  # same pid, different process creation time
    expected = "COMPANION_SERVICE_DRIFT" if mutation == "pid" else "PROCESS_BIRTH_DRIFT"
    with pytest.raises(b.BootstrapError) as caught:
        original.compare_installed_services()
    assert caught.value.code == expected
    with pytest.raises(b.BootstrapError) as stop_refused:
        stop(original, plan, companion_raw)
    assert stop_refused.value.code == expected
    assert stops(backend) == []
    # The birth witness never re-opens a pid: it re-reads the retained HANDLE.
    assert len(calls(backend, "OpenProcess")) == opens_before


def test_stop_refuses_every_control_call_without_the_child_quiescence_witness():
    # Capability without an actual witness is not enough: no STOP may be issued
    # while the broker's own desktop/Job children are unproven.
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, witness=False)
    start(original, plan, companion_raw)
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN"
    assert caught.value.safe_retry is False
    assert caught.value.execution_state == "UNKNOWN"
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert "LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE" in str(caught.value)
    assert stops(backend) == []
    assert original.state == "SERVICE_LIFECYCLE_AMBIGUOUS"
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    assert calls(backend, "service_child_admission_readmit") == []
    assert all(not handle.closed for handle in original._lifecycle["processes"].values())
    with pytest.raises(b.BootstrapError) as restore_refused:
        original.restore()
    assert restore_refused.value.code == "LIFECYCLE_RUNNING_RESTORE_REFUSED"
    assert destructive(backend) == []


def test_live_broker_child_refuses_stop_before_any_control_service_call():
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, live_children=(5001,))
    start(original, plan, companion_raw)
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN"
    assert stops(backend) == []  # no ControlServiceW at all, so no Job can be torn down
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    assert calls(backend, "service_child_admission_readmit") == []
    assert [row[0] for row in backend.calls if row[0] in {"service_child_quiescence", "ControlServiceW"}] == \
        ["service_child_quiescence"]


def test_uncertain_gate_close_never_reopens_or_retries():
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    start(original, plan, companion_raw)
    original_close = backend.service_child_admission_close

    def uncertain_close(name):
        original_close(name)  # the native signal may have taken effect
        raise b.BootstrapError("FENCE_CLOSE_UNKNOWN", "completion was not observed")

    backend.service_child_admission_close = uncertain_close
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN"
    assert caught.value.safe_retry is False
    assert caught.value.execution_state == "UNKNOWN"
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    assert stops(backend) == []
    assert calls(backend, "service_child_admission_readmit") == []
    assert all(not handle.closed for handle in original._lifecycle["processes"].values())
    with pytest.raises(b.BootstrapError) as again:
        stop(original, plan, companion_raw)
    assert again.value.code == "LIFECYCLE_AMBIGUOUS"
    assert len(calls(backend, "service_child_admission_close")) == 1


def test_receipted_start_accepts_original_apply_before_primary_admission(monkeypatch):
    """Ordering model: the channel/ledger suite separately proves acceptance."""
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra

    real_apply = b.CompanionServiceInstaller.apply

    def signed_apply(installer):
        ra.provision_companion_receipt_authority(installer)
        return real_apply(installer)

    monkeypatch.setattr(b.CompanionServiceInstaller, "apply", signed_apply)
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    companion = original._companion
    session = ra.CompanionReceiptAuthoritySession(
        installer=companion, identity_api=object(), transport_factory=lambda: None)
    observed = []

    def transfer_apply(owner_session):
        assert owner_session is session
        assert starts(backend) == [COMPANION, plan.service_name]
        assert [row[1] for row in calls(backend, "service_child_admission_admit")] == [COMPANION]
        record = {"receipt_sha256": companion._apply_receipt.receipt_sha256}
        session._apply_record = record
        observed.append(record)
        return dict(record)

    monkeypatch.setattr(ra.CompanionReceiptAuthoritySession, "transfer_apply", transfer_apply)
    report = start(original, plan, companion_raw)
    assert report["lifecycle"] == "RUNNING"
    assert observed == [session._apply_record]
    assert [row[1] for row in calls(backend, "service_child_admission_admit")] == [COMPANION, plan.service_name]


def test_receipted_start_unknown_apply_never_admits_primary_or_replays(monkeypatch):
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra

    real_apply = b.CompanionServiceInstaller.apply

    def signed_apply(installer):
        ra.provision_companion_receipt_authority(installer)
        return real_apply(installer)

    monkeypatch.setattr(b.CompanionServiceInstaller, "apply", signed_apply)
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    session = ra.CompanionReceiptAuthoritySession(
        installer=original._companion, identity_api=object(), transport_factory=lambda: None)
    attempts = []

    def lost_ack(owner_session):
        assert owner_session is session
        attempts.append("APPLY")
        raise RuntimeError("the APPLY acknowledgment was lost")

    monkeypatch.setattr(ra.CompanionReceiptAuthoritySession, "transfer_apply", lost_ack)
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.execution_state == "UNKNOWN" and caught.value.safe_retry is False
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert [row[1] for row in calls(backend, "service_child_admission_admit")] == [COMPANION]
    assert original._lifecycle["phase"] == "AMBIGUOUS" and stops(backend) == []
    with pytest.raises(b.BootstrapError) as again:
        start(original, plan, companion_raw)
    assert again.value.code == "LIFECYCLE_AMBIGUOUS" and attempts == ["APPLY"]


def test_receipted_stop_transfers_original_restore_before_stopping_primary(monkeypatch):
    """Ordering model only; authenticated transfer is tested by the channel suite."""
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra

    real_apply = b.CompanionServiceInstaller.apply

    def signed_apply(installer):
        ra.provision_companion_receipt_authority(installer)
        return real_apply(installer)

    monkeypatch.setattr(b.CompanionServiceInstaller, "apply", signed_apply)
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    companion = original._companion
    session = ra.CompanionReceiptAuthoritySession(
        installer=companion, identity_api=object(), transport_factory=lambda: None)
    # The channel suite proves authenticated acceptance. This fixture models
    # its accepted result to isolate the owner's teardown ordering.
    model_receipt_apply(monkeypatch, session)
    observed = []

    def transfer_restore(owner_session):
        assert owner_session is session
        assert backend.services[plan.service_name]["state"] == 4
        assert COMPANION not in backend.services
        receipt = companion._restore_receipt
        assert receipt is not None and receipt.signature is not None
        assert receipt.document()["source_apply_receipt_sha256"] == session._apply_record["receipt_sha256"]
        observed.append(receipt.receipt_sha256)
        session._restore_record = {"receipt_sha256": receipt.receipt_sha256}
        return dict(session._restore_record)

    monkeypatch.setattr(ra.CompanionReceiptAuthoritySession, "transfer_restore", transfer_restore)
    start(original, plan, companion_raw)
    started_companion = dict(original._lifecycle["companion"])
    report = stop(original, plan, companion_raw)
    assert report["lifecycle"] == "STOPPED"
    release = original._lifecycle["process_object_release"]["companion_exit"]
    assert release == {"pid": started_companion["pid"], "birth": started_companion["birth"],
                       "exit_code": 0, "handle_closed": True}
    assert stops(backend) == [COMPANION, plan.service_name]
    assert observed == [companion._restore_receipt.receipt_sha256]
    assert original._companion_restored is True
    assert original.compare_installed_services()["companion_service_removed"] is True


def test_receipt_transfer_unknown_retains_running_primary_and_never_replays(monkeypatch):
    """A lost RESTORE acknowledgment cannot authorize a primary STOP."""
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra

    real_apply = b.CompanionServiceInstaller.apply

    def signed_apply(installer):
        ra.provision_companion_receipt_authority(installer)
        return real_apply(installer)

    monkeypatch.setattr(b.CompanionServiceInstaller, "apply", signed_apply)
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    companion = original._companion
    session = ra.CompanionReceiptAuthoritySession(
        installer=companion, identity_api=object(), transport_factory=lambda: None)
    model_receipt_apply(monkeypatch, session)
    attempts = []

    def lost_ack(_session):
        attempts.append("RESTORE")
        raise RuntimeError("the pipe acknowledgment was lost")

    monkeypatch.setattr(ra.CompanionReceiptAuthoritySession, "transfer_restore", lost_ack)
    start(original, plan, companion_raw)
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.safe_retry is False
    assert caught.value.execution_state == "UNKNOWN"
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert stops(backend) == [COMPANION]
    assert backend.services[plan.service_name]["state"] == 4
    assert COMPANION not in backend.services
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    with pytest.raises(b.BootstrapError) as again:
        stop(original, plan, companion_raw)
    assert again.value.code == "LIFECYCLE_AMBIGUOUS"
    assert attempts == ["RESTORE"] and stops(backend) == [COMPANION]


def test_receipt_drift_refuses_before_either_service_is_stopped(monkeypatch):
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra

    real_apply = b.CompanionServiceInstaller.apply

    def signed_apply(installer):
        ra.provision_companion_receipt_authority(installer)
        return real_apply(installer)

    monkeypatch.setattr(b.CompanionServiceInstaller, "apply", signed_apply)
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend)
    companion = original._companion
    session = ra.CompanionReceiptAuthoritySession(
        installer=companion, identity_api=object(), transport_factory=lambda: None)
    model_receipt_apply(monkeypatch, session)
    start(original, plan, companion_raw)
    companion._apply_receipt._body["service_name"] = "different-service"
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_RECEIPT_AUTHORITY_UNPROVEN"
    assert caught.value.execution_state == "UNKNOWN" and caught.value.safe_retry is False
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert stops(backend) == [] and calls(backend, "service_child_admission_close") == []
    assert original._lifecycle["phase"] == "AMBIGUOUS"


def test_unproven_process_termination_is_ambiguous_with_the_handle_retained():
    original, plan, backend, companion_raw = pair()
    runtime_owner(backend)
    start(original, plan, companion_raw)
    backend.live_processes = {original._lifecycle["primary"]["pid"]}
    with pytest.raises(b.BootstrapError) as caught:
        stop(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_PROCESS_TERMINATION_UNPROVEN"
    assert stops(backend) == [plan.service_name]  # never replayed, never compensated
    assert original.state == "SERVICE_LIFECYCLE_AMBIGUOUS"
    assert original._lifecycle["phase"] == "AMBIGUOUS"
    assert all(not handle.closed for handle in original._lifecycle["processes"].values())
    assert not original._lifecycle_exit_proven()
    with pytest.raises(b.BootstrapError) as again:
        stop(original, plan, companion_raw)
    assert again.value.code == "LIFECYCLE_AMBIGUOUS"
    with pytest.raises(b.BootstrapError) as restore_refused:
        original.restore()
    assert restore_refused.value.code == "LIFECYCLE_RUNNING_RESTORE_REFUSED"
    assert destructive(backend) == []


def test_restore_refuses_when_a_claimed_stop_lacks_a_proven_process_exit():
    original, plan, backend, companion_raw = pair()
    runtime_owner(backend)
    start(original, plan, companion_raw)
    stop(original, plan, companion_raw)
    original._lifecycle["exit"] = {}  # an unbacked stopped claim must not unlock restore
    assert original._lifecycle_exit_proven() is False
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "LIFECYCLE_EXIT_UNPROVEN"
    assert destructive(backend) == []


def test_restore_refuses_while_running_before_any_destruction():
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "LIFECYCLE_RUNNING_RESTORE_REFUSED"
    assert destructive(backend) == []
    assert COMPANION in backend.services and plan.service_name in backend.services


def test_clean_stop_keeps_service_restore_and_tree_retention_fail_closed():
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    stopped = stop(original, plan, companion_raw)
    # The companion SERVICE itself remains restorable through the same owner:
    # the stopped liveness binding tolerates the runtime counters.
    assert original._companion.restore()["state"] == "RESTORED"
    assert COMPANION not in backend.services
    assert backend.services[plan.service_name]["state"] == 1
    assert backend.services[plan.service_name]["sid_type"] == 3
    # A started service honestly flips the owned-children diagnostic, so the
    # full install-tree restore stays refused and every remaining object is
    # retained with the owner marked UNKNOWN rather than destructively cleaned.
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "CHILDREN_UNKNOWN"
    assert plan.service_name in backend.services
    # The outward diagnostic reports only what this run really did.  The fixture
    # bound a MODELLED fence, so the barrier fields say so, while the restore
    # above stays refused because a modelled fence never proves a real chain:
    # nothing native was observed, and native stop stays NOT_RUN.
    assert stopped["child_witness"] == "OWNER_LIMIT_FREE_JOB_CHAIN_BEHIND_ADMISSION_BARRIER"
    assert stopped["fence_diagnostic"] == "ARMED_LIMIT_FREE_NO_KERNEL_LIMIT"
    assert stopped["prebind_birth_window"] == "CLOSED_AT_BIND_BY_ADMISSION_BARRIER"
    assert stopped["native_stop_acceptance"] == "NOT_RUN_OFFLINE_WITNESS_ONLY"
    assert [row[1] for row in calls(backend, "service_child_witness_bind")] == [
        COMPANION, plan.service_name]
    # No kernel process limit is ever armed on the owner fence, and the route
    # says so explicitly instead of offering a backstop it cannot honor.
    assert stopped["kernel_no_new_birth_fence"] == "NOT_USED_ACTIVE_PROCESS_LIMIT_TERMINATES_PROCESSES"
    assert stopped["job_completion_port_messages"] == "NEVER_USED_NOT_GUARANTEED"


def test_a_clean_stop_capability_string_without_a_bound_barrier_refuses_the_start():
    # The capability answer alone is not a route: without the provisioned gate
    # there is nothing that can hold admission closed, so nothing is started.
    original, plan, backend, companion_raw = installed_pair()
    runtime_owner(backend, barrier=False)
    # Bind the SHIPPED barrier methods onto this SCM-only fake: its modelled SDK
    # carries no event/Job/token surface, so the real fence is what refuses here.
    backend.service_child_admission_provision = (
        b._Windows.service_child_admission_provision.__get__(backend))
    backend.service_child_admission_unprovision = (
        b._Windows.service_child_admission_unprovision.__get__(backend))
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    # The real backend has no gate surface at all, so provisioning the barrier is
    # where this refuses: effect-free, with any partial gate known-closed again.
    assert caught.value.code == "LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE"
    assert starts(backend) == [] and stops(backend) == []
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    assert original._lifecycle["phase"] == "NEVER"


class _ChannelOwner:
    """Stand-in bootstrap object for the two admission-declaration guards."""

    class _Intent:
        service_name = "svc"
        bootstrap_request = None
        bootstrap_request_sha256 = None

    intent = _Intent()
    service = None

    class _Companion:
        class _Intent:
            service_name = "svc-c"
            bootstrap_request = None
            bootstrap_request_sha256 = None
        intent = _Intent()

    _companion = _Companion()
    _companion.service = None


def test_an_admission_declaration_of_another_shape_or_flag_refuses_the_lifecycle():
    owner = _ChannelOwner()
    owner.intent.sha256 = "a" * 64
    owner._companion.intent.sha256 = "b" * 64
    owner.service_sid = "S-1-5-80-0-0-0-0"
    owner._companion.service_sid = "S-1-5-80-1-1-1-1"
    block = {"protocol": lc.fence.ADMISSION_PROTOCOL, "barrier_flag": "--w30-admission",
             "barrier_source_relpath": "app/broker.py",
             "barrier_source_sha256": "c" * 64,
             "bootstrap_request_path": None, "bootstrap_request_sha256": None}

    class _Config:
        broker = {"admission": dict(block)}

    owner._configuration = _Config()
    image = {"binary": "python.exe daemon.py --w30-admission"}
    owner.service_image = image
    owner._companion.service_image = image
    owner.backend = type("_B", (), {"service_image": staticmethod(lambda handle: dict(image))})()
    node = type("_N", (), {"image": type("_I", (), {
        "directory": False, "sha256": "c" * 64})()})()
    owner.nodes = {"app/broker.py": node}
    owner.runtime_mutable = set()

    def refused(code, call):
        with pytest.raises(b.BootstrapError) as caught:
            call()
        assert caught.value.code == code
        return caught.value

    # A valid declaration still buys nothing while the authenticated channel and
    # the pinned handoff attester are unwired: no peer can be proven, so no
    # service may be started behind a barrier nobody can hand a handle to.
    refused("ADMISSION_CHANNEL_UNBOUND", lambda: lc._admission_channel(owner))
    owner.admission_channel = {"delivery": lambda *a: None, "provenance": "daemon.startup/v1",
                               "attester": lambda pid, birth: True}  # attester_source missing
    refused("ADMISSION_CHANNEL_UNBOUND", lambda: lc._admission_channel(owner))
    owner.admission_channel = {"delivery": lambda *a: None, "provenance": "daemon.startup/v1",
                               "attester": lambda pid, birth: True,
                               "attester_source": {"barrier_source_relpath": "app/broker.py",
                                                   "barrier_source_sha256": "c" * 64}}
    assert set(lc._admission_channel(owner)) == lc.CHANNEL_KEYS
    records = lc._admission_records(owner)
    assert [record["service_name"] for record in records] == ["svc-c", "svc"]
    assert all(record["protocol"] == lc.fence.ADMISSION_PROTOCOL for record in records)
    # A flag the installed launch command does not carry selects no code.
    owner.service_image = {"binary": "python.exe daemon.py"}
    refused("ADMISSION_BARRIER_FLAG_NOT_PINNED", lambda: lc._admission_records(owner))
    owner.service_image = dict(image)
    # A runtime-mutable object is never pinned bytes, so naming it as the barrier
    # consumer cannot make a config string into installed code.
    owner.runtime_mutable = {"app/broker.py"}
    refused("ADMISSION_BARRIER_SOURCE_UNPINNED", lambda: lc._admission_records(owner))
    owner.runtime_mutable = set()
    owner.nodes = {}
    refused("ADMISSION_BARRIER_SOURCE_UNPINNED", lambda: lc._admission_records(owner))
    owner.nodes = {"app/broker.py": node}
    # A declaration of another shape, or no declaration at all, is not a route.
    owner._configuration.broker["admission"]["protocol"] = "w30-admission-barrier/v9"
    refused("ADMISSION_INTEGRATION_MISMATCH", lambda: lc._admission_records(owner))
    owner._configuration.broker = {}
    assert lc._admission_records(owner) is None


def test_lifecycle_refused_before_the_installed_pair_exists():
    doc, source = intent_doc()
    source[CONFIG_RELATIVE] = CONFIG_BYTES
    doc["files"] = list(doc["files"]) + [
        {"path": CONFIG_RELATIVE, "size": len(CONFIG_BYTES),
         "sha256": b.digest(CONFIG_BYTES), "role": "runtime"}]
    plan = b.parse_plan(b.canonical(doc))
    backend = LifecycleDual(source, {plan.service_name: SERVICE_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    original.handoff_runtime()
    with pytest.raises(b.BootstrapError) as caught:
        original.start_installed_services(approved_plan_sha256=plan.sha256,
                                          approved_companion_plan_sha256="1" * 64)
    assert caught.value.code == "ORIGINAL_OWNER"  # the state guard precedes any digest/SDK use
    with pytest.raises(b.BootstrapError) as compare_refused:
        original.compare_installed_services()
    assert compare_refused.value.code == "ORIGINAL_OWNER"
    assert starts(backend) == [] and stops(backend) == []


@pytest.mark.parametrize("wrong", ["primary", "companion"])
def test_v3_start_checks_both_approvals_before_ledger_provision(monkeypatch, wrong):
    from comsol_mcp import _windows_bootstrap_ledger_provision as ledger

    original, plan, backend, companion_raw = installed_v3()
    calls = []
    monkeypatch.setattr(ledger, "ensure_broker_claim_ledger_provisioned",
                        lambda owner: calls.append(owner))
    companion_sha = b.digest(companion_raw)
    with pytest.raises(b.BootstrapError) as refused:
        original.start_installed_services(
            approved_plan_sha256=("0" * 64 if wrong == "primary" else plan.sha256),
            approved_companion_plan_sha256=("0" * 64 if wrong == "companion" else companion_sha))
    assert refused.value.code == "LIFECYCLE_APPROVAL_REQUIRED"
    assert calls == [] and starts(backend) == []


def test_v3_start_checks_clean_stop_route_before_ledger_provision(monkeypatch):
    from comsol_mcp import _windows_bootstrap_ledger_provision as ledger

    original, plan, backend, companion_raw = installed_v3()
    model_admission_channel(original, backend)
    calls = []
    monkeypatch.setattr(ledger, "ensure_broker_claim_ledger_provisioned",
                        lambda owner: calls.append(owner))

    def unavailable(_name, _service_image):
        raise b.BootstrapError("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE", "no original job")

    monkeypatch.setattr(backend, "service_child_quiescence_capability", unavailable)
    with pytest.raises(b.BootstrapError) as refused:
        start(original, plan, companion_raw)
    assert refused.value.code == "LIFECYCLE_NO_CLEAN_STOP_ROUTE"
    assert calls == [] and starts(backend) == []


def test_v3_materialized_pair_runs_the_profile_bound_lifecycle(monkeypatch):
    # This SCM-only lifecycle fixture has no native ledger identity API; the
    # separate broker-ledger tests exercise the real provision/open contract.
    from comsol_mcp import _windows_bootstrap_ledger_provision as ledger

    original, plan, backend, companion_raw = installed_v3()
    runtime_owner(backend, live_children=())
    model_admission_channel(original, backend)
    ledger_gates = []
    def prove_fixture_ledger(owner):
        assert owner is original and starts(backend) == []
        ledger_gates.append(owner)
    monkeypatch.setattr(ledger, "ensure_broker_claim_ledger_provisioned", prove_fixture_ledger)
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    assert starts(backend) == []  # install plus companion install started nothing
    report = start(original, plan, companion_raw)
    assert ledger_gates == [original]
    assert report["lifecycle"] == "RUNNING"
    assert starts(backend) == [BROKER_SERVICE, plan.service_name]
    stopped = stop(original, plan, companion_raw)
    assert stopped["lifecycle"] == "STOPPED" and stops(backend) == [plan.service_name, BROKER_SERVICE]
    assert original.compare_installed_services()["lifecycle"] == "STOPPED"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "CHILDREN_UNKNOWN"
    assert destructive(backend) == []
    assert BROKER_SERVICE in backend.services and plan.service_name in backend.services


def test_forged_quiescent_diagnostic_without_the_bound_witness_refuses_restore():
    # The diagnostic string is never the proof: with the fixture witness left
    # unproven, forcing QUIESCENT_PROVEN still refuses restore and destroys
    # nothing.
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    stop(original, plan, companion_raw)
    assert original.children_state == "UNKNOWN"
    original.children_state = "QUIESCENT_PROVEN"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code == "CHILDREN_PROOF_UNBOUND"
    assert destructive(backend) == []

def test_the_host_effect_witness_brackets_the_close_and_precedes_every_control_call():
    """Both host-effect witnesses run, and no stop control can precede them."""
    original, plan, backend, companion_raw = pair()
    start(original, plan, companion_raw)
    stopped = stop(original, plan, companion_raw)
    reads = [index for index, row in enumerate(backend.calls)
             if row[0] in {"host_restore_loopback_read", "host_restore_wfp_snapshot"}]
    assert [backend.calls[index][0] for index in reads] == [
        "host_restore_loopback_read",  # stopped-broker baseline at start
        "host_restore_loopback_read", "host_restore_wfp_snapshot",
        "host_restore_loopback_read", "host_restore_wfp_snapshot",
    ]
    first_control = min(index for index, row in enumerate(backend.calls)
                        if row[0] == "ControlServiceW")
    closes = [index for index, row in enumerate(backend.calls)
              if row[0] == "service_child_admission_close"]
    assert reads[0] < reads[1] < reads[2] < min(closes)
    assert max(closes) < reads[3] < reads[4] < first_control
    assert stopped["host_effect_restoration"] == "ORIGINAL_OWNER_NATIVE_READBACK"
    assert stopped["host_effect_witness_repeated_after_close"] is True
    # The legacy unreceipted stop never removes the companion, so the
    # process-object release stays a required, ungranted fact here.
    assert stopped["broker_process_object_release"] == "REQUIRED_BEFORE_COMPANION_REMOVAL"
    assert stopped["window_station_desktop_pre_exit_attestation"] == \
        "UNAVAILABLE_BROKER_LANE_NOT_WIRED"


@pytest.mark.parametrize("which", ["companion", "primary"])
def test_the_autostart_request_flag_refuses_start_effect_free_for_either_service(which):
    """V1 has no immutable pin; the companion is forbidden in every shape.

    Only the V3 primary path/digest pair is eligible for the deferred route;
    these legacy owners have no such admission record, and a companion request
    would strand host effects only the pinned broker identity can reverse.
    """
    original, plan, backend, companion_raw = pair()
    target = original._companion if which == "companion" else original
    target.service_image = {**target.service_image,
                            "binary": (target.service_image["binary"]
                                       + " --windows-scm-bootstrap-request "
                                       + original.intent.destination("profiles/req.json"))}
    with pytest.raises(b.BootstrapError) as caught:
        start(original, plan, companion_raw)
    assert caught.value.code == "LIFECYCLE_AUTOSTART_REQUEST_REFUSED"
    assert starts(backend) == [] and stops(backend) == []
    assert not calls(backend, "service_child_admission_provision")
    assert original._lifecycle["phase"] == "NEVER"
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
