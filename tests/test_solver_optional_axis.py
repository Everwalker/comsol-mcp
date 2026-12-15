from types import SimpleNamespace as NS

import pytest

from comsol_mcp import _g3_results as results, _g3_solver_ops as ops
from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger, model_ref_from_mapping
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._operation_store import OperationStore
from tests.test_g3_solver_ops import Collection, Model, SolverSequence, Study, Worker


@pytest.fixture
def stationary(monkeypatch):
    seq = SolverSequence()
    model = Model({"seq": seq}, {"source": Study({})})
    seq.getSize = lambda: [37, 1]
    seq.getSizeMulti = lambda: [1, 1]
    seq.getNU = lambda kind: 1
    seq.getType = lambda: "Stationary"
    seq.getSequenceType = lambda: "SolverSequence"
    seq.isAttached = lambda: True
    seq.getPNames = lambda: [""]
    info = NS(getLevelNames=lambda: [], getLevels=lambda: 0, getOuterSolnum=lambda: [])
    binding = dict(dataset="field", solution="seq", dataset_type="Solution", binding_complete=True,
                   sources={"solution": "dataset.solution -> model.sol().tags()"}, read_errors=[], error=None)
    info.getSolnum = lambda *_: pytest.fail("no tuple lookup on empty outer axis")
    seq.getSolutioninfo = lambda: info
    seq.getPVals = lambda *_: [0.]
    seq.getPValsImag = lambda *_: [0.]
    monkeypatch.setattr(results, "bound_model", lambda *_: model)
    monkeypatch.setattr(results, "_dataset_container", lambda _: Collection({"field": object()}))
    monkeypatch.setattr(results, "_resolve_dataset_binding", lambda *_: binding)
    indices = results.dataset_solution_indices(Worker(model), "model", {"path": "field"})
    assert results._strict_attached_stationary_singleton(indices["numeric_count_observation"])
    monkeypatch.setattr(ops, "dataset_solution_indices", lambda *_: indices)
    monkeypatch.setattr(ops, "bound_model", lambda *_: model)
    return Worker(model), seq, indices


@pytest.mark.parametrize("failure", ["protocol", "inflight", "unknown_reply", "external"])
def test_managed_optional_axis(stationary, tmp_path, failure):
    worker, seq, indices = stationary
    ledger = SessionLedger("session", "server")
    adapter = NS(model_snapshot=lambda tag: dict(model_tag=tag, server_instance_id="server",
                                                 external_event_counter=0, fingerprint="fp"))
    service = ExecutionService(ledger, adapter, project_root=tmp_path)
    ref = model_ref_from_mapping(service.bind_model("model")["execution"]["model_ref"])
    store = OperationStore(tmp_path / "ops.sqlite3")
    backend = ManagedBackend(tmp_path, store, service=service, worker=worker, registry={}, project_root=tmp_path)
    try:
        def inspect(key):
            return backend._invoke_g3_model("solver.solution_inspect", ref, {"solution": {"dataset": "field"}},
                                            {"expected_revision": 0, "request_id": key}, key, "session")

        reply = inspect("first")
        state = ledger._state_for(ref)
        assert reply["success"], (reply.get("error", {}).get("code"), state.dirty, state.revision)
        data = reply["data"]
        assert data["status"] == "INCOMPLETE"
        assert data["availability"] == data["selection_status"] == "UNVERIFIED"
        assert data["selected_pairs"] == [] and data["binding_complete"] is False
        assert data["read_errors"] == indices["read_errors"]
        assert not state.dirty and state.revision == reply["execution"]["revision"] == 0
        # A subsequent complete mapping must remain selectable through the same route.
        with pytest.MonkeyPatch.context() as patch:
            from tests.test_g3_solver_ops import _indices

            complete = dict(_indices(solution="seq"), dataset="field")
            complete["dataset_binding"]["dataset"] = "field"
            patch.setattr(ops, "dataset_solution_indices", lambda *_: complete)
            next_read = inspect("second")
            assert next_read["success"] and next_read["data"]["status"] == "AVAILABLE"
            assert next_read["data"]["selection_status"] == "MATCHED"
        ticket = ledger.begin_write("synthetic", {}, ref, 0, fingerprint="fp")
        ledger.finish(ticket, outcome="succeeded", changed=False)
        if failure == "protocol":
            indices["read_errors"].append({"code": "WORKER_PROTOCOL_ERROR"})
        elif failure == "external":
            ledger.observe_external_change(ref, fingerprint="changed")
        else:
            from comsol_mcp._domain_outcome import current_witness

            def pending():
                if failure == "inflight":
                    current_witness().active_worker_requests.add("unanswered")
                else:
                    current_witness().unknown_worker_replies += 1
                return 1

            seq.getDefaultSolnum = pending
            with pytest.raises(ExecutionContractError) as raised:
                inspect("broken")
            assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        if failure == "protocol":
            assert inspect("broken")["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert state.dirty and state.revision == 0
        with pytest.raises(ExecutionContractError, match="reconciliation"):
            ledger.begin_write("synthetic", {}, ref, state.revision, fingerprint=state.fingerprint)
    finally:
        backend.docs_index.close()
        store.close()


@pytest.mark.parametrize("fault", ["identity", "count", "timeout", "axis", "unknown", "probe", "status", "witness"])
def test_optional_axis_fail_closed(stationary, fault):
    worker, seq, indices = stationary
    if fault == "identity":
        indices["dataset_binding"]["solution"] = "other"
    elif fault == "status":
        indices["status"] = "FAILED"
    elif fault == "witness":
        indices["numeric_count_observation"]["observation"]["solution_tag"] = "different"
    elif fault == "count":
        indices["solution_count"] = True
    elif fault == "timeout":
        indices["read_errors"][0]["code"] = "TIMEOUT"
    elif fault == "axis":
        indices["outer_indices"] = [1]
    elif fault == "unknown":
        indices["execution_state_unknown"] = True
    else:
        seq.getDefaultSolnum = lambda: None
    data = ops.solver_solution_inspect(worker, "model", {"solution": {"dataset": "field"}})
    assert data["status"] == "UNVERIFIED" and not data["selected_pairs"]
