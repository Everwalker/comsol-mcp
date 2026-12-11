"""Offline checks for the startup fence inside the control daemon.

The point of these tests is the linearization, not the payload: the fence decision
and the in-flight count must be one operation, so a CLOSE that lands after a task
was accepted can never answer DRAINED while that task is still queued.  The bodies
behind the fenced routes are replaced, which keeps the check on the fence itself.
Software only: nothing here is native Windows, SCM or COMSOL evidence.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import Future

import pytest

from comsol_mcp import _windows_service_admission as adm
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_t037_broker import WindowsScmError

SERVICE = "ComsolMCP_ControlDaemon"
SERVICE_SID = "S-1-5-80-3-4-5"
PLAN = "c" * 64
OWNER_PID = 711
OWNER_BIRTH = adm.FILETIME_EPOCH_100NS + 7_700_000_000
OWNER_IMAGE = r"C:\COMSOL\python312\tools\python.exe"
OWN_PID = 812
OWN_BIRTH = adm.FILETIME_EPOCH_100NS + 7_800_000_000
HANDLES = {"admit": 11, "report": 12, "close": 13, "drained": 14}
ROLE_BY_HANDLE = {value: role for role, value in HANDLES.items()}
_TEST_RECEIVERS = []
ARGV = ('"C:\\COMSOL\\python312\\tools\\python.exe" -B -I -m comsol_mcp._control_daemon '
        " --windows-scm-service-name " + SERVICE + " " + adm.BARRIER_FLAG)


@pytest.fixture(autouse=True)
def _stop_test_receivers():
    """Do not leave fake admission watchers behind after a test or failure."""
    yield
    receivers, _TEST_RECEIVERS[:] = _TEST_RECEIVERS[:], []
    for instance in receivers:
        instance.stop_watchers()
    for instance in receivers:
        for thread in instance._threads:
            thread.join(timeout=6.0)
            assert not thread.is_alive(), "a test admission watcher did not stop"


def _frame():
    return {"protocol": adm.ADMISSION_PROTOCOL, "barrier_flag": adm.BARRIER_FLAG,
            "barrier_source_relpath": adm.CONSUMER_SOURCE_RELPATH,
            "barrier_source_sha256": adm.consumer_source_sha256()[1],
            "plan_sha256": PLAN, "service_name": SERVICE, "service_sid": SERVICE_SID,
            "owner_pid": OWNER_PID, "owner_birth_100ns": OWNER_BIRTH,
            "owner_image_path": OWNER_IMAGE, "own_pid": OWN_PID,
            "own_birth_100ns": OWN_BIRTH,
            "bindings": adm.owner_gate_names(PLAN, SERVICE), "handles": dict(HANDLES)}


class FakeNative:
    """The pinned method names only; the CLOSE gate is opened by the test."""

    def __init__(self, *, argv=ARGV, admit_open=True, close_gate=None,
                 channel_close_error=None, file_security="c" * 64):
        self.argv = argv
        self.admit_open = admit_open
        self.close_gate = close_gate
        self.channel_close_error = channel_close_error
        self.file_security = file_security
        self.unknown_close_retained = []
        self.sets = []
        self.acks = []
        self.channel_opens = 0
        self.closed_channels = []

    def command_line(self):
        return self.argv

    def own_identity(self):
        return {"pid": OWN_PID, "birth_100ns": OWN_BIRTH}

    def open_admission_channel(self, name):
        self.channel_opens += 1
        return "client"

    def channel_server_pid(self, handle):
        return OWNER_PID

    def read_channel_frame(self, handle):
        return json.dumps(_frame()).encode("utf-8")

    def write_channel_ack(self, handle, payload):
        self.acks.append(payload)

    def close_admission_channel(self, handle):
        # The consumer owns this client handle and hands it to CloseHandle
        # exactly once; a refused close is an unproven release.
        self.closed_channels.append(handle)
        if self.channel_close_error is not None:
            raise self.channel_close_error

    def file_security_sha256(self, path):
        # Same measurement shape the receipt lane performs: the canonical
        # self-relative descriptor digest of the pinned owner image.
        return self.file_security

    def process_proof(self, pid):
        return {"pid": pid, "birth_100ns": OWNER_BIRTH, "image_path": OWNER_IMAGE}

    def wait(self, handle, milliseconds):
        role = ROLE_BY_HANDLE[handle]
        if role == "admit":
            return adm.WAIT_OBJECT_0 if self.admit_open else adm.WAIT_TIMEOUT
        if role == "close":
            if self.close_gate is None:
                if milliseconds > 0:
                    time_sleep(min(milliseconds / 1000.0, 0.01))
                return adm.WAIT_TIMEOUT
            return (adm.WAIT_OBJECT_0 if self.close_gate.wait(max(0, milliseconds) / 1000.0)
                    else adm.WAIT_TIMEOUT)
        return adm.WAIT_TIMEOUT

    def set_event(self, handle):
        self.sets.append(ROLE_BY_HANDLE[handle])
        return True

    def last_error(self):
        return 0


class FakeBarrier:
    def __init__(self, record, *, api, drain_block=None):
        self.record = dict(record)
        self.handles = dict(HANDLES)
        self.api = api
        self.pinned = True
        self.pinning = "OWNER_HANDED_DUPLICATED_HANDLES"
        self.reported = False
        self.frozen = False
        self.drained_acknowledged = False
        self.drain_block = drain_block
        self.drain_calls = 0
        self._inflight = 0

    def adopt_handed_handles(self, handles):
        pass

    def verify_handed_rights(self):
        pass

    def report_barrier_arrived(self):
        # the assert really travels as SetEvent on the handed REPORT gate
        self.api.set_event(self.handles["report"])
        self.reported = True

    def inflight(self):
        return self._inflight

    def freeze_and_drain(self, *, limit_s=None):
        self.drain_calls += 1
        self.frozen = True
        if self.drain_block is not None:
            self.drain_block.wait(5.0)
        if self.api.wait(self.handles["close"], 0) != adm.WAIT_OBJECT_0:
            raise RuntimeError("HOST_BROKER_ADMISSION_NOT_CLOSED")
        self.api.set_event(self.handles["drained"])
        self.drained_acknowledged = True
        return {"drained": True, "inflight": 0, "protocol": adm.ADMISSION_PROTOCOL,
                "acknowledged": "ONCE"}


def _daemon(*, admit_open=True, drain_block=None):
    """A daemon with the real receive side bound and the fenced bodies replaced."""
    native = FakeNative(admit_open=admit_open)
    built = []

    def build(record):
        barrier = FakeBarrier(record, api=native, drain_block=drain_block)
        built.append(barrier)
        return barrier

    admission = adm.WindowsServiceStartupAdmission(
        native=native, service_name=SERVICE, service_sid=SERVICE_SID,
        barrier_builder=build, admit_limit_s=1.0, channel_limit_s=0.2,
        drain_limit_s=10.0, sleep=lambda seconds: time_sleep(min(seconds, 0.001)))
    _TEST_RECEIVERS.append(admission)
    daemon = _bare_daemon()
    daemon.bind_startup_admission(admission)
    return daemon, admission, native, built


def time_sleep(seconds):
    import time
    time.sleep(seconds)


def _admitted(**kwargs):
    daemon, admission, native, built = _daemon(**kwargs)
    admission.receive()
    assert admission.state == adm.STATE_CONFIRMED, admission.status()
    return daemon, admission, native, built[0]


def test_no_fence_keeps_the_pre_w30_route_untouched():
    daemon = object.__new__(ControlDaemon)
    daemon._startup_admission = None
    assert daemon.startup_admission_status() is None
    assert daemon._startup_admission_take("a mutation", WindowsScmError) is None
    assert daemon._startup_admission_blocks("a mutation") is None
    daemon._startup_admission_release(None)
    daemon._startup_admission_hold_until(Future(), None)
    assert daemon._drain_startup_admission_for_close() is None


def test_bind_only_accepts_the_shared_receiver_once():
    daemon, admission, _native, _built = _daemon()
    with pytest.raises(WindowsScmError) as wrong:
        daemon.bind_startup_admission(object())
    assert wrong.value.code == "HOST_CONTROL_SERVICE_ADMISSION_INVALID"
    assert wrong.value.safe_retry is False
    with pytest.raises(WindowsScmError) as twice:
        daemon.bind_startup_admission(admission)
    assert twice.value.code == "HOST_CONTROL_SERVICE_ADMISSION_ALREADY_BOUND"
    assert daemon.startup_admission_status()["state"] == adm.STATE_CLOSED


def test_an_unadmitted_fence_refuses_every_dangerous_ingress_before_any_work():
    daemon, admission, _native, _built = _daemon(admit_open=False)
    reached = []
    daemon._submit_internal_host_control_unfenced = lambda _r: reached.append("host")
    daemon._dispatch_session_start_unfenced = lambda *_a: reached.append("session")
    daemon._dispatch_desktop_control_unfenced = lambda *_a: reached.append("desktop")

    with pytest.raises(WindowsScmError) as host:
        daemon._submit_internal_host_control(object())
    assert host.value.code == "HOST_CONTROL_SERVICE_ADMISSION_CLOSED"
    assert host.value.safe_retry is False
    assert host.value.details["queued"] is False
    assert host.value.details["effect_attempted"] is False
    with pytest.raises(ExecutionContractError) as session:
        daemon._dispatch_session_start({}, {})
    assert session.value.code == "HOST_CONTROL_SERVICE_ADMISSION_CLOSED"
    with pytest.raises(ExecutionContractError) as desktop:
        daemon._dispatch_desktop_control("desktop.capture", {}, {})
    assert desktop.value.code == "HOST_CONTROL_SERVICE_ADMISSION_CLOSED"
    assert reached == []


def test_an_unknown_fence_answers_recovery_required_never_a_retry():
    daemon, admission, _native, _built = _daemon()
    admission.receive()
    admission.latch(adm.STATE_UNKNOWN, "injected: an ambiguous native answer")
    daemon._submit_internal_host_control_unfenced = lambda _r: Future()
    daemon._dispatch_session_start_unfenced = lambda *_a: {"started": True}
    daemon._dispatch_desktop_control_unfenced = lambda *_a: {"ok": True}

    for call, error_type in ((lambda: daemon._submit_internal_host_control(object()),
                              WindowsScmError),
                             (lambda: daemon._dispatch_session_start({}, {}),
                              ExecutionContractError),
                             (lambda: daemon._dispatch_desktop_control(
                                 "desktop.action", {}, {}), ExecutionContractError)):
        with pytest.raises(error_type) as caught:
            call()
        assert caught.value.code == "HOST_CONTROL_SERVICE_ADMISSION_UNKNOWN"
        assert caught.value.safe_retry is False
        details = caught.value.details
        assert details["fence_state"] == adm.STATE_UNKNOWN
        assert details["execution_state"] == "UNKNOWN"
        assert details["host_change_state"] == "RECOVERY_REQUIRED"
        assert details["replayed"] is False and details["queued"] is False


def test_close_after_an_accepted_mutation_cannot_ack_before_the_lane_settles():
    # The exact race: the submit passes the fence check, the lane accepts the job,
    # and CLOSE lands while that job is still queued.  The drain must wait for the
    # queued job, not assert DRAINED behind it.
    daemon, admission, native, barrier = _admitted()
    lane = Future()
    daemon._submit_internal_host_control_unfenced = lambda _request: lane
    slot_holder = {}
    original_take = daemon._startup_admission_take

    def take(what, error_type):
        slot = original_take(what, error_type)
        slot_holder["slot"] = slot
        return slot

    daemon._startup_admission_take = take
    returned = daemon._submit_internal_host_control(object())
    assert returned is lane and slot_holder["slot"] is not None
    assert admission.inflight_effects() == 1

    gate = threading.Event()
    native.close_gate = gate
    # receive() already started the watcher: it is polling this exact gate, so the
    # test only has to assert on what the one watcher does.
    gate.set()
    assert _wait_state(admission, adm.STATE_FROZEN) == adm.STATE_FROZEN, admission.status()
    # the fence is frozen, the queued job is still counted, and nothing has been
    # acknowledged to the owner yet
    assert admission.inflight_effects() == 1
    assert admission.drain_answer() is None
    assert barrier.drain_calls == 0 and native.sets == ["report"]
    assert admission.effects_allowed() is False
    # a second submit while frozen is refused without queueing
    with pytest.raises(WindowsScmError) as away:
        daemon._submit_internal_host_control(object())
    assert away.value.code == "HOST_CONTROL_SERVICE_ADMISSION_CLOSED"
    assert admission.inflight_effects() == 1

    lane.set_result({"settled": True})
    assert admission.inflight_effects() == 0
    assert _wait_state(admission, adm.STATE_DRAINED) == adm.STATE_DRAINED, admission.status()
    assert barrier.drain_calls == 1 and native.sets == ["report", "drained"]
    assert admission.drain_answer()["acknowledged"] == "ONCE"
    # the daemon's own stop path then only records the answer that already exists
    assert daemon._drain_startup_admission_for_close()["acknowledged"] == "ALREADY"
    assert daemon.startup_admission_drain()["acknowledged"] == "ALREADY"
    assert barrier.drain_calls == 1
    admission.stop_watchers()


def _wait_state(admission, wanted, limit_s=5.0):
    import time
    deadline = time.monotonic() + limit_s
    while admission.state != wanted and time.monotonic() < deadline:
        time.sleep(0.005)
    return admission.state


def test_a_session_launch_holds_its_slot_for_the_whole_attempt():
    daemon, admission, _native, _barrier = _admitted()
    entered, release = threading.Event(), threading.Event()

    def body(*_args):
        entered.set()
        release.wait(5.0)
        return {"session_id": "session-1"}

    daemon._dispatch_session_start_unfenced = body
    worker = threading.Thread(target=lambda: daemon._dispatch_session_start({}, {}))
    worker.start()
    assert entered.wait(5.0) is True
    assert admission.inflight_effects() == 1
    assert admission.effects_allowed() is True
    release.set()
    worker.join(5.0)
    assert not worker.is_alive()
    assert admission.inflight_effects() == 0


def test_a_read_only_status_route_is_never_stuck_behind_the_fence():
    # The owner must still be able to observe the service after the fence closed:
    # desktop.status is not a host effect, so it takes no slot and is not refused.
    daemon, admission, _native, _barrier = _admitted()
    admission.latch(adm.STATE_DRAINED, "test: fence already drained")
    daemon._dispatch_desktop_control_unfenced = lambda *_a: {"observed": True}
    assert daemon._dispatch_desktop_control("desktop.status", {}, {}) == {"observed": True}
    with pytest.raises(ExecutionContractError) as mutating:
        daemon._dispatch_desktop_control("desktop.show_model", {}, {})
    assert mutating.value.code == "HOST_CONTROL_SERVICE_ADMISSION_CLOSED"
    assert mutating.value.safe_retry is False


# ---------------------------------------------------------------- receipt lane

class FakeLedger:
    def __init__(self, *, close_error=None, close_block=None):
        self.close_calls = 0
        self.close_error = close_error
        # (entered, release): holds the durable ledger close open so a competing
        # drain caller can be observed, instead of assumed, to wait
        self.close_block = close_block

    def close(self):
        self.close_calls += 1
        if self.close_block is not None:
            entered, release = self.close_block
            entered.set()
            release.wait(10.0)
        if self.close_error is not None:
            raise self.close_error


class FakeSink:
    def __init__(self, *, block=None, error=None):
        self.sessions = []
        # (entered, release): makes one session measurably live inside serve_session,
        # so "drain waits for a live session" is shown rather than assumed.
        self.block = block
        # An identity/IPC failure inside the session is the sink's answer; the
        # lane must fence it, not retry it.
        self.error = error

    def serve_session(self, transport):
        self.sessions.append(transport)
        if self.block is not None:
            entered, release = self.block
            entered.set()
            release.wait(5.0)
        if self.error is not None:
            raise self.error
        return {"accepted": True}


def _receipt_stack(sink=None, **kwargs):
    """The real lane container, built around stand-in ledger and sink parts."""
    from comsol_mcp._windows_bootstrap_receipt_authority import (
        CompanionReceiptDaemonStack)
    sink = sink if sink is not None else FakeSink()
    ledger = FakeLedger(close_error=kwargs.get("close_error"),
                        close_block=kwargs.get("close_block"))
    stack = CompanionReceiptDaemonStack(authority=object(), store_plan=object(),
                                        ledger=ledger, sink=sink,
                                        receipt_channel_core_sha256="e" * 64)
    return stack, sink, ledger


class FakeChannelError(Exception):
    """A coded failure, the way the shipped receipt channel answers.

    The lane records the failure's CODE as cause_code; a bare RuntimeError would
    only ever contribute its type name, so the fake has to carry the code the
    real transport carries or the assertion would test the fake, not the lane.
    """

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FakeReceiptTransport:
    """Stand-in for the pinned receipt pipe transport, call-counted.

    The gap-free contract the daemon requires and this fake honours: open()
    leaves the instance PENDING a connect; accept() answers True (one client
    connected), False (a definitively cancelled no-client wait that leaves THIS
    same instance pending) or raises (connect outcome UNKNOWN); listen_proved()
    says whether a connect is outstanding on this instance RIGHT NOW, never that
    one existed once; end_session() puts the same instance back to pending;
    cancel_pending() then close() are the shutdown pair.  Every proof value the
    lane read is recorded, so a test can show there was no window without a
    pending instance instead of assuming it.

    The two session answers the lane needs before it may touch the pipe again are
    explicit, in the shipped transport's shape: result_read_proven() gives the ONE
    bounded client-read witness (True proves the owner read the RESULT), and
    end_session() merely consumes that recorded proof -- it settles nothing itself and
    refuses outright without a proved read.  rearmed_before_ack() is the only thing
    that can earn cross-session readiness.  Every answer, and the instance state at
    that moment, is recorded, so a test can show the witness was asked exactly once.
    """

    def __init__(self, *, open_error=None, connect=None, no_client=False,
                 close_error=None, cancel_error=None, rearm_error=None,
                 idle_rounds=None, listen_lapse_after=None,
                 pending_after_open=True, honor_wait=False, answers=None,
                 result_read=True, settle_error=None,
                 pre_ack_rearm=None, rearm_order_error=None, cancel="STOPPED"):
        self.open_error = open_error
        # an explicit scripted accept sequence wins over the flags above, which is
        # how the persistent-accept token dialect (CONNECTED / STOPPED / UNKNOWN)
        # is exercised
        self.answers = list(answers) if answers is not None else None
        self.connect = connect
        self.no_client = no_client
        self.close_error = close_error
        self.cancel_error = cancel_error
        self.rearm_error = rearm_error
        # first N accepts answer an exact False, then the connect answer is used
        self.idle_rounds = idle_rounds
        # simulate an instance that stops reporting a pending connect
        self.listen_lapse_after = listen_lapse_after
        self.pending_after_open = pending_after_open
        self.honor_wait = honor_wait
        # the ONE settle witness result_read_proven() gives: True proves the owner
        # read the RESULT, False proves nothing, "raise" answers a state error
        self.result_read = result_read
        self.settle_error = settle_error
        # what this transport asserts about WHEN it re-armed relative to the ACK;
        # "raise" means the ordering itself is unprovable
        self.pre_ack_rearm = pre_ack_rearm
        self.rearm_order_error = rearm_order_error
        # what cancel_pending() ANSWERS at shutdown: STOPPED is the only settled
        # answer; CONNECTED / UNKNOWN / None all leave the handle unsettled
        self.cancel_answer = cancel
        self.pending = False
        self.opened = 0
        self.accepted = 0
        self.closed = 0
        self.rearms = 0
        self.cancels = 0
        # what the lane saw each time it asked, and the wait it was given
        self.proof_values = []
        self.wait_values = []
        self.witness_values = []
        self.witness_pending = []
        self.end_session_calls = 0
        self._read_proven = None
        self.events = []

    def open(self):
        self.opened += 1
        self.events.append("open")
        if self.open_error is not None:
            raise self.open_error
        self.pending = bool(self.pending_after_open)

    def listen_proved(self):
        self.proof_values.append(self.pending)
        if (self.listen_lapse_after is not None
                and self.accepted >= self.listen_lapse_after):
            return False
        return self.pending

    def accept(self, wait_ms):
        self.accepted += 1
        self.events.append("accept")
        self.wait_values.append(int(wait_ms))
        assert 0 < int(wait_ms) <= 60_000
        if self.honor_wait:
            import time
            time.sleep(int(wait_ms) / 1000.0)
        if self.answers is not None:
            answer = self.answers.pop(0) if self.answers else "STOPPED"
            if answer == "CONNECTED":
                self.pending = False
                return "CONNECTED"
            if answer == "STOPPED":
                return "STOPPED"
            if answer == "RAISE":
                # the shipped transport reports an uncertain accept by raising
                raise FakeChannelError("RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")
            # an explicit UNKNOWN value answer, as some transports report it
            return answer
        if self.no_client or (self.idle_rounds is not None
                              and self.accepted <= int(self.idle_rounds)):
            # definitively cancelled with no client: THIS instance stays pending
            return False
        if self.connect is not None:
            if not self.connect.wait(5.0):
                raise FakeChannelError("RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")
            self.pending = False  # a live session owns the instance now
            return True
        # the shipped transport reports an uncertain accept rather than a bare
        # timeout when nothing was proved, and refuses reuse after that
        raise FakeChannelError("RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN")

    def end_session(self):
        """Consumes the recorded read proof; performs no settle of its own.

        Like the shipped transport: with no proved read it disconnects nothing,
        re-arms nothing and refuses, so an unread RESULT stays readable.
        """
        self.end_session_calls += 1
        if self._read_proven is not True:
            raise FakeChannelError("RECEIPT_CHANNEL_SESSION_UNSETTLED")
        if self.rearm_error is not None:
            raise self.rearm_error
        self.rearms += 1
        self.events.append("rearm")
        self.pending = True

    def result_read_proven(self):
        """The single settle witness, answered on the live session."""
        self.events.append("witness")
        self.witness_values.append(
            "raised" if (self.result_read == "raise"
                         or self.settle_error is not None) else self.result_read)
        # answered while the session still owns the instance, so NOT pending
        self.witness_pending.append(self.pending)
        if self.settle_error is not None:
            raise self.settle_error
        if self.result_read == "raise":
            raise FakeChannelError("RECEIPT_CHANNEL_SESSION_UNSETTLED")
        self._read_proven = self.result_read is True
        return self._read_proven

    def rearmed_before_ack(self):
        if self.rearm_order_error is not None:
            raise self.rearm_order_error
        if self.pre_ack_rearm == "raise":
            raise FakeChannelError("RECEIPT_CHANNEL_REARM_ORDER_UNKNOWN")
        return self.pre_ack_rearm

    def cancel_pending(self):
        self.cancels += 1
        self.events.append("cancel")
        if self.cancel_error is not None:
            raise self.cancel_error
        self.pending = False
        return self.cancel_answer

    def close(self):
        self.closed += 1
        self.events.append("close")
        if self.close_error is not None:
            raise self.close_error
        self.pending = False


class _NoRearmTransport(FakeReceiptTransport):
    """A transport with only the old one-shot surface: no gap-free re-arm."""

    listen_proved = None
    end_session = None
    cancel_pending = None
    result_read_proven = None


def _connected():
    """An accept answer that is ready now, so a session starts without a wait."""
    ready = threading.Event()
    ready.set()
    return ready


def _init_receipt_lane_state(daemon):
    """The lane fields ControlDaemon.__init__ owns, mirrored for __new__ builds.

    These tests build the daemon without running __init__, so the lane
    bookkeeping has to be installed explicitly; otherwise a test would exercise
    an attribute layout no production daemon ever has (and the lane methods
    would fail on a missing guard rather than on the behaviour under test).
    """
    daemon._receipt_lane_guard = threading.Lock()
    daemon._receipt_lane_condition = threading.Condition(daemon._receipt_lane_guard)
    daemon._receipt_lane_stack = None
    daemon._receipt_lane_transport_factory = None
    daemon._receipt_lane_state = "UNBOUND"
    daemon._receipt_lane_inflight = 0
    daemon._receipt_lane_sessions = 0
    daemon._receipt_lane_answer = None
    daemon._receipt_lane_failures = []
    daemon._receipt_lane_close_unknown = []
    daemon._receipt_lane_thread = None
    daemon._receipt_lane_ready = threading.Event()
    daemon._receipt_lane_listen_ready = False
    daemon._receipt_lane_listening = False
    # the rest of ControlDaemon.__init__'s lane bookkeeping, mirrored so these
    # __new__ builds carry the same attribute layout a real daemon has
    daemon._receipt_lane_cross_session = "UNPROVEN"
    daemon._receipt_lane_unproven_windows = 0
    daemon._receipt_lane_rounds_proved = 0
    daemon._receipt_lane_result_unproven = 0
    daemon._receipt_lane_retained_unsettled = 0
    daemon._receipt_lane_ledger_close = "UNRESERVED"
    return daemon


def _bare_daemon():
    """A daemon with both W30 lanes' constructor state and nothing else."""
    daemon = object.__new__(ControlDaemon)
    daemon._startup_admission = None
    daemon._startup_admission_drain = None
    daemon._admission_lock = threading.RLock()
    _init_receipt_lane_state(daemon)
    return daemon


