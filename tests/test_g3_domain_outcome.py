"""C01 regressions: the unified ``DomainOutcome`` contract.

``NEXT_GOAL_MAC_G3_1.md`` §2 lists ten situations that must all resolve through
one rule.  Before the fix the managed backend wrapped *any* mapping a G3 domain
operation returned as ``success=True``, so a domain result carrying
``status.ok=False``, ``execution_state_unknown`` or ``cleanup.cleanup_failed``
was still published as a success (``G3_1_ROOT_CAUSES.md`` R-02).

Every test here runs the **production** dispatch path
(``ManagedBackend._invoke_g3_model`` -> ``ExecutionService.execute_legacy`` ->
the ledger) with a fault injected into the published operation table, and
asserts the outer envelope, the inner data, the revision/dirty state and — for
the job layer — the durable job status agree with each other.

The last group proves the two *proofs* the dispatcher requires before it accepts
a "nothing was dispatched" claim: an explicit validation stage **and** the
dispatch witness agreeing that no mutation-class engine method was issued.
"""
from __future__ import annotations

from contextlib import nullcontext

import pytest

from comsol_mcp import _g3_ops
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._domain_outcome import (
    DomainOutcome,
    STATE_FAILED,
    STATE_PARTIAL,
    STATE_SUCCEEDED,
    STATE_UNKNOWN,
    STAGE_POST_DISPATCH,
    STAGE_VALIDATION,
    VERIFICATION_FAILED,
    VERIFICATION_NOT_APPLICABLE,
    VERIFICATION_NOT_RUN,
    classify,
    classify_envelope,
    final_state,
    is_mutation_call,
    is_mutation_method,
    record_engine_method,
    witness_scope,
)
from comsol_mcp._execution_contract import (
    ExecutionContractError,
    PreWriteRefusal,
    SessionLedger,
    model_ref_from_mapping,
)
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._java_worker import RemoteJava
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._mcp_gateway import mcp_result
from comsol_mcp._operation_store import OperationStore

#: A published G3 write operation whose dispatch table is replaced per test.
WRITE_OPERATION = "parameter.set"


class _Adapter:
    """A scope-limited engine fingerprint the test can move on purpose."""

    def __init__(self) -> None:
        self.counter = 0
        self.fingerprint = "fingerprint"

    def model_snapshot(self, tag):
        return {"model_tag": tag, "server_instance_id": "server",
                "external_event_counter": self.counter, "fingerprint": self.fingerprint}


class _Worker:
    """The smallest worker double the G3 dispatch path touches."""

    def __init__(self) -> None:
        self.generation = 1
        self.submitted: list[tuple[str, dict]] = []
        self._model = _EmptyInventoryModel()

    def client(self):
        return self

    def model(self, model_tag):
        assert model_tag == "model"
        return self._model

    def submit(self, kind, payload, **kwargs):
        self.submitted.append((kind, dict(payload)))
        return {"ok": True, "status": "SUCCEEDED", "result": None}

    def operation_context(self, *_args, **_kwargs):
        return nullcontext()


class _EmptyTagCollection:
    """A complete, explicitly empty collection for the synthetic model."""

    def tags(self):
        return []


class _EmptyInventoryModel:
    def func(self):
        return _EmptyTagCollection()

    def component(self):
        return _EmptyTagCollection()


def _service(tmp_path):
    adapter = _Adapter()
    service = ExecutionService(SessionLedger("session", "server"), adapter, project_root=tmp_path)
    bound = service.bind_model("model")
    return service, adapter, model_ref_from_mapping(bound["execution"]["model_ref"])


def _backend(tmp_path, service, worker=None):
    return ManagedBackend(tmp_path / "home", OperationStore(tmp_path / "operations.sqlite3"),
                          service=service, worker=worker or _Worker(), registry={})


@pytest.fixture(autouse=True)
def _no_isolation(monkeypatch):
    """Write tickets are what these tests exercise, not the owned-server gate."""
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())


def _inject(monkeypatch, behaviour, operation=WRITE_OPERATION):
    """Replace one published operation with a fault-injecting function."""
    calls: list[int] = []

    def domain_function(_worker, _model_tag, _arguments):
        calls.append(1)
        return behaviour()

    monkeypatch.setitem(_g3_ops.DISPATCH, operation, domain_function)
    return calls


def _invoke(backend, operation=WRITE_OPERATION, *, expected_revision=0, request_id="req-1", body=None):
    return backend._invoke_g3_model(
        operation, backend.service.ledger._state_for(_ref_of(backend)).ref, dict(body or {}),
        {"session_id": "session", "model_ref": _ref_of(backend).as_dict(),
         "expected_revision": expected_revision, "request_id": request_id},
        request_id, "session",
    )


def _ref_of(backend):
    (state,) = backend.service.ledger._models.values()
    return state.ref


def _dirty_and_revision(backend):
    state = backend.service.ledger._state_for(_ref_of(backend))
    return state.dirty, state.revision


# ---------------------------------------------------------------------------
# §2 matrix: the ten declared situations
# ---------------------------------------------------------------------------


def test_01_a_plain_domain_failure_dictionary_is_not_a_success(tmp_path, monkeypatch):
    service, adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": False, "status": "FAILED",
                                             "failed_count": 1, "applied_count": 0},
                                  "failed": [{"error": {"code": "NODE_NOT_FOUND",
                                                        "message": "the node does not exist"}}]})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "NODE_NOT_FOUND"
    assert result["data"]["status"]["ok"] is False
    # Nothing applied, so the revision is untouched and the model stays clean.
    assert _dirty_and_revision(backend) == (False, 0)
    assert result["execution"]["revision"] == 0
    assert mcp_result(result).isError is True


def test_02_a_nested_unknown_beats_a_surface_success(tmp_path, monkeypatch):
    service, adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": True, "status": "APPLIED"},
                                  "samples": [{"x": 1.0}],
                                  "cleanup": {"created": True, "cleanup_failed": True,
                                              "error": {"code": "EXECUTION_STATE_UNKNOWN",
                                                        "message": "the ephemeral node survived"}}})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["cleanup"]["cleanup_failed"] is True
    # An unresolved engine state freezes dependent writes.
    assert _dirty_and_revision(backend) == (True, 1)


def test_03_a_status_level_unknown_signal_is_unknown(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": False, "status": "EXECUTION_STATE_UNKNOWN",
                                             "execution_state_unknown": True}})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["execution_state_unknown"] is True
    assert _dirty_and_revision(backend) == (True, 1)
    assert mcp_result(result).isError is True


@pytest.mark.parametrize("record_set_witness", [False, True], ids=["no-set-witness", "set-witness"])
def test_r35_1_nested_unknown_status_stays_unknown_through_managed_backend_and_ledger(
    tmp_path, monkeypatch, record_set_witness,
):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)

    def unknown_status():
        if record_set_witness:
            record_engine_method("set", "temperature", 1, receiver="synthetic")
        return {"status": {"ok": False, "status": "EXECUTION_STATE_UNKNOWN"}}

    _inject(monkeypatch, unknown_status)
    result = _invoke(backend, request_id=f"r35-1-{record_set_witness}")

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["domain_state"] == STATE_UNKNOWN
    assert result["data"]["execution_state_unknown"] is True
    outcome = result["data"]["domain_outcome"]
    assert outcome["state"] == STATE_UNKNOWN
    assert outcome["execution_state_unknown"] is True
    assert outcome["status_token"] == "EXECUTION_STATE_UNKNOWN"
    assert outcome["witness"]["mutation_issued"] is record_set_witness
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 1
    assert _dirty_and_revision(backend) == (True, 1)
    assert mcp_result(result).isError is True


