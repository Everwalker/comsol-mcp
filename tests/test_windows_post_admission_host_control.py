"""Offline tests for the W30 POST-ADMISSION host-control request route.

What is being proven here, and what is not:

* a barrier start that carries the pinned request switch produces NO request
  dispatch before the startup fence admits this process,
* the request path is pinned against this process' own live launch command
  (switch token plus value token) before the receiver is even constructed,
* the deferred request waits once on the fence's terminal state, re-reads its
  bytes once under the startup digest capture, and dispatches at most once,
* a CLOSED / REFUSED / UNKNOWN fence or a digest change ends the request
  without any dispatch, and an UNKNOWN fence carries RECOVERY_REQUIRED,
* an APPLY-then-RESTORE pair really puts BOTH phases on the daemon's sealed
  SCM route inside one admitted service lifetime, in order, and stops on the
  first half that does not report confirmed terminal success.

These are software checks against stand-ins for the fence, the SCM runtime and
the daemon's issuer lane. Nothing here is, or may be reported as, native
Windows, SCM, broker-pipe or COMSOL evidence; the deferred document is never
bound to an approved install inventory by these tests either (see the module
notes in _control_daemon._start_scm_startup_admission).
"""

from __future__ import annotations

import os
import threading
import tempfile
from types import SimpleNamespace

import pytest

from comsol_mcp import _control_daemon as daemon_module
from comsol_mcp import _windows_service_admission as admission_module
from comsol_mcp import _windows_t037_bootstrap as bootstrap_module
from comsol_mcp._windows_t037_bootstrap import (BootstrapPairRequest,
                                                BootstrapRequest,
                                                _pair_receipt_matches_apply,
                                                _submit_pair_bootstrap)
from comsol_mcp._windows_t037_broker import WindowsScmError
from comsol_mcp._w26_os_resources import AppliedHostChangeReceipt

SERVICE = "ComsolMCP_ControlDaemon"
SERVICE_SID = "S-1-5-80-3-4-5"
IMAGE = r"C:\COMSOL\python312\tools\python.exe"
REQUEST_PATH = r"C:\COMSOL\state\bootstrap-request.json"
BASE_ARGV = ('"' + IMAGE + '" -B -I -m comsol_mcp._control_daemon '
             "--windows-scm-service-name " + SERVICE)


def barrier_argv(extra=""):
    return BASE_ARGV + " --windows-scm-admission-barrier" + extra


class FakeLaunchNative:
    """Only the argv surface _start_scm_startup_admission reads before wiring."""

    def __init__(self, argv):
        self.argv = argv
        self.commands = 0

    def command_line(self):
        self.commands += 1
        return self.argv


class FakeDaemon:
    def __init__(self):
        self.bound = []
        self.started = 0
        self.dispatches = []
        self._startup_admission = None
        self._post_admission_bootstrap = None
        self._windows_t037_profile = object()

    def bind_startup_admission(self, admission):
        self.bound.append(admission)
        self._startup_admission = admission


def fake_profile():
    return SimpleNamespace(host_resource_profile=SimpleNamespace(
        windows_isolation=SimpleNamespace(service_name=SERVICE,
                                         service_sid=SERVICE_SID)))


class StubReceiver:
    """Stands in for WindowsServiceStartupAdmission construction/start."""

    built = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = 0
        StubReceiver.built.append(self)

    def start(self):
        self.started += 1


@pytest.fixture()
def stub_receiver(monkeypatch):
    StubReceiver.built = []
    monkeypatch.setattr(admission_module, "WindowsServiceStartupAdmission",
                        StubReceiver)
    # The owner-pin requirement (receipt_channel publication -> owner_pin) has
    # its own coverage in the admission modules; these tests are about the
    # request switch/value pinning that happens BEFORE this call.
    monkeypatch.setattr(daemon_module, "_admission_owner_pin", lambda publication: None)
    return StubReceiver