def _lane_daemon():
    return _bare_daemon()


def test_the_receipt_lane_refuses_to_be_bound_by_guesswork():
    daemon = _lane_daemon()
    assert daemon.service_receipt_lane_status() is None
    with pytest.raises(WindowsScmError) as unbound:
        daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert unbound.value.code == "HOST_CONTROL_RECEIPT_LANE_UNBOUND"
    assert unbound.value.safe_retry is False
    with pytest.raises(WindowsScmError) as wrong:
        daemon.bind_service_receipt_lane(stack=object(), transport_factory=lambda: None)
    assert wrong.value.code == "HOST_CONTROL_RECEIPT_LANE_STACK_INVALID"
    stack, _sink, _ledger = _receipt_stack()
    with pytest.raises(WindowsScmError) as nofactory:
        daemon.bind_service_receipt_lane(stack=stack, transport_factory="pipe")
    assert nofactory.value.code == "HOST_CONTROL_RECEIPT_LANE_TRANSPORT_UNBOUND"
    daemon.bind_service_receipt_lane(stack=stack, transport_factory=lambda: None)
    with pytest.raises(WindowsScmError) as twice:
        daemon.bind_service_receipt_lane(stack=stack, transport_factory=lambda: None)
    assert twice.value.code == "HOST_CONTROL_RECEIPT_LANE_ALREADY_BOUND"
    assert daemon.service_receipt_lane_status()["receipt_channel_core_sha256"] == "e" * 64


