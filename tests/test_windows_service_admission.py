"""Offline tests for the W30 startup fence's RECEIVE side.

The kernel surface is a stand-in behind exactly the method names the pinned ctypes
table provides, and the barrier object carries the shape BrokerBirthAdmissionBarrier
really exposes (adopt_handed_handles / verify_handed_rights / report_barrier_arrived
/ inflight / freeze_and_drain).  These tests are software checks: nothing here is,
or may be reported as, native Windows, SCM or COMSOL evidence.
"""

from __future__ import annotations

import hashlib
import ctypes
import json
import struct
import threading
import time

import pytest

from comsol_mcp import _windows_bootstrap_service_quiescence as owner
from comsol_mcp import _windows_service_admission as adm

SERVICE = "ComsolMCP_ControlDaemon"
SERVICE_SID = "S-1-5-80-3-4-5"
PLAN = "a" * 64
OWNER_PID = 4242
OWNER_BIRTH = adm.FILETIME_EPOCH_100NS + 9_000_000_000
OWNER_IMAGE = r"C:\COMSOL\python312\tools\python.exe"
OWN_PID = 4300
OWN_BIRTH = adm.FILETIME_EPOCH_100NS + 9_100_000_000
BARRIER_ARGV = ('"C:\\COMSOL\\python312\\tools\\python.exe" -B -I -m '
                "comsol_mcp._control_daemon --windows-scm-service-name "
                + SERVICE + " --windows-scm-admission-barrier")
HANDLES = {"admit": 901, "report": 902, "close": 903, "drained": 904}
ROLE_BY_HANDLE = {value: role for role, value in HANDLES.items()}
_TEST_RECEIVERS = []


@pytest.fixture(autouse=True)
def _stop_test_receivers():
    """Release fake watcher threads even when an assertion fails."""
    yield
    receivers, _TEST_RECEIVERS[:] = _TEST_RECEIVERS[:], []
    for instance in receivers:
        instance.stop_watchers()
    for instance in receivers:
        for thread in instance._threads:
            thread.join(timeout=6.0)
            assert not thread.is_alive(), "a test admission watcher did not stop"


def valid_frame(**changes):
    frame = {"protocol": adm.ADMISSION_PROTOCOL, "barrier_flag": adm.BARRIER_FLAG,
             "barrier_source_relpath": adm.CONSUMER_SOURCE_RELPATH,
             "barrier_source_sha256": adm.consumer_source_sha256()[1],
             "plan_sha256": PLAN, "service_name": SERVICE, "service_sid": SERVICE_SID,
             "owner_pid": OWNER_PID, "owner_birth_100ns": OWNER_BIRTH,
             "owner_image_path": OWNER_IMAGE, "own_pid": OWN_PID,
             "own_birth_100ns": OWN_BIRTH,
             "bindings": adm.owner_gate_names(PLAN, SERVICE), "handles": dict(HANDLES)}
    for key, value in changes.items():
        if value is None:
            frame.pop(key)
        else:
            frame[key] = value
    return frame


class FakeNative:
    """Stand-in for WindowsAdmissionNative: same methods, recorded answers."""

    def __init__(self, *, argv=BARRIER_ARGV, frame="valid", peer_pid=OWNER_PID,
                 owner_birth=OWNER_BIRTH, owner_image=OWNER_IMAGE, open_error=None,
                 answers=None, close_ok=True, close_gate_event=None,
                 file_security="c" * 64, channel_close_error=None,
                 image_size=None, image_hard_links=None, image_info_drift=False,
                 image_stop_early=False, image_extra_byte=False,
                 image_close_error=None):
        self.argv = argv
        self.frame = frame
        self.peer_pid = peer_pid
        self.owner_birth = owner_birth
        self.owner_image = owner_image
        self.open_error = open_error
        self.answers = dict(answers or {})
        # When supplied, a CLOSE wait blocks until the test opens the event, so a
        # close can be raced against in-flight work with no timing guesswork.
        self.close_gate_event = close_gate_event
        # The answer for the pinned image's descriptor measurement, and an
        # optional refusal of the consumer's own client-handle release.
        self.file_security = file_security
        self.channel_close_error = channel_close_error
        self.unknown_close_retained = []
        self.channels = []
        self.acks = []
        self.frames_read = 0
        self.waits = []
        self.sets = []
        self.proof_reads = 0
        self.peer_reads = 0
        self.closed_channels = 0
        # pinned-image read seam knobs
        self.image_size = image_size
        self.image_hard_links = image_hard_links
        self.image_info_drift = image_info_drift
        self.image_stop_early = image_stop_early
        self.image_extra_byte = image_extra_byte
        self.image_close_error = image_close_error
        self.image_opens = 0
        self.image_closes = 0


    def command_line(self):
        return self.argv

    def own_identity(self):
        return {"pid": OWN_PID, "birth_100ns": OWN_BIRTH}

    def open_admission_channel(self, name):
        """Mirrors the real contract: None means "not open yet", anything else fails."""
        self.channels.append(name)
        if self.open_error is not None:
            if self.open_error in (adm.ERROR_FILE_NOT_FOUND, adm.ERROR_PIPE_BUSY):
                return None
            raise adm.ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_UNOPENABLE",
                "CreateFileW on the admission channel failed: %d" % self.open_error)
        return "client-handle"

    def channel_server_pid(self, handle):
        self.peer_reads += 1
        return self.peer_pid

    def read_channel_frame(self, handle):
        self.frames_read += 1
        if self.frame == "valid":
            return json.dumps(valid_frame()).encode("utf-8")
        if self.frame == "broken":
            raise adm.ServiceAdmissionUnknown(
                "ADMISSION_CHANNEL_READ_FAILED", "ReadFile on the channel failed: 109")
        if isinstance(self.frame, bytes):
            return self.frame
        return json.dumps(self.frame).encode("utf-8")

    def write_channel_ack(self, handle, payload):
        self.acks.append(payload)

    def close_admission_channel(self, handle):
        self.closed_channels += 1
        if self.channel_close_error is not None:
            raise self.channel_close_error

    def file_security_sha256(self, path):
        return self.file_security

    # ------------------------------------------------- pinned image read seam
    #
    # Mirrors WindowsAdmissionNative's pinned-handle surface over a local file, so
    # the admission object's measurement POLICY (bounded size, one object, exact
    # byte count, no aliasing, handle closed once) is exercised; the ctypes calls
    # themselves stay Windows-only and are reported as unrun.

    def open_pinned_image(self, path):
        self.image_opens += 1
        return {"file": open(path, "rb"), "read": 0, "infos": 0}

    def pinned_image_info(self, handle):
        import os
        status = os.fstat(handle["file"].fileno())
        handle["infos"] += 1
        drifted = handle["infos"] > 1 and self.image_info_drift
        info = {"size_bytes": (status.st_size if self.image_size is None
                               else self.image_size),
                "hard_links": (status.st_nlink if self.image_hard_links is None
                               else self.image_hard_links),
                "volume_serial": status.st_dev,
                "file_id": (status.st_ino, 0),
                "last_write_100ns": status.st_mtime_ns // 100
                + (1 if drifted else 0)}
        return info

    def read_pinned_image(self, handle, count):
        if self.image_extra_byte and handle["read"] >= 4:
            return b"z"
        chunk = handle["file"].read(count)
        if self.image_stop_early and handle["read"] + len(chunk) > 4:
            chunk = chunk[:max(0, 4 - handle["read"])]
        handle["read"] += len(chunk)
        return chunk

    def pinned_image_security_sha256(self, handle):
        return self.file_security

    def close_pinned_image(self, handle):
        self.image_closes += 1
        handle["file"].close()
        if self.image_close_error is not None:
            raise self.image_close_error


    def process_proof(self, pid):
        self.proof_reads += 1
        return {"pid": pid, "birth_100ns": self.owner_birth, "image_path": self.owner_image}

    def wait(self, handle, milliseconds):
        role = ROLE_BY_HANDLE.get(handle, "?")
        self.waits.append((role, int(milliseconds)))
        if role == "close" and self.close_gate_event is not None:
            return adm.WAIT_OBJECT_0 if self.close_gate_event.wait(max(0, milliseconds) / 1000.0) \
                else adm.WAIT_TIMEOUT
        queue = self.answers.get(role)
        if isinstance(queue, list):
            answer = queue.pop(0) if queue else self.answers.get("default", adm.WAIT_TIMEOUT)
        elif queue is not None:
            answer = queue
        else:
            answer = self.answers.get("default", adm.WAIT_TIMEOUT)
        if role == "close" and answer == adm.WAIT_TIMEOUT and milliseconds > 0:
            time.sleep(min(milliseconds / 1000.0, 0.01))
        return answer

    def set_event(self, handle):
        self.sets.append(ROLE_BY_HANDLE.get(handle, "?"))
        return True

    def last_error(self):
        return adm.ERROR_ACCESS_DENIED