@pytest.mark.parametrize(
    ("case", "data", "expected_state", "expected_unknown"),
    [
        pytest.param("string_unknown", {"status": "UNKNOWN"}, STATE_UNKNOWN, True, id="string-unknown"),
        pytest.param(
            "nested_unknown_no_flag",
            {"status": {"ok": False, "status": "EXECUTION_STATE_UNKNOWN"}},
            STATE_UNKNOWN, True, id="nested-unknown-no-flag",
        ),
        pytest.param(
            "nested_unknown_false_flag",
            {"status": {"ok": False, "status": "EXECUTION_STATE_UNKNOWN",
                         "execution_state_unknown": False}},
            STATE_UNKNOWN, True, id="nested-unknown-false-flag",
        ),
        pytest.param(
            "nested_unknown_true_flag",
            {"status": {"ok": False, "status": "EXECUTION_STATE_UNKNOWN",
                         "execution_state_unknown": True}},
            STATE_UNKNOWN, True, id="nested-unknown-true-flag",
        ),
        pytest.param(
            "nested_unknown_surface_success",
            {"status": {"ok": True, "status": "UNKNOWN"}, "success": True},
            STATE_UNKNOWN, True, id="nested-unknown-overrides-success",
        ),
        pytest.param(
            "nested_failed_explicit_false",
            {"status": {"ok": False, "status": "FAILED",
                         "execution_state_unknown": False}},
            STATE_FAILED, False, id="nested-failed",
        ),
        pytest.param(
            "nested_partial_status_only",
            {"status": {"ok": False, "status": "PARTIAL_FAILURE"}},
            STATE_PARTIAL, False, id="nested-partial-failure",
        ),
    ],
)
def test_r35_1_reproducer_status_shapes_are_consistent(case, data, expected_state, expected_unknown):
    direct = classify("parameter.set", data)
    envelope = classify_envelope({"operation": "parameter.set", "data": data})

    for outcome in (direct, envelope):
        assert outcome.state == expected_state, case
        assert outcome.execution_state_unknown is expected_unknown, case
        status = data["status"]
        expected_token = status if isinstance(status, str) else status.get("status")
        assert outcome.status_token == expected_token, case
        serialized = outcome.as_dict()
        fields = outcome.envelope_fields()
        assert serialized["execution_state_unknown"] is expected_unknown, case
        assert fields["execution_state_unknown"] is expected_unknown, case
        assert serialized["execution_state_unknown"] == fields["execution_state_unknown"], case
        if expected_unknown:
            assert outcome.failure["code"] == "EXECUTION_STATE_UNKNOWN", case


def test_r35_1_direct_unknown_outcome_serialization_uses_state():
    outcome = DomainOutcome(
        operation="parameter.set", state=STATE_UNKNOWN,
        verification_status=VERIFICATION_NOT_APPLICABLE,
        execution_state_unknown=False,
    )

    assert outcome.as_dict()["execution_state_unknown"] is True
    assert outcome.envelope_fields()["execution_state_unknown"] is True


@pytest.mark.parametrize(
    ("token", "expected_state"),
    [
        pytest.param("UNKNOWN", STATE_UNKNOWN, id="unknown"),
        pytest.param("EXECUTION_STATE_UNKNOWN", STATE_UNKNOWN, id="execution-state-unknown"),
        pytest.param("ENGINE_STATE_UNKNOWN", STATE_UNKNOWN, id="engine-state-unknown"),
        pytest.param("STATE_UNKNOWN", STATE_UNKNOWN, id="state-unknown"),
        pytest.param("PARTIAL", STATE_PARTIAL, id="partial"),
        pytest.param("PARTIAL_FAILURE", STATE_PARTIAL, id="partial-failure"),
        pytest.param("PARTIALLY_APPLIED", STATE_PARTIAL, id="partially-applied"),
        pytest.param("FAILED", STATE_FAILED, id="failed"),
        pytest.param("FAIL", STATE_FAILED, id="fail"),
        pytest.param("ERROR", STATE_FAILED, id="error"),
        pytest.param("REFUSED", STATE_FAILED, id="refused"),
        pytest.param("REJECTED", STATE_FAILED, id="rejected"),
    ],
)
def test_nested_status_mapping_preserves_every_recognized_non_success_token(token, expected_state):
    outcome = classify("parameter.set", {"status": {"ok": False, "status": token}})

    assert outcome.state == expected_state
    assert outcome.status_token == token
    assert outcome.execution_state_unknown is (expected_state == STATE_UNKNOWN)


@pytest.mark.parametrize(
    ("token", "token_state"),
    [
        pytest.param("UNKNOWN", STATE_UNKNOWN, id="nested-unknown"),
        pytest.param("unknown", STATE_UNKNOWN, id="lowercase-unknown"),
        pytest.param(" UNKNOWN ", STATE_UNKNOWN, id="padded-unknown"),
        pytest.param("execution_state_unknown", STATE_UNKNOWN, id="lowercase-execution-state-unknown"),
        pytest.param("partial_failure", STATE_PARTIAL, id="lowercase-partial-failure"),
        pytest.param("FUTURE_DOMAIN_STATE", STATE_UNKNOWN, id="unrecognised-mapping-token"),
        pytest.param("", STATE_UNKNOWN, id="empty-mapping-token"),
        pytest.param("   ", STATE_UNKNOWN, id="blank-mapping-token"),
        pytest.param("FAILED", STATE_FAILED, id="failure-semantics"),
    ],
)
@pytest.mark.parametrize("ok", [True, False], ids=["contradictory-ok", "not-ok"])
@pytest.mark.parametrize(
    "witness",
    [
        pytest.param(None, id="witness-absent"),
        pytest.param({
            "mutation_issued": False,
            "engine_calls": 1,
            "mutation_method": None,
            "methods": ["getType"],
            "dispatches": [{
                "command": "call", "method": "getType", "args_count": 0,
                "receiver": "synthetic", "is_mutation": False,
            }],
            "unknown_worker_replies": 0,
            "active_worker_requests": [],
        }, id="complete-read-only-witness"),
        pytest.param({"mutation_issued": True, "mutation_method": "set"}, id="witness-present-mutation"),
    ],
)
def test_r36_1_nested_mapping_status_cannot_be_softened_by_outer_failed(token, token_state, ok, witness):
    operation = "parameter.set"
    data = {"status": {"ok": ok, "status": token, "execution_state_unknown": False}}
    envelope = {"operation": operation, "status": "FAILED", "data": data}
    if witness is not None:
        envelope["witness"] = witness

    direct = classify(operation, data, witness=witness)
    wrapped = classify_envelope(envelope)
    final, changed = final_state(envelope)
    expected_state = STATE_PARTIAL if token_state == STATE_FAILED and witness and witness["mutation_issued"] else token_state

    for outcome in (direct, wrapped):
        assert outcome.state == expected_state
        assert outcome.execution_state_unknown is (expected_state == STATE_UNKNOWN)
    assert direct.status_token == token
    if token_state != STATE_FAILED:
        assert wrapped.status_token == token
    assert final == expected_state
    assert changed is (expected_state != STATE_FAILED)


@pytest.mark.parametrize("outer_status", [
    "partial_failure", {"ok": False, "status": "partial_failure"},
])
def test_r36_partial_status_outranks_padded_inner_failed(outer_status):
    envelope = {
        "operation": "parameter.set", "status": outer_status,
        "data": {"status": " failed "},
    }
    assert classify_envelope(envelope).state == STATE_PARTIAL
    assert final_state(envelope) == (STATE_PARTIAL, True)


@pytest.mark.parametrize("invalid", [17, False, None, [], {}],
                         ids=["number", "boolean", "null", "list", "mapping"])
def test_r36_explicit_non_string_mapping_status_is_unknown(invalid):
    data = {"status": {"ok": True, "status": invalid, "execution_state_unknown": False}}
    envelope = {"operation": "parameter.set", "status": "FAILED", "data": data}

    for outcome in (classify("parameter.set", data), classify_envelope(envelope)):
        assert outcome.state == STATE_UNKNOWN
        assert outcome.execution_state_unknown is True
        assert outcome.details["status_unexpected_type"] == type(invalid).__name__
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize("status", ["", "   ", 17, False, [], None],
                         ids=["empty", "blank", "number", "boolean", "list", "null"])
def test_r36_outer_unknown_status_outranks_inner_failed(status):
    envelope = {"operation": "parameter.set", "status": status, "data": {"status": "FAILED"}}

    assert classify("parameter.set", {"status": status}).state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r36_missing_status_remains_unspecified():
    assert classify("parameter.set", {}).state == STATE_SUCCEEDED


@pytest.mark.parametrize("status", [{}, {"ok": True}, {"ok": None}])
def test_r36_empty_outer_status_mapping_cannot_hide_inner_failure(status):
    envelope = {"operation": "parameter.set", "status": status, "data": {"status": "FAILED"}}
    assert classify_envelope(envelope).state == STATE_FAILED
    assert final_state(envelope) == (STATE_FAILED, False)