def test_the_receipt_lane_is_not_gated_by_the_startup_fence():
    # The owner's staged stop order needs this lane reachable after both gates were
    # frozen and the fence was drained, so it must not take a fence effect slot.
    daemon, admission, _native, _barrier = _admitted()
    stack, sink, ledger = _receipt_stack()
    daemon.bind_service_receipt_lane(
        stack=stack,
        transport_factory=lambda: FakeReceiptTransport(connect=_connected()))
    admission.latch(adm.STATE_DRAINED, "test: fence drained by the owner")
    assert admission.effects_allowed() is False
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False, max_sessions=1,
                                             accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    assert len(sink.sessions) == 1 and ledger.close_calls == 0
    assert admission.inflight_effects() == 0
    assert daemon.drain_service_receipt_lane()["drained"] is True
    assert ledger.close_calls == 1


def test_a_bad_pipe_object_ends_the_lane_without_a_second_attempt():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    made = []

    def factory():
        transport = FakeReceiptTransport(
            open_error=RuntimeError("RECEIPT_CHANNEL_PIPE_DESCRIPTOR_MISMATCH"))
        made.append(transport)
        return transport

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert answer["code"] == "RECEIPT_LANE_OPEN_UNKNOWN"
    assert answer["host_change_state"] == "RECOVERY_REQUIRED" and answer["replayed"] is False
    assert len(made) == 1, "a second pipe instance was created after an unknown open"
    again = daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert again == answer and len(made) == 1
    assert daemon.service_receipt_lane_status()["state"] == "UNKNOWN"
    assert daemon.drain_service_receipt_lane()["code"] == "RECEIPT_LANE_OPEN_UNKNOWN"
    assert ledger.close_calls == 0


def test_the_ledger_closes_once_and_an_uncertain_close_is_never_retried():
    daemon = _lane_daemon()
    failure = RuntimeError("RECEIPT_STORE_LEDGER_CLOSE_UNKNOWN")
    stack, _sink, ledger = _receipt_stack(close_error=failure)
    daemon.bind_service_receipt_lane(
        stack=stack,
        transport_factory=lambda: FakeReceiptTransport(connect=_connected()))
    daemon.run_service_receipt_lane(stop_check=lambda: False, max_sessions=1,
                                    accept_wait_ms=10)
    answer = daemon.drain_service_receipt_lane()
    assert answer["code"] == "RECEIPT_LANE_LEDGER_CLOSE_UNKNOWN"
    assert answer["execution_state"] == "UNKNOWN" and answer["safe_retry"] is False
    assert ledger.close_calls == 1
    assert daemon.service_receipt_lane_status()["close_unknown_retained"] == 1
    assert daemon.drain_service_receipt_lane() == answer
    assert ledger.close_calls == 1, "the ledger was closed twice"