def start_admission(native_argv, wired, *, stub_ok=True):
    daemon = FakeDaemon()
    admission = daemon_module._start_scm_startup_admission(
        daemon, fake_profile(), native=FakeLaunchNative(native_argv),
        owner_publication=None, bootstrap_request=wired)
    return daemon, admission


# ------------------------------------------------------- entrypoint plumbing


def test_the_barrier_and_request_switches_are_accepted_and_wired(monkeypatch, tmp_path):
    seen = {}

    def fake_entry(home, **kwargs):
        seen["home"] = home
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(daemon_module, "serve_windows_scm_service", fake_entry)
    # tempfile rather than pytest's tmp_path: this module deliberately leaves no
    # basetemp directory behind for the shared run to reconcile.
    with tempfile.TemporaryDirectory(prefix="w30-post-admission-") as home:
        request = os.path.join(home, "request.json")
        code = daemon_module.main([
            "--home", home, "--windows-scm-service-name", SERVICE,
            "--windows-scm-admission-barrier", "--windows-scm-bootstrap-request",
            request])
    assert code == 0
    # The combination is accepted and the request path reaches the SCM
    # entrypoint; the barrier switch itself is a bare flag that never carries a
    # value, so it cannot smuggle a path.
    assert seen["bootstrap_request"] == request
    assert seen["service_name"] == SERVICE


def test_a_request_switch_without_the_scm_entrypoint_still_refuses(monkeypatch):
    monkeypatch.setattr(daemon_module, "serve_windows_scm_service",
                        lambda *a, **k: pytest.fail("must not start"))
    with tempfile.TemporaryDirectory(prefix="w30-post-admission-") as home:
        with pytest.raises(SystemExit):
            daemon_module.main(["--home", home, "--windows-scm-bootstrap-request",
                                os.path.join(home, "request.json")])


# ------------------------------------------------- argv/value pinning matrix


def test_a_paired_switch_and_value_wires_the_pin_without_any_dispatch(stub_receiver):
    daemon, admission = start_admission(
        barrier_argv(' --windows-scm-bootstrap-request "' + REQUEST_PATH + '"'),
        REQUEST_PATH)
    assert len(StubReceiver.built) == 1
    built = StubReceiver.built[0]
    assert built.kwargs["pinned_request_path"] == REQUEST_PATH
    assert built.started == 1 and admission is built
    assert daemon.bound == [built]
    # Nothing ran at startup: the request is only ever dispatched by the
    # post-admission lane, which never existed in this call.
    assert daemon.dispatches == [] and daemon._post_admission_bootstrap is None


def test_an_unquoted_matching_value_pins_too(stub_receiver):
    argv = (BASE_ARGV + ' --windows-scm-bootstrap-request "' + REQUEST_PATH
            + '" --windows-scm-admission-barrier')
    start_admission(argv, REQUEST_PATH)
    assert StubReceiver.built[0].kwargs["pinned_request_path"] == REQUEST_PATH


def test_a_value_that_names_another_path_refuses_before_any_receiver(stub_receiver):
    with pytest.raises(WindowsScmError) as caught:
        start_admission(barrier_argv(" --windows-scm-bootstrap-request "
                                     + r"C:\OTHER\request.json"), REQUEST_PATH)
    assert caught.value.code == "SCM_ADMISSION_REQUEST_UNPINNED"
    assert caught.value.safe_retry is False
    assert StubReceiver.built == []


def test_a_switch_with_no_usable_value_refuses_before_any_receiver(stub_receiver):
    for argv in (barrier_argv(" --windows-scm-bootstrap-request"),
                 barrier_argv(" --windows-scm-bootstrap-request --windows-scm-x"),
                 barrier_argv(" --windows-scm-bootstrap-request " + REQUEST_PATH
                              + " --windows-scm-bootstrap-request " + REQUEST_PATH)):
        with pytest.raises(WindowsScmError) as caught:
            start_admission(argv, REQUEST_PATH)
        assert caught.value.code == "SCM_ADMISSION_REQUEST_UNPINNED", argv
    assert StubReceiver.built == []