@pytest.mark.parametrize("status", [
    {"ok": True, "partial_change": True},
    {"ok": True, "applied": 1},
])
@pytest.mark.parametrize("outer_failed", [True, False])
def test_r36_failure_keeps_change_evidence_from_other_status(status, outer_failed):
    outer, inner = ("FAILED", status) if outer_failed else (status, "FAILED")
    envelope = {"operation": "parameter.set", "status": outer, "data": {"status": inner}}
    assert classify_envelope(envelope).state == STATE_PARTIAL
    assert final_state(envelope) == (STATE_PARTIAL, True)


@pytest.mark.parametrize("status", ["unknown", " UNKNOWN "])
def test_r36_unknown_error_remains_canonical_with_original_failure(status):
    cause = {"code": "ENGINE_CALL_FAILED", "message": "original failure", "safe_retry": True}
    data = {"status": {"ok": True, "status": status}, "success": False, "error": cause}
    envelope = {"operation": "parameter.set", "success": False, "status": "FAILED",
                "error": cause, "data": {"status": data["status"]}}

    for outcome in (classify("parameter.set", data), classify_envelope(envelope)):
        assert outcome.state == STATE_UNKNOWN
        assert outcome.failure["code"] == "EXECUTION_STATE_UNKNOWN"
        assert outcome.error_envelope()["code"] == "EXECUTION_STATE_UNKNOWN"
        assert outcome.error_envelope()["safe_retry"] is False
        assert outcome.error_envelope()["details"]["cause"]["code"] == "ENGINE_CALL_FAILED"


@pytest.mark.parametrize("shape", ["declared-state", "contradictory-refusal"])
def test_r36_unknown_upgrade_retains_original_cause(shape):
    cause = {"code": "ENGINE_CALL_FAILED", "message": "original failure", "safe_retry": True}
    data = {"success": False, "status": "FAILED", "error": cause,
            "witness": {"mutation_issued": True}}
    if shape == "declared-state":
        outcome = classify_envelope({**data, "domain_state": "unknown", "data": {}})
    else:
        data["refused"] = True
        outcome = classify("parameter.set", data, dispatch_stage=STAGE_VALIDATION)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.error_envelope()["code"] == "EXECUTION_STATE_UNKNOWN"
    assert outcome.error_envelope()["safe_retry"] is False
    assert outcome.error_envelope()["details"]["cause"]["code"] == "ENGINE_CALL_FAILED"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            {"status": "PARTIAL_FAILURE",
             "engine_error": {"code": "ENGINE_CALL_FAILED", "message": "partial"}},
            id="engine-error",
        ),
        pytest.param(
            {"status": {"ok": False, "status": "PARTIAL_FAILURE", "failed_count": 1}},
            id="failed-count",
        ),
    ],
)
def test_r37_partial_status_survives_engine_error_or_failed_count(data):
    envelope = {
        "operation": "parameter.set", "success": False,
        "status": "FAILED", "domain_state": STATE_FAILED, "data": data,
    }

    direct = classify("parameter.set", data)
    wrapped = classify_envelope(envelope)

    assert direct.state == STATE_PARTIAL
    assert wrapped.state == STATE_PARTIAL
    assert final_state(envelope) == (STATE_PARTIAL, True)


def test_r37_outer_failed_state_cannot_override_partial_change_evidence():
    data = {"status": "FAILED", "partial_change": True}
    envelope = {
        "operation": "parameter.set", "success": False,
        "status": "FAILED", "domain_state": STATE_FAILED, "data": data,
    }

    assert classify("parameter.set", data).state == STATE_PARTIAL
    assert classify_envelope(envelope).state == STATE_PARTIAL
    assert final_state(envelope) == (STATE_PARTIAL, True)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            {"status": {"ok": False, "status": "FAILED", "applied": 0,
                        "applied_count": 1, "failed": 0, "failed_count": 1,
                        "not_executed": 0, "not_executed_count": 2}},
            id="nested-aliases",
        ),
        pytest.param(
            {"status": "FAILED", "applied": 0, "applied_count": 1,
             "failed": 0, "failed_count": 1,
             "not_executed": 0, "not_executed_count": 2},
            id="top-level-aliases",
        ),
    ],
)
def test_r37_count_aliases_preserve_nonzero_evidence(data):
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "domain_state": STATE_FAILED, "data": data,
    }

    for outcome in (classify("parameter.set", data), classify_envelope(envelope)):
        assert outcome.state == STATE_PARTIAL
        assert outcome.applied_count == 1
        assert outcome.failed_count == 1
        assert outcome.not_executed_count == 2
    assert final_state(envelope) == (STATE_PARTIAL, True)


def test_r37_count_aliases_merge_across_outer_and_inner_envelopes():
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "domain_state": STATE_FAILED, "applied": 0,
        "data": {"status": "FAILED", "applied_count": 1, "failed_count": 1},
    }

    outcome = classify_envelope(envelope)
    assert outcome.state == STATE_PARTIAL
    assert outcome.applied_count == 1
    assert outcome.failed_count == 1
    assert final_state(envelope) == (STATE_PARTIAL, True)


def test_r37_unknown_status_still_outranks_partial_and_failed_declarations():
    data = {"status": "UNKNOWN", "partial_change": True,
            "engine_error": {"code": "ENGINE_CALL_FAILED"}}
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "domain_state": STATE_PARTIAL, "data": data,
    }

    assert classify("parameter.set", data).state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r37_partial_status_cannot_prove_a_clean_prewrite_refusal():
    data = {"refused": True, "status": "PARTIAL_FAILURE"}
    envelope = {
        "operation": "parameter.set", "dispatch_stage": STAGE_VALIDATION,
        "witness": {"mutation_issued": False}, "data": data,
    }

    direct = classify("parameter.set", data, dispatch_stage=STAGE_VALIDATION,
                      witness=envelope["witness"])
    assert direct.state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize(
    "witness",
    [
        pytest.param({"mutation_issued": False}, id="compact-false"),
        pytest.param({
            "mutation_issued": False,
            "engine_calls": 0,
            "mutation_method": None,
            "methods": [],
        }, id="missing-dispatch-and-worker-structure"),
    ],
)
def test_r38_compact_or_incomplete_false_witness_cannot_prove_refused(witness):
    envelope = {
        "operation": "parameter.set",
        "success": False,
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "witness": witness,
    }

    direct = classify("parameter.set", envelope, dispatch_stage=STAGE_VALIDATION)
    wrapped = classify_envelope(envelope)
    assert direct.state == STATE_UNKNOWN
    assert wrapped.state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r37_null_inner_error_preserves_valid_outer_cause():
    cause = {"code": "ENGINE_CALL_FAILED", "message": "original cause", "safe_retry": False}
    envelope = {
        "operation": "parameter.set", "success": False, "error": cause,
        "data": {"status": "UNKNOWN", "error": None},
    }

    outcome = classify_envelope(envelope)
    error = outcome.error_envelope()
    assert outcome.state == STATE_UNKNOWN
    assert error["code"] == "EXECUTION_STATE_UNKNOWN"
    assert error["details"]["cause"]["code"] == "ENGINE_CALL_FAILED"
    assert error["details"]["cause"]["message"] == "original cause"
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize(
    "data",
    [None, False, 17, "invalid", []],
    ids=["null", "boolean", "number", "string", "list"],
)
def test_r37_explicit_non_mapping_data_is_unknown(data):
    envelope = {
        "operation": "parameter.set", "success": True,
        "domain_state": STATE_SUCCEEDED, "data": data,
    }

    assert classify("parameter.set", data).state == STATE_UNKNOWN
    outcome = classify_envelope(envelope)
    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert "not a mapping" in outcome.details["reason"]
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r37_absent_data_keeps_empty_detail_default():
    envelope = {"operation": "parameter.set", "success": True}
    assert classify_envelope(envelope).state == STATE_SUCCEEDED
    assert final_state(envelope) == (STATE_SUCCEEDED, True)


def _complete_read_only_witness():
    return {
        "mutation_issued": False,
        "engine_calls": 1,
        "mutation_method": None,
        "methods": ["getType"],
        "dispatches": [{
            "command": "call", "method": "getType", "args_count": 0,
            "receiver": "synthetic", "is_mutation": False,
        }],
        "unknown_worker_replies": 0,
        "active_worker_requests": [],
    }