def test_a_live_receipt_session_is_drained_before_the_lane_closes():
    daemon = _lane_daemon()
    entered, release = threading.Event(), threading.Event()
    sink = FakeSink(block=(entered, release))
    stack, sink, ledger = _receipt_stack(sink=sink)
    assert sink.block is not None
    daemon.bind_service_receipt_lane(
        stack=stack,
        transport_factory=lambda: FakeReceiptTransport(connect=_connected()))
    worker = threading.Thread(target=lambda: daemon.run_service_receipt_lane(
        stop_check=lambda: False, max_sessions=1, accept_wait_ms=10))
    worker.daemon = True
    worker.start()
    assert entered.wait(5.0) is True
    # the session is live inside serve_next: the drain must wait, not assert
    assert _wait_lane(daemon, inflight=1) is True, daemon.service_receipt_lane_status()
    drained = {}
    waiter = threading.Thread(
        target=lambda: drained.update(daemon.drain_service_receipt_lane(limit_s=5.0)))
    waiter.start()
    assert _wait_lane(daemon, state="FROZEN") is True
    assert drained == {} and ledger.close_calls == 0
    release.set()
    worker.join(5.0)
    assert not worker.is_alive()
    waiter.join(5.0)
    assert drained.get("drained") is True and ledger.close_calls == 1
    assert len(sink.sessions) == 1


def _wait_lane(daemon, *, inflight=None, state=None, limit_s=3.0):
    import time
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        status = daemon.service_receipt_lane_status()
        if inflight is not None and status["inflight"] == inflight:
            return True
        if state is not None and status["state"] == state:
            return True
        time.sleep(0.005)
    return False


# ------------------------------------------------------------- SCM wiring
#
# Offline wiring checks for the daemon's startup binding: the receipt lane is
# built ONLY from the trusted profile chain (profile broker pins -> broker
# config CORE digest -> nested receipt_channel publication), its listen thread
# starts before the fence can reach ADMIT, and the admission consumer takes
# its owner image pin from that same pinned publication -- never from the
# frame.  config_loader / stack_builder / transport_factory are the daemon's
# documented offline seams; store and transport internals stay covered by the
# receipt authority's and channel's own suites.

def _publication():
    """A valid closed publication document (the authority validates it)."""
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra
    doc = {
        "schema": ra.PUBLICATION_SCHEMA,
        "pipe_name": "\\\\.\\pipe\\comsol-mcp-w30-receipt-test",
        "verification_key_hex": "a" * 64,
        "expected_plan_sha256": PLAN,
        "installer_pid": 4000,
        "installer_birth_filetime_hex": "01dc104a3fe70000",
        "installer_image_path": OWNER_IMAGE,
        "installer_image_sha256": "b" * 64,
        "installer_image_security_sha256": "c" * 64,
        "store_path": "C:\\COMSOL\\store\\receipts",
        "parent_path": "C:\\COMSOL\\store",
        "file_name": "ledger.db",
        "expected_file_id": 11,
        "expected_parent_file_id": 12,
        "volume_serial": 13,
        "expected_owner_sid": "S-1-5-80-3-4-5",
        "file_sddl": "D:P(A;;GA;;;SY)",
        "parent_sddl": "D:P(A;;GA;;;SY)",
        "expected_file_sd_sha256": "d" * 64,
        "expected_parent_sd_sha256": "e" * 64,
        "witness_parent_path": "C:\\COMSOL\\store\\witnesses",
        "witness_file_name": "witness.json",
        "witness_path": "C:\\COMSOL\\store\\witnesses\\witness.json",
        "witness_volume_serial": 14,
        "expected_witness_parent_file_id": 15,
        "expected_witness_file_id": 16,
        "witness_parent_sddl": "D:P(A;;GA;;;SY)",
        "witness_file_sddl": "D:P(A;;GA;;;SY)",
        "expected_witness_parent_sd_sha256": "f" * 64,
        "expected_witness_sd_sha256": "1" * 64,
        "witness_owner_sid": "S-1-5-80-3-4-5",
        "primary_service_sid": SERVICE_SID,
        "actor_user_sid": "S-1-5-80-3-4-5",
    }
    return ra.validate_receipt_channel_document(doc)


def _broker_config_document(publication=None):
    from comsol_mcp import _windows_t037_privileged_broker as pb
    doc = {}
    for field in pb.CONFIG_CLOSED_FIELDS:
        if field == "receipt_channel":
            if publication is not None:
                doc[field] = publication
            continue
        if field == "schema":
            doc[field] = pb.CONFIG_SCHEMA
        elif field.endswith("sha256"):
            doc[field] = pb.canonical_sha([field])
        else:
            doc[field] = "C:\\COMSOL\\profiles\\pinned-" + field
    return doc


def _wiring_profile(config_sha):
    from types import SimpleNamespace
    broker = SimpleNamespace(
        config_path=r"C:\COMSOL\profiles\broker-config.json",
        config_sha256=config_sha,
        service_name="ComsolMCP_Broker",
        service_sid="S-1-5-80-30-30-30",
        binary_path=OWNER_IMAGE,
        binary_sha256="8" * 64,
        service_security_descriptor_sha256="7" * 64)
    isolation = SimpleNamespace(service_name=SERVICE, service_sid=SERVICE_SID,
                                broker=broker)
    return SimpleNamespace(host_resource_profile=SimpleNamespace(
        windows_isolation=isolation))


def test_the_lane_binds_from_the_pinned_config_core_and_listens_before_admit():
    import time
    from comsol_mcp import _control_daemon as cd
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra
    from comsol_mcp import _windows_t037_privileged_broker as pb
    daemon = _lane_daemon()
    publication = _publication()
    document = _broker_config_document(publication)
    profile = _wiring_profile(pb.config_core_sha256(document))
    loads = []

    def loader(path):
        loads.append(path)
        return document, "f" * 64

    built = {}

    def stack_builder(**kwargs):
        built.update(kwargs)
        stack, _sink, _ledger = _receipt_stack()
        return stack

    made = []

    def transport_factory():
        transport = FakeReceiptTransport(no_client=True)
        made.append(transport)
        return transport

    returned = cd._start_scm_receipt_lane(
        daemon, profile, config_loader=loader, stack_builder=stack_builder,
        transport_factory=transport_factory)
    assert returned == publication
    assert loads == [r"C:\COMSOL\profiles\broker-config.json"]
    assert built["receipt_channel_document"] == publication
    assert (built["expected_receipt_core_sha256"]
            == ra.receipt_channel_core_sha256(publication))
    assert built["trusted_broker_identity"] == {
        "primary_service_name": SERVICE, "primary_service_sid": SERVICE_SID,
        "broker_service_name": "ComsolMCP_Broker",
        "broker_service_sid": "S-1-5-80-30-30-30",
        "broker_binary_path": OWNER_IMAGE, "broker_binary_sha256": "8" * 64,
        "broker_service_security_sha256": "7" * 64}
    # the listen thread is already serving rounds before any ADMIT could land
    deadline = time.monotonic() + 5.0
    while not made and time.monotonic() < deadline:
        time.sleep(0.005)
    assert made, "the lane thread never started listening"
    # ONE pinned instance, already carrying at least one accept round
    assert len(made) == 1, [t.opened for t in made]
    assert made[0].opened == 1 and made[0].accepted >= 1
    assert made[0].closed == 0, "the listen thread released its pipe early"
    assert all(made[0].proof_values) and made[0].proof_values
    # the same pinned publication is what names the admission owner image
    assert cd._admission_owner_pin(returned) == {
        "owner_pid": 4000,
        "owner_birth_filetime_hex": "01dc104a3fe70000",
        "image_path": OWNER_IMAGE,
        "image_sha256": "b" * 64,
        "image_security_sha256": "c" * 64}
    # ... and this call did not return until the first pinned pipe instance was
    # proven: the owner sends APPLY and opens the channel exactly once.
    assert daemon.service_receipt_lane_status()["listen_ready"] is True
    drain = daemon.drain_service_receipt_lane(limit_s=2.0)
    assert drain["drained"] is True, drain
    daemon._receipt_lane_thread.join(5.0)
    assert not daemon._receipt_lane_thread.is_alive()


class _SlowOpenTransport(FakeReceiptTransport):
    """A transport whose pinned pipe creation never completes cleanly.

    open() is where the shipped transport creates the first-instance pipe, reads
    the DACL back and proves it is hosted by this process; delaying or failing it
    is exactly what the startup readiness handshake has to notice.
    """

    def __init__(self, *, delay_s=1.0, open_error=None):
        super().__init__(open_error=open_error)
        self.delay_s = delay_s

    def open(self):
        if self.delay_s:
            import time
            time.sleep(self.delay_s)
        super().open()


def _readiness_wiring(daemon, factory, made, *, ready_limit_s=0.2):
    """Wire the lane through the real profile-pinned chain, tiny ready bound."""
    from comsol_mcp import _control_daemon as cd
    from comsol_mcp import _windows_t037_privileged_broker as pb
    daemon.RECEIPT_LANE_READY_LIMIT_S = ready_limit_s
    publication = _publication()
    document = _broker_config_document(publication)
    profile = _wiring_profile(pb.config_core_sha256(document))

    def counted():
        transport = factory()
        made.append(transport)
        return transport

    returned = cd._start_scm_receipt_lane(
        daemon, profile, config_loader=lambda _path: (document, "f" * 64),
        stack_builder=lambda **_k: _receipt_stack()[0],
        transport_factory=counted)
    return returned, made