class SeamlessNative(FakeNative):
    """A kernel seam predating the pinned-image surface: the checks must refuse."""

    open_pinned_image = None
    pinned_image_info = None
    read_pinned_image = None
    pinned_image_security_sha256 = None
    close_pinned_image = None

class BarrierRefused(Exception):
    """Stands in for the barrier's own refusal, carrying its code like the real one."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FakeBarrier:
    """The consumer shape BrokerBirthAdmissionBarrier provides, recorded.

    It acts on the gates through the same gate api the real barrier uses, so
    REPORT and DRAINED really travel as SetEvent on the handed handles and the
    "never assert DRAINED behind an unasserted CLOSE" rule is exercised too.
    """

    def __init__(self, record, *, api=None, drain_error=None, inflight=0, missing=None,
                 drain_block_s=0.0):
        self.record = dict(record)
        self.handles = dict(HANDLES)
        self.api = api
        self.pinned = False
        self.pinning = None
        self.reported = False
        self.frozen = False
        self.drained_acknowledged = False
        self.adopted = None
        self.verified = False
        self.calls = []
        self._inflight = inflight
        self.drain_error = drain_error
        # A drain that takes time is how a racing second caller gets caught: the
        # receiver must serialise it, not let two DRAINED asserts overlap.
        self.drain_block_s = float(drain_block_s)
        self._drain_lock = threading.Lock()
        self._drain_live = 0
        self.peak_concurrent_drains = 0
        self.drain_set_events = 0
        # Lets a test enter exactly when the drain attempt has begun, so a second
        # drain caller is raced against the first one rather than guessed at.
        self.drain_started = threading.Event()
        if missing:
            for name in missing:
                # not callable -> the receiver must notice the missing operation
                setattr(self, name, None)

    def adopt_handed_handles(self, handles):
        self.calls.append("adopt")
        self.adopted = dict(handles)
        self.pinned = True
        self.pinning = "OWNER_HANDED_DUPLICATED_HANDLES"

    def verify_handed_rights(self):
        self.calls.append("verify")
        self.verified = True

    def report_barrier_arrived(self):
        self.calls.append("report")
        if self.api is not None and not self.api.set_event(self.handles["report"]):
            raise BarrierRefused("ADMISSION_REPORT_UNKNOWN")
        self.reported = True

    def inflight(self):
        return self._inflight

    def freeze_and_drain(self, *, limit_s=None):
        self.calls.append(("drain", limit_s))
        self.frozen = True
        with self._drain_lock:
            self._drain_live += 1
            self.peak_concurrent_drains = max(self.peak_concurrent_drains,
                                              self._drain_live)
        self.drain_started.set()
        try:
            if self.drain_block_s:
                time.sleep(self.drain_block_s)
            if self.drain_error is not None:
                raise self.drain_error
            # The real barrier refuses to acknowledge a drain the owner never closed.
            if (self.api is not None
                    and self.api.wait(self.handles["close"], 0) != adm.WAIT_OBJECT_0):
                raise BarrierRefused("ADMISSION_NOT_CLOSED")
            if self.api is not None:
                self.drain_set_events += 1
                if not self.api.set_event(self.handles["drained"]):
                    raise BarrierRefused("ADMISSION_DRAIN_ACK_UNKNOWN")
            self.drained_acknowledged = True
            return {"drained": True, "inflight": 0, "protocol": adm.ADMISSION_PROTOCOL,
                    "acknowledged": "ONCE"}
        finally:
            with self._drain_lock:
                self._drain_live -= 1


def receiver(*, native=None, admit_limit_s=0.2, channel_limit_s=0.2,
             drain_limit_s=0.2, barrier_kwargs=None, owner_pin=None,
             pinned_request_path=None,
             **native_changes):
    """Build a receiver with a stand-in kernel surface and one barrier builder."""
    native = native if native is not None else FakeNative(**native_changes)
    built = []

    def build(record):
        barrier = FakeBarrier(record, api=native, **(barrier_kwargs or {}))
        built.append(barrier)
        return barrier

    instance = adm.WindowsServiceStartupAdmission(
        native=native, service_name=SERVICE, service_sid=SERVICE_SID,
        barrier_builder=build, channel_limit_s=channel_limit_s,
        admit_limit_s=admit_limit_s, drain_limit_s=drain_limit_s,
        sleep=lambda seconds: time.sleep(min(seconds, 0.001)),
        owner_pin=owner_pin, pinned_request_path=pinned_request_path)
    _TEST_RECEIVERS.append(instance)
    return instance, native, built


def confirmed(**native_changes):
    native_changes.setdefault("answers", {})["admit"] = adm.WAIT_OBJECT_0
    instance, native, built = receiver(admit_limit_s=1.0, **native_changes)
    instance.receive()
    return instance, native, built[0]


@pytest.mark.parametrize("digest,path", [(None, r"C:\profile\request.json"),
                                        ("z" * 64, r"C:\profile\request.json"),
                                        ("d" * 64, r"C:\profile\other.json")])
def test_bound_request_rejects_missing_malformed_or_mismatched_owner_pin(digest, path):
    request = r"C:\profile\request.json"
    frame = valid_frame(bootstrap_request_path=path)
    if digest is not None:
        frame["bootstrap_request_sha256"] = digest
    instance, native, built = receiver(
        pinned_request_path=request, frame=frame,
        argv=BARRIER_ARGV + ' --windows-scm-bootstrap-request "' + request + '"')
    with pytest.raises(adm.ServiceAdmissionUnknown):
        instance.receive()
    assert instance.state == adm.STATE_UNKNOWN
    assert native.acks == [] and built == []


def test_unbound_request_rejects_an_unexpected_owner_digest():
    instance, native, built = receiver(frame=valid_frame(bootstrap_request_sha256="d" * 64))
    with pytest.raises(adm.ServiceAdmissionUnknown):
        instance.receive()
    assert instance.state == adm.STATE_UNKNOWN
    assert native.acks == [] and built == []


def test_no_host_effect_is_allowed_before_any_admission_proof():
    instance, native, _built = receiver()
    assert instance.required is True
    assert instance.state == adm.STATE_CLOSED
    assert instance.effects_allowed() is False
    status = instance.status()
    assert set(status["proofs"]) and not any(status["proofs"].values())
    assert status["barrier"] is None
    # Nothing was reached: no channel open, no gate wait, no event asserted.
    assert native.channels == [] and native.waits == [] and native.sets == []


def test_confirm_happens_only_after_every_proof_and_an_ack():
    instance, native, barrier = confirmed()
    assert instance.state == adm.STATE_CONFIRMED and instance.effects_allowed() is True
    status = instance.status()
    proofs = status["proofs"]
    assert proofs["argv_no_autostart_flag"] is True
    assert proofs["argv_autostart_request_pinned"] is False  # no request was supplied
    assert all(value for name, value in proofs.items()
               if name != "argv_autostart_request_pinned"), proofs
    assert status["owner"] == {"pid": OWNER_PID, "birth_100ns": OWNER_BIRTH,
                               "image_path": OWNER_IMAGE}
    assert status["plan_sha256"] == PLAN
    # the receiver adopted exactly the handed values and proved the right split
    # before it asserted REPORT, and the ack let the owner's delivery return.
    assert barrier.adopted == HANDLES and barrier.verified is True
    assert barrier.calls[:3] == ["adopt", "verify", "report"]
    assert len(native.acks) == 1
    assert json.loads(native.acks[0])["ack"] == "ADMISSION_FRAME_RECEIVED"
    assert native.channels == [adm.admission_channel_name(SERVICE)]
    # the pinned channel name is derived from the service name only: the service
    # cannot know the plan digest before the frame that carries it.
    other = json.dumps(valid_frame(plan_sha256="b" * 64,
                                   bindings=adm.owner_gate_names("b" * 64, SERVICE))
                       ).encode("utf-8")
    assert adm.admission_channel_name(SERVICE) == native.channels[0]
    assert other


def _stopped(native_changes, code, state, *, admit_limit_s=0.2, barrier_kwargs=None):
    """Run the receive route once and pin answer class, code and latched state.

    REFUSED is only allowed where the decision was made without touching the
    handoff; every answer at or past the channel boundary has to be UNKNOWN with
    RECOVERY_REQUIRED, never a retryable-looking refusal.
    """
    instance, native, built = receiver(admit_limit_s=admit_limit_s,
                                       barrier_kwargs=barrier_kwargs, **native_changes)
    with pytest.raises(adm.ServiceAdmissionError) as caught:
        instance.receive()
    assert caught.value.code == code, code
    assert caught.value.safe_retry is False, code
    expected = (adm.ServiceAdmissionRefused if state == adm.STATE_REFUSED
                else adm.ServiceAdmissionUnknown)
    assert isinstance(caught.value, expected), (code, caught.value)
    if state == adm.STATE_UNKNOWN:
        assert caught.value.host_change_state == "RECOVERY_REQUIRED", code
        assert caught.value.execution_state == "UNKNOWN", code
    assert instance.effects_allowed() is False, code
    assert instance.state == state, (code, instance.state)
    status = instance.status()
    assert status["safe_retry"] is False
    assert status["recovery"] == ("RECOVERY_REQUIRED" if state == adm.STATE_UNKNOWN
                                  else "NOT_APPLICABLE")
    return instance, native, built


def _refused(native_changes, code, **kwargs):
    return _stopped(native_changes, code, adm.STATE_REFUSED, **kwargs)


def test_a_launch_command_that_does_not_carry_the_switch_never_reports():
    for argv in (BARRIER_ARGV.replace("--windows-scm-admission-barrier", ""),
                 BARRIER_ARGV + "x", BARRIER_ARGV.replace(
                     "--windows-scm-admission-barrier",
                     "prefix--windows-scm-admission-barrier")):
        instance, native, _built = _refused({"argv": argv},
                                            "ADMISSION_BARRIER_FLAG_ABSENT")
        assert native.channels == []
    # a token-adjacent variant is refused too, so the switch cannot be smuggled
    # into another argument.


def test_the_auto_start_switch_never_shares_a_barrier_launch():
    argv = BARRIER_ARGV + " --windows-scm-bootstrap-request {}"
    instance, native, _built = _refused({"argv": argv},
                                        "ADMISSION_AUTOSTART_FLAG_PRESENT")
    assert native.channels == []


def test_every_frame_disagreement_is_an_ambiguous_answer_not_a_routine_refusal():
    # (expected code, frame) -- one row per disagreement the receive side sees.
    # The frame already crossed the channel and the owner has a delivery call in
    # flight, so each row must land UNKNOWN / RECOVERY_REQUIRED: a refused
    # identity boundary must never look like an ordinary retryable failure.
    rows = [
        ("ADMISSION_FRAME_KEYS", valid_frame(extra_key="x")),
        ("ADMISSION_FRAME_PROTOCOL", valid_frame(protocol="w30-admission-barrier/v2")),
        ("ADMISSION_FRAME_FLAG", valid_frame(barrier_flag="--other-barrier")),
        # The inventory relpath is slash-separated, so a backslash path is exactly
        # the shape that can never match a Bootstrap inventory node.
        ("ADMISSION_FRAME_CONSUMER_PATH",
         valid_frame(barrier_source_relpath="comsol_mcp\\_windows_service_admission.py")),
        ("ADMISSION_FRAME_CONSUMER_BYTES", valid_frame(barrier_source_sha256="0" * 64)),
        ("ADMISSION_FRAME_PLAN", valid_frame(plan_sha256="abc")),
        ("ADMISSION_FRAME_SERVICE_NAME", valid_frame(service_name="Other_Service")),
        ("ADMISSION_FRAME_SERVICE_SID", valid_frame(service_sid="S-1-5-18")),
        ("ADMISSION_FRAME_OWN_IDENTITY", valid_frame(own_pid=OWN_PID + 1)),
        ("ADMISSION_FRAME_OWN_IDENTITY", valid_frame(own_birth_100ns=OWN_BIRTH + 1)),
        ("ADMISSION_FRAME_OWNER_PID", valid_frame(owner_pid=OWN_PID)),
        ("ADMISSION_FRAME_OWNER_BIRTH", valid_frame(owner_birth_100ns=1)),
        ("ADMISSION_FRAME_OWNER_IMAGE", valid_frame(owner_image_path="relative/python.exe")),
        # bindings derived from another plan digest describe another barrier
        # instance, even with the right service name.
        ("ADMISSION_FRAME_BINDINGS",
         valid_frame(bindings=adm.owner_gate_names("b" * 64, SERVICE))),
        ("ADMISSION_FRAME_HANDLES", valid_frame(handles={**HANDLES, "close": 901})),
        ("ADMISSION_FRAME_HANDLES", valid_frame(handles={**HANDLES, "admit": "901"})),
        ("ADMISSION_FRAME_UNPARSEABLE", b"not json at all"),
    ]
    for code, frame in rows:
        instance, native, _built = _stopped({"frame": frame}, code, adm.STATE_UNKNOWN)
        # nothing past the frame check ran: no gate wait, no asserted event, and
        # the owner was never told the frame was accepted.
        assert native.sets == [], code
        assert native.waits == [], code
        assert native.acks == [], code


def test_the_owner_is_proved_from_the_kernel_not_from_the_frame():
    # The frame can claim anything; the pipe peer pid, the creation time and the
    # image are what the receive side checks.  Each disagreement is an ambiguous
    # protocol answer (UNKNOWN), not a refusal, because the exchange is already
    # live by then.
    for changes, code in (({"peer_pid": OWNER_PID + 1}, "ADMISSION_OWNER_PID_MISMATCH"),
                          ({"owner_birth": OWNER_BIRTH + 100},
                           "ADMISSION_OWNER_BIRTH_MISMATCH"),
                          ({"owner_image": r"C:\COMSOL\other.exe"},
                           "ADMISSION_OWNER_IMAGE_MISMATCH")):
        instance, native, _built = _stopped(changes, code, adm.STATE_UNKNOWN)
        assert native.sets == [] and native.acks == [], code
    # the kernel peer read is attempted exactly once and never re-attempted, and a
    # peer that already disagrees is never opened again to read more about it
    native = _stopped({"peer_pid": OWNER_PID + 1}, "ADMISSION_OWNER_PID_MISMATCH",
                      adm.STATE_UNKNOWN)[1]
    assert native.peer_reads == 1 and native.proof_reads == 0
    # when the peer agrees, the birth/image read happens exactly once: an
    # ambiguity is never retried against a possibly recycled pid
    native = _stopped({"owner_birth": OWNER_BIRTH + 100}, "ADMISSION_OWNER_BIRTH_MISMATCH",
                      adm.STATE_UNKNOWN)[1]
    assert native.peer_reads == 1 and native.proof_reads == 1


def test_a_channel_that_never_opens_is_an_unknown_not_a_refusal():
    # None (ERROR_FILE_NOT_FOUND / ERROR_PIPE_BUSY) is the only answer that keeps
    # the bounded wait going; ACCESS_DENIED fails the attempt at once.  Both
    # endings are UNKNOWN: the owner may already be waiting on this channel.
    for error, code in ((adm.ERROR_FILE_NOT_FOUND, "ADMISSION_CHANNEL_TIMEOUT"),
                        (adm.ERROR_PIPE_BUSY, "ADMISSION_CHANNEL_TIMEOUT"),
                        (adm.ERROR_ACCESS_DENIED, "ADMISSION_CHANNEL_UNOPENABLE")):
        instance, native, _built = _stopped({"open_error": error}, code,
                                            adm.STATE_UNKNOWN)
        assert instance.state == adm.STATE_UNKNOWN, code
    # the wait is bounded, and after the deadline a second receive() adds nothing:
    # there is no fresh round of CreateFileW attempts and no replayed handshake
    instance, native, _built = _stopped({"open_error": adm.ERROR_PIPE_BUSY},
                                        "ADMISSION_CHANNEL_TIMEOUT", adm.STATE_UNKNOWN)
    attempts = len(native.channels)
    assert attempts >= 2
    assert instance.receive()["state"] == adm.STATE_UNKNOWN
    assert len(native.channels) == attempts and native.frames_read == 0


def test_admission_not_opened_refuses_every_effect_and_is_never_retried():
    instance, native, built = receiver(admit_limit_s=0.05, answers={"default": adm.WAIT_TIMEOUT})
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_NOT_OPEN"
    # the ack and REPORT already travelled, so an owner that never opened the
    # fence leaves this process in the ambiguous state, not a clean refusal
    assert instance.state == adm.STATE_UNKNOWN and instance.effects_allowed() is False
    # REPORT was still asserted (the arrival is honest), but the fence never opened.
    assert native.sets == ["report"] and built[0].calls == ["adopt", "verify", "report"]
    waited = len(native.waits)
    assert waited > 0
    # a second call is a no-op: the latched state answers, no second proof run
    again = instance.receive()
    assert again["state"] == adm.STATE_UNKNOWN
    assert len(native.waits) == waited and native.frames_read == 1


def test_a_failed_gate_wait_latches_unknown():
    instance, native, _built = _stopped({"answers": {"admit": adm.WAIT_FAILED}},
                                        "ADMISSION_GATE_WAIT_UNKNOWN", adm.STATE_UNKNOWN)
    assert instance.effects_allowed() is False
    assert "admitted" not in [name for name, done in instance.status()["proofs"].items()
                              if done]


def test_close_freezes_new_effects_and_the_drain_is_acknowledged_once():
    # The owner asserts CLOSE while this service is still running, so the drain and
    # the DRAINED assert have to happen on the watcher -- not in a shutdown hook.
    gate = threading.Event()
    instance, native, barrier = confirmed(answers={"admit": adm.WAIT_OBJECT_0},
                                          close_gate_event=gate, drain_limit_s=10.0,
                                          barrier_kwargs={"drain_block_s": 0.05})
    # CLOSE has not been observed yet, so an effect may still take a slot.
    slot = instance.open_effect("in-flight-effect")
    assert instance.state == adm.STATE_CONFIRMED
    gate.set()
    deadline = time.monotonic() + 3.0
    while instance.state != adm.STATE_FROZEN and time.monotonic() < deadline:
        time.sleep(0.005)
    # the effect still holds a slot, so the fence freezes and waits for it instead
    # of asserting DRAINED with work in flight
    assert instance.state == adm.STATE_FROZEN
    assert instance.effects_allowed() is False
    assert instance.inflight_effects() == 1
    assert instance.drain_answer() is None
    with pytest.raises(adm.ServiceAdmissionRefused) as away:
        instance.open_effect("after-close")
    assert away.value.code == "ADMISSION_EFFECT_CLOSED"
    instance.close_effect(slot)
    while instance.state != adm.STATE_DRAINED and time.monotonic() < deadline:
        time.sleep(0.005)
    assert instance.state == adm.STATE_DRAINED, instance.status()
    assert instance.drain_answer()["acknowledged"] == "ONCE"
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    assert barrier.drain_set_events == 1
    assert instance.inflight_effects() == 0
    # a stop that arrives afterwards is answered from the record, never by
    # asserting the gate a second time
    assert instance.ack_drain()["acknowledged"] == "ALREADY"
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    assert barrier.drain_set_events == 1
    instance.stop_watchers()


def test_a_stop_racing_the_close_watcher_asserts_drained_exactly_once():
    # The CLOSE watcher and the stop path both reach the drain.  One of them runs
    # the attempt; the other waits for its recorded answer.  Two SetEvent(DRAINED)
    # calls, or a retry after an ambiguous one, would be a protocol lie.
    gate = threading.Event()
    instance, native, barrier = confirmed(answers={"admit": adm.WAIT_OBJECT_0},
                                          close_gate_event=gate, drain_limit_s=10.0,
                                          barrier_kwargs={"drain_block_s": 0.3})
    gate.set()
    assert barrier.drain_started.wait(5.0) is True
    answers = {}

    def stopper():
        try:
            answers["stop"] = instance.ack_drain()
        except BaseException as exc:  # pragma: no cover - recorded for the assert
            answers["stop_error"] = exc

    thread = threading.Thread(target=stopper)
    thread.start()
    thread.join(6.0)
    assert not thread.is_alive()
    assert barrier.peak_concurrent_drains == 1, barrier.peak_concurrent_drains
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    assert barrier.drain_set_events == 1
    assert instance.state == adm.STATE_DRAINED
    assert answers.get("stop", {}).get("acknowledged") == "ALREADY"
    assert instance.drain_answer()["acknowledged"] == "ONCE"
    instance.stop_watchers()


def test_an_ambiguous_drain_answer_is_never_replayed_by_a_concurrent_caller():
    # If the single attempt is ambiguous, a second caller must not try to assert
    # DRAINED again: the state stays UNKNOWN and the answer says RECOVERY_REQUIRED.
    instance, native, barrier = confirmed(
        answers={"admit": adm.WAIT_OBJECT_0},
        barrier_kwargs={"drain_error": RuntimeError("HOST_BROKER_ADMISSION_NOT_CLOSED"),
                        "drain_block_s": 0.2})
    answers = {}

    def drainer(key):
        try:
            answers[key] = ("ok", instance.ack_drain())
        except BaseException as exc:
            answers[key] = ("err", exc)

    first = threading.Thread(target=drainer, args=("first",))
    first.start()
    # the attempt is live, so the second caller joins it rather than starting one
    assert barrier.drain_started.wait(5.0) is True
    second = threading.Thread(target=drainer, args=("second",))
    second.start()
    second.join(6.0)
    first.join(6.0)
    assert not first.is_alive() and not second.is_alive()
    assert barrier.peak_concurrent_drains == 1, barrier.peak_concurrent_drains
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    assert instance.state == adm.STATE_UNKNOWN
    assert barrier.drain_set_events == 0
    for key in ("first", "second"):
        kind, value = answers[key]
        assert kind == "err" and isinstance(value, adm.ServiceAdmissionUnknown), key
        assert value.code == "ADMISSION_DRAIN_UNKNOWN", key
        assert value.safe_retry is False and value.host_change_state == "RECOVERY_REQUIRED"
    assert instance.drain_answer()["host_change_state"] == "RECOVERY_REQUIRED"
    assert instance.effects_allowed() is False
    with pytest.raises(adm.ServiceAdmissionRefused) as away:
        instance.open_effect("still-running")
    assert away.value.code == "ADMISSION_EFFECT_FENCE_UNKNOWN"
    # once the ambiguity is recorded, no further drain attempt is allowed either
    with pytest.raises(adm.ServiceAdmissionRefused) as later:
        instance.ack_drain()
    assert later.value.code == "ADMISSION_DRAIN_NOT_REPLAYABLE"
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    instance.stop_watchers()


def test_no_wire_answer_for_a_broken_fence_is_ever_retryable():
    # The classification both services must publish: an ambiguous fence is
    # RECOVERY_REQUIRED with safe_retry false, a refused effect is a refusal with
    # safe_retry false, and neither is ever replayed by this module.
    for changes, code, state in (
            ({"frame": "broken"}, "ADMISSION_CHANNEL_READ_FAILED", adm.STATE_UNKNOWN),
            ({"peer_pid": OWNER_PID + 7}, "ADMISSION_OWNER_PID_MISMATCH",
             adm.STATE_UNKNOWN),
            ({"frame": valid_frame(plan_sha256="z" * 64)}, "ADMISSION_FRAME_PLAN",
             adm.STATE_UNKNOWN),
            ({"open_error": adm.ERROR_ACCESS_DENIED}, "ADMISSION_CHANNEL_UNOPENABLE",
             adm.STATE_UNKNOWN),
            ({"argv": BARRIER_ARGV.replace(adm.BARRIER_FLAG, "")},
             "ADMISSION_BARRIER_FLAG_ABSENT", adm.STATE_REFUSED)):
        instance, _native, _built = _stopped(changes, code, state)
        status = instance.status()
        assert status["safe_retry"] is False, code
        assert status["effects_allowed"] is False, code
        assert status["recovery"] == ("RECOVERY_REQUIRED"
                                      if state == adm.STATE_UNKNOWN
                                      else "NOT_APPLICABLE"), code
        # the fence answer a host would put on the wire: refused, never replayed
        with pytest.raises(adm.ServiceAdmissionRefused) as away:
            instance.open_effect("mutation")
        assert away.value.safe_retry is False, code
        expected_effect_code = ("ADMISSION_EFFECT_FENCE_UNKNOWN"
                                if state == adm.STATE_UNKNOWN
                                else "ADMISSION_EFFECT_CLOSED")
        assert away.value.code == expected_effect_code, code
        # a drain acknowledgement is never attempted for a fence that never opened:
        # there is no gate to assert, and no DRAINED claim is manufactured
        with pytest.raises(adm.ServiceAdmissionRefused) as drain:
            instance.ack_drain()
        expected_drain_code = ("ADMISSION_NEVER_ADMITTED" if state == adm.STATE_REFUSED
                               else "ADMISSION_BARRIER_UNBOUND")
        assert drain.value.code == expected_drain_code, code
        assert drain.value.safe_retry is False, code


def test_a_close_that_never_arrived_is_never_answered_with_drained():
    # The barrier itself refuses when CLOSE was never signalled; the receiver
    # latches that as UNKNOWN instead of claiming an empty fence or retrying.
    refusal = RuntimeError("HOST_BROKER_ADMISSION_NOT_CLOSED")
    instance, _native, barrier = confirmed(
        answers={"admit": adm.WAIT_OBJECT_0},
        barrier_kwargs={"drain_error": refusal, "drain_block_s": 0.0})
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.ack_drain()
    assert caught.value.code == "ADMISSION_DRAIN_UNKNOWN"
    assert caught.value.safe_retry is False
    assert caught.value.host_change_state == "RECOVERY_REQUIRED"
    assert instance.state == adm.STATE_UNKNOWN and instance.effects_allowed() is False
    # the latch is permanent: a later drain request is refused from the record and
    # the barrier is never asked a second time.
    with pytest.raises(adm.ServiceAdmissionRefused) as later:
        instance.ack_drain()
    assert later.value.code == "ADMISSION_DRAIN_NOT_REPLAYABLE"
    assert instance.state == adm.STATE_UNKNOWN
    assert len([call for call in barrier.calls if call[0] == "drain"]) == 1
    instance.stop_watchers()


def test_an_inflight_birth_that_never_empties_stays_unknown():
    busy = RuntimeError("HOST_BROKER_ADMISSION_DRAIN_UNKNOWN")
    instance, _native, _barrier = confirmed(answers={"admit": adm.WAIT_OBJECT_0},
                                            barrier_kwargs={"drain_error": busy,
                                                            "inflight": 1})
    with pytest.raises(adm.ServiceAdmissionUnknown):
        instance.ack_drain()
    assert instance.state == adm.STATE_UNKNOWN
    assert instance.status()["barrier"]["inflight_births"] == 1
    instance.stop_watchers()


def test_a_refused_service_never_acknowledges_a_drain():
    instance, native, _built = _refused({"argv": BARRIER_ARGV.replace(adm.BARRIER_FLAG, "")},
                                        "ADMISSION_BARRIER_FLAG_ABSENT")
    with pytest.raises(adm.ServiceAdmissionRefused) as caught:
        instance.ack_drain()
    assert caught.value.code == "ADMISSION_NEVER_ADMITTED"
    assert instance.state == adm.STATE_REFUSED
    assert native.waits == []


def test_unnamed_gates_are_never_opened_by_name_or_closed_early():
    native = FakeNative()
    api = adm.AdmissionGateApi(native)
    with pytest.raises(adm.ServiceAdmissionRefused) as opened:
        api.open_event("W30-ADMISSION-BINDING-x-admit", adm.SYNCHRONIZE)
    assert opened.value.code == "ADMISSION_GATE_NAME_OPEN_FORBIDDEN"
    with pytest.raises(adm.ServiceAdmissionRefused) as closed:
        api.close_handle(HANDLES["admit"])
    assert closed.value.code == "ADMISSION_GATE_HANDLE_CLOSE_FORBIDDEN"
    assert api.WAIT_FAILED == adm.WAIT_FAILED


def test_a_barrier_that_cannot_honour_the_gates_stops_the_service_ambiguously():
    # The frame already arrived, so the owner is mid-handoff even though this side
    # adopted nothing: the answer is UNKNOWN, not a clean refusal.
    instance, native, built = _stopped({}, "ADMISSION_BARRIER_SHAPE_INVALID",
                                       adm.STATE_UNKNOWN,
                                       barrier_kwargs={"missing": ["verify_handed_rights"]})
    assert built[0].adopted is None and native.sets == [] and native.acks == []


def test_the_receiver_thread_latches_instead_of_killing_the_service():
    instance, native, _built = receiver(argv=BARRIER_ARGV.replace(adm.BARRIER_FLAG, ""))
    instance.start()
    deadline = time.monotonic() + 2.0
    while instance.state == adm.STATE_CLOSED and time.monotonic() < deadline:
        time.sleep(0.01)
    assert instance.state == adm.STATE_REFUSED
    assert "ADMISSION_BARRIER_FLAG_ABSENT" in instance.status()["reason"]
    assert native.channels == []


# ------------------------------------------------- pinned owner image checks

def _write_pinned_image(tmp_path, *, content=b"installed-owner-bytes"):
    path = tmp_path / "owner-image.exe"
    path.write_bytes(content)
    return str(path), hashlib.sha256(content).hexdigest()


def _pin(**changes):
    """The closed five-key pin the profile/config lane publishes.

    The pin identifies a process INSTANCE, not just a path: pid plus the full
    100ns creation FILETIME, plus the image path, its content digest and its
    canonical descriptor digest.
    """
    pin = {"owner_pid": OWNER_PID,
           "owner_birth_filetime_hex": format(OWNER_BIRTH, "016x"),
           "image_path": OWNER_IMAGE, "image_sha256": "b" * 64,
           "image_security_sha256": "c" * 64}
    pin.update(changes)
    return pin


def _receiver_for_pinned(tmp_path, pin, *, kernel_image, **native_changes):
    frame = valid_frame(owner_image_path=kernel_image)
    native = FakeNative(frame=frame, owner_image=kernel_image, **native_changes)
    return receiver(native=native, owner_pin=pin)


def test_the_pinned_owner_image_completes_the_confirm_side(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    # the ADMIT gate is asserted by the fake owner, so a clean pin run confirms
    instance, native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, answers={"admit": adm.WAIT_OBJECT_0})
    instance.receive()
    status = instance.status()
    assert status["state"] == adm.STATE_CONFIRMED, status["reason"]
    assert status["proofs"]["owner_pinned"] is True
    assert native.closed_channels == 1


def test_an_owner_image_the_profile_never_pinned_latches_recovery(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    # the kernel and the frame agree on an image the profile never pinned
    drifted = str(tmp_path / "impostor.exe")
    instance, native, _built = _receiver_for_pinned(tmp_path, pin, kernel_image=drifted)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_MISMATCH"
    assert caught.value.safe_retry is False
    assert instance.state == adm.STATE_UNKNOWN
    assert instance.status()["recovery"] == "RECOVERY_REQUIRED"
    with pytest.raises(adm.ServiceAdmissionError) as effect:
        instance.open_effect("child birth")
    assert "FENCE_UNKNOWN" in effect.value.code


def test_drifted_bytes_under_the_pinned_owner_path_refuse_admission(tmp_path):
    path, _digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256="0" * 64)
    instance, _native, _built = _receiver_for_pinned(tmp_path, pin, kernel_image=path)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_HASH_MISMATCH"
    assert instance.state == adm.STATE_UNKNOWN


def test_a_changed_descriptor_on_the_pinned_owner_image_refuses_admission(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, _native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, file_security="9" * 64)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SECURITY_MISMATCH"
    assert instance.state == adm.STATE_UNKNOWN


def test_the_pin_names_a_process_instance_not_just_an_image_path():
    # the same pinned bytes run by a DIFFERENT pid is not the owner the profile
    # measured: the kernel-measured peer pid is compared to the pinned pid
    pin = _pin(owner_pid=OWNER_PID + 1)
    instance, _native, _built = receiver(owner_pin=pin)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_PID_MISMATCH"
    assert caught.value.safe_retry is False
    assert instance.state == adm.STATE_UNKNOWN
    assert instance.status()["recovery"] == "RECOVERY_REQUIRED"


def test_a_recycled_owner_pid_under_the_pin_latches_recovery():
    # pid reuse: identical frame and identical kernel image, but the kernel
    # creation time is not the pinned 100ns FILETIME
    pin = _pin(owner_birth_filetime_hex=format(OWNER_BIRTH + 1_000_000, "016x"))
    instance, _native, _built = receiver(owner_pin=pin)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_BIRTH_MISMATCH"
    assert instance.state == adm.STATE_UNKNOWN


def test_a_seam_without_the_pinned_handle_surface_refuses_to_measure(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    native = SeamlessNative(frame=valid_frame(owner_image_path=path), owner_image=path)
    instance, _native, _built = receiver(native=native, owner_pin=pin)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_MEASUREMENT_UNBOUND"
    assert instance.state == adm.STATE_UNKNOWN


def test_an_aliased_pinned_image_object_is_never_certified(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, _native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, image_hard_links=2)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_ALIASED"


def test_an_unbounded_pinned_image_size_is_refused(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, _native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, image_size=adm.IMAGE_MAX_BYTES + 1)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SIZE_UNKNOWN"


def test_a_pinned_image_that_ends_early_is_never_certified(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, image_stop_early=True)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SHORT_READ"
    # the handle is still released exactly once on the failed measurement
    assert native.image_closes == 1


def test_the_pinned_image_must_stay_one_object_under_the_digest(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, _native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, image_info_drift=True)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_CHANGED"


def test_a_pinned_image_that_grew_behind_the_handle_is_refused(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, _native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path, image_extra_byte=True)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        instance.receive()
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_CHANGED"


def test_a_refused_pinned_image_close_is_unknown_and_never_retried(tmp_path):
    path, digest = _write_pinned_image(tmp_path)
    pin = _pin(image_path=path, image_sha256=digest)
    instance, native, _built = _receiver_for_pinned(
        tmp_path, pin, kernel_image=path,
        image_close_error=adm.ServiceAdmissionUnknown(
            "ADMISSION_HANDLE_CLOSE_UNKNOWN", "CloseHandle refused"))
    with pytest.raises(adm.ServiceAdmissionUnknown):
        instance.receive()
    assert instance.state == adm.STATE_UNKNOWN
    assert native.image_closes == 1


def test_an_unshaped_owner_pin_is_a_construction_refused_before_anything():
    base = _pin()
    broken = [dict(base, image_path="not-absolute"),
              dict(base, image_path="./relative-owner.exe"),
              dict(base, image_sha256="zz"),
              dict(base, image_security_sha256="C" * 64),
              dict(base, owner_pid=0),
              dict(base, owner_pid=2 ** 32),
              dict(base, owner_pid=str(OWNER_PID)),
              dict(base, owner_birth_filetime_hex=format(OWNER_BIRTH, "x")),
              dict(base, owner_birth_filetime_hex=format(OWNER_BIRTH, "016X")),
              {k: v for k, v in base.items() if k != "owner_pid"},
              dict(base, owner_extra="pinned")]
    for pin in broken:
        with pytest.raises(adm.ServiceAdmissionRefused) as caught:
            receiver(owner_pin=pin)
        assert caught.value.code == "ADMISSION_OWNER_PIN_INVALID"
    # a valid pin survives the round trip unchanged, so the caller sees exactly
    # what was published
    assert adm.validate_owner_pin(base) == base


def test_the_installed_windows_pin_shape_is_accepted_at_construction():
    # The production pin is copied verbatim from the pinned broker config, where
    # the owner image is drive-rooted.  Construction must accept that shape;
    # nothing is measured or trusted until the owner check re-reads it.
    pin = _pin()
    instance, _native, _built = receiver(owner_pin=pin)
    assert instance.owner_pin == pin
    assert "owner_pinned" not in instance.proofs


def test_the_receipt_channel_publication_becomes_the_pin():
    # the daemon and the companion broker both take the pin through this helper,
    # so the five published installer measurements must map exactly
    publication = {"installer_pid": OWNER_PID,
                   "installer_birth_filetime_hex": format(OWNER_BIRTH, "016x"),
                   "installer_image_path": OWNER_IMAGE,
                   "installer_image_sha256": "d" * 64,
                   "installer_image_security_sha256": "e" * 64,
                   "channel": "\\\\.\\pipe\\x", "role": "receipt"}
    assert adm.owner_pin_from_receipt_channel(publication) == _pin(
        image_sha256="d" * 64, image_security_sha256="e" * 64)


def test_a_publication_missing_any_pinned_value_refuses_the_pin():
    publication = {"installer_pid": OWNER_PID,
                   "installer_birth_filetime_hex": format(OWNER_BIRTH, "016x"),
                   "installer_image_path": OWNER_IMAGE,
                   "installer_image_sha256": "d" * 64,
                   "installer_image_security_sha256": "e" * 64}
    for missing in sorted(publication):
        partial = {k: v for k, v in publication.items() if k != missing}
        with pytest.raises(adm.ServiceAdmissionRefused) as caught:
            adm.owner_pin_from_receipt_channel(partial)
        assert caught.value.code == "ADMISSION_OWNER_PIN_UNPUBLISHED"
        assert missing in caught.value.message
    for nothing in (None, "", 7):
        with pytest.raises(adm.ServiceAdmissionRefused) as caught:
            adm.owner_pin_from_receipt_channel(nothing)
        assert caught.value.code == "ADMISSION_OWNER_PIN_UNPUBLISHED"


# ------------------------------------------------------ drain answer honesty

def test_a_drain_answer_without_a_proven_gate_assert_never_latches_drained():
    close_gate = threading.Event()
    instance, native, barrier = confirmed(close_gate_event=close_gate)

    def unproven_drain(*, limit_s=None):
        # claims success while never asserting the DRAINED gate
        barrier.frozen = True
        return {"drained": True, "inflight": 0}

    barrier.freeze_and_drain = unproven_drain
    close_gate.set()
    deadline = time.monotonic() + 5.0
    while instance.state not in (adm.STATE_UNKNOWN,) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert instance.state == adm.STATE_UNKNOWN, instance.status()
    answer = instance.drain_answer()
    assert answer["code"] == "ADMISSION_DRAIN_UNKNOWN"
    assert answer["barrier_acknowledged"] is False
    assert answer["host_change_state"] == "RECOVERY_REQUIRED"
    assert "drained" not in native.sets
    with pytest.raises(adm.ServiceAdmissionRefused) as retry:
        instance.ack_drain()
    assert retry.value.code == "ADMISSION_DRAIN_NOT_REPLAYABLE"
    instance.stop_watchers()


def test_a_drain_that_raises_before_answering_records_one_unknown_answer():
    close_gate = threading.Event()
    instance, native, _barrier = confirmed(close_gate_event=close_gate)
    attempts = []

    def boom(**_kwargs):
        attempts.append(1)
        raise RuntimeError("inflight accounting exploded")

    instance._drain_once = boom
    close_gate.set()
    deadline = time.monotonic() + 5.0
    while instance.drain_answer() is None and time.monotonic() < deadline:
        time.sleep(0.005)
    answer = instance.drain_answer()
    assert answer is not None, "a raising drain stranded the recorded answer"
    assert answer["code"] == "ADMISSION_DRAIN_UNKNOWN"
    assert answer["cause_code"] == "RuntimeError"
    assert answer["drained"] is False and answer["safe_retry"] is False
    assert instance.state == adm.STATE_UNKNOWN
    assert "drained" not in native.sets
    # a second caller is served the SAME recorded answer; the attempt never runs
    again = instance._drain_and_ack(reason="second caller")
    assert again["code"] == "ADMISSION_DRAIN_UNKNOWN"
    assert len(attempts) == 1
    instance.stop_watchers()


# ------------------------------------------- channel ownership and ipc mode

def test_the_consumer_closes_its_client_handle_once_after_the_ack():
    instance, native, _barrier = confirmed()
    assert len(native.acks) == 1
    assert native.closed_channels == 1
    assert instance.state == adm.STATE_CONFIRMED


def test_an_unproven_client_handle_close_is_unknown_and_stops_the_sequence():
    instance, native, _built = receiver(
        admit_limit_s=1.0, channel_close_error=adm.ServiceAdmissionUnknown(
            "ADMISSION_HANDLE_CLOSE_UNKNOWN", "CloseHandle refused"))
    with pytest.raises(adm.ServiceAdmissionUnknown):
        instance.receive()
    assert instance.state == adm.STATE_UNKNOWN
    assert len(native.acks) == 1, "the ack still travelled before the close"
    assert native.sets == [], "nothing may be reported into an uncontrolled channel"
    assert instance.status()["recovery"] == "RECOVERY_REQUIRED"
    assert instance.drain_answer() is None
    instance.stop_watchers()


def _offline_native_table(**overrides):
    """A table over exactly the required exports, with chosen answers.

    The entries are ordinary callables, so the prototypes this module assigns are
    still recorded on them, and a call with the wrong number of arguments becomes
    a TypeError the module must answer as UNKNOWN -- never a silent success.
    """
    table = {}
    for _dll, _export, key in adm.ADMISSION_NATIVE_EXPORTS:
        table[key] = lambda *_args: 0
    table.update(overrides)
    return adm.WindowsAdmissionNative(fn=table)


CHANNEL = adm.CHANNEL_PREFIX + "x"


def _mode_table(*, state=adm.PIPE_READMODE_MESSAGE, flags=adm.PIPE_INFO_TYPE_MESSAGE,
                max_instances=adm.ADMISSION_PINNED_MAX_INSTANCES,
                current_instances=1, set_ok=1, get_ok=1, info_ok=1):
    """A client-handle surface whose three pipe queries are recorded exactly."""
    seen = {}

    def set_state(handle, mode, max_collection, collect_timeout):
        seen["set"] = (handle, mode._obj.value, max_collection, collect_timeout)
        return set_ok

    def get_state(handle, observed, current, max_collection, collect_timeout, name,
                  buffer_size):
        observed._obj.value = state
        current._obj.value = current_instances
        seen["get"] = (observed._obj.value, current._obj.value, max_collection,
                       collect_timeout, name, buffer_size)
        return get_ok

    def get_info(handle, flags_out, in_size, out_size, max_instances_out):
        flags_out._obj.value = flags
        max_instances_out._obj.value = max_instances
        seen["info"] = (flags_out._obj.value, in_size, out_size,
                        max_instances_out._obj.value)
        return info_ok

    native = _offline_native_table(
        CreateFileW=lambda *_a: 42, GetLastError=lambda: 0,
        CloseHandle=lambda *_a: 1, SetNamedPipeHandleState=set_state,
        GetNamedPipeHandleStateW=get_state, GetNamedPipeInfo=get_info)
    return native, seen


# ------------------------------------------ pinned native ABI (fake host only)
#
# These checks inspect the CALL SHAPE (export name, arity, which slots are NULL,
# which flags and access bits are asked for, where the struct fields really sit).
# They are software checks against the documented SDK surface: none of them is,
# or may be reported as, a call on a real Windows host.

def test_the_documented_export_names_are_the_ones_production_binds():
    exports = {export for _dll, export, _key in adm.ADMISSION_OPTIONAL_NATIVE_EXPORTS}
    # kernel32 exports the UNSUFFISED name; a W-suffixed lookup would fail on the
    # real host and silently skip the mode proof.
    assert "SetNamedPipeHandleState" in exports
    assert "SetNamedPipeHandleStateW" not in exports
    # the state query alone cannot prove type or instance bound, so the table must
    # carry GetNamedPipeInfo as well
    assert "GetNamedPipeInfo" in exports
    assert "GetNamedPipeHandleStateW" in exports
    assert "GetSecurityInfo" in exports and "LocalFree" in exports


def test_the_message_mode_exchange_uses_the_documented_arity_and_null_slots():
    native, seen = _mode_table()
    assert native.open_admission_channel(CHANNEL) == 42
    # four slots, and both collection-count slots MUST be NULL for a local pipe
    assert seen["set"] == (42, adm.PIPE_READMODE_MESSAGE, None, None)
    # seven slots; the two count slots and the name are NULL, buffer size is 0,
    # and the accepted read mode is PIPE_READMODE_MESSAGE (0x2)
    assert seen["get"][0] == adm.PIPE_READMODE_MESSAGE
    assert seen["get"][2:] == (None, None, None, 0)
    # GetNamedPipeInfo: size slots NULL, flags and the instance BOUND read back
    assert seen["info"][1:3] == (None, None)
    assert seen["info"][0] & adm.PIPE_INFO_TYPE_MESSAGE
    assert seen["info"][3] == adm.ADMISSION_PINNED_MAX_INSTANCES
    arity = [len(native._fn[name].argtypes) for name in
             ("SetNamedPipeHandleState", "GetNamedPipeHandleStateW",
              "GetNamedPipeInfo")]
    assert arity == [4, 7, 5]
    # the lpState vocabulary is exactly NOWAIT and READMODE_MESSAGE
    assert adm.PIPE_NOWAIT_STATE == 0x00000001
    assert adm.PIPE_READMODE_MESSAGE == 0x00000002


def test_a_byte_read_mode_or_nowait_handle_is_never_read_from():
    for state in (0, adm.PIPE_NOWAIT_STATE,
                  adm.PIPE_READMODE_MESSAGE | adm.PIPE_NOWAIT_STATE):
        native, _seen = _mode_table(state=state)
        with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
            native.open_admission_channel(CHANNEL)
        assert caught.value.code == "ADMISSION_CHANNEL_STATE_MISMATCH"


def test_the_type_and_instance_bound_come_from_get_named_pipe_info():
    # GetNamedPipeHandleStateW reports the CURRENT instance count, never the
    # bound: a high current count must not refuse a pinned single-instance pipe.
    native, _seen = _mode_table(current_instances=255)
    assert native.open_admission_channel(CHANNEL) == 42
    for flags, bound in ((0, 1),
                         (adm.PIPE_SERVER_END | adm.PIPE_INFO_TYPE_MESSAGE, 1),
                         (adm.PIPE_INFO_TYPE_MESSAGE, 2),
                         (adm.PIPE_INFO_TYPE_MESSAGE, 0)):
        native, _seen = _mode_table(flags=flags, max_instances=bound)
        with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
            native.open_admission_channel(CHANNEL)
        assert caught.value.code == "ADMISSION_CHANNEL_STATE_MISMATCH"


def test_a_refused_pipe_query_is_unknown_and_stops_before_any_read():
    for changes in ({"set_ok": 0}, {"get_ok": 0}, {"info_ok": 0}):
        native, _seen = _mode_table(**changes)
        with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
            native.open_admission_channel(CHANNEL)
        assert caught.value.code == "ADMISSION_CHANNEL_MODE_UNKNOWN"
        assert caught.value.safe_retry is False


def test_a_table_without_the_state_surface_skips_instead_of_faking_the_check():
    native = _offline_native_table(CreateFileW=lambda *_a: 42, GetLastError=lambda: 0)
    assert native.open_admission_channel(CHANNEL) == 42
    # a PARTIAL surface (mode queries, no GetNamedPipeInfo) cannot prove the
    # pinned type and bound, so it must skip rather than claim them
    native = _offline_native_table(CreateFileW=lambda *_a: 42, GetLastError=lambda: 0,
                                   SetNamedPipeHandleState=lambda *_a: 1,
                                   GetNamedPipeHandleStateW=lambda *_a: 1)
    assert native.open_admission_channel(CHANNEL) == 42


def test_the_pinned_image_open_asks_for_read_control_and_sequential_scan():
    seen = {}

    def create_file(path, access, share, attributes, disposition, flags, template):
        seen.update(access=access, share=share, disposition=disposition, flags=flags)
        return 77

    native = _offline_native_table(CreateFileW=create_file, GetLastError=lambda: 0)
    assert native.open_pinned_image(OWNER_IMAGE) == 77
    # the descriptor read on the SAME handle needs READ_CONTROL; bytes alone would
    # hash the content and then refuse its security descriptor
    assert seen["access"] == adm.PINNED_IMAGE_ACCESS
    assert seen["access"] & adm.READ_CONTROL
    assert seen["access"] & adm.FILE_READ_DATA
    assert seen["share"] == adm.FILE_SHARE_READ
    assert seen["disposition"] == adm.OPEN_EXISTING
    # winbase.h: SEQUENTIAL_SCAN is 0x08000000; 0x02000000 is BACKUP_SEMANTICS
    assert seen["flags"] & 0x08000000
    assert not seen["flags"] & 0x02000000
    assert seen["flags"] & adm.FILE_FLAG_OPEN_REPARSE_POINT
    assert adm.FILE_FLAG_SEQUENTIAL_SCAN == 0x08000000
    assert adm.FILE_FLAG_BACKUP_SEMANTICS == 0x02000000
    # 0x10 is DIRECTORY, 0x20 is ARCHIVE, 0x40 is DEVICE
    assert adm.FILE_ATTRIBUTE_DIRECTORY == 0x00000010
    assert adm.FILE_ATTRIBUTE_DEVICE == 0x00000040


@pytest.mark.parametrize("attributes", [0x20, 0x20 | 0x80])
def test_pinned_image_info_accepts_archive_attributes(attributes):
    def get_info(handle, out):
        assert handle == 77
        out._obj.dwFileAttributes = attributes
        out._obj.nFileSizeLow = 123
        out._obj.nNumberOfLinks = 1
        return 1

    native = _offline_native_table(GetFileInformationByHandle=get_info)
    result = native.pinned_image_info(77)
    assert result["size_bytes"] == 123
    assert result["hard_links"] == 1


def test_pinned_image_info_refuses_device_attribute():
    def get_info(handle, out):
        assert handle == 77
        out._obj.dwFileAttributes = 0x40
        return 1

    native = _offline_native_table(GetFileInformationByHandle=get_info)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.pinned_image_info(77)
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_DEVICE"
    assert caught.value.safe_retry is False


def _field_offset(structure, name, probe=0x5A4B3A29):
    """Where one DWORD field really sits in the ABI struct, byte-probed."""
    item = structure()
    ctypes.memset(ctypes.addressof(item), 0, ctypes.sizeof(item))
    setattr(item, name, probe)
    raw = ctypes.string_at(ctypes.addressof(item), ctypes.sizeof(item))
    return raw.index(struct.pack("<I", probe))


def test_the_by_handle_information_struct_matches_winbase_h():
    structure = adm._ByHandleFileInformation
    # a FILETIME is TWO DWORDs: a 64-bit field would force 8-byte alignment on a
    # 4-byte-aligned Win32 struct and read every later field out of a timestamp
    assert [ftype for _name, ftype in structure._fields_] == [ctypes.c_uint32] * 13
    assert ctypes.sizeof(structure) == 52
    assert _field_offset(structure, "dwFileAttributes") == 0
    assert _field_offset(structure, "ftCreationTimeLow") == 4
    assert _field_offset(structure, "ftLastWriteTimeLow") == 20
    assert _field_offset(structure, "dwVolumeSerialNumber") == 28
    assert _field_offset(structure, "nNumberOfLinks") == 40
    assert adm._filetime_100ns(0xDC104A3F, 0x01DC) == (0x01DC << 32) | 0xDC104A3F
    native = _offline_native_table(GetFileInformationByHandle=lambda *_a: 1,
                                   LocalFree=lambda _h: None, GetLastError=lambda: 0)
    assert native._fn["GetFileInformationByHandle"].argtypes == [
        ctypes.c_void_p, ctypes.POINTER(adm._ByHandleFileInformation)]
    assert len(native._fn["LocalFree"].argtypes) == 1


_SELF_RELATIVE_SD = (struct.pack("<BBHIIII", 1, 0, 0x8000, 20, 20, 0, 0)
                     + bytes([1, 1, 0, 0, 0, 0, 0, 5]) + struct.pack("<I", 18))


def _descriptor_table(*, status=0, write_pointer=True, freed=None):
    """One handle-based descriptor query, every answer chosen by the test."""
    from comsol_mcp import _windows_t037_native as native_api
    seen = {}
    buffer = ctypes.create_string_buffer(_SELF_RELATIVE_SD, len(_SELF_RELATIVE_SD))
    address = ctypes.addressof(buffer)

    def get_security_info(handle, object_type, information, owner, group, dacl, sacl,
                          descriptor):
        seen["args"] = (handle, object_type, information, owner, group, dacl, sacl)
        if write_pointer:
            descriptor._obj.value = address
        return status

    def get_control(descriptor, control_out, sacl_present):
        control_out._obj.value = 0x8000
        sacl_present._obj.value = 0
        return 1

    def local_free(descriptor):
        seen.setdefault("frees", []).append(descriptor.value)
        return freed

    table = {}
    for _dll, _export, key in adm.ADMISSION_NATIVE_EXPORTS:
        table[key] = lambda *_args: 0
    table.update(GetSecurityInfo=get_security_info,
                 GetSecurityDescriptorControl=get_control,
                 GetSecurityDescriptorLength=lambda _d: len(_SELF_RELATIVE_SD),
                 MakeSelfRelativeSD=lambda *_a: 0,
                 LocalFree=local_free, GetLastError=lambda: 0)
    return {"seen": seen, "address": address, "table": table, "sd": buffer,
            "digest": native_api.canonical_security_descriptor_sha256(
                _SELF_RELATIVE_SD)}


def test_the_descriptor_query_is_the_eight_slot_getsecurityinfo():
    probe = _descriptor_table(status=5, write_pointer=False)
    native = adm.WindowsAdmissionNative(fn=probe["table"])
    before = len(adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.pinned_image_security_sha256(77)
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN"
    # EIGHT slots, and the SACL slot is separate from the returned descriptor: a
    # seven-argument call would hand the answer pointer to the SACL slot
    assert probe["seen"]["args"] == (77, adm.SE_FILE_OBJECT,
                                     adm.OWNER_GROUP_DACL_QUERY,
                                     None, None, None, None)
    assert probe["seen"].get("frees") in (None, []), "nothing was allocated to free"
    assert len(adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS) == before
    assert len(native._fn["GetSecurityInfo"].argtypes) == 8


def test_a_refused_descriptor_query_that_wrote_a_pointer_retains_it():
    probe = _descriptor_table(status=5, write_pointer=True)
    native = adm.WindowsAdmissionNative(fn=probe["table"])
    before = len(adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.pinned_image_security_sha256(77)
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN"
    retained = adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS
    assert len(retained) == before + 1 and retained[-1] == probe["address"]
    assert probe["seen"].get("frees") in (None, []), "an unproven block is never freed"


def test_the_descriptor_digest_travels_with_a_proven_release():
    probe = _descriptor_table(status=0, write_pointer=True, freed=None)
    native = adm.WindowsAdmissionNative(fn=probe["table"])
    assert native.pinned_image_security_sha256(77) == probe["digest"]
    assert probe["seen"]["frees"] == [probe["address"]]


def test_a_refused_release_fences_even_though_the_digest_hashed():
    probe = _descriptor_table(status=0, write_pointer=True, freed=0x9999)
    native = adm.WindowsAdmissionNative(fn=probe["table"])
    before = len(adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.pinned_image_security_sha256(77)
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN"
    assert "LocalFree" in caught.value.message
    retained = adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS
    assert len(retained) == before + 1 and retained[-1] == probe["address"]
    # exactly ONE release attempt: a refused free is never handed back
    assert probe["seen"]["frees"] == [probe["address"]]


def test_a_raising_release_is_retained_and_answered_unknown():
    probe = _descriptor_table(status=0, write_pointer=True)

    def boom(descriptor):
        probe["seen"].setdefault("frees", []).append(descriptor.value)
        raise RuntimeError("LocalFree exploded")

    probe["table"]["LocalFree"] = boom
    native = adm.WindowsAdmissionNative(fn=probe["table"])
    before = len(adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.pinned_image_security_sha256(77)
    assert caught.value.code == "ADMISSION_OWNER_PIN_IMAGE_SECURITY_UNKNOWN"
    retained = adm._ADMISSION_UNPROVEN_NATIVE_ALLOCATIONS
    assert len(retained) == before + 1 and retained[-1] == probe["address"]
    assert probe["seen"]["frees"] == [probe["address"]]



def test_a_refused_close_of_the_client_handle_is_retained_and_never_retried():
    native = _offline_native_table(CreateFileW=lambda *_a: 42,
                                   GetLastError=lambda: 5)
    with pytest.raises(adm.ServiceAdmissionUnknown) as caught:
        native.close_admission_channel(42)
    assert caught.value.code == "ADMISSION_HANDLE_CLOSE_UNKNOWN"
    retained = native.unknown_close_retained
    assert len(retained) == 1 and retained[0]["label"] == "admission channel"
    assert retained[0]["retried"] is False