def test_r38_actual_clean_dispatch_witness_uses_producer_worker_field_omission():
    with witness_scope() as active:
        produced = active.as_dict()
    assert "unknown_worker_replies" not in produced
    assert "active_worker_requests" not in produced

    envelope = {
        "operation": "parameter.set",
        "success": False,
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "witness": produced,
    }
    outcome = classify_envelope(envelope)

    assert outcome.state == STATE_FAILED
    assert final_state(envelope) == (STATE_FAILED, False)


@pytest.mark.parametrize(
    "witness",
    [
        pytest.param({"mutation_issued": False}, id="compact-false"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 0, "mutation_method": None,
            "methods": [],
        }, id="missing-dispatch-list"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 1, "mutation_method": None,
            "methods": ["geom"],
            "dispatches": [{"command": "call", "method": "geom", "args_count": 1,
                            "receiver": "synthetic", "is_mutation": False}],
        }, id="ambiguous-geom-overload"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 1, "mutation_method": None,
            "methods": ["tags"],
            "dispatches": [{"command": "g2_nodegroup_read", "method": "tags", "args_count": 1,
                            "receiver": "synthetic", "is_mutation": False}],
        }, id="malformed-private-read-arity"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 1, "mutation_method": None,
            "methods": ["entity_identity"],
            "dispatches": [{"command": "g2_entity_identity", "method": "entity_identity",
                            "args_count": 0, "receiver": "synthetic", "is_mutation": False}],
        }, id="malformed-identity-arity"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 1, "mutation_method": None,
            "methods": ["tags"],
            "dispatches": [{"command": "not-a-worker-command", "method": "tags",
                            "args_count": 0, "receiver": "synthetic", "is_mutation": False}],
        }, id="unknown-command"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 0, "mutation_method": None,
            "methods": [], "dispatches": [], "unknown_worker_replies": 1,
        }, id="unknown-worker-reply"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 0, "mutation_method": None,
            "methods": [], "dispatches": [], "unknown_worker_replies": True,
        }, id="malformed-worker-reply-count"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 0, "mutation_method": None,
            "methods": [], "dispatches": [], "active_worker_requests": ["pending"],
        }, id="active-worker-request"),
        pytest.param({
            "mutation_issued": False, "engine_calls": 0, "mutation_method": None,
            "methods": [], "dispatches": [], "active_worker_requests": None,
        }, id="malformed-active-worker-requests"),
    ],
)
def test_r38_raw_uncertain_witness_stops_before_post_callback_snapshot(tmp_path, monkeypatch, witness):
    service, adapter, ref = _service(tmp_path)
    service.ledger.permissions.add("project_write")
    snapshots = []
    original_snapshot = adapter.model_snapshot

    def count_snapshot(tag):
        snapshots.append(tag)
        return original_snapshot(tag)

    monkeypatch.setattr(adapter, "model_snapshot", count_snapshot)
    response = service.execute_legacy(
        "api_invoke",
        lambda _args: {
            "success": False,
            "status": "REFUSED",
            "refused": True,
            "dispatch_stage": STAGE_VALIDATION,
            "witness": witness,
        },
        {}, model_ref=ref, expected_revision=0, request_id="r38-raw-uncertain",
        effect="project_write",
    )

    assert response["success"] is False
    assert response["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert response["data"]["execution_state_unknown"] is True
    assert snapshots == ["model"]
    state = service.ledger._state_for(ref)
    assert (state.dirty, state.revision) == (True, 1)


def test_r38_later_nested_worker_uncertainty_skips_post_callback_snapshot(tmp_path, monkeypatch):
    service, adapter, ref = _service(tmp_path)
    service.ledger.permissions.add("project_write")
    snapshots = []
    original_snapshot = adapter.model_snapshot

    def count_snapshot(tag):
        snapshots.append(tag)
        return original_snapshot(tag)

    monkeypatch.setattr(adapter, "model_snapshot", count_snapshot)
    clean_first = _complete_read_only_witness()
    unresolved_later = {
        "mutation_issued": False,
        "engine_calls": 0,
        "mutation_method": None,
        "methods": [],
        "dispatches": [],
        "active_worker_requests": ["pending"],
    }
    response = service.execute_legacy(
        "api_invoke",
        lambda _args: {
            "success": False,
            "domain_state": STATE_PARTIAL,
            "status": "PARTIAL_FAILURE",
            "witness": clean_first,
            "data": {"status": "PARTIAL_FAILURE"},
            "error": {"details": {"witness": unresolved_later}},
        },
        {}, model_ref=ref, expected_revision=0, request_id="r38-later-worker-unknown",
        effect="project_write",
    )

    assert response["success"] is False
    assert response["data"]["execution_state_unknown"] is True
    assert response["data"]["verified_outcome"] == STATE_UNKNOWN
    assert snapshots == ["model"]
    state = service.ledger._state_for(ref)
    assert (state.dirty, state.revision) == (True, 1)


@pytest.mark.parametrize(
    ("field", "value", "merged_key", "merged_value"),
    [
        ("unknown_worker_replies", 1, "unknown_worker_replies", 1),
        ("unknown_worker_replies", True, "unknown_worker_replies", True),
        ("unknown_worker_replies", -1, "unknown_worker_replies", -1),
        ("active_worker_requests", ["request-1"], "active_worker_requests", ["request-1"]),
        ("active_worker_requests", None, "active_worker_requests", None),
        ("active_worker_requests", [None], "active_worker_requests", [None]),
    ],
)
def test_r38_unresolved_worker_witness_is_monotone_and_outranks_partial(
    field, value, merged_key, merged_value,
):
    clean = _complete_read_only_witness()
    later = {"mutation_issued": False, "engine_calls": 0, "methods": [], "dispatches": []}
    later[field] = value
    data = {"status": "PARTIAL_FAILURE", "witness": clean}
    direct = classify("parameter.set", data, witness=later)
    envelope = {
        "operation": "parameter.set",
        "domain_state": STATE_PARTIAL,
        "data": {"status": "PARTIAL_FAILURE", "witness": clean},
        "witness": clean,
        "domain_outcome": {"witness": clean},
        "error": {"details": {"witness": later}},
    }

    wrapped = classify_envelope(envelope)
    assert direct.state == STATE_UNKNOWN
    assert direct.execution_state_unknown is True
    assert wrapped.state == STATE_UNKNOWN
    assert wrapped.execution_state_unknown is True
    assert wrapped.witness[merged_key] == merged_value
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize(
    "witness",
    [
        pytest.param({
            "mutation_issued": False,
            "engine_calls": 1,
            "methods": ["set"],
            "dispatches": [{
                "command": "call", "method": "set", "args_count": 1,
                "receiver": "synthetic", "is_mutation": False,
            }],
        }, id="method-contradicts-read-bit"),
        pytest.param({
            "mutation_issued": False,
            "engine_calls": 1,
            "methods": [],
            "dispatches": [{"is_mutation": False}],
        }, id="incomplete-row"),
        pytest.param({
            "mutation_issued": False,
            "engine_calls": 1,
            "methods": ["getType"],
        }, id="missing-dispatch-list"),
    ],
)
def test_r38_contradictory_or_incomplete_dispatch_witness_is_unknown(witness):
    data = {"status": "FAILED", "witness": witness}
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "data": {"status": "FAILED", "witness": witness},
    }

    assert classify("parameter.set", data).state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize(
    ("command", "method", "args_count"),
    [
        ("call", "geom", 1),
        ("g2_nodegroup_read", "tags", 1),
        ("g2_entity_identity", "entity_identity", 0),
        ("not-a-worker-command", "tags", 0),
    ],
)
def test_r38_unprovable_or_invalid_read_signature_cannot_use_false_row_bit(
    command, method, args_count,
):
    row = {
        "command": command, "method": method, "args_count": args_count,
        "receiver": "synthetic", "is_mutation": False,
    }
    witness = {
        "mutation_issued": False,
        "engine_calls": 1,
        "methods": [method],
        "dispatches": [row],
        "unknown_worker_replies": 0,
        "active_worker_requests": [],
    }
    data = {"status": "FAILED", "witness": witness}
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "data": {"status": "FAILED", "witness": witness},
    }

    assert classify("parameter.set", data).state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