def test_the_lane_start_does_not_return_before_a_pinned_pipe_exists():
    # The owner delivers APPLY and opens the receipt channel exactly once, so a
    # lane that is not listening yet is a startup failure: the start is refused
    # closed, the fence never reaches ADMIT over it, and nothing re-listens.
    daemon = _lane_daemon()
    made = []
    with pytest.raises(WindowsScmError) as late:
        _readiness_wiring(daemon, lambda: _SlowOpenTransport(delay_s=1.0), made)
    assert late.value.code == "SCM_RECEIPT_LANE_LISTEN_TIMEOUT"
    assert late.value.safe_retry is False
    status = daemon.service_receipt_lane_status()
    assert status["listen_ready"] is False, status
    assert len(made) == 1, "the lane re-listened while startup was still waiting"
    daemon._receipt_lane_thread.join(5.0)


def test_a_failed_first_pipe_creation_refuses_the_start_as_unknown():
    daemon = _lane_daemon()
    made = []
    with pytest.raises(WindowsScmError) as unknown:
        _readiness_wiring(
            daemon,
            lambda: _SlowOpenTransport(
                delay_s=0.0,
                open_error=RuntimeError("RECEIPT_CHANNEL_PIPE_CREATE_FAILED")),
            made)
    assert unknown.value.code == "SCM_RECEIPT_LANE_LISTEN_UNKNOWN"
    assert "RECEIPT_LANE_OPEN_UNKNOWN" in str(unknown.value)
    assert len(made) == 1, "a failed pipe creation was retried"
    status = daemon.service_receipt_lane_status()
    assert status["state"] == "UNKNOWN" and status["listen_ready"] is False
    assert [item["stage"] for item in status["failures"]] == ["open"], status


def test_an_unproven_first_round_never_marks_the_lane_listening():
    daemon = _lane_daemon()
    stack, _sink, _ledger = _receipt_stack()
    daemon.bind_service_receipt_lane(
        stack=stack,
        transport_factory=lambda: FakeReceiptTransport(
            open_error=RuntimeError("RECEIPT_CHANNEL_PIPE_DACL_READBACK_MISMATCH")))
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert answer["code"] == "RECEIPT_LANE_OPEN_UNKNOWN"
    assert daemon._receipt_lane_ready.is_set() is False
    assert daemon.service_receipt_lane_status()["listen_ready"] is False


def test_an_open_that_leaves_no_pending_connect_is_never_readiness():
    # "a pipe existed once" is not availability: the instance has to be holding an
    # outstanding connect, or the owner's single APPLY meets no listener
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(no_client=True, pending_after_open=False)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_NOT_LISTENING", answer
    assert daemon._receipt_lane_ready.is_set() is False
    assert transport.accepted == 0, "a round was attempted with no pending connect"
    assert transport.opened == 1 and transport.closed == 1
    assert daemon.service_receipt_lane_status()["listen_ready"] is False
    assert daemon.drain_service_receipt_lane()["code"] == "RECEIPT_LANE_NOT_LISTENING"
    assert ledger.close_calls == 0


def test_a_pending_proof_that_lapses_fences_instead_of_reopening_a_pipe():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(no_client=True, listen_lapse_after=2)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_NOT_LISTENING", answer
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert transport.opened == 1 and transport.closed == 1
    assert transport.accepted == 2, "the lane listened again on a lapsed instance"
    assert daemon.service_receipt_lane_status()["listening"] is False
    assert daemon.service_receipt_lane_status()["failures"][-1]["stage"] == "listen"
    assert ledger.close_calls == 0


def test_a_transport_without_gap_free_rearm_is_refused_before_any_pipe():
    # close-then-recreate IS the gap this rule forbids, so a transport that can
    # only do that never gets a pinned pipe object created at all
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    made = []

    def factory():
        made.append(_NoRearmTransport())
        return made[-1]

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CAPABILITY_UNKNOWN", answer
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert len(made) == 1, "a second transport was built after the refusal"
    # no pipe object was ever created, and nothing was cancelled or released
    assert (made[0].opened, made[0].closed, made[0].cancels) == (0, 0, 0)
    assert daemon.service_receipt_lane_status()["listen_ready"] is False
    again = daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert again == answer and len(made) == 1
    assert daemon.drain_service_receipt_lane()["code"] \
        == "RECEIPT_LANE_TRANSPORT_CAPABILITY_UNKNOWN"
    assert ledger.close_calls == 0


def test_the_scm_start_refuses_a_lane_that_cannot_hold_its_pipe_pending():
    # the production wiring fails closed on the same rule, naming the cause, so
    # the fence can never reach ADMIT over a lane with a window in it
    daemon = _lane_daemon()
    made = []
    with pytest.raises(WindowsScmError) as refused:
        _readiness_wiring(daemon, _NoRearmTransport, made)
    assert refused.value.code == "SCM_RECEIPT_LANE_LISTEN_UNKNOWN"
    assert "RECEIPT_LANE_TRANSPORT_CAPABILITY_UNKNOWN" in str(refused.value)
    assert refused.value.safe_retry is False
    assert len(made) == 1 and made[0].opened == 0
    status = daemon.service_receipt_lane_status()
    assert status["state"] == "UNKNOWN" and status["listen_ready"] is False
    assert [item["stage"] for item in status["failures"]] == ["capability"]


def test_an_unproven_shutdown_cancel_is_never_reported_as_a_clean_stop():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(
        no_client=True, cancel_error=RuntimeError("PIPE_CANCEL_UNKNOWN"))
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: True,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CANCEL_UNKNOWN", answer
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    # the cancellation itself is unsettled, so the handle is retained: closing it
    # here could release a pipe whose connect is still in flight
    assert transport.cancels == 1 and transport.closed == 0
    assert "close" not in transport.events, transport.events
    assert daemon.service_receipt_lane_status()["state"] == "UNKNOWN"
    assert daemon.service_receipt_lane_status()["retained_unsettled_instances"] == 1
    assert daemon.drain_service_receipt_lane()["code"] \
        == "RECEIPT_LANE_TRANSPORT_CANCEL_UNKNOWN"
    assert ledger.close_calls == 0, "an unproven pipe release is not drained as clean"


def test_a_broker_config_drifted_from_the_profile_pin_never_builds_a_lane():
    from comsol_mcp import _control_daemon as cd
    daemon = _lane_daemon()
    publication = _publication()
    document = _broker_config_document(publication)
    profile = _wiring_profile("0" * 64)
    with pytest.raises(WindowsScmError) as drift:
        cd._start_scm_receipt_lane(
            daemon, profile, config_loader=lambda _path: (document, "f" * 64),
            stack_builder=lambda **_k: _receipt_stack()[0],
            transport_factory=lambda: None)
    assert drift.value.code == "SCM_RECEIPT_LANE_CONFIG_CORE_UNBOUND"
    assert drift.value.safe_retry is False
    assert daemon.service_receipt_lane_status() is None


def test_an_install_that_published_no_receipt_namespace_has_no_lane():
    from comsol_mcp import _control_daemon as cd
    daemon = _lane_daemon()
    document = _broker_config_document(None)
    from comsol_mcp import _windows_t037_privileged_broker as pb
    profile = _wiring_profile(pb.config_core_sha256(document))
    assert cd._start_scm_receipt_lane(
        daemon, profile, config_loader=lambda _path: (document, "f" * 64),
        stack_builder=lambda **_k: _receipt_stack()[0],
        transport_factory=lambda: None) is None
    assert daemon.service_receipt_lane_status() is None


def test_a_profile_without_broker_config_pins_refuses_the_lane_closed():
    from comsol_mcp import _control_daemon as cd
    daemon = _lane_daemon()
    profile = _wiring_profile(None)
    with pytest.raises(WindowsScmError) as unpinned:
        cd._start_scm_receipt_lane(
            daemon, profile, config_loader=lambda _path: ({}, "f" * 64),
            stack_builder=lambda **_k: _receipt_stack()[0],
            transport_factory=lambda: None)
    assert unpinned.value.code == "SCM_RECEIPT_LANE_CONFIG_UNPINNED"
    assert daemon.service_receipt_lane_status() is None


class _WiringNative:
    """Minimal receive-side surface for the barrier-start wiring tests."""

    def __init__(self):
        # status() reports the native seam's retained unproven closes; the real
        # seam always carries the list.
        self.unknown_close_retained = []

    def command_line(self):
        return ARGV

    def own_identity(self):
        return {"pid": OWN_PID, "birth_100ns": OWN_BIRTH}

    def open_admission_channel(self, name):
        return None  # never open: the receiver waits until stop_watchers

    def wait(self, handle, milliseconds):
        return adm.WAIT_TIMEOUT

    def set_event(self, handle):
        return False

    def last_error(self):
        return 0


def test_a_barrier_start_without_a_pinned_owner_publication_is_refused():
    from comsol_mcp import _control_daemon as cd
    daemon = _lane_daemon()
    with pytest.raises(WindowsScmError) as refused:
        cd._start_scm_startup_admission(
            daemon, _wiring_profile("9" * 64), native=_WiringNative(),
            owner_publication=None)
    assert refused.value.code == "SCM_ADMISSION_OWNER_PIN_UNPINNED"
    assert refused.value.safe_retry is False
    assert daemon.startup_admission_status() is None


def test_a_barrier_start_binds_the_pinned_owner_into_the_consumer():
    from comsol_mcp import _control_daemon as cd
    daemon = _lane_daemon()
    admission = cd._start_scm_startup_admission(
        daemon, _wiring_profile("9" * 64), native=_WiringNative(),
        owner_publication=_publication())
    assert admission is not None
    _TEST_RECEIVERS.append(admission)
    assert admission.owner_pin == {
        "owner_pid": 4000,
        "owner_birth_filetime_hex": "01dc104a3fe70000",
        "image_path": OWNER_IMAGE,
        "image_sha256": "b" * 64,
        "image_security_sha256": "c" * 64}
    assert daemon.startup_admission_status() is not None
    admission.stop_watchers()