def test_a_declared_switch_with_nothing_wired_refuses(stub_receiver):
    with pytest.raises(WindowsScmError) as caught:
        start_admission(barrier_argv(' --windows-scm-bootstrap-request "'
                                     + REQUEST_PATH + '"'), None)
    assert caught.value.code == "SCM_ADMISSION_AUTOSTART_FLAG_PRESENT"
    assert StubReceiver.built == []


def test_a_wired_request_on_an_argv_without_the_switch_refuses(stub_receiver):
    with pytest.raises(WindowsScmError) as caught:
        start_admission(BASE_ARGV, REQUEST_PATH)
    assert caught.value.code == "SCM_ADMISSION_REQUEST_UNPINNED"
    assert StubReceiver.built == []


def test_a_pre_barrier_start_is_unchanged_and_binds_no_fence():
    daemon, admission = start_admission(BASE_ARGV, None)
    assert admission is None and daemon.bound == []


# ------------------------------------------------ the deferred dispatch lane


class FakeFence:
    def __init__(self, outcome, *, gate=None, approved_sha256="a" * 64):
        self._outcome = outcome
        self._gate = gate
        # Software-only stand-in for a future authenticated owner handoff.
        self._owner_approved_bootstrap_sha256 = approved_sha256
        self.calls = []

    def await_admission_open(self, *, limit_s):
        self.calls.append(limit_s)
        if self._gate is not None:
            self._gate.wait(5.0)
        return dict(self._outcome)


class DeferredLaneDaemon(FakeDaemon):
    def __init__(self, fence):
        super().__init__()
        self._startup_admission = fence


@pytest.fixture()
def bootstrap_lane(monkeypatch):
    """Replace document read + submit with recorded stand-ins."""

    state = {"document": SimpleNamespace(source_sha256="a" * 64, phase="APPLY"),
             "reads": 0, "submits": [], "sha": "a" * 64}

    def validate(path, profile):
        state["reads"] += 1
        return SimpleNamespace(source_sha256=state["sha"], phase=state["document"].phase)

    def submit(daemon, runtime, request):
        state["submits"].append(request)
        return {"submitted": True}

    monkeypatch.setattr(bootstrap_module, "validate_bootstrap_document", validate)
    monkeypatch.setattr(bootstrap_module, "submit_parsed_bootstrap", submit)
    return state


def dispatch(daemon, *, pinned="a" * 64):
    return daemon_module._dispatch_post_admission_bootstrap(
        daemon, "runtime-handle", REQUEST_PATH, pinned)


def test_the_deferred_lane_waits_without_blocking_the_listener(bootstrap_lane):
    gate = threading.Event()
    fence = FakeFence({"open": True, "state": "CONFIRMED", "reason": "admitted",
                       "settled": True}, gate=gate)
    daemon = DeferredLaneDaemon(fence)
    future = daemon_module._run_post_admission_bootstrap(
        daemon, "runtime-handle", REQUEST_PATH, "a" * 64)
    # serve_forever() must not wait behind the fence: the handle comes back
    # unresolved and the record says "waiting", not "never wired".
    assert future.done() is False
    assert daemon._post_admission_bootstrap["reason"] == "awaiting-admission"
    gate.set()
    assert future.result(timeout=5) == {"submitted": True}
    assert daemon._post_admission_bootstrap["dispatched"] is True


def test_an_open_fence_re_reads_once_and_dispatches_exactly_once(bootstrap_lane):
    daemon = DeferredLaneDaemon(FakeFence({"open": True, "state": "CONFIRMED",
                                           "reason": "admitted", "settled": True}))
    assert dispatch(daemon) == {"submitted": True}
    assert len(bootstrap_lane["submits"]) == 1
    assert bootstrap_lane["reads"] == 1
    assert fence_calls(daemon) == [daemon_module.POST_ADMISSION_REQUEST_LIMIT_S]


def fence_calls(daemon):
    return daemon._startup_admission.calls