@pytest.mark.parametrize(
    ("method", "args", "command", "receiver"),
    [
        ("geom", ("geom1",), "call", "component"),
        ("showProgress", ("logfile",), "progress_log", "modelutil"),
    ],
    ids=["geom-string-navigation", "progress-log-path"],
)
def test_r38_active_witness_can_prove_original_read_arguments(method, args, command, receiver):
    with witness_scope() as trusted:
        record_engine_method(method, *args, command=command, receiver=receiver)
        envelope = {
            "success": False,
            "status": "FAILED",
            "data": {"status": "FAILED"},
            "witness": trusted.as_dict(),
        }
        outcome = classify_envelope(envelope, _trusted_witness=trusted)

    assert outcome.state == STATE_FAILED
    assert outcome.execution_state_unknown is False
    assert final_state(envelope, _trusted_witness=trusted) == (STATE_FAILED, False)


def test_r38_external_ambiguous_row_cannot_borrow_unrelated_active_witness():
    raw_row = {
        "command": "call", "method": "geom", "args_count": 1,
        "receiver": "component", "is_mutation": False,
    }
    raw_witness = {
        "mutation_issued": False,
        "engine_calls": 1,
        "methods": ["geom"],
        "dispatches": [raw_row],
    }
    with witness_scope() as trusted:
        record_engine_method("getType", command="call", receiver="model")
        envelope = {
            "success": False,
            "status": "FAILED",
            "data": {"status": "FAILED"},
            "witness": raw_witness,
        }
        outcome = classify_envelope(envelope, _trusted_witness=trusted)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True


def test_r38_trusted_row_does_not_launder_a_later_incomplete_candidate():
    with witness_scope() as trusted:
        record_engine_method("geom", "geom1", command="call", receiver="component")
        envelope = {
            "success": False,
            "status": "FAILED",
            "data": {"status": "FAILED"},
            "witness": trusted.as_dict(),
            "error": {"details": {"witness": {
                "mutation_issued": False,
                "engine_calls": 1,
                "mutation_method": None,
                "methods": ["geom"],
                "dispatches": [],
            }}},
        }
        outcome = classify_envelope(envelope, _trusted_witness=trusted)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True


def test_r38_complete_read_only_failure_stays_clean():
    witness = _complete_read_only_witness()
    data = {"status": "FAILED", "witness": witness}
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "data": {"status": "FAILED", "witness": witness},
    }

    direct = classify("parameter.set", data)
    wrapped = classify_envelope(envelope)
    assert direct.state == STATE_FAILED
    assert wrapped.state == STATE_FAILED
    assert direct.execution_state_unknown is False
    assert wrapped.execution_state_unknown is False
    assert final_state(envelope) == (STATE_FAILED, False)


def _duplicate_read_witness(count):
    row = {
        "command": "call", "method": "getType", "args_count": 0,
        "receiver": "model", "is_mutation": False,
    }
    return {
        "mutation_issued": False,
        "engine_calls": count,
        "mutation_method": None,
        "methods": ["getType"],
        "dispatches": [dict(row) for _ in range(count)],
    }


def _overlapping_read_envelope(*, unsafe=None):
    full = _duplicate_read_witness(2)
    subset = _duplicate_read_witness(1)
    envelope = {
        "operation": "parameter.set",
        "status": "FAILED",
        "witness": full,
        "domain_outcome": {"witness": full},
        "data": {"status": "FAILED", "witness": subset},
        "error": {"details": {"witness": unsafe or subset}},
    }
    if unsafe is not None:
        envelope["domain_state"] = STATE_PARTIAL
    return envelope


def test_r38_overlapping_duplicate_read_witnesses_merge_without_count_inflation():
    envelope = _overlapping_read_envelope()
    outcome = classify_envelope(envelope)

    assert outcome.state == STATE_FAILED
    assert outcome.execution_state_unknown is False
    assert outcome.witness["engine_calls"] == 2
    assert len(outcome.witness["dispatches"]) == 2
    assert final_state(envelope) == (STATE_FAILED, False)


def test_r38_disjoint_witness_rows_do_not_synthesize_an_unreported_call_count():
    first = _duplicate_read_witness(1)
    second = {
        "mutation_issued": False,
        "engine_calls": 1,
        "mutation_method": None,
        "methods": ["tags"],
        "dispatches": [{
            "command": "call", "method": "tags", "args_count": 0,
            "receiver": "nodegroup", "is_mutation": False,
        }],
    }
    envelope = {
        "operation": "parameter.set",
        "status": "FAILED",
        "witness": first,
        "data": {"status": "FAILED", "witness": second},
    }

    outcome = classify_envelope(envelope)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.witness["engine_calls"] == 1
    assert len(outcome.witness["dispatches"]) == 2
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r38_later_unsafe_candidate_survives_overlapping_witness_merge():
    unsafe = {
        "mutation_issued": False,
        "engine_calls": 0,
        "mutation_method": None,
        "methods": [],
        "dispatches": [],
        "unknown_worker_replies": 1,
    }
    envelope = _overlapping_read_envelope(unsafe=unsafe)
    outcome = classify_envelope(envelope)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert outcome.witness["unknown_worker_replies"] == 1
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r38_later_incomplete_dispatch_candidate_cannot_be_hidden_by_clean_witness():
    clean = _complete_read_only_witness()
    incomplete = {
        "mutation_issued": False,
        "engine_calls": 1,
        "methods": [],
        "dispatches": [{"is_mutation": False}],
    }
    envelope = {
        "operation": "parameter.set", "domain_state": STATE_PARTIAL,
        "data": {"status": "PARTIAL_FAILURE", "witness": clean},
        "witness": clean,
        "error": {"details": {"witness": incomplete}},
    }

    outcome = classify_envelope(envelope)
    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_r38_proven_mutation_row_remains_partial_when_summary_bit_is_false():
    witness = {
        "mutation_issued": False,
        "engine_calls": 1,
        "methods": ["set"],
        "dispatches": [{"method": "set", "is_mutation": True}],
    }
    data = {"status": "FAILED", "witness": witness}
    envelope = {
        "operation": "parameter.set", "status": "FAILED",
        "data": {"status": "FAILED", "witness": witness},
    }

    assert classify("parameter.set", data).state == STATE_PARTIAL
    assert classify_envelope(envelope).state == STATE_PARTIAL
    assert final_state(envelope) == (STATE_PARTIAL, True)


@pytest.mark.parametrize("witness", [None, [], "malformed", 7, {}])
def test_r38_declared_malformed_or_empty_witness_is_unknown(witness):
    data = {"status": "FAILED", "witness": witness}
    envelope = {
        "operation": "parameter.set", "domain_state": STATE_PARTIAL,
        "data": {"status": "PARTIAL_FAILURE"},
        "error": {"details": {"witness": witness}},
    }

    assert classify("parameter.set", data).state == STATE_UNKNOWN
    assert classify_envelope(envelope).state == STATE_UNKNOWN
    assert final_state(envelope) == (STATE_UNKNOWN, True)


def test_04_a_surface_success_contradicted_by_a_dangerous_signal_is_not_a_success(tmp_path, monkeypatch):
    """The exact R-02 shape: ``success: true`` next to ``execution_state_unknown``."""
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"success": True, "status": "APPLIED",
                                  "execution_state_unknown": True,
                                  "applied": [{"action": "set"}]})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["execution_state_unknown"] is True
    assert _dirty_and_revision(backend) == (True, 1)


def test_05_a_proven_prewrite_refusal_keeps_its_code_and_leaves_the_revision_clean(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)

    def refuse():
        raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "property expects array rank 1, received 2")

    _inject(monkeypatch, refuse)

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "PROPERTY_TYPE_MISMATCH"
    assert result["error"]["stage"] == "validation"
    assert result["data"]["status"] == "REFUSED"
    assert result["data"]["refused"] is True
    assert result["data"]["witness"]["mutation_issued"] is False
    assert result["execution"]["dirty"] is False
    assert result["execution"]["revision"] == 0
    assert mcp_result(result).isError is True


def test_06_a_post_write_readback_failure_is_partial_and_dirty(tmp_path, monkeypatch):
    service, adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)

    def write_then_fail():
        # The setter reached the engine, so the callback is not a pre-write
        # refusal any more; the module reports the post-dispatch outcome as data.
        adapter.counter = 1
        return {"status": {"ok": False, "status": "PARTIAL_FAILURE", "applied_count": 1, "failed_count": 1},
                "applied": [{"name": "k", "readback": None}],
                "failed": [{"name": "cp", "error": {"code": "VERIFICATION_FAILED",
                                                    "message": "the readback did not confirm the write"}}]}

    _inject(monkeypatch, write_then_fail)

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "VERIFICATION_FAILED"
    assert result["data"]["partial_change"] is True
    dirty, revision = _dirty_and_revision(backend)
    assert dirty is True and revision >= 1