@pytest.mark.parametrize("request_path", [None, r"C:\COMSOL\request.json"])
def test_primary_startup_builds_real_barrier_with_owner_keys(monkeypatch, request_path):
    from comsol_mcp import _control_daemon as cd
    from comsol_mcp import _windows_bootstrap_service_quiescence as owner
    from comsol_mcp import _windows_t037_privileged_broker as broker

    monkeypatch.setattr(adm.WindowsServiceStartupAdmission, "start", lambda self: None)
    profile = _wiring_profile("9" * 64)
    profile.host_resource_profile.windows_isolation.service_name = "ComsolMCP_W30_SVC64"
    native = _WiringNative()
    native.command_line = lambda: (ARGV + (" " + adm.FORBIDDEN_AUTOSTART_FLAG + " " + request_path
                                          if request_path else ""))
    admission = cd._start_scm_startup_admission(
        _lane_daemon(), profile, native=native, owner_publication=_publication(),
        bootstrap_request=request_path)
    digest = "d" * 64 if request_path else None
    admission._owner_approved_bootstrap_sha256 = digest
    record = {"protocol": adm.ADMISSION_PROTOCOL, "service_name": "ComsolMCP_W30_SVC64",
              "service_sid": SERVICE_SID, "plan_sha256": PLAN,
              "barrier_flag": adm.BARRIER_FLAG,
              "barrier_source_relpath": adm.CONSUMER_SOURCE_RELPATH,
              "barrier_source_sha256": adm.consumer_source_sha256()[1]}
    barrier = admission._build_barrier(record)
    assert type(barrier) is broker.BrokerBirthAdmissionBarrier
    assert set(barrier.integration) == set(owner.ADMISSION_INTEGRATION_KEYS)
    assert barrier.integration == {**record, "service_role": "primary",
                                   "primary_service_name": "ComsolMCP_W30_SVC64",
                                   "bootstrap_request_path": request_path,
                                   "bootstrap_request_sha256": digest}
    from comsol_mcp._windows_host_bootstrap import BootstrapError
    with pytest.raises(BootstrapError):
        admission._build_barrier({**record, "plan_sha256": "invalid"})


def test_a_no_client_round_keeps_the_same_pending_pipe_instance():
    # An exact False is a normal listen round.  The lane must NOT release this
    # pinned instance and create another one: the owner connects exactly once, and
    # its APPLY can land in the window a close/recreate cycle opens.
    daemon = _lane_daemon()
    stack, sink, ledger = _receipt_stack()
    made = []

    def factory():
        # two definitively-cancelled no-client rounds, then one real connect, all
        # on the ONE instance this factory produced
        transport = FakeReceiptTransport(idle_rounds=2, connect=_connected())
        made.append(transport)
        return transport

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    assert len(made) == 1, [t.opened for t in made]
    assert made[0].opened == 1 and made[0].accepted == 3
    assert made[0].rearms == 1, "a served session must re-arm the held instance"
    assert made[0].proof_values and all(made[0].proof_values), made[0].proof_values
    assert len(sink.sessions) == 1 and ledger.close_calls == 0
    status = daemon.service_receipt_lane_status()
    # every round was entered on a proved pending instance: two idle rounds plus
    # the round that took the connect, all on one instance
    assert status["rounds_proved"] == 3, status
    # the session made that instance busy, and nothing proved the re-arm landed
    # before its ACK, so cross-session availability is NOT claimed here
    assert status["cross_session_readiness"] == "UNPROVEN", status
    assert status["unproven_cross_session_windows"] == 1, status
    assert (made[0].events.index("rearm") > made[0].events.index("accept")
            ), made[0].events
    # exactly one settle witness per served session, none for an idle round
    assert made[0].witness_values == [True], made[0].witness_values
    assert made[0].end_session_calls == 1, made[0].end_session_calls
    assert daemon.service_receipt_lane_status()["state"] == "RUNNING"
    assert daemon.service_receipt_lane_status()["failures"] == []
    # the round budget ended the lane, and the only release it performed is the
    # shutdown pair: cancel the pending connect, then close once
    assert made[0].events[-2:] == ["cancel", "close"], made[0].events
    assert made[0].cancels == 1 and made[0].closed == 1
    # the cancel answered STOPPED, so the release was allowed and nothing was
    # retained
    assert (daemon.service_receipt_lane_status()["retained_unsettled_instances"]
            == 0), daemon.service_receipt_lane_status()
    assert made[0].events.count("open") == 1, made[0].events
    assert daemon.service_receipt_lane_status()["listening"] is False
    assert daemon.drain_service_receipt_lane()["drained"] is True


def test_a_held_lane_is_cancelled_and_closed_once_when_the_drain_freezes_it():
    # the drain must be able to end a lane that is sitting in its accept wait,
    # without the lane ever dropping the pipe instance before that moment
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(no_client=True, honor_wait=True)
    daemon.bind_service_receipt_lane(stack=stack, transport_factory=lambda: transport)
    worker = threading.Thread(target=lambda: daemon.run_service_receipt_lane(
        stop_check=lambda: False, accept_wait_ms=20))
    worker.start()
    deadline = __import__("time").monotonic() + 5.0
    while transport.accepted < 1 and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.005)
    assert transport.accepted >= 1, "the lane never entered its accept wait"
    assert transport.opened == 1 and transport.closed == 0
    assert daemon.service_receipt_lane_status()["listening"] is True
    answer = daemon.drain_service_receipt_lane(limit_s=5.0)
    assert answer["drained"] is True, answer
    worker.join(5.0)
    assert not worker.is_alive()
    assert transport.events[-2:] == ["cancel", "close"], transport.events
    assert transport.cancels == 1 and transport.closed == 1
    assert ledger.close_calls == 1


def test_a_no_client_lane_idles_at_a_pinned_cadence_instead_of_spinning():
    # The accept wait inside the HELD instance is the idle wait: the lane must not
    # recreate a pinned instance per round, and must not spin with a zero wait.
    import time
    daemon = _lane_daemon()
    stack, _sink, _ledger = _receipt_stack()
    made = []

    def factory():
        made.append(FakeReceiptTransport(no_client=True, honor_wait=True))
        return made[-1]

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    started = time.monotonic()
    stop_at = started + 0.50
    worker = threading.Thread(target=lambda: daemon.run_service_receipt_lane(
        stop_check=lambda: time.monotonic() >= stop_at, accept_wait_ms=10))
    worker.start()
    worker.join(20.0)
    assert not worker.is_alive(), "the lane ignored its stop check"
    elapsed = max(0.05, time.monotonic() - started)
    transport = made[0]
    # exactly one pinned pipe instance for the whole idle window
    assert len(made) == 1, [t.opened for t in made]
    assert transport.opened == 1
    # rounds kept happening, bounded by the accept wait it was given
    assert transport.accepted >= 3, transport.accepted
    assert transport.accepted <= int(elapsed / 0.010) + 3, (transport.accepted, elapsed)
    assert set(transport.wait_values) == {10}, set(transport.wait_values)
    assert transport.events.count("accept") == transport.accepted
    # an idle round asks for no session bookkeeping at all: no settle witness, no
    # re-arm, and therefore no extra native call per round
    assert transport.witness_values == [] and transport.end_session_calls == 0
    assert transport.rearms == 0
    assert daemon.service_receipt_lane_status()["state"] == "RUNNING"
    assert daemon.service_receipt_lane_status()["failures"] == []
    drained = {}
    waiter = threading.Thread(
        target=lambda: drained.update(daemon.drain_service_receipt_lane(limit_s=5.0)))
    waiter.start()
    waiter.join(5.0)
    assert drained.get("drained") is True, drained
    assert _ledger.close_calls == 1
    assert transport.closed == 1 and transport.cancels == 1


def test_an_ambiguous_accept_ends_the_lane_with_no_second_attempt():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    made = []

    def factory():
        transport = FakeReceiptTransport()  # accept() answers UNKNOWN
        made.append(transport)
        return transport

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_ACCEPT_UNKNOWN", answer
    assert answer["cause_code"] == "RECEIPT_CHANNEL_PIPE_ACCEPT_UNKNOWN"
    assert answer["host_change_state"] == "RECOVERY_REQUIRED" and answer["replayed"] is False
    assert len(made) == 1, "the lane re-listened behind an ambiguous accept"
    assert made[0].accepted == 1 and made[0].closed == 1
    assert daemon.service_receipt_lane_status()["state"] == "UNKNOWN"
    again = daemon.run_service_receipt_lane(stop_check=lambda: False)
    assert again == answer and len(made) == 1
    assert daemon.drain_service_receipt_lane()["code"] == "RECEIPT_LANE_ACCEPT_UNKNOWN"
    assert ledger.close_calls == 0


def test_an_accept_answer_outside_true_and_false_fences_the_lane_immediately():
    daemon = _lane_daemon()
    stack, sink, ledger = _receipt_stack()
    made = []

    class GarbageAnswer:
        def __init__(self):
            made.append(self)
            self.accepted = 0
            self.closed = 0
            self.cancels = 0

        def open(self):
            return None

        def listen_proved(self):
            return True

        def end_session(self):
            return "SETTLED"

        def result_read_proven(self):
            return True

        def cancel_pending(self):
            self.cancels += 1
            # settled: this transport's fault is its accept answer, not its
            # shutdown answer, so the release is allowed and stays the subject
            return "STOPPED"

        def accept(self, wait_ms):
            self.accepted += 1
            return None  # neither True nor an exact False

        def close(self):
            self.closed += 1

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=GarbageAnswer)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_ACCEPT_UNKNOWN", answer
    assert answer["cause_code"] == "RECEIPT_LANE_ACCEPT_ANSWER_INVALID"
    assert len(made) == 1 and made[0].accepted == 1
    assert made[0].closed == 1, "the suspect instance must still be closed once"
    assert sink.sessions == [] and ledger.close_calls == 0
    assert daemon.service_receipt_lane_status()["failures"][-1]["stage"] == "accept"