def test_a_closed_fence_never_dispatches_and_is_a_plain_refusal(bootstrap_lane):
    daemon = DeferredLaneDaemon(FakeFence({"open": False, "state": "REFUSED",
                                           "reason": "owner refused", "settled": True}))
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_POST_ADMISSION_CLOSED"
    assert caught.value.details["effect_attempted"] is False
    assert caught.value.details["dispatched"] is False
    assert caught.value.details["replayed"] is False
    assert "execution_state" not in caught.value.details
    assert bootstrap_lane["submits"] == [] and bootstrap_lane["reads"] == 0
    assert fence_calls(daemon) == [daemon_module.POST_ADMISSION_REQUEST_LIMIT_S]


def test_an_unknown_fence_reports_unknown_and_recovery_required(bootstrap_lane):
    daemon = DeferredLaneDaemon(FakeFence({"open": False, "state": "UNKNOWN",
                                           "reason": "ambiguous native answer",
                                           "settled": True}))
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_POST_ADMISSION_UNKNOWN"
    assert caught.value.details["execution_state"] == "UNKNOWN"
    assert caught.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert caught.value.details["replayed"] is False
    assert bootstrap_lane["submits"] == []


def test_an_unsettled_fence_times_out_without_a_second_wait(bootstrap_lane):
    daemon = DeferredLaneDaemon(FakeFence({"open": False, "state": "CLOSED",
                                           "reason": "no ADMIT inside the bound",
                                           "settled": False}))
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_POST_ADMISSION_CLOSED"
    assert caught.value.details["settled"] is False
    assert fence_calls(daemon) == [daemon_module.POST_ADMISSION_REQUEST_LIMIT_S]
    assert bootstrap_lane["submits"] == []


def test_a_changed_document_never_dispatches_and_is_read_once(bootstrap_lane):
    bootstrap_lane["sha"] = "b" * 64
    daemon = DeferredLaneDaemon(FakeFence({"open": True, "state": "CONFIRMED",
                                           "reason": "admitted", "settled": True}))
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_REQUEST_CHANGED"
    assert caught.value.details["dispatched"] is False
    assert caught.value.details["replayed"] is False
    assert bootstrap_lane["reads"] == 1 and bootstrap_lane["submits"] == []
    assert daemon._post_admission_bootstrap["reason"] == "digest-drift"


@pytest.mark.parametrize("approved", [None, "b" * 64])
def test_a_missing_or_different_owner_digest_refuses_before_read_or_submit(bootstrap_lane, approved):
    fence = FakeFence({"open": True, "state": "CONFIRMED", "reason": "admitted",
                       "settled": True}, approved_sha256=approved)
    daemon = DeferredLaneDaemon(fence)
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_OWNER_DIGEST_UNPROVEN"
    assert bootstrap_lane["reads"] == 0 and bootstrap_lane["submits"] == []


def test_the_lane_refuses_without_its_fence_or_without_a_digest(bootstrap_lane):
    daemon = FakeDaemon()
    with pytest.raises(WindowsScmError) as unbound:
        dispatch(daemon)
    assert unbound.value.code == "SCM_BOOTSTRAP_ADMISSION_UNBOUND"
    other = DeferredLaneDaemon(FakeFence({"open": True, "state": "CONFIRMED",
                                          "reason": "admitted", "settled": True}))
    with pytest.raises(WindowsScmError) as unpinned:
        dispatch(other, pinned=None)
    assert unpinned.value.code == "SCM_BOOTSTRAP_REQUEST_UNPINNED"
    assert bootstrap_lane["submits"] == [] and bootstrap_lane["reads"] == 0


# --------------------------- the APPLY-then-RESTORE pair inside one lifetime


class FakePlan:
    def __init__(self, sha):
        self.sha256 = sha


def receipt_for(plan_sha, rows=(("file", r"C:\a", "old"),)):
    actions = tuple({"kind": kind, "path": path, "before": value}
                    for kind, path, value in rows)
    return AppliedHostChangeReceipt(plan_sha256=plan_sha, host_id="host-1",
                                    platform="win32", actions=actions,
                                    receipt_sha256="c" * 64)


