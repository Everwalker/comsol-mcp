"""model.list may only publish a dispatch stage it can attest for THIS request (T33).

The baseline wrapped every ModelUtil.tags() read failure as ENGINE_UNRESPONSIVE
with stage=pre_dispatch, which invites replaying a request that may already have
run.  The opposite error is just as wrong: an UNKNOWN stamped by the Worker does
not show that the current tags frame left the process.  ``_java_worker.py``
re-raises the first UNKNOWN already latched for an operation
(``_raise_if_operation_unknown``, :2711-2743, called at :2790) before the current
frame is serialized or written (:2412-2437), and its ``transport_stage`` only ever
says how far some submit got locally - ``reply_read`` means a local write and flush
returned, not that the Worker received, parsed or ran a frame.  So an unattested
cause keeps EXECUTION_STATE_UNKNOWN and safe_retry=false while naming no stage,
and an explicit refusal keeps its own proven stage.

No OS process, socket or engine is involved.  Causes come from the production
producers, and the latch-replay negative control drives the production latch and
re-raise helpers on a never-connected PersistentJavaWorker instance.
"""
from __future__ import annotations

import threading

import pytest

from comsol_mcp import _g3_managed_models as models
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp._java_worker import (
    JavaWorkerError,
    JavaWorkerTimeout,
    PersistentJavaWorker,
    _unknown_worker_serialization_error,
    _unknown_worker_transport_error,
)

from tests.test_g3_managed_models import _args, env  # env is the shared fixture

_CURRENT = {"request_id": "modelutil-current", "type": "modelutil"}


def _raised(environment, cause: BaseException) -> ExecutionContractError:
    environment["worker"]._client.tags = lambda: (_ for _ in ()).throw(cause)
    with pytest.raises(ExecutionContractError) as caught:
        models.list_models(environment["worker"], "", _args(environment["context"]))
    return caught.value


def _assert_unknown_without_stage(failure: ExecutionContractError, stage: str | None = None) -> dict:
    published = failure.as_dict()
    assert failure.code == "EXECUTION_STATE_UNKNOWN", published
    assert failure.safe_retry is False, published
    assert failure.stage is None, published
    assert "stage" not in published, published
    assert published["details"]["stage_evidence"] == "unbound", published
    assert "handed to the Worker" not in published["message"], published
    if stage is not None:
        assert published["details"]["unattributed_transport_stage"] == stage, published
    return published


def _latched_replay(transport_stage: str) -> JavaWorkerError:
    """Replay an earlier request's UNKNOWN through the production latch."""
    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._operation_context = threading.local()
    worker._operation_context.value = None
    earlier = _unknown_worker_transport_error({"request_id": "modelutil-earlier", "type": "modelutil"},
                                             stage=transport_stage, reason="transport_error")
    with worker.operation_context("op-t33-latch"):
        try:
            raise earlier
        except JavaWorkerError as exc:
            worker._latch_operation_unknown(exc)
    with worker.operation_context("op-t33-latch"):
        try:
            worker._raise_if_operation_unknown()
        except JavaWorkerError as replayed:
            assert replayed.reply.get("request_id") == "modelutil-earlier", replayed.reply
            assert replayed.reply.get("transport_stage") == transport_stage, replayed.reply
            return replayed
    raise AssertionError("production latch did not replay the earlier UNKNOWN")


def test_latched_replay_of_earlier_reply_read_gives_no_stage(env):
    """The counterexample: a stale reply_read UNKNOWN, current tags never written."""
    published = _assert_unknown_without_stage(_raised(env, _latched_replay("reply_read")), "reply_read")
    assert published["details"]["unattributed_request_id"] == "modelutil-earlier", published


def test_latched_replay_of_earlier_authentication_gives_no_stage(env):
    _assert_unknown_without_stage(_raised(env, _latched_replay("authentication")), "authentication")


def test_current_frame_local_write_then_lost_contact_gives_no_stage(env):
    """Positive control: reply_read is still only a local write/flush fact."""
    published = _assert_unknown_without_stage(
        _raised(env, _unknown_worker_transport_error(_CURRENT, stage="reply_read", reason="transport_error")),
        "reply_read")
    assert published["details"]["unattributed_request_id"] == "modelutil-current", published


def test_authentication_stage_is_not_a_stage_claim(env):
    cause = _unknown_worker_transport_error(_CURRENT, stage="authentication", reason="authentication_rejected")
    published = _assert_unknown_without_stage(_raised(env, cause), "authentication")
    assert published["details"]["unattributed_reason"] == "authentication_rejected", published


def test_serialization_stage_is_not_a_stage_claim(env):
    cause = _unknown_worker_serialization_error(_CURRENT, cause_type="TypeError", after_callback=False)
    published = _assert_unknown_without_stage(_raised(env, cause), "request_serialization")
    assert published["details"]["unattributed_reason"] == "request_serialization_failed", published


def test_request_write_stage_is_not_a_stage_claim(env):
    cause = _unknown_worker_transport_error(_CURRENT, stage="request_write", reason="transport_error")
    _assert_unknown_without_stage(_raised(env, cause), "request_write")


def test_timeout_after_local_write_gives_no_stage(env):
    cause = JavaWorkerTimeout(
        "RPC timeout; worker request may still be executing",
        reply={"status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
               "request_id": "modelutil-current", "type": "modelutil",
               "source_operation_dispatched": False, "transport_stage": "reply_read"})
    _assert_unknown_without_stage(_raised(env, cause), "reply_read")


def test_gate_stamped_unknown_without_transport_stage_is_not_invented(env):
    cause = JavaWorkerError("Worker request state is unknown")
    cause.reply = {"status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                   "request_id": "modelutil-current"}
    cause.execution_state_unknown = True
    published = _assert_unknown_without_stage(_raised(env, cause))
    assert "unattributed_transport_stage" not in published["details"], published


def test_proven_pre_dispatch_refusal_is_published_verbatim(env):
    """A refusal that already proved no dispatch keeps its own stage and retry bit."""
    cause = ExecutionContractError("ENGINE_UNRESPONSIVE", "no connected Worker exists",
                                   safe_retry=True, stage="pre_dispatch",
                                   details={"marker": "proven-before-dispatch"})
    failure = _raised(env, cause)
    assert failure is cause, failure.as_dict()
    published = failure.as_dict()
    assert published["code"] == "ENGINE_UNRESPONSIVE", published
    assert published["stage"] == "pre_dispatch", published
    assert published["safe_retry"] is True, published
    assert published["details"] == {"marker": "proven-before-dispatch"}, published


def test_validation_refusal_is_not_rewritten(env):
    failure = _raised(env, PreWriteRefusal("MODEL_LOCK_UNAVAILABLE", "another operation holds the model"))
    assert failure.as_dict()["code"] == "MODEL_LOCK_UNAVAILABLE"


def test_plain_cause_without_certification_declares_no_stage(env):
    failure = _raised(env, RuntimeError("endpoint vanished"))
    published = failure.as_dict()
    assert failure.code == "ENGINE_UNRESPONSIVE", published
    assert failure.safe_retry is False, published
    assert failure.stage is None, published
    assert "stage" not in published, published
    assert published["details"]["cause_type"] == "RuntimeError", published


def test_invalid_shape_still_reports_post_dispatch_unknown(env):
    """Baseline behaviour for a malformed tags reply is untouched."""
    env["worker"]._client.tags = lambda: {"not": "a list"}
    with pytest.raises(ExecutionContractError) as caught:
        models.list_models(env["worker"], "", _args(env["context"]))
    assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    assert caught.value.stage == "post_dispatch"
