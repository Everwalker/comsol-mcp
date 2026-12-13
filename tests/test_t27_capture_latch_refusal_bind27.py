"""T27 bind27 regression: capture-step latch-refusal audit verified through
the real OperationStore and the public solver_log_read reader.

Offline stand-ins only: real OperationStore, real Worker gate methods, and a
scripted transport. No COMSOL, no Worker process, no network, no solve. The
same assertions run unchanged against the frozen a8eb8883 baseline and the
candidate, with no capability branching and no source-hash binding.

Negative controls kept explicit: an earlier request with an unresolved reply
inside the same witness, a proven dispatched run whose disable is then
refused, normal completion without any latch, other local refusals that are
not latch replays, an event-store write failure, and an externally rebound
scratch directory. The overall stage and the overall native-dispatch claim
must stay at their baseline values in every shape; only capture-step fields
may carry the refusal.

Association limits are asserted as behaviour. A latched reply never produces
a claim about the prior request's dispatch stage, whatever bare markers it
carries, and never produces a claim about which prior request it came from.
The reply shapes that cannot be decided from the reply alone are driven
explicitly: an explicit post_dispatch marker, one post_dispatch=False marker
alongside an execution-state-unknown bit, contradictory markers, a latched
answer carrying a different wrk-shaped id, and a caller-supplied id in the
default wrk-uuid shape. Each control also asserts the capture-step fields the
candidate does publish, so a control cannot pass on a tree with no refusal
audit at all.

The Worker request rows these controls inspect live in the Worker
request-event stream that the stand-in keeps in memory. They are not written
into the OperationStore that the public reader queries, so no test here
claims that a public read joins a capture event to an original request row.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

import pytest

from comsol_mcp import _g3_solver_ops
from comsol_mcp import _java_worker as jw
from comsol_mcp._comsol_progress_capture import ComsolProgressCapture
from comsol_mcp._domain_outcome import witness_scope
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore

MODEL_REF = {
    "session_id": "session-1", "model_tag": "model-1", "server_instance_id": "server-1",
    "worker_generation": 3,
}

RUN_REPLY_UNKNOWN = {
    "ok": False,
    "status": "FAILED",
    "type": "call",
    "failure": {
        "ok": False,
        "code": "ENGINE_CALL_FAILED",
        "message": "FlException: raw engine argument text must never be echoed",
        "execution_state_unknown": True,
        "cause_chain": [
            {"type": "com.comsol.util.exceptions.FlException",
             "message": "Parameter_names_not_consistent_with_number_of_parameter_lists"},
        ],
    },
}

RUN_REPLY_KNOWN = {
    "ok": False,
    "status": "FAILED",
    "type": "call",
    "failure": {"ok": False, "code": "ENGINE_CALL_FAILED",
                "execution_state_unknown": False},
}

MODEL_READ_REPLY_UNRESOLVED = {
    "ok": False,
    "status": "FAILED",
    "type": "modelutil",
    "code": "ENGINE_CALL_FAILED",
    "execution_state_unknown": True,
    "failure": {"ok": False, "code": "ENGINE_CALL_FAILED",
                "execution_state_unknown": True},
}

ENABLE_REFUSAL_REPLY = {
    "ok": False,
    "status": "FAILED",
    "type": "progress_log",
    "failure": {"ok": False, "code": "METHOD_REJECTED",
                "message": "SecurityException: METHOD_REJECTED",
                "execution_state_unknown": False, "post_dispatch": False,
                "safe_retry": False, "allowlist_rejected": True,
                "pre_invocation_refusal": True, "cause_chain": []},
}

# The real code the Worker builds for a serialization-stage unknown in
# _java_worker._unknown_worker_serialization_error. This audit keeps only a
# fixed subset of protocol codes, so this real code is projected rather than
# preserved. The assertions below use literal expected values, with no import
# of any candidate-only symbol.
REAL_SERIALIZATION_UNKNOWN_CODE = "WORKER_REQUEST_SERIALIZATION_FAILED"


def enable_reply(path, request_id):
    return {"ok": True, "status": "SUCCEEDED", "type": "progress_log",
            "request_id": request_id,
            "result": {"active": True, "disabled": False, "path": path}}


def disable_reply(request_id):
    return {"ok": True, "status": "SUCCEEDED", "type": "progress_log",
            "request_id": request_id, "result": {"active": False, "disabled": True}}


class FakeClient:
    def __init__(self, worker):
        self.worker = worker

    def set_progress_log(self, path, **kwargs):
        reply = self.worker.submit("progress_log", {"path": path}, **kwargs)
        if reply.get("status") != "SUCCEEDED" or reply.get("ok") is not True:
            raise jw.JavaWorkerError("Worker progress-log request was not confirmed",
                                     reply=reply)
        result = reply.get("result")
        if not isinstance(result, dict):
            raise jw.JavaWorkerError("Worker returned an invalid progress-log receipt")
        return result


class FakeWorker:
    """Real gate methods over a scripted transport.

    submit reproduces the production ordering: the unknown latch is consulted
    first and only then is the submitted request event emitted; an unresolved
    correlated reply latches the identical error object that later submits
    replay before any event. mismatched_reply_id answers a request with a
    different wrk-shaped id, which production treats as unresolved and latches
    without a usable correlation for the answering reply.
    """

    operation_context = jw.PersistentJavaWorker.operation_context
    _latch_operation_unknown = jw.PersistentJavaWorker._latch_operation_unknown
    _raise_if_operation_unknown = jw.PersistentJavaWorker._raise_if_operation_unknown
    _emit_request_event = jw.PersistentJavaWorker._emit_request_event

    def __init__(self, script=None, raise_on_progress_enable=False,
                 mismatched_reply_id=False):
        self.script = list(script or [])
        self.raise_on_progress_enable = raise_on_progress_enable
        self.mismatched_reply_id = mismatched_reply_id
        self.request_events = []
        self._operation_context = threading.local()
        self._on_request_event = self.request_events.append
        self._progress_active = False
        self._sequence = 0
        self._coupled_admission_owner = None

    def client(self):
        return FakeClient(self)

    def scripted(self, kind, payload):
        self._sequence += 1
        request_id = "wrk-fake-%02d" % self._sequence
        if kind == "progress_log":
            path = payload.get("path")
            if path is None:
                if not self._progress_active:
                    return {"ok": False, "status": "FAILED", "type": "progress_log",
                            "request_id": request_id, "code": "INVALID_REQUEST",
                            "message": "there is no active progress capture to stop",
                            "failure": {"ok": False, "code": "INVALID_REQUEST",
                                        "capture_dispatched": False}}
                self._progress_active = False
                return disable_reply(request_id)
            if self._refuse_enable:
                return dict(ENABLE_REFUSAL_REPLY)
            if self._progress_active:
                return {"ok": False, "status": "FAILED", "type": "progress_log",
                        "request_id": request_id,
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": "another progress capture is active or unresolved",
                        "post_dispatch": True, "execution_state_unknown": True,
                        "safe_retry": False,
                        "failure": {"ok": False, "code": "EXECUTION_STATE_UNKNOWN",
                                    "post_dispatch": True,
                                    "execution_state_unknown": True,
                                    "safe_retry": False}}
            self._progress_active = True
            return enable_reply(str(path), request_id)
        if not self.script:
            raise AssertionError("no scripted reply left for " + kind)
        return dict(self.script.pop(0))

    @property
    def _refuse_enable(self):
        return bool(self.script and self.script[0].get("type") == "progress_log")

    def submit(self, kind, payload, request_id=None, **kwargs):
        self._raise_if_operation_unknown()
        if kind not in {"call", "modelutil", "progress_log"}:
            raise AssertionError("unexpected kind " + kind)
        if (self.raise_on_progress_enable and kind == "progress_log"
                and payload.get("path") is not None):
            # Mirrors _enter_worker_submission refusing admission before
            # any request event is emitted.
            raise jw.JavaWorkerError("Worker submission overlapped handle release",
                                     reply={"ok": False, "status": "FAILED",
                                            "code": "HANDLE_RELEASE_IN_PROGRESS",
                                            "source_operation_dispatched": False,
                                            "safe_retry": True})
        identifier = request_id or f"wrk-{uuid.uuid4()}"
        self._emit_request_event("submitted", request_id=identifier, kind=kind,
                                 payload=dict(payload))
        scripted = dict(self.scripted(kind, payload))
        reply = {**scripted, "request_id": identifier, "type": kind}
        if self.mismatched_reply_id and kind != "progress_log":
            # Only the run answer is corrupted, so the progress-log handshake
            # stays correlated and the latch still comes from the run reply.
            reply["request_id"] = f"wrk-{uuid.uuid4()}"
        unresolved = jw._task_reply_unresolved(reply, identifier, kind)
        observed = dict(reply)
        if unresolved:
            observed.update(execution_state_unknown=True, safe_retry=False)
        self._emit_request_event("observed", request_id=identifier, kind=kind,
                                 payload=dict(payload),
                                 status="UNKNOWN" if unresolved else reply.get("status", ""),
                                 reply=copy.deepcopy(observed))
        if unresolved:
            self._latch_operation_unknown(jw.JavaWorkerError(
                "Worker request returned an unresolved reply", reply=observed))
            return observed
        return reply

    def phases(self, kind):
        return [event["phase"] for event in self.request_events if event["kind"] == kind]


class FailingEventStore(OperationStore):
    """Real OperationStore whose add_event fails for exactly one event name."""

    def __init__(self, path, failing_event):
        super().__init__(path)
        self._failing_event = failing_event

    def add_event(self, job_id, event, metadata=None):
        if event == self._failing_event:
            raise RuntimeError("synthetic durable event-store failure")
        return super().add_event(job_id, event, metadata)


def new_env_root():
    root = Path(tempfile.mkdtemp(prefix="t27-bind27-", dir="/private/tmp"))
    os.chmod(root, 0o700)
    return root


def remove_root(root):
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), 0o600)
            os.unlink(os.path.join(dirpath, name))
        for name in dirnames:
            os.rmdir(os.path.join(dirpath, name))
    os.rmdir(root)


def bound_job(store: OperationStore) -> tuple[dict, dict]:
    execution = {
        "project_id": "project-1", "session_id": "session-1", "model_ref": MODEL_REF,
        "expected_revision": 7, "request_id": "request-1",
    }
    metadata = {"operation": "study.run", "arguments": {}, "execution": execution}
    record, reused = store.begin(
        request_id="request-1", idempotency_key="idempotency-1", request_hash="a" * 64,
        operation="study.run", metadata=metadata,
    )
    assert reused is False
    store.update_job(record["job_id"], "RUNNING")
    return record, execution


def read_all_events(store: OperationStore, job_id: str):
    first = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": job_id, "limit": 2})
    events = list(first["events"])
    cursor = first["next_cursor"]
    while cursor:
        page = _g3_solver_ops.solver_log_read(store, "project-1",
                                              {"job_id": job_id, "cursor": cursor})
        events.extend(page["events"])
        cursor = page["next_cursor"]
    final = _g3_solver_ops.solver_log_read(store, "project-1",
                                           {"job_id": job_id, "limit": 1000})
    return final, events


def named_meta(events, name):
    return [row["metadata"] for row in events if row["event"] == name]


def run_capture(worker, store: OperationStore, project_root: Path,
                body, before=None):
    project_root.mkdir(mode=0o700)
    record, execution = bound_job(store)
    capture = ComsolProgressCapture(
        worker, store, project_root, operation_id=record["operation_id"],
        operation="study.run", execution=execution, model_ref=MODEL_REF,
        model_revision=7,
    )
    error = None
    with witness_scope():
        try:
            if before is not None:
                before(worker)
            with capture:
                body(worker, capture)
        except BaseException as exc:
            error = exc
    return record, capture, error


def unknown_run_body(worker, capture):
    reply = worker.submit("call", {"method": "run"})
    assert reply["status"] == "FAILED"
    assert reply["execution_state_unknown"] is True
    raise ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        "COMSOL run outcome is unknown; the operation stops without further Worker calls",
        stage="post_dispatch",
    )


def known_run_body(worker, capture):
    reply = worker.submit("call", {"method": "run"})
    assert reply["status"] == "FAILED"
    Path(capture.log_path).write_bytes(b"   3 % - study 1\n")


def earlier_unknown_probe(worker):
    with worker.operation_context("op-earlier-probe"):
        reply = worker.submit("modelutil", {"method": "getComsolVersion"})
    assert reply["execution_state_unknown"] is True


def test_disable_refusal_after_dispatched_run_is_queryable_and_overall_stays_baseline():
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")
        worker = FakeWorker([RUN_REPLY_UNKNOWN])
        record, capture, error = run_capture(worker, store, root / "project",
                                             unknown_run_body)
        assert isinstance(error, ExecutionContractError)
        assert error.code == "EXECUTION_STATE_UNKNOWN"
        # The gate still blocks the disable: the original failure is intact.
        assert worker.phases("progress_log") == ["submitted", "observed"]
        assert len(worker.request_events) == 4

        final, events = read_all_events(store, record["job_id"])
        failed = named_meta(events, "COMSOLProgressCaptureFailed")
        assert len(failed) == 1
        event = failed[0]
        assert event["failure_step"] == "disable"
        assert event["cause_type"] == "JavaWorkerError"
        assert event["worker_sink_state"] == "UNKNOWN"
        assert event["cleanup_verified"] is False
        assert event["residual_status"] == "UNKNOWN"
        # Overall claims keep the baseline conservative values.
        assert event["native_operation_dispatched"] is True
        # Capture-step refusal facts are durable and publicly queryable.
        assert event["refusal_reason"] == "operation_unknown_latch"
        assert event["disable_dispatched"] is False
        assert event["original_error_code"] == "ENGINE_CALL_FAILED"
        assert event["original_execution_state_unknown"] is True
        assert event["scratch_state"] == "UNKNOWN"
        # Nothing here claims which prior request the latch came from or what
        # stage that request reached; the capture publishes no stage or
        # request-id field in any shape.
        for carrier_name, carrier in (("event", event), ("details", error.details),
                                      ("wire", error.as_dict()["details"])):
            assert "original_error_stage" not in carrier, carrier_name
            assert "latch_source_request_id" not in carrier, carrier_name
        # The prior run's own request rows stay in the Worker request-event
        # stream for an auditor to inspect; this test does not claim the
        # public OperationStore read returns them.
        assert worker.phases("call") == ["submitted", "observed"]

        assert error.stage == "post_dispatch"
        assert error.details["native_operation_dispatched"] is True
        assert error.details["cleanup_attempted"] is False
        assert error.details["refusal_reason"] == "operation_unknown_latch"
        assert error.details["disable_dispatched"] is False
        assert error.details["original_error_code"] == "ENGINE_CALL_FAILED"
        assert error.details["capture_audit_persisted"] is True

        wire = error.as_dict()
        assert wire["details"]["original_error_code"] == "ENGINE_CALL_FAILED"

        # The failure stays an independent UNKNOWN fact for the reader.
        assert final["solver_output_log"]["status"] == "UNKNOWN"
        assert named_meta(events, "COMSOLProgressCaptureCompleted") == []

        # No raw exception text, engine message, or private path leaks.
        blob = json.dumps([row for row in events]) + json.dumps(wire)
        for needle in ("FlException", "Parameter_names_not_consistent",
                       "Worker request returned an unresolved reply", str(root)):
            assert needle not in blob
        assert scratch_dirs(root / "project") != []
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def scratch_dirs(root: Path):
    return sorted(name for name in os.listdir(root)
                  if name.startswith(".comsol-progress-"))


def test_enable_refusal_stays_local_with_prior_request_and_baseline_overall():
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")
        worker = FakeWorker([MODEL_READ_REPLY_UNRESOLVED, RUN_REPLY_UNKNOWN])
        record, capture, error = run_capture(worker, store, root / "project",
                                             unknown_run_body,
                                             before=earlier_unknown_probe)
        assert isinstance(error, ExecutionContractError)
        assert error.code == "EXECUTION_STATE_UNKNOWN"
        # The earlier real request and its unresolved reply stay visible, and
        # the refused enable produced no progress request of its own.
        assert worker.phases("modelutil") == ["submitted", "observed"]
        assert worker.phases("progress_log") == []

        _final, events = read_all_events(store, record["job_id"])
        activation = named_meta(events, "COMSOLProgressCaptureActivationUnknown")
        assert len(activation) == 1
        event = activation[0]
        assert event["refusal_reason"] == "operation_unknown_latch"
        assert event["enable_dispatched"] is False
        assert event["original_error_code"] == "ENGINE_CALL_FAILED"
        assert event["original_execution_state_unknown"] is True
        assert event["scratch_state"] == "UNKNOWN"
        # The refused enable names no prior request and no prior stage, even
        # though an earlier request with an unresolved reply really happened
        # inside the same witness.
        for carrier_name, carrier in (("event", event), ("details", error.details)):
            assert "original_error_stage" not in carrier, carrier_name
            assert "latch_source_request_id" not in carrier, carrier_name
        assert worker.phases("modelutil") == ["submitted", "observed"]
        assert named_meta(events, "COMSOLProgressCaptureActivated") == []

        # Overall stage and dispatch claim keep their baseline values.
        assert error.stage == "post_dispatch"
        assert error.details["native_operation_dispatched"] is True
        assert error.details["partial_change"] is True
        assert error.details["enable_dispatched"] is False
        assert error.details["refusal_reason"] == "operation_unknown_latch"
        assert error.details["capture_audit_persisted"] is True

        blob = json.dumps(events) + json.dumps(error.as_dict())
        assert "FlException" not in blob
        assert "Parameter_names_not_consistent" not in blob
        assert scratch_dirs(root / "project") != []
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def test_no_latch_completion_has_no_refusal_fields_and_cleans_scratch():
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")
        worker = FakeWorker([RUN_REPLY_KNOWN])
        record, capture, error = run_capture(worker, store, root / "project",
                                             known_run_body)
        assert error is None
        final, events = read_all_events(store, record["job_id"])
        completed = named_meta(events, "COMSOLProgressCaptureCompleted")
        assert len(completed) == 1
        assert completed[0]["cleanup_verified"] is True
        for row in events:
            assert "refusal_reason" not in row["metadata"]
            assert "capture_audit_persisted" not in row["metadata"]
        assert final["solver_output_log"]["status"] == "CAPTURED"
        assert scratch_dirs(root / "project") == []
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def test_other_local_refusals_keep_baseline_shape_without_refusal_fields():
    for mode in ("refusal_reply", "submit_raises"):
        root = new_env_root()
        store = None
        try:
            store = OperationStore(root / "operations.sqlite")
            if mode == "refusal_reply":
                worker = FakeWorker([dict(ENABLE_REFUSAL_REPLY)])
            else:
                worker = FakeWorker([], raise_on_progress_enable=True)
            _record, capture, error = run_capture(worker, store, root / "project",
                                                  unknown_run_body)
            assert isinstance(error, ExecutionContractError)
            assert error.code == "EXECUTION_STATE_UNKNOWN"
            # Not a same-object latch replay: no refusal classification, and
            # the baseline description and stage stay exactly as before.
            assert "refusal_reason" not in error.details
            assert "capture_audit_persisted" not in error.details
            assert error.stage == "post_dispatch"
            assert error.details["native_operation_dispatched"] is True
            if mode == "refusal_reply":
                assert error.details["cause_type"] == "JavaWorkerError"
            else:
                assert error.details["cause_type"] == "JavaWorkerError"
            assert scratch_dirs(root / "project") != []
        finally:
            if store is not None:
                store.close()
            remove_root(root)


def test_event_store_write_failure_marks_audit_persistence_unknown():
    root = new_env_root()
    store = None
    try:
        store = FailingEventStore(root / "operations.sqlite",
                                  "COMSOLProgressCaptureFailed")
        worker = FakeWorker([RUN_REPLY_UNKNOWN])
        record, capture, error = run_capture(worker, store, root / "project",
                                             unknown_run_body)
        assert isinstance(error, ExecutionContractError)
        assert error.code == "EXECUTION_STATE_UNKNOWN"
        assert worker.phases("progress_log") == ["submitted", "observed"]
        assert error.details["refusal_reason"] == "operation_unknown_latch"
        assert error.details["disable_dispatched"] is False
        assert error.details["capture_audit_persisted"] is False
        _final, events = read_all_events(store, record["job_id"])
        assert named_meta(events, "COMSOLProgressCaptureFailed") == []
        assert named_meta(events, "COMSOLProgressCaptureRequested")
        assert scratch_dirs(root / "project") != []
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def test_rebound_scratch_identity_stays_unknown_and_untouched():
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")

        def body(worker, capture):
            reply = worker.submit("call", {"method": "run"})
            assert reply["execution_state_unknown"] is True
            scratch = capture.scratch
            os.unlink(Path(scratch, "progress.log"))
            os.rmdir(scratch)
            os.mkdir(scratch, 0o700)
            Path(scratch, "foreign.bin").write_bytes(b"foreign")
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "COMSOL run outcome is unknown; the operation stops without further Worker calls",
                stage="post_dispatch",
            )

        worker = FakeWorker([RUN_REPLY_UNKNOWN])
        record, capture, error = run_capture(worker, store, root / "project", body)
        assert isinstance(error, ExecutionContractError)
        _final, events = read_all_events(store, record["job_id"])
        failed = named_meta(events, "COMSOLProgressCaptureFailed")
        assert len(failed) == 1
        # The capture never claims the original scratch is still present, and
        # it never removes or renames the rebound foreign entry.
        assert failed[0]["scratch_state"] == "UNKNOWN"
        assert failed[0]["residual_status"] == "UNKNOWN"
        assert Path(root / "project", scratch_dirs(root / "project")[0], "foreign.bin").read_bytes() == b"foreign"
    finally:
        if store is not None:
            store.close()
        remove_root(root)

def disable_refusal_case(reply_entry, *, mismatched_reply_id=False):
    """Drive the real capture into a disable latch refusal and read back."""
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")
        worker = FakeWorker([dict(reply_entry)], mismatched_reply_id=mismatched_reply_id)

        def body(worker_, capture):
            reply = worker_.submit("call", {"method": "run"})
            assert reply["execution_state_unknown"] is True
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "COMSOL run outcome is unknown; the operation stops without further Worker calls",
                stage="post_dispatch",
            )

        record, capture, error = run_capture(worker, store, root / "project", body)
        assert isinstance(error, ExecutionContractError)
        assert error.code == "EXECUTION_STATE_UNKNOWN"
        _final, events = read_all_events(store, record["job_id"])
        failed = named_meta(events, "COMSOLProgressCaptureFailed")
        assert len(failed) == 1
        wire = error.as_dict()
        blob = json.dumps(events) + json.dumps(wire)
        return failed[0], error, worker, wire, blob
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def assert_local_refusal_facts(event, error, wire):
    """The local same-object latch facts stay; no stage or prior-request claim.

    Every shape below asserts these fields so a control cannot pass on a tree
    that publishes no latch-refusal audit at all.
    """
    assert event["refusal_reason"] == "operation_unknown_latch"
    assert event["disable_dispatched"] is False
    assert event["scratch_state"] == "UNKNOWN"
    assert error.details["refusal_reason"] == "operation_unknown_latch"
    assert error.details["disable_dispatched"] is False
    assert error.stage == "post_dispatch"
    assert error.details["native_operation_dispatched"] is True
    for carrier_name, carrier in (("event", event), ("details", error.details),
                                  ("wire", wire["details"])):
        assert "original_error_stage" not in carrier, carrier_name
        assert "latch_source_request_id" not in carrier, carrier_name


def test_explicit_post_dispatch_marker_makes_no_stage_claim():
    entry = dict(RUN_REPLY_UNKNOWN)
    entry["failure"] = {**RUN_REPLY_UNKNOWN["failure"], "post_dispatch": True}
    event, error, _worker, wire, _blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)
    assert event["original_error_code"] == "ENGINE_CALL_FAILED"
    assert event["original_execution_state_unknown"] is True


def test_single_false_marker_with_unknown_state_makes_no_stage_claim():
    # A latched reply with one false marker next to an unknown bit is not
    # proof of a pre-dispatch refusal. The Worker itself only proves a
    # pre-dispatch refusal when every marker at every level is exactly False
    # and no structured UNKNOWN signal is present, so the very reply the
    # capture latches here would not prove a pre-dispatch stage for the
    # Worker either.
    entry = dict(RUN_REPLY_UNKNOWN)
    entry["failure"] = {**RUN_REPLY_UNKNOWN["failure"], "post_dispatch": False}
    assert jw._pre_dispatch_refusal_markers(entry) is False
    event, error, _worker, wire, _blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)
    assert event["original_error_code"] == "ENGINE_CALL_FAILED"


def test_contradictory_dispatch_markers_make_no_stage_claim():
    entry = dict(RUN_REPLY_UNKNOWN)
    entry["post_dispatch"] = False
    entry["failure"] = {**RUN_REPLY_UNKNOWN["failure"], "post_dispatch": True}
    event, error, _worker, wire, _blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)


def test_latched_reply_with_a_mismatched_id_makes_no_association_claim():
    # An answer carrying a different wrk-shaped id is unresolved and gets
    # latched, and its id is not a usable reference for the request it
    # answers. That id must not be published as an association.
    entry = dict(RUN_REPLY_UNKNOWN)
    event, error, worker, wire, _blob = disable_refusal_case(entry, mismatched_reply_id=True)
    assert_local_refusal_facts(event, error, wire)
    assert worker.phases("call") == ["submitted", "observed"]
    observed = next(row for row in worker.request_events
                    if row["kind"] == "call" and row["phase"] == "observed")
    answered_id = observed["reply"]["request_id"]
    assert answered_id != observed["request_id"]
    assert answered_id not in json.dumps([event])
    assert answered_id not in json.dumps(wire)


def test_caller_supplied_default_shaped_id_is_not_a_claimed_association():
    # The Worker takes a caller-supplied request id as-is and only falls back
    # to the wrk-uuid shape, so the shape proves neither who generated the id
    # nor that any durable row exists for it.
    supplied_id = "wrk-11111111-2222-4222-8222-333333333333"
    root = new_env_root()
    store = None
    try:
        store = OperationStore(root / "operations.sqlite")
        worker = FakeWorker([dict(RUN_REPLY_UNKNOWN)])

        def body(worker_, capture):
            reply = worker_.submit("call", {"method": "run"}, request_id=supplied_id)
            assert reply["execution_state_unknown"] is True
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "COMSOL run outcome is unknown; the operation stops without further Worker calls",
                stage="post_dispatch",
            )

        record, capture, error = run_capture(worker, store, root / "project", body)
        assert isinstance(error, ExecutionContractError)
        _final, events = read_all_events(store, record["job_id"])
        failed = named_meta(events, "COMSOLProgressCaptureFailed")
        assert len(failed) == 1
        event = failed[0]
        assert event["refusal_reason"] == "operation_unknown_latch"
        assert event["disable_dispatched"] is False
        assert event["original_error_code"] == "ENGINE_CALL_FAILED"
        assert event["scratch_state"] == "UNKNOWN"
        assert "latch_source_request_id" not in event
        assert "original_error_stage" not in event
        assert error.details["capture_audit_persisted"] is True
        assert supplied_id not in json.dumps(events)
        assert supplied_id not in json.dumps(error.as_dict())
    finally:
        if store is not None:
            store.close()
        remove_root(root)


def test_untrusted_code_is_mapped_and_never_echoed():
    # A shaped but untrusted code slot (for example a corrupted reply carrying
    # a private token) maps to UNRECOGNIZED and never reaches a durable event
    # or the error wire projection.
    entry = dict(RUN_REPLY_UNKNOWN)
    entry["failure"] = {**RUN_REPLY_UNKNOWN["failure"], "code": "USER_PRIVATE_VALUE_42"}
    event, error, _worker, wire, blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)
    assert event["original_error_code"] == "UNRECOGNIZED"
    assert wire["details"]["original_error_code"] == "UNRECOGNIZED"
    assert "USER_PRIVATE_VALUE_42" not in blob
    assert event["original_execution_state_unknown"] is True


def test_real_worker_serialization_code_projects_to_unrecognized():
    # The Worker builds WORKER_REQUEST_SERIALIZATION_FAILED for a
    # serialization-stage unknown. That real code sits outside this audit's
    # fixed code set, so it projects to UNRECOGNIZED and the audit keeps no
    # description of it. That fixed set is a deliberate subset, and the
    # audit cannot claim that any original error code is preserved.
    entry = {"ok": False, "status": "FAILED", "type": "call",
             "code": REAL_SERIALIZATION_UNKNOWN_CODE,
             "failure": {"ok": False, "code": REAL_SERIALIZATION_UNKNOWN_CODE,
                         "message": "the request frame was never written",
                         "execution_state_unknown": True}}
    event, error, _worker, wire, blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)
    assert event["original_error_code"] == "UNRECOGNIZED"
    assert REAL_SERIALIZATION_UNKNOWN_CODE not in blob
    assert event["original_execution_state_unknown"] is True


def test_allow_listed_serialization_code_is_preserved():
    entry = {"ok": False, "status": "FAILED", "type": "call",
             "code": "SERIALIZATION_FAILED",
             "failure": {"ok": False, "code": "SERIALIZATION_FAILED",
                         "message": "the request frame was never written",
                         "execution_state_unknown": True}}
    event, error, _worker, wire, _blob = disable_refusal_case(entry)
    assert_local_refusal_facts(event, error, wire)
    assert event["original_error_code"] == "SERIALIZATION_FAILED"
    assert wire["details"]["original_error_code"] == "SERIALIZATION_FAILED"