def test_the_persistent_accept_token_dialect_is_understood():
    # the receipt transport's persistent-accept surface answers named tokens; the
    # lane must read STOPPED as "cancelled, same instance still pending" and
    # CONNECTED as one client, with no instance churn in between
    daemon = _lane_daemon()
    stack, sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["STOPPED", "STOPPED", "CONNECTED"])
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    assert transport.opened == 1 and transport.accepted == 3
    assert transport.rearms == 1 and transport.closed == 1
    assert transport.events.count("open") == 1
    assert all(transport.proof_values), transport.proof_values
    assert len(sink.sessions) == 1 and ledger.close_calls == 0


def test_an_explicit_unknown_accept_answer_fences_without_a_second_round():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["UNKNOWN"])
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_ACCEPT_UNKNOWN", answer
    assert answer["cause_code"] == "RECEIPT_LANE_ACCEPT_UNKNOWN"
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert transport.accepted == 1 and transport.closed == 1
    assert daemon.service_receipt_lane_status()["listening"] is False
    assert ledger.close_calls == 0


def test_a_session_that_fails_inside_the_sink_fences_the_lane():
    daemon = _lane_daemon()
    sink = FakeSink(error=FakeChannelError("RECEIPT_CHANNEL_PIPE_READ_UNKNOWN"))
    stack, sink, ledger = _receipt_stack(sink=sink)
    made = []

    def factory():
        transport = FakeReceiptTransport(connect=_connected())
        made.append(transport)
        return transport

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_SESSION_UNKNOWN", answer
    assert answer["cause_code"] == "RECEIPT_CHANNEL_PIPE_READ_UNKNOWN"
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert len(made) == 1 and made[0].closed == 1
    assert len(sink.sessions) == 1  # the session started; its answer was ambiguous
    assert daemon.service_receipt_lane_status()["sessions_served"] == 0
    assert ledger.close_calls == 0


def test_a_transport_close_that_cannot_be_proved_ends_the_lane_once():
    # "continue listening only after ... a successful close": an unproven close
    # fences, and the loop never calls close() on that instance a second time.
    daemon = _lane_daemon()
    stack, sink, ledger = _receipt_stack()
    made = []

    def factory():
        transport = FakeReceiptTransport(connect=_connected(),
                                         close_error=RuntimeError("PIPE_CLOSE_UNKNOWN"))
        made.append(transport)
        return transport

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CLOSE_UNKNOWN", answer
    assert len(made) == 1 and made[0].closed == 1
    assert answer["cause_code"] == "RuntimeError"
    assert daemon.service_receipt_lane_status()["state"] == "UNKNOWN"
    assert daemon.drain_service_receipt_lane()["code"] == "RECEIPT_LANE_TRANSPORT_CLOSE_UNKNOWN"
    assert ledger.close_calls == 0, "a fenced lane is not drained as if closed"


def test_a_transport_without_the_read_witness_is_refused_before_any_pipe():
    # without result_read_proven() the only way to end a session is a blind
    # DisconnectNamedPipe, which can discard an unread receipt; such a transport is
    # refused before a pipe object exists
    class _NoWitness(FakeReceiptTransport):
        result_read_proven = None

    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    made = []

    def factory():
        made.append(_NoWitness())
        return made[-1]

    daemon.bind_service_receipt_lane(stack=stack, transport_factory=factory)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CAPABILITY_UNKNOWN", answer
    assert len(made) == 1 and (made[0].opened, made[0].closed) == (0, 0)
    with pytest.raises(WindowsScmError) as refused:
        daemon._require_gap_free_listen(made[0])
    assert "result_read_proven" in str(refused.value), str(refused.value)
    assert ledger.close_calls == 0


def test_an_unproven_read_never_disconnects_the_owner():
    # The receipt is committed on this side, but the one settle witness did not prove
    # the owner read the RESULT, so DisconnectNamedPipe could discard it.  The lane
    # stops without ever asking for a re-arm: no disconnect, no retry.
    daemon = _lane_daemon()
    stack, sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["CONNECTED"], result_read=False)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_SESSION_RESULT_UNPROVEN", answer
    assert answer["stage"] == "drain" and answer["safe_retry"] is False
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert len(sink.sessions) == 1, "the session ran and committed"
    assert transport.witness_values == [False], transport.witness_values
    assert transport.witness_pending == [False], (
        "the witness is answered while the session still owns the instance")
    assert transport.end_session_calls == 0, "no re-arm is even requested"
    assert transport.rearms == 0 and "rearm" not in transport.events
    status = daemon.service_receipt_lane_status()
    assert status["result_delivery_unproven"] == 1, status
    assert status["failures"][-1]["stage"] == "drain", status
    assert daemon.drain_service_receipt_lane()["code"] == (
        "RECEIPT_LANE_SESSION_RESULT_UNPROVEN")
    assert ledger.close_calls == 0, "an undelivered receipt is not drained as clean"


def test_a_settle_witness_that_raises_fences_at_the_same_stage():
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["CONNECTED"], result_read="raise")
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_SESSION_RESULT_UNPROVEN", answer
    assert answer["cause_code"] == "RECEIPT_CHANNEL_SESSION_UNSETTLED", answer
    assert answer["stage"] == "drain"
    assert transport.witness_values == ["raised"], transport.witness_values
    assert transport.end_session_calls == 0 and transport.rearms == 0
    assert daemon.service_receipt_lane_status()["result_delivery_unproven"] == 1
    assert ledger.close_calls == 0


def test_any_witness_answer_that_is_not_true_is_not_evidence():
    # only an exact True proves delivery; None, 0 or a truthy string all prove
    # nothing, and none of them may buy a DisconnectNamedPipe
    for value in (None, 0, "true", 1, []):
        daemon = _bare_daemon()
        stack, _sink, ledger = _receipt_stack()
        transport = FakeReceiptTransport(answers=["CONNECTED"], result_read=value)
        daemon.bind_service_receipt_lane(stack=stack,
                                         transport_factory=lambda: transport)
        answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                                 accept_wait_ms=10)
        assert answer["code"] == "RECEIPT_LANE_SESSION_RESULT_UNPROVEN", (value, answer)
        assert answer["stage"] == "drain", (value, answer)
        assert transport.end_session_calls == 0 and transport.rearms == 0
        assert daemon.service_receipt_lane_status()["result_delivery_unproven"] == 1
        assert ledger.close_calls == 0, value


def test_the_witness_is_asked_once_and_end_session_never_settles_again():
    # exactly one native settle per session: the lane asks result_read_proven() once,
    # then end_session() only consumes that recorded proof
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["STOPPED", "CONNECTED"],
                                     pre_ack_rearm=True)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    assert transport.witness_values == [True], transport.witness_values
    assert transport.end_session_calls == 1 and transport.rearms == 1
    assert transport.events.count("witness") == 1
    assert (transport.events.index("accept")
            < transport.events.index("witness")
            < transport.events.index("rearm")), transport.events
    assert transport.opened == 1
    assert ledger.close_calls == 0


def test_a_pre_ack_rearm_proof_is_what_earns_cross_session_readiness():
    # A held instance is busy through the whole live session, so the only thing
    # that can cover the owner's NEXT one-shot CreateFileW is a transport that
    # proves it already re-armed (or keeps a pre-armed spare) before the ACK.
    daemon = _lane_daemon()
    stack, _sink, _ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["STOPPED", "CONNECTED"],
                                     pre_ack_rearm=True)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    status = daemon.service_receipt_lane_status()
    assert status["cross_session_readiness"] == "PRE_ACK_REARM_PROVEN", status
    assert status["unproven_cross_session_windows"] == 0, status
    assert status["failures"] == []


def test_an_unprovable_rearm_order_is_recorded_and_never_trusted():
    daemon = _lane_daemon()
    stack, _sink, _ledger = _receipt_stack()
    transport = FakeReceiptTransport(answers=["CONNECTED"],
                                     pre_ack_rearm="raise")
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: False,
                                             max_sessions=1, accept_wait_ms=10)
    assert answer["sessions_served"] == 1, answer
    status = daemon.service_receipt_lane_status()
    assert status["cross_session_readiness"] == "UNPROVEN", status
    assert status["unproven_cross_session_windows"] == 1, status
    last = status["failures"][-1]
    assert last["stage"] == "rearm", last
    assert last["code"] == "RECEIPT_LANE_REARM_ORDER_UNKNOWN", last
    assert last["cause_code"] == "RECEIPT_CHANNEL_REARM_ORDER_UNKNOWN", last
    # this session completed, so the lane keeps serving; the missing ordering
    # proof is recorded, never asserted away
    assert daemon.service_receipt_lane_status()["state"] == "RUNNING"
    assert daemon.drain_service_receipt_lane()["drained"] is True


def test_a_cancel_that_answers_connected_retains_the_instance():
    # A client is attached when this lane exits, so the connect is not settled.
    # The lane keeps the pinned instance rather than closing a live pipe: the
    # handle is retained, never closed, and the lane is reported UNKNOWN.
    daemon = _lane_daemon()
    stack, _sink, ledger = _receipt_stack()
    transport = FakeReceiptTransport(no_client=True, cancel="CONNECTED")
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    answer = daemon.run_service_receipt_lane(stop_check=lambda: True,
                                             accept_wait_ms=10)
    assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CANCEL_UNKNOWN", answer
    assert answer["cause_code"] == "RECEIPT_LANE_CANCEL_ANSWER_CONNECTED", answer
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert transport.cancels == 1 and transport.closed == 0
    assert "close" not in transport.events, transport.events
    status = daemon.service_receipt_lane_status()
    assert status["retained_unsettled_instances"] == 1, status
    assert status["state"] == "UNKNOWN"
    assert daemon.drain_service_receipt_lane()["code"] == (
        "RECEIPT_LANE_TRANSPORT_CANCEL_UNKNOWN")
    assert ledger.close_calls == 0
    again = daemon.run_service_receipt_lane(stop_check=lambda: True)
    assert again == answer and transport.cancels == 1, "nothing is attempted twice"


