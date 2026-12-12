"""W21 case admission uses a temporary operation ledger and no engine."""
import sqlite3

import pytest

from comsol_mcp import _w21_execution as execution
from comsol_mcp import _g3_w21 as w21
from comsol_mcp._domain_outcome import record_engine_method, witness_scope
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g2_registry import validate_call
from comsol_mcp._observation_store import observation_context
from comsol_mcp._operation_store import OperationStore
from tests.test_w21_canonical_contracts import _definition, _identity


@pytest.fixture
def managed(tmp_path, monkeypatch):
    store = OperationStore(tmp_path / "operations.sqlite3")
    record, _ = store.begin(request_id="request", idempotency_key="key", request_hash="hash",
                            operation="registry_call", metadata={"execution": {"project_id": "project-a"}})
    store.update_job(record["job_id"], "RUNNING")
    monkeypatch.setattr(execution, "validate_definition", lambda *args: None)
    monkeypatch.setattr(execution, "validate_parameters", lambda *args: None)
    try:
        with observation_context(store, _identity(), 8, record["operation_id"], project_id="project-a"):
            yield store, record
    finally:
        store.close()


def _arguments(retries=1, max_cases=3):
    definition = _definition()
    definition["parameters"] = {"heat": [1.0]}
    definition["retry_policy"] = {"max_retries": retries}
    return {"study": "std1", "definition": definition, "max_cases": max_cases}


def _sweep(arguments):
    return execution.op_study_sweep_manage(object(), "model-a", arguments)


def _busy():
    error = sqlite3.OperationalError("synthetic contention")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def _completed(worker, tag, study, definition, values, budget, case_id, **options):
    budget.record_case(True)
    return {"case_id": case_id, "case_attempt_id": (options.get("experiment_binding") or {}).get("attempt_id"),
            "status": "COMPLETED", "parameters": values, "peak": 301.0}


def test_sweep_retries_a_real_busy_read_before_one_case_dispatch(managed, monkeypatch):
    store, record = managed
    store.db.execute("PRAGMA journal_mode=DELETE")
    store.db.execute("PRAGMA busy_timeout=0")
    lock = sqlite3.connect(store.path)
    original = store.operation_job
    reads, calls = [], []

    def read(producer):
        reads.append(producer)
        try:
            return original(producer)
        finally:
            lock.rollback()

    def dispatch(*args, **options):
        calls.append(args[6])
        return _completed(*args, **options)

    monkeypatch.setattr(store, "operation_job", read)
    monkeypatch.setattr(execution, "_dispatch_case", dispatch)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        result = _sweep(_arguments())
    finally:
        lock.close()
    assert reads == [record["operation_id"]] * 2
    assert calls == ["case-1"]
    assert result["status"] == "COMPLETE"
    assert result["budget"]["cases_evaluated"] == 2
    assert result["budget"]["total_failures"] == 1
    assert result["budget"]["consecutive_failures"] == 0
    failed, completed = result["cases"][0]["attempt_history"]
    assert failed["error_code"] == "SQLITE_BUSY"
    assert failed["engine_dispatched"] is failed["side_effect_started"] is False
    assert [failed["status"], completed["status"]] == ["FAILED", "COMPLETED"]


@pytest.mark.parametrize("retries,limit,count,reason", [
    (0, 3, 1, None), (1, 3, 2, None), (3, 2, 2, "MAX_CASES_EXCEEDED"),
    (8, 10, 5, "CONSECUTIVE_FAILURES_EXCEEDED"),
])
def test_retry_limit_and_failure_budgets_stop_before_worker(managed, monkeypatch, retries, limit, count, reason):
    store, _ = managed
    reads = []

    def locked(producer):
        reads.append(producer)
        raise _busy()

    monkeypatch.setattr(store, "operation_job", locked)
    monkeypatch.setattr(execution, "_dispatch_case", lambda *a, **kw: pytest.fail("dispatched a refused case"))
    arguments = _arguments(retries, limit)
    arguments["definition"]["parameters"]["heat"].append(2.0)
    result = _sweep(arguments)
    assert result["status"] == "FAILED"
    assert len(result["cases"]) == 1
    assert len(reads) == len(result["cases"][0]["attempt_history"]) == count
    assert result["budget"]["cases_evaluated"] == result["budget"]["total_failures"] == count
    assert result["budget"]["exhaustion_reason"] == reason