class PairDaemon:
    """Records exactly what reached the daemon's sealed SCM issuer route."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def _submit_scm_host_control(self, runtime, *, phase, plan, authorization_ref,
                                 receipt):
        self.calls.append((phase, plan.sha256, authorization_ref, receipt))
        outcome = self.results.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def pair_requests(plan_sha="d" * 64):
    apply_request = BootstrapRequest("APPLY", "approval-apply", FakePlan(plan_sha), None,
                                     "e" * 64)
    restore_request = BootstrapRequest("RESTORE", "approval-restore", FakePlan(plan_sha),
                                       receipt_for(plan_sha), "f" * 64)
    return BootstrapPairRequest(apply_request, restore_request, "0" * 64)


def pair_result(plan_sha="d" * 64):
    return receipt_for(plan_sha)


def run_pair(daemon, pair):
    return _submit_pair_bootstrap(daemon, "runtime-handle", pair)


def test_both_halves_reach_the_scm_route_in_order_exactly_once():
    pair = pair_requests()
    daemon = PairDaemon([pair_result(), {"success": True,
                                         "execution_state": "SUCCEEDED"}])
    outcome = run_pair(daemon, pair).result(timeout=5)
    assert [call[0] for call in daemon.calls] == ["APPLY", "RESTORE"]
    assert daemon.calls[1][3] is pair.restore_request.receipt
    assert outcome["sequence_state"] == "SUCCEEDED"
    assert [step["half"] for step in outcome["completed_steps"]] == ["APPLY", "RESTORE"]
    assert len(daemon.calls) == 2


def test_a_failing_apply_half_never_dispatches_the_restore():
    daemon = PairDaemon([WindowsScmError("HOST_CHANGE_RECOVERY_REQUIRED", "unknown",
                                         safe_retry=False, stage="execution")])
    with pytest.raises(WindowsScmError) as caught:
        run_pair(daemon, pair_requests()).result(timeout=5)
    assert caught.value.code == "SCM_BOOTSTRAP_PAIR_APPLY_STOPPED"
    assert caught.value.details["restore_dispatched"] is False
    assert caught.value.details["execution_state"] == "UNKNOWN"
    assert caught.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert [call[0] for call in daemon.calls] == ["APPLY"]


def test_an_unconfirmed_apply_half_stops_the_pair():
    daemon = PairDaemon([{"success": False, "execution_state": "FAILED"}])
    with pytest.raises(WindowsScmError) as caught:
        run_pair(daemon, pair_requests()).result(timeout=5)
    assert caught.value.code == "SCM_BOOTSTRAP_PAIR_APPLY_UNCONFIRMED"
    assert caught.value.details["restore_dispatched"] is False
    assert [call[0] for call in daemon.calls] == ["APPLY"]


def test_a_restore_receipt_that_is_not_this_runs_apply_receipt_never_dispatches():
    pair = pair_requests()
    applied = AppliedHostChangeReceipt(plan_sha256="d" * 64, host_id="host-1",
                                       platform="win32", actions=(),
                                       receipt_sha256="9" * 64)
    daemon = PairDaemon([applied])
    with pytest.raises(WindowsScmError) as caught:
        run_pair(daemon, pair).result(timeout=5)
    assert caught.value.code == "SCM_BOOTSTRAP_PAIR_RECEIPT_UNBOUND"
    assert caught.value.details["restore_dispatched"] is False
    assert caught.value.details["effect_attempted"] is False
    # The APPLY that really ran is not re-dispatched to "re-prove" the pairing.
    assert [call[0] for call in daemon.calls] == ["APPLY"]


def test_an_unconfirmed_restore_half_reports_unknown_and_replays_nothing():
    daemon = PairDaemon([pair_result(), {"success": False,
                                         "execution_state": "RECOVERY_REQUIRED"}])
    with pytest.raises(WindowsScmError) as caught:
        run_pair(daemon, pair_requests()).result(timeout=5)
    assert caught.value.code == "SCM_BOOTSTRAP_PAIR_RESTORE_UNCONFIRMED"
    assert caught.value.details["restore_dispatched"] is True
    assert caught.value.details["execution_state"] == "UNKNOWN"
    assert caught.value.details["replayed"] is False
    assert [call[0] for call in daemon.calls] == ["APPLY", "RESTORE"]


def test_pair_receipt_binding_compares_every_field_of_the_accepted_record():
    applied = receipt_for("d" * 64)
    assert _pair_receipt_matches_apply(applied, applied) is True
    assert _pair_receipt_matches_apply(
        receipt_for("d" * 64, rows=(("file", r"C:\a", "other"),)), applied) is False
    assert _pair_receipt_matches_apply(
        AppliedHostChangeReceipt("d" * 64, "host-2", "win32", applied.actions,
                                 applied.receipt_sha256), applied) is False
    assert _pair_receipt_matches_apply(None, applied) is False
    # A precomputed document is not an applied record: only the lane's own
    # AppliedHostChangeReceipt can bind a RESTORE.
    assert _pair_receipt_matches_apply(applied, {"phase": "APPLY"}) is False


def test_a_sequence_half_cannot_be_smuggled_into_a_pair():
    step = {"index": 1, "phase": "APPLY", "authorization_ref": "approval-1",
            "plan": {"plan_sha256": "d" * 64}}
    document = {"schema": bootstrap_module.PAIR_SCHEMA,
                "apply_document": {"schema": bootstrap_module.SEQUENCE_SCHEMA,
                                   "phase": "APPLY", "steps": [step]},
                "restore_document": {"schema": bootstrap_module.SEQUENCE_SCHEMA,
                                     "phase": "RESTORE", "steps": [step]}}
    with pytest.raises(WindowsScmError) as caught:
        bootstrap_module._parse_pair_value(document, "0" * 64, None)
    assert caught.value.code == "SCM_BOOTSTRAP_PAIR_HALF_INVALID"


def test_an_unknown_pair_envelope_is_refused_without_parsing():
    with pytest.raises(WindowsScmError) as caught:
        bootstrap_module._parse_pair_value({"schema": bootstrap_module.PAIR_SCHEMA,
                                            "apply_document": {},
                                            "restore_document": {},
                                            "extra": 1}, "0" * 64, None)
    assert caught.value.code == "SCM_BOOTSTRAP_SCHEMA_INVALID"


def test_the_barrier_route_has_one_wait_one_read_and_one_submit_per_start(bootstrap_lane):
    # Same start, both outcomes: the fence is asked once, the pinned document is
    # read once, and either it dispatches once or it never dispatches.  No retry
    # loop and no second read exist on this route.
    open_fence = FakeFence({"open": True, "state": "CONFIRMED", "reason": "admitted",
                            "settled": True})
    daemon = DeferredLaneDaemon(open_fence)
    dispatch(daemon)
    assert fence_calls(daemon) == [daemon_module.POST_ADMISSION_REQUEST_LIMIT_S]
    assert bootstrap_lane["reads"] == 1 and len(bootstrap_lane["submits"]) == 1
    # Exactly-once belongs to the route, not only to its single call site: a
    # second attempt is refused before the fence is re-asked or the private
    # file is re-read, and the first dispatch is never repeated.
    with pytest.raises(WindowsScmError) as caught:
        dispatch(daemon)
    assert caught.value.code == "SCM_BOOTSTRAP_POST_ADMISSION_ALREADY_DISPATCHED"
    assert caught.value.details["replayed"] is False
    assert caught.value.details["dispatched_once_before"] is True
    assert fence_calls(daemon) == [daemon_module.POST_ADMISSION_REQUEST_LIMIT_S]
    assert bootstrap_lane["reads"] == 1 and len(bootstrap_lane["submits"]) == 1