def test_any_other_cancel_answer_is_never_a_settled_release():
    # UNKNOWN is the transport saying it cannot prove the cancellation; every
    # other value, including no answer at all, proves nothing either.  None of
    # them buys a CloseHandle, and the instance stays retained and counted.
    for value in ("UNKNOWN", None, "", "settled", 0):
        daemon = _bare_daemon()
        stack, _sink, ledger = _receipt_stack()
        transport = FakeReceiptTransport(no_client=True, cancel=value)
        daemon.bind_service_receipt_lane(stack=stack,
                                         transport_factory=lambda: transport)
        answer = daemon.run_service_receipt_lane(stop_check=lambda: True,
                                                 accept_wait_ms=10)
        assert answer["code"] == "RECEIPT_LANE_TRANSPORT_CANCEL_UNKNOWN", (value, answer)
        assert answer["cause_code"] == (
            "RECEIPT_LANE_CANCEL_ANSWER_UNKNOWN" if value == "UNKNOWN"
            else "RECEIPT_LANE_CANCEL_ANSWER_INVALID"), (value, answer)
        assert answer["host_change_state"] == "RECOVERY_REQUIRED", (value, answer)
        assert (transport.cancels, transport.closed) == (1, 0), (value, transport.events)
        assert "close" not in transport.events, (value, transport.events)
        assert (daemon.service_receipt_lane_status()["retained_unsettled_instances"]
                == 1), (value, daemon.service_receipt_lane_status())
        assert ledger.close_calls == 0, value


def test_a_lane_fence_while_the_drain_waits_is_never_reported_as_drained():
    # The drain must not answer DRAINED from a stale pre-wait check: the lane can
    # fence UNKNOWN while the drain waits on the live session, and that answer wins.
    import time
    entered, release = threading.Event(), threading.Event()
    sink = FakeSink(block=(entered, release),
                    error=FakeChannelError("RECEIPT_CHANNEL_PIPE_READ_UNKNOWN"))
    stack, _sink, ledger = _receipt_stack(sink=sink)
    daemon = _lane_daemon()
    transport = FakeReceiptTransport(connect=_connected())
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    lane = threading.Thread(
        target=lambda: daemon.run_service_receipt_lane(stop_check=lambda: False,
                                                       accept_wait_ms=10))
    lane.start()
    assert entered.wait(5.0), "no session ever became live"
    drained = {}
    first = threading.Thread(target=lambda: drained.update(
        daemon.drain_service_receipt_lane(limit_s=10.0)))
    first.start()
    # deterministic hand-off: the drain has frozen the lane and is waiting on the
    # live session; only now does that session end ambiguously
    deadline = time.monotonic() + 5.0
    while (daemon.service_receipt_lane_status() or {}).get("state") != "FROZEN":
        assert time.monotonic() < deadline, daemon.service_receipt_lane_status()
        time.sleep(0.005)
    release.set()
    first.join(10.0)
    lane.join(10.0)
    assert not first.is_alive() and not lane.is_alive()
    assert drained.get("code") == "RECEIPT_LANE_SESSION_UNKNOWN", drained
    assert drained.get("drained") is False, drained
    status = daemon.service_receipt_lane_status()
    assert status["state"] == "UNKNOWN", status
    assert status["answer"]["code"] == "RECEIPT_LANE_SESSION_UNKNOWN", status
    assert status["answer"]["host_change_state"] == "RECOVERY_REQUIRED", status
    assert status["ledger_close_reservation"] == "UNRESERVED", status
    assert ledger.close_calls == 0, "the ledger is retained behind an UNKNOWN lane"


def test_two_concurrent_drains_reserve_one_ledger_close():
    # One durable ledger close per process: the caller that reserves it performs it,
    # and a competing caller waits for that answer instead of closing twice.
    import time
    entered, release = threading.Event(), threading.Event()
    stack, _sink, ledger = _receipt_stack(close_block=(entered, release))
    daemon = _lane_daemon()
    transport = FakeReceiptTransport(no_client=True)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    lane = threading.Thread(
        target=lambda: daemon.run_service_receipt_lane(stop_check=lambda: False,
                                                       accept_wait_ms=10))
    lane.start()
    first = {}
    t1 = threading.Thread(target=lambda: first.update(
        daemon.drain_service_receipt_lane(limit_s=15.0)))
    t1.start()
    assert entered.wait(5.0), "the reserved ledger close never started"
    second = {}
    t2 = threading.Thread(target=lambda: second.update(
        daemon.drain_service_receipt_lane(limit_s=15.0)))
    t2.start()
    time.sleep(0.2)
    assert ledger.close_calls == 1, "a second caller closed the ledger"
    assert (daemon.service_receipt_lane_status()["ledger_close_reservation"]
            == "IN_PROGRESS"), daemon.service_receipt_lane_status()
    release.set()
    for worker in (t1, t2, lane):
        worker.join(10.0)
        assert not worker.is_alive()
    assert first.get("drained") is True, first
    assert second == first, second
    assert ledger.close_calls == 1, "the ledger was closed twice"
    assert (daemon.service_receipt_lane_status()["ledger_close_reservation"]
            == "DONE"), daemon.service_receipt_lane_status()
    assert transport.closed == 1 and transport.cancels == 1


def test_two_drain_callers_behind_one_live_session_reserve_one_close():
    # both callers enter the drain while the session is still live, so both sit in the
    # in-flight wait; when that clears, exactly one of them may reserve the close
    import time
    entered, release_session = threading.Event(), threading.Event()
    close_entered, close_release = threading.Event(), threading.Event()
    sink = FakeSink(block=(entered, release_session))
    stack, _sink, ledger = _receipt_stack(sink=sink,
                                          close_block=(close_entered, close_release))
    daemon = _lane_daemon()
    transport = FakeReceiptTransport(connect=_connected())
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    lane = threading.Thread(
        target=lambda: daemon.run_service_receipt_lane(stop_check=lambda: False,
                                                       accept_wait_ms=10))
    lane.start()
    assert entered.wait(5.0), "no session ever became live"
    first, second = {}, {}
    t1 = threading.Thread(target=lambda: first.update(
        daemon.drain_service_receipt_lane(limit_s=20.0)))
    t2 = threading.Thread(target=lambda: second.update(
        daemon.drain_service_receipt_lane(limit_s=20.0)))
    t1.start()
    t2.start()
    deadline = time.monotonic() + 5.0
    while (daemon.service_receipt_lane_status() or {}).get("state") != "FROZEN":
        assert time.monotonic() < deadline, daemon.service_receipt_lane_status()
        time.sleep(0.005)
    assert daemon._receipt_lane_inflight == 1
    assert t1.is_alive() and t2.is_alive(), (
        "a caller closed the ledger while a session was still live")
    release_session.set()
    assert close_entered.wait(5.0), "no caller reserved the ledger close"
    time.sleep(0.2)
    assert ledger.close_calls == 1, "both callers reserved the same ledger close"
    assert (daemon.service_receipt_lane_status()["ledger_close_reservation"]
            == "IN_PROGRESS"), daemon.service_receipt_lane_status()
    close_release.set()
    for worker in (t1, t2, lane):
        worker.join(10.0)
        assert not worker.is_alive()
    assert first.get("drained") is True, first
    assert second == first, second
    assert ledger.close_calls == 1, "the ledger was closed twice"


def test_a_drain_that_gives_up_behind_another_close_stays_unknown():
    # an unresolved outcome is latched, not just reported: the close that later
    # succeeds may record its own fact, but it never rewrites this drain into DRAINED,
    # and no caller is offered a replay of the drain
    close_entered, close_release = threading.Event(), threading.Event()
    stack, _sink, ledger = _receipt_stack(close_block=(close_entered, close_release))
    daemon = _lane_daemon()
    transport = FakeReceiptTransport(no_client=True)
    daemon.bind_service_receipt_lane(stack=stack,
                                     transport_factory=lambda: transport)
    lane = threading.Thread(
        target=lambda: daemon.run_service_receipt_lane(stop_check=lambda: False,
                                                       accept_wait_ms=10))
    lane.start()
    first = {}
    t1 = threading.Thread(target=lambda: first.update(
        daemon.drain_service_receipt_lane(limit_s=20.0)))
    t1.start()
    assert close_entered.wait(5.0), "the reserved ledger close never started"
    second = {}
    t2 = threading.Thread(target=lambda: second.update(
        daemon.drain_service_receipt_lane(limit_s=0.2)))
    t2.start()
    t2.join(10.0)
    assert not t2.is_alive()
    assert second.get("code") == "RECEIPT_LANE_DRAIN_WAIT_UNKNOWN", second
    assert second.get("drained") is False and second.get("safe_retry") is False
    assert second.get("host_change_state") == "RECOVERY_REQUIRED", second
    assert daemon.service_receipt_lane_status()["state"] == "UNKNOWN"
    close_release.set()
    t1.join(10.0)
    lane.join(10.0)
    assert not t1.is_alive() and not lane.is_alive()
    assert first == second, first
    status = daemon.service_receipt_lane_status()
    assert status["state"] == "UNKNOWN", status
    assert status["answer"]["code"] == "RECEIPT_LANE_DRAIN_WAIT_UNKNOWN", status
    assert status["ledger_close_reservation"] == "DONE", status
    assert ledger.close_calls == 1, ledger.close_calls
    assert ([item["code"] for item in status["failures"]][-1]
            == "RECEIPT_LANE_DRAIN_LATCHED_UNKNOWN"), status["failures"]
    assert daemon.drain_service_receipt_lane()["code"] == (
        "RECEIPT_LANE_DRAIN_WAIT_UNKNOWN")
    assert daemon.run_service_receipt_lane(stop_check=lambda: False)["code"] == (
        "RECEIPT_LANE_DRAIN_WAIT_UNKNOWN")