def test_optimizer_counts_attempts_separately_from_candidates(managed, monkeypatch):
    store, _ = managed
    original = store.operation_job
    calls = []

    def read(producer):
        monkeypatch.setattr(store, "operation_job", original)
        raise _busy()

    def dispatch(*args, **options):
        calls.append(args[4])
        return _completed(*args, **options)

    monkeypatch.setattr(store, "operation_job", read)
    monkeypatch.setattr(execution, "_dispatch_case", dispatch)
    result = execution.op_optimization_bounded_run(object(), "model-a", dict(
        _arguments(max_cases=2), objective_name="peak", parameter_bounds={"heat": (1.0, 2.0)},
        constraints=[{"expression": "peak", "max_value": 400.0}], grid_points_per_dim=2,
    ))
    assert calls == [{"heat": 1.0}]
    assert result["completion_status"] == "BUDGET_EXHAUSTED"
    assert result["compute_budget"]["cases_evaluated"] == 2
    assert result["compute_budget"]["total_failures"] == 1
    assert result["feasible_count"] == 1
    assert len(result["best_candidate"]["raw_results"]["attempt_history"]) == 2


@pytest.mark.parametrize("limit,expected", [(1, "FAILED"), (2, "PARTIAL")])
def test_experiment_readback_lock_preserves_attempt_and_reduced_budget(managed, monkeypatch, limit, expected):
    store, _ = managed
    definition = _arguments()["definition"]
    definition["parameters"]["heat"].append(2.0)
    validate_call("experiment.design", {"project_id": "project-a", "session_id": "session-a",
                                        "model_ref": _identity(), "idempotency_key": "design",
                                        "definition": definition})
    with observation_context(store, _identity(), 7, "design-op", project_id="project-a"):
        design = execution.op_experiment_design(object(), "model-a", {"definition": definition})
    experiment_id = design["experiment_id"]
    original = store.get_metadata
    claims = []

    def read(table, key):
        value = original(table, key)
        if key == f"w21experimentattempt:{experiment_id}:case-0001":
            claims.append(value["attempt_id"])
            if len(claims) == 1:
                exc = sqlite3.OperationalError("temporary read lock")
                exc.sqlite_errorcode = sqlite3.SQLITE_LOCKED
                raise exc
        return value

    monkeypatch.setattr(store, "get_metadata", read)
    monkeypatch.setattr(execution, "_dispatch_case", _completed)
    arguments = {"experiment_id": experiment_id, "resources": {"max_cases": limit}}
    with pytest.raises(ExecutionContractError):
        execution.op_experiment_run(object(), "model-a", dict(arguments, resources={"max_retries": 5}))
    result = execution.op_experiment_run(object(), "model-a", arguments)
    with pytest.raises(ExecutionContractError, match="already has a run claim"):
        execution.op_experiment_run(object(), "model-a", arguments)
    assert result["status"] == expected
    assert result["budget"]["cases_evaluated"] == limit
    assert result["budget"]["total_failures"] == 1
    case = result["cases"][0]
    assert claims == [case["case_attempt_id"]] * limit
    assert len(case["attempt_history"]) == limit
    assert case["attempt_history"][0]["error_code"] == "SQLITE_LOCKED"
    assert original("artifacts", f"w21experimentcase:{experiment_id}:case-0001")["case"] == case
    assert original("artifacts", f"w21experimentattempt:{experiment_id}:case-0002") is None


def test_foreign_job_and_duplicate_attempt_are_never_admitted(managed, monkeypatch):
    store, record = managed
    monkeypatch.setattr(execution, "model_identity", lambda *a: pytest.fail("unauthorized case"))
    with observation_context(store, _identity(), 7, "design-op", project_id="project-a"):
        design = execution.op_experiment_design(object(), "model-a", _arguments())
    key = f"w21experimentattempt:{design['experiment_id']}:case-0001"
    prior = {"attempt_id": "prior"}
    prior["sha256"] = execution.digest(prior)
    store.register_artifact_if_absent(key, prior)
    with pytest.raises(ExecutionContractError, match="already exists"):
        execution.op_experiment_run(object(), "model-a", {"experiment_id": design["experiment_id"]})
    assert store.get_metadata("artifacts", key) == prior
    store.update_job(record["job_id"], "RUNNING", {"project_id": "project-b"})
    with pytest.raises(ExecutionContractError, match="project-bound"):
        _sweep(_arguments())


@pytest.mark.parametrize("policy", [None, {}, {"max_retries": True}, {"max_retries": -1},
                                    {"max_retries": 1.0}, {"max_retries": 1, "safe_retry": True}])