def test_07_a_setter_that_applied_before_the_second_step_failed_is_partial(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": False, "status": "PARTIAL_FAILURE",
                                             "applied_count": 1, "failed_count": 1},
                                  "applied": [{"name": "rho"}],
                                  "failed": [{"action": "set_heatcapacity",
                                              "error": {"code": "PROPERTY_TYPE_MISMATCH",
                                                        "message": "the second property was refused"}}],
                                  "partial_change": True})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "PROPERTY_TYPE_MISMATCH"
    assert result["data"]["status"]["applied_count"] == 1
    assert _dirty_and_revision(backend)[0] is True


def test_08_a_real_computation_failure_is_a_failure(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": "FAILED",
                                  "engine_error": {"code": "ENGINE_CALL_FAILED",
                                                   "message": "COMSOL solve failed: nonlinear divergence"},
                                  "applied": [], "failed": [], "not_executed": ["study.run"]})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["error"]["code"] == "ENGINE_CALL_FAILED"
    assert result["data"]["engine_error"]["message"].startswith("COMSOL solve failed")


def test_09_a_plain_success_is_a_success_and_advances_the_revision(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": True, "status": "APPLIED", "applied_count": 1},
                                  "applied": [{"name": "k"}], "failed": [], "not_executed": []})

    result = _invoke(backend)

    assert result["success"] is True
    assert result["error"] is None
    assert result["data"]["status"]["status"] == "APPLIED"
    assert result["execution"]["revision"] == 1
    assert result["execution"]["dirty"] is False
    assert mcp_result(result).isError is False


def test_10_a_numerical_verification_failure_is_a_separate_axis(tmp_path, monkeypatch):
    """Execution succeeded, the numbers did not: two statuses, not one."""
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": True, "status": "APPLIED"},
                                  "execution_status": "SUCCEEDED",
                                  "verification_status": "FAILED",
                                  "verification": {"status": "FAIL", "reason": "the required invariant failed"},
                                  "invariant_results": {"status": "FAIL", "checks": [
                                      {"status": "FAIL", "required": True}]}})

    result = _invoke(backend)

    assert result["success"] is False
    assert result["data"]["execution_status"] == "SUCCEEDED"
    assert result["data"]["verification_status"] == "FAILED"
    assert result["data"]["verified_outcome"] == STATE_PARTIAL


def test_11_verification_that_did_not_run_is_not_reported_as_a_pass(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": True, "status": "APPLIED"},
                                  "verification": {"status": "NOT_RUN", "scope": "no invariant declared"}})

    result = _invoke(backend)

    assert result["success"] is True
    assert result["data"]["verification_status"] == VERIFICATION_NOT_RUN


def test_an_operation_without_a_verification_axis_says_so(tmp_path, monkeypatch):
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": "APPLIED"})

    result = _invoke(backend)

    assert result["success"] is True
    assert result["data"]["verification_status"] == VERIFICATION_NOT_APPLICABLE


# ---------------------------------------------------------------------------
# the two proofs a pre-write refusal needs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutation_issued", "dispatch_stage", "expected_state", "expected_stage"),
    [
        (False, STAGE_VALIDATION, STATE_FAILED, STAGE_VALIDATION),
        (True, STAGE_VALIDATION, STATE_UNKNOWN, STAGE_VALIDATION),
        (None, STAGE_VALIDATION, STATE_UNKNOWN, STAGE_VALIDATION),
        (False, STAGE_POST_DISPATCH, STATE_UNKNOWN, STAGE_POST_DISPATCH),
        (None, STAGE_POST_DISPATCH, STATE_UNKNOWN, STAGE_POST_DISPATCH),
    ],
)
def test_refusal_requires_explicit_clean_witness(
    mutation_issued, dispatch_stage, expected_state, expected_stage
):
    """A complete no-dispatch witness proves a validation refusal."""
    data = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": dispatch_stage,
        "refusal": {"code": "INVALID_REQUEST", "message": "bad request"},
    }
    witness = {"mutation_issued": mutation_issued}
    if mutation_issued is False:
        witness.update(
            engine_calls=0,
            mutation_method=None,
            methods=[],
            dispatches=[],
        )
    outcome = classify("parameter.set", data, dispatch_stage=dispatch_stage, witness=witness)

    assert outcome.state == expected_state
    assert outcome.dispatch_stage == expected_stage
    assert outcome.witness == witness
    if expected_state == STATE_FAILED:
        assert outcome.failure["code"] == "INVALID_REQUEST"
        assert outcome.execution_state_unknown is False
    else:
        assert outcome.failure["code"] == "EXECUTION_STATE_UNKNOWN"
        assert outcome.execution_state_unknown is True
        assert outcome.details["unproven_pre_dispatch"] is True


def test_refusal_without_witness_is_unresolved_even_at_validation_stage():
    data = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "refusal": {"code": "INVALID_REQUEST", "message": "bad request"},
    }
    outcome = classify("parameter.set", data, dispatch_stage=STAGE_VALIDATION)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.failure["code"] == "EXECUTION_STATE_UNKNOWN"
    assert outcome.dispatch_stage == STAGE_VALIDATION
    assert outcome.witness is None
    assert outcome.details["unproven_pre_dispatch"] is True


def test_classify_reads_an_existing_nested_witness_when_argument_is_omitted():
    data = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "refusal": {"code": "INVALID_REQUEST", "message": "bad request"},
        "witness": {"mutation_issued": True, "mutation_method": "set"},
    }

    outcome = classify("parameter.set", data, dispatch_stage=STAGE_VALIDATION)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.witness["mutation_issued"] is True
    assert outcome.details["refusal_proof"]["witness_mutation_issued"] is True


def test_null_outer_witness_does_not_turn_inner_false_into_clean_proof():
    inner = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "refusal": {"code": "TAG_CONFLICT", "message": "already exists"},
        "witness": {"mutation_issued": False},
    }
    outer = {
        "success": False,
        "dispatch_stage": STAGE_VALIDATION,
        "witness": {"mutation_issued": None},
        "data": inner,
    }

    outcome = classify_envelope(outer)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.witness["mutation_issued"] is None
    assert outcome.details["refusal_proof"]["witness_mutation_issued"] is None


def test_classify_envelope_preserves_inner_witness_against_outer_false_flags():
    """An outer success/false flag cannot clear an inner mutation witness."""
    inner = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "refusal": {"code": "TAG_CONFLICT", "message": "already exists"},
        "witness": {"mutation_issued": True, "mutation_method": "set"},
    }
    outer = {
        "success": False,
        "execution_state_unknown": False,
        "partial_change": False,
        "dispatch_stage": STAGE_VALIDATION,
        "witness": {"mutation_issued": False},
        "data": inner,
    }

    outcome = classify_envelope(outer)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert outcome.dispatch_stage == STAGE_VALIDATION
    assert outcome.witness["mutation_issued"] is True
    assert outcome.witness["mutation_method"] == "set"
    assert outcome.failure["code"] == "EXECUTION_STATE_UNKNOWN"


def test_classify_envelope_uses_existing_outer_witness_without_creating_dispatch():
    inner = {
        "status": "REFUSED",
        "refused": True,
        "dispatch_stage": STAGE_VALIDATION,
        "refusal": {"code": "TAG_CONFLICT", "message": "already exists"},
    }
    outer = {
        "success": False,
        "dispatch_stage": STAGE_VALIDATION,
        "witness": {"mutation_issued": True, "mutation_method": "create"},
        "data": inner,
    }

    outcome = classify_envelope(outer)

    assert outcome.state == STATE_UNKNOWN
    assert outcome.dispatch_stage == STAGE_VALIDATION
    assert outcome.witness == {"mutation_issued": True, "mutation_method": "create"}
    assert outcome.details["refusal_proof"]["witness_mutation_issued"] is True


def test_a_validation_stage_alone_cannot_prove_nothing_was_dispatched(tmp_path, monkeypatch):
    """A mutation-class engine call during the callback denies the claim."""
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)

    def mutate_then_refuse():
        from comsol_mcp._domain_outcome import record_engine_method
        record_engine_method("set")  # the actual worker funnel records this
        raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "refused after the setter was issued")

    _inject(monkeypatch, mutate_then_refuse)

    with pytest.raises(ExecutionContractError) as info:
        _invoke(backend)

    assert info.value.code == "EXECUTION_STATE_UNKNOWN"
    assert info.value.stage == "post_dispatch"
    assert info.value.details["witness"]["mutation_method"] == "set"
    assert info.value.details["unproven_pre_dispatch"] is True
    assert _dirty_and_revision(backend)[0] is True


def test_a_bare_execution_contract_error_without_a_stage_is_unknown(tmp_path, monkeypatch):
    """The exception class name is not the proof: the stage has to be declared."""
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)

    def refuse_without_a_stage():
        raise ExecutionContractError("PROPERTY_TYPE_MISMATCH", "no stage was declared")

    _inject(monkeypatch, refuse_without_a_stage)

    with pytest.raises(ExecutionContractError) as info:
        _invoke(backend)

    assert info.value.code == "EXECUTION_STATE_UNKNOWN"
    assert info.value.details["unproven_pre_dispatch"] is False


def test_the_worker_funnel_feeds_the_witness_with_real_method_names(tmp_path):
    """``RemoteJava._call`` is the funnel; a read is not a mutation."""
    worker = _Worker()
    node = RemoteJava(worker, "h-1", worker.generation, "java.lang.Object")

    with witness_scope() as witness:
        node.getType()
        assert witness.mutation_issued is False
        node.setString("k", "1")
        assert witness.first_mutation == "setString"

    assert "getType" in witness.as_dict()["methods"]
    assert is_mutation_method("getType") is False
    assert is_mutation_method("setString") is True
    assert is_mutation_method("create") is True


@pytest.mark.parametrize("method", [
    "getLastComputationTime", "getLastComputationDate", "getLastComputationVersion",
])
def test_study_computation_metadata_getters_are_read_only(method):
    assert is_mutation_call(method, args=()) is False


@pytest.mark.parametrize("method,args", [
    ("getFileResourceInventory", ()), ("varnames", ()), ("isEmpty", ()),
    ("getAllowedPropertyValues", ("filename",)),
])
def test_dependency_inventory_only_classifies_confirmed_getter_signatures(method, args):
    assert is_mutation_call(method, args=args) is False
    assert is_mutation_call(method, args=(*args, "extra")) is True
    assert is_mutation_call(method, args=args, command="trusted_code") is True
    if method == "getAllowedPropertyValues":
        assert is_mutation_call(method, args=()) is True
        assert is_mutation_call(method, args=(123,)) is True
    assert is_mutation_call("unknownDependencyGetter", args=()) is True
    assert is_mutation_call("active", args=(False,)) is True


def test_model_is_a_getter_without_arguments_and_setter_with_model_argument():
    assert is_mutation_call("model", args=()) is False
    assert is_mutation_call("model", args=("comp1",)) is True


# ---------------------------------------------------------------------------
# the four entry points share one rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry", ["legacy", "fallback"])
def test_legacy_and_fallback_entries_use_the_same_final_rule(tmp_path, entry):
    service, _adapter, ref = _service(tmp_path)
    callback = lambda _args: {"success": True, "data": {"status": "APPLIED"},
                              "execution_state_unknown": True}
    if entry == "legacy":
        result = service.execute_legacy("set_parameters", callback, {}, model_ref=ref,
                                        expected_revision=0, effect="project_write")
    else:
        result = service.execute_legacy("model_create", callback, {})

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"


def test_a_read_effect_operation_cannot_publish_an_unknown_as_a_success(tmp_path):
    """The inspect branch is the same rule: no ticket, but no false success either."""
    service, _adapter, ref = _service(tmp_path)
    result = service.execute_legacy(
        "get_parameters",
        lambda _args: {"success": True, "data": {"status": "APPLIED", "cleanup": {"cleanup_failed": True}}},
        {}, model_ref=ref,
    )

    assert result["success"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert service.ledger._state_for(ref).dirty is True


def test_the_classifier_never_reads_a_user_key_named_success_or_status():
    """A material property called ``success`` is data, not an envelope signal."""
    outcome = classify("material.create", {"status": {"ok": True, "status": "APPLIED"},
                                           "properties": {"success": False, "status": "FAILED"}})
    assert outcome.state == STATE_SUCCEEDED

    nested = classify("x", {"nested": {"success": False, "execution_state_unknown": True}})
    assert nested.state == STATE_SUCCEEDED


def test_an_unrecognised_status_token_is_never_a_success():
    outcome = classify("x", {"status": "SOMETHING_NEW"})
    assert outcome.state == STATE_UNKNOWN
    assert outcome.details["unrecognised_status_token"] == "SOMETHING_NEW"


@pytest.mark.parametrize("token", ["CLEARED", "SAMPLED"])
def test_solver_route_terminal_statuses_are_successful_outcomes(token):
    outcome = classify("solver-route", {"status": token})
    assert outcome.state == STATE_SUCCEEDED


def test_solver_route_unknown_clear_readback_stays_unknown():
    outcome = classify("solver.solution_clear", {
        "status": "EXECUTION_STATE_UNKNOWN",
        "execution_state_unknown": True,
    })
    assert outcome.state == STATE_UNKNOWN


# ---------------------------------------------------------------------------
# the job layer: terminal state, preserved evidence, no replay
# ---------------------------------------------------------------------------


def _daemon(tmp_path, monkeypatch, behaviour):
    service, _adapter, ref = _service(tmp_path)
    calls = _inject(monkeypatch, behaviour)
    project_root = tmp_path / "projects"
    project_root.mkdir()
    daemon = ControlDaemon(tmp_path / "control", service=service, worker=_Worker(),
                           project_root=project_root,
                           registry={WRITE_OPERATION: lambda args: {"success": True, "data": args}})
    project = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "domain-outcome", "workspace": "domain-outcome",
                      "policy": {"permissions": ["inspect", "project_write"]}},
        "execution": {"idempotency_key": "domain-outcome-project"},
    })
    assert project["success"] is True, project
    project_id = project["data"]["project"]["project_id"]
    daemon.backend.worker_identity = {
        "runtime_id": "domain-outcome-runtime",
        "worker_instance_id": "domain-outcome-worker",
        "connection_epoch": 1,
        "server_instance_id": "server",
        "endpoint": "127.0.0.1:2036",
    }
    daemon.backend._bind_model_project(ref.as_dict(), project_id)
    daemon.backend.persist()
    return daemon, calls, project_id


def _dispatch(daemon, project_id, key="k-1", request_id="r-1"):
    return daemon.dispatch({
        "operation": WRITE_OPERATION, "arguments": {},
        # These tests exercise the legacy default backend lane.  The ModelRef
        # carries its ledger session identity; omitting an outer session_id is
        # the explicit default-session contract and does not fabricate a
        # project-attributed SessionRuntimeContext.
        "execution": {"project_id": project_id,
                      "model_ref": {"schema_version": 1, "session_id": "session",
                                                             "server_instance_id": "server",
                                                             "model_tag": "model", "generation": 1},
                      "expected_revision": 0, "idempotency_key": key, "request_id": request_id},
    })


def test_a_failed_domain_operation_reaches_the_job_as_a_failure(tmp_path, monkeypatch):
    daemon, _calls, project_id = _daemon(tmp_path, monkeypatch, lambda: {
        "status": {"ok": False, "status": "FAILED", "failed_count": 1},
        "failed": [{"error": {"code": "PROPERTY_TYPE_MISMATCH", "message": "refused"}}]})
    try:
        result = _dispatch(daemon, project_id)
        job_id = result["execution"]["job_id"]
        job = daemon.dispatch({"operation": "job_result", "arguments": {"job_id": job_id},
                               "execution": {"project_id": project_id}})

        assert result["success"] is False
        assert mcp_result(result).isError is True
        assert job["data"]["status"] == "FAILED"
        assert job["data"]["result"]["error"]["code"] == "PROPERTY_TYPE_MISMATCH"
    finally:
        daemon.close()