def test_invalid_policy_never_dispatches(managed, monkeypatch, policy):
    arguments = _arguments()
    arguments["definition"]["retry_policy"] = policy
    monkeypatch.setattr(execution, "execute_case", lambda *a: pytest.fail("bad policy admitted"))
    with pytest.raises(ExecutionContractError, match="retry_policy"):
        _sweep(arguments)


@pytest.mark.parametrize("bad_budget", [{"max_cases": 1.5}, {"max_wall_time_s": float("nan")}])
def test_retry_cannot_run_on_an_invalid_budget(managed, monkeypatch, bad_budget):
    monkeypatch.setattr(execution, "_dispatch_case", _completed)
    with pytest.raises(ExecutionContractError, match="budget"):
        _sweep(dict(_arguments(), **bad_budget))


@pytest.mark.parametrize("stop", ["cancel", "expired", "unknown", "engine_call"])
def test_admission_rechecks_stop_signals(managed, monkeypatch, stop):
    store, record = managed
    original = store.operation_job
    reads = []

    def read(producer):
        reads.append(producer)
        if len(reads) > 1:
            return original(producer)
        error = _busy()
        if stop == "cancel":
            assert store.record_cancel_intent(record["job_id"], project_id="project-a",
                                              expected_status="RUNNING", reason="stop")[0]
        elif stop == "expired":
            now = w21.time.time()
            monkeypatch.setattr(w21.time, "time", lambda: now + 500)
        elif stop == "unknown":
            error.execution_state_unknown = True
        else:
            record_engine_method("set")
        raise error

    monkeypatch.setattr(store, "operation_job", read)
    monkeypatch.setattr(execution, "_dispatch_case", lambda *a, **kw: pytest.fail("ignored stop"))
    with witness_scope():
        result = _sweep(_arguments())
    assert len(reads) == (2 if stop == "cancel" else 1)
    if stop in {"unknown", "engine_call"}:
        assert result["status"] == "EXECUTION_STATE_UNKNOWN"
    elif stop == "cancel":
        assert result["cases"][0]["reason"] == "CANCEL_REQUESTED"
    else:
        assert result["budget"]["exhaustion_reason"] == "WALL_TIME_EXCEEDED"


@pytest.mark.parametrize("status", ["FAILED", "UNKNOWN"])
def test_dispatched_failure_claiming_retryability_is_terminal(managed, monkeypatch, status):
    calls = []

    def dispatch(*args, **options):
        calls.append(args[6])
        args[5].record_case(False)
        return {"case_id": args[6], "status": status, "safe_retry": True, "engine_dispatched": False,
                "error_code": "SQLITE_BUSY", "side_effect_started": False}

    monkeypatch.setattr(execution, "_dispatch_case", dispatch)
    arguments = _arguments()
    arguments["definition"]["parameters"]["heat"].append(2.0)
    result = _sweep(arguments)
    assert calls == ["case-1"]
    assert result["status"] == ("EXECUTION_STATE_UNKNOWN" if status == "UNKNOWN" else "FAILED")


def test_verified_cache_hit_after_busy_is_free_and_does_not_reuse_retry_history(managed, monkeypatch):
    store, _ = managed
    arguments = _arguments()
    definition = arguments["definition"]
    identity = {"engine": {"comsol_version": "synthetic"}, "cache_policy": "REUSE_VERIFIED_CONFIGURATION"}
    cached = {"case_id": "original", "observation_ref": {}, "sample": {"solution": "sol1"}}
    key = w21.ResultCache.compute_key(execution.digest(identity), {"heat": 1.0},
                                     {"definition": definition, "study": "std1"}, "synthetic")
    cache = w21.ResultCache(store)
    cache.store(key, {"status": "COMPLETED", "result": cached, "result_digest": execution.digest(cached)})
    monkeypatch.setattr(execution, "model_identity", lambda *a: identity)
    monkeypatch.setattr(execution, "resolve_observation", lambda *a, **kw: (None, cached["sample"]))
    monkeypatch.setattr(execution, "apply_parameters", lambda *a: pytest.fail("cache hit wrote parameters"))
    original = store.operation_job

    def read(producer):
        monkeypatch.setattr(store, "operation_job", original)
        raise _busy()

    monkeypatch.setattr(store, "operation_job", read)
    result = _sweep(arguments)
    assert result["cache_hits"] == 1
    assert result["budget"]["cases_evaluated"] == result["budget"]["total_failures"] == 1
    assert [row["status"] for row in result["cases"][0]["attempt_history"]] == ["FAILED", "CACHED"]
    assert cache.get(key)["result"] == cached