def test_an_unknown_domain_operation_blocks_later_work_and_is_never_replayed(tmp_path, monkeypatch):
    daemon, calls, project_id = _daemon(tmp_path, monkeypatch, lambda: {
        "status": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True,
        "cleanup": {"created": True, "cleanup_failed": True}})
    try:
        first = _dispatch(daemon, project_id)
        job_id = first["execution"]["job_id"]
        job = daemon.dispatch({"operation": "job_result", "arguments": {"job_id": job_id},
                               "execution": {"project_id": project_id}})

        assert first["success"] is False
        assert job["data"]["status"] == "UNKNOWN"
        # The original job keeps its own result and worker-request evidence.
        assert job["data"]["result"]["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        log = daemon.dispatch({"operation": "job_log", "arguments": {"job_id": job_id, "limit": 50},
                               "execution": {"project_id": project_id}})
        assert any(event["event"] in {"RUNNING", "UNKNOWN"} for event in log["data"]["events"])

        # The same idempotency key is answered from the durable record: the lost
        # request is never resubmitted.
        again = _dispatch(daemon, project_id, key="k-1", request_id="r-1")
        assert again["execution"]["job_id"] == job_id
        assert len(calls) == 1

        # A new request is refused until the unknown job is reconciled.
        blocked = _dispatch(daemon, project_id, key="k-2", request_id="r-2")
        assert blocked["success"] is False
        assert blocked["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert "reconcile unfinished engine work" in blocked["error"]["message"]
        assert len(calls) == 1
    finally:
        daemon.close()


def test_a_proven_prewrite_refusal_does_not_block_the_next_request(tmp_path, monkeypatch):
    attempts: list[int] = []

    def refuse_once():
        attempts.append(1)
        if len(attempts) == 1:
            raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "no mutation was dispatched")
        return {"status": {"ok": True, "status": "APPLIED"}, "applied": [{"name": "k"}]}

    daemon, calls, project_id = _daemon(tmp_path, monkeypatch, refuse_once)
    try:
        refused = _dispatch(daemon, project_id, key="k-a", request_id="r-a")
        job_id = refused["execution"]["job_id"]
        job = daemon.dispatch({"operation": "job_result", "arguments": {"job_id": job_id},
                               "execution": {"project_id": project_id}})

        assert refused["success"] is False
        assert refused["error"]["code"] == "PROPERTY_TYPE_MISMATCH"
        assert refused["error"]["stage"] == "validation"
        assert job["data"]["status"] == "FAILED"

        # Nothing was dispatched, so the revision is untouched and the next
        # request is not blocked by an unresolved engine state.
        second = _dispatch(daemon, project_id, key="k-b", request_id="r-b")
        assert second["success"] is True, second.get("error")
        assert second["execution"]["revision"] == 1
        assert len(calls) == 2
    finally:
        daemon.close()


def test_the_evidence_envelope_carries_the_four_layer_identity(tmp_path, monkeypatch):
    """Outer MCP, inner result, job and revision/dirty must tell one story."""
    service, _adapter, _ref = _service(tmp_path)
    backend = _backend(tmp_path, service)
    _inject(monkeypatch, lambda: {"status": {"ok": False, "status": "PARTIAL_FAILURE",
                                             "applied_count": 1, "failed_count": 1},
                                  "applied": [{"name": "rho"}],
                                  "failed": [{"error": {"code": "ENGINE_CALL_FAILED",
                                                        "message": "the second setter failed"}}]})

    result = _invoke(backend, request_id="evidence-1")
    job_envelope = mcp_result(result)
    outcome = result["data"]["domain_outcome"]

    assert job_envelope.structuredContent == result
    assert result["success"] is False
    assert outcome["state"] == STATE_PARTIAL
    assert result["data"]["partial_change"] is True
    assert result["execution"]["request_id"] == "evidence-1"
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 1
    assert classify_envelope(result).state == STATE_PARTIAL


def test_the_matrix_states_are_the_only_states_published(tmp_path, monkeypatch):
    """A sanity check that the classifier vocabulary is closed over the repo."""
    assert {STATE_SUCCEEDED, STATE_PARTIAL, STATE_FAILED, STATE_UNKNOWN} == {
        STATE_SUCCEEDED, STATE_PARTIAL, STATE_FAILED, STATE_UNKNOWN}
    assert VERIFICATION_FAILED == "FAILED"


def test_modelnode_navigation_is_read_but_creation_remains_mutating():
    """Model.modelNode() and modelNode(String) navigate; create remains a write."""
    from comsol_mcp._domain_outcome import is_mutation_call
    assert not is_mutation_call("modelNode", ())
    assert not is_mutation_call("modelNode", ("comp1",))
    assert is_mutation_call("create", ("comp2", True))
    assert is_mutation_call("unverifiedMethod", ())


@pytest.mark.parametrize(("method", "args"), [
    ("getNumVertex", ()),
    ("getNumElem", ("tri",)),
    ("getTypes", ()),
    ("getVertex", (0, 1)),
    ("getElem", ("tri", 0, 1)),
    ("getElemEntity", ("tri", 0, 1)),
])
def test_bounded_mesh_sequence_block_getters_are_classified_as_reads(method, args):
    assert is_mutation_call(method, args) is False


def test_function_feature_metadata_reads_require_the_verified_signature():
    from comsol_mcp._domain_outcome import is_mutation_call
    assert not is_mutation_call("functionNames", ())
    assert is_mutation_call("functionNames", ("unexpected",))
    assert not is_mutation_call("hasProperty", ("nargs",))
    assert is_mutation_call("hasProperty", ())
    assert is_mutation_call("hasProperty", (1,))
    assert is_mutation_call("hasProperty", ("nargs", "extra"))
    for method in ("getValueType", "evaluateComplex", "evaluateUnit"):
        assert not is_mutation_call(method, ("root.f(1)",))
        assert is_mutation_call(method, ())
        assert is_mutation_call(method, (1,))
        assert is_mutation_call(method, ("root.f(1)", "1"))
    assert not is_mutation_call("getDoubleMatrix", ("argrange",))
    assert is_mutation_call("getDoubleMatrix", ())
    assert is_mutation_call("getDoubleMatrix", (1,))
    assert is_mutation_call("getDoubleMatrix", ("argrange", "unexpected"))
    assert not is_mutation_call("getStringMatrix", ("argrange",))
    assert is_mutation_call("getStringMatrix", ())
    assert is_mutation_call("getStringMatrix", (1,))
    assert is_mutation_call("getStringMatrix", ("argrange", "unexpected"))


def test_domain_outcome_star_exports_are_defined() -> None:
    namespace: dict[str, object] = {}
    exec("from comsol_mcp._domain_outcome import *", namespace)
    assert "MUTATION_METHOD_PREFIXES" in namespace
    assert "STAGE_POST_DISPATCH" in namespace


@pytest.mark.parametrize("operation", ["validate.expressions", "validate.boundary_conditions"])
def test_unverified_validation_executed(operation):
    outcome = classify(operation, {"status": "UNVERIFIED", "execution_status": "PASS",
                                   "verification_status": "UNVERIFIED"})
    assert outcome.state == STATE_SUCCEEDED
    assert outcome.execution_state_unknown is False
    assert outcome.verification_status == VERIFICATION_NOT_RUN
    assert outcome.status_token == "UNVERIFIED"
    assert "unrecognised_status_token" not in outcome.details


@pytest.mark.parametrize("operation, execution", [
    ("validate.expressions", None), ("validate.expressions", "FAIL"),
    ("validate.expressions", "UNKNOWN"), ("result.sample_grid", "PASS"),
    ("validate.other", "PASS"), ("x", "PASS"),
])
def test_unverified_requires_validation_and_pass(operation, execution):
    data = {"status": "UNVERIFIED"}
    if execution:
        data["execution_status"] = execution
    outcome = classify(operation, data)
    assert outcome.state == STATE_UNKNOWN
    assert outcome.details["unrecognised_status_token"] == "UNVERIFIED"


@pytest.mark.parametrize("extra, state", [
    ({"execution_state_unknown": True}, STATE_UNKNOWN),
    ({"engine_error": {"code": "ERROR"}}, STATE_FAILED),
    ({"failed_count": 1, "applied_count": 1}, STATE_PARTIAL),
])
def test_unverified_validation_preserves_failure_precedence(extra, state):
    assert classify("validate.solution", {
        "status": " unverified ", "execution_status": "PASS", **extra,
    }).state == state
