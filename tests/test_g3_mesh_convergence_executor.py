"""Software-only tests for the private owned-branch mesh convergence runner."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from comsol_mcp import _g2_checkpoint_ops, _g3_mesh_convergence_executor as convergence
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal, model_ref_from_mapping
from comsol_mcp._g3_w21 import ComputationBudget


SOURCE_REF = {"schema_version": 1, "session_id": "session", "server_instance_id": "server",
              "model_tag": "source", "generation": 1}
METRIC_SHA = "a" * 64
MESH_PATH = {"segments": [{"collection": "component", "tag": "comp1"},
                           {"collection": "mesh", "tag": "mesh1"}]}
STUDY_PATH = {"segments": [{"collection": "study", "tag": "std1"}]}
DATASET_PATH = {"segments": [{"accessor": "result"},
                              {"collection": "dataset", "tag": "dset1"}]}


class _State:
    def __init__(self, ref, revision=0, active=None):
        self.ref = ref
        self.revision = revision
        self.dirty = False
        self.active_operation_id = active


class _Ledger:
    def __init__(self):
        self.states = {}

    def _state_for(self, ref):
        tag = ref.model_tag if hasattr(ref, "model_tag") else ref["model_tag"]
        state = self.states[tag]
        assert state.ref == ref
        return state


class _Service:
    def __init__(self):
        self.ledger = _Ledger()
        self.calls = []

    def execute_legacy(self, tool_name, callback, arguments, *, model_ref, expected_revision,
                       request_id, session_id, effect):
        state = self.ledger._state_for(model_ref)
        assert state.revision == expected_revision
        assert not state.dirty and not state.active_operation_id
        state.active_operation_id = request_id
        self.calls.append((tool_name, effect, request_id))
        envelope = callback(dict(arguments))
        state.active_operation_id = None
        if envelope.get("success") is True:
            state.revision += 1
        else:
            state.dirty = True
        return {"success": envelope.get("success") is True,
                "data": envelope.get("data"), "error": envelope.get("error")}


class _Step:
    def __init__(self):
        self.selected_mesh = "auto"
        self.calls = []

    def mesh(self, *args):
        self.calls.append(args)
        if len(args) == 1:
            return self.selected_mesh
        if len(args) == 2:
            self.selected_mesh = args[1]
            return None
        raise AssertionError(args)


class _FeatureList:
    def __init__(self, step):
        self.step = step

    def get(self, tag):
        assert tag == "time1"
        return self.step


class _Study:
    def __init__(self, step):
        self.step = step

    def feature(self):
        return _FeatureList(self.step)

    def getSolverSequences(self, kind):
        assert kind == "SolverSequence"
        return ["seq1"]


class _SolutionInfo:
    def getSolverSequence(self, outer):
        assert outer == 1
        return "seq1"

    def getISol(self, outer, inner):
        assert (outer, inner) == (1, 1)
        return [0, 0]


class _Solution:
    def study(self):
        return "std1"

    def getSolutioninfo(self):
        return _SolutionInfo()

    def getMesh(self, geometry, object_index):
        assert (geometry, object_index) == ("geom1", 0)
        return "mesh1"


class _SolutionList:
    def get(self, tag):
        assert tag == "sol1"
        return _Solution()


class _Model:
    def __init__(self):
        self.step = _Step()
        self.study_node = _Study(self.step)

    def study(self, tag):
        assert tag == "std1"
        return self.study_node

    def sol(self):
        return _SolutionList()


class _Backend:
    def __init__(self):
        self.service = _Service()
        self.store = object()
        self.frozen = []

    def model_project_binding(self, ref):
        return {"attribution": "PROJECT_BOUND", "project_id": "project"}

    def _freeze_g2_model(self, ref, reason):
        state = self.service.ledger._state_for(ref)
        state.dirty = True
        self.frozen.append((ref.as_dict(), reason))


def _configured_executor():
    backend = _Backend()
    source_ref = model_ref_from_mapping(SOURCE_REF)
    backend.service.ledger.states["source"] = _State(source_ref, revision=3, active="outer-op")
    executor = convergence.MeshConvergenceExecutor(
        backend, object(), source_ref, 3,
        {"project_id": "project", "session_id": "session", "request_id": "req",
         "idempotency_key": "idem"}, "outer-op")
    executor.plan = {
        "checkpoint_id": "cp1", "checkpoint_record": {"source_binding": {"model_ref": SOURCE_REF, "revision": 3},
                                                            "sha256": "b" * 64},
        "checkpoint_path": object(), "mesh_path": MESH_PATH, "mesh_component": "comp1",
        "mesh_tag": "mesh1", "geometry_tag": "geom1", "study_path": STUDY_PATH,
        "study_tag": "std1", "step_bindings": [{"feature": "time1", "type_id": "Transient",
                                                       "geometry": "geom1", "source_mesh_readback": "auto"}],
        "refine_tags": {"case1": "mc_case1"},
        "datasets": {METRIC_SHA: {"dataset": "dset1", "path": DATASET_PATH,
                                  "requested_solution": None, "requested_outer": None,
                                  "requested_inner": None}},
        "metric_hashes": [METRIC_SHA],
        "source_model_ref": SOURCE_REF, "source_revision": 3,
    }
    executor.budget = ComputationBudget(max_cases=2, max_wall_time_s=300.0, max_consecutive_failures=1)
    return backend, executor


def test_solution_tuple_selection_uses_metric_selectors_and_refuses_ambiguity():
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    dataset = {"dataset": "dset1", "requested_solution": "sol1",
               "requested_outer": 2, "requested_inner": 1}
    axes = {"binding_complete": True, "solution": "sol1", "study": "std1",
            "dataset_binding": {"solution": "sol1"},
            "solnum_pairs": [{"outer": 1, "inner": 1, "solnum": 1},
                             {"outer": 2, "inner": 1, "solnum": 4}]}
    selected = executor._select_solution_tuple({}, dataset, axes, None, case_id="case1")
    assert selected == {"dataset": "dset1", "solution": "sol1", "study": "std1",
                        "outer": 2, "inner": 1, "solnum": 4}

    dataset["requested_outer"] = None
    with pytest.raises(ExecutionContractError) as exc:
        executor._select_solution_tuple({}, dataset, axes, None, case_id="case1")
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["case_evidence"]["available_pairs"] == axes["solnum_pairs"]


def test_solution_tuple_selection_refuses_stationary_empty_outer_axis():
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    axes = {"binding_complete": False, "solution": "sol1", "study": "std1",
            "pair_mapping_complete": False, "solnum_pairs": []}
    with pytest.raises(ExecutionContractError) as exc:
        executor._select_solution_tuple({}, {"dataset": "dset1"}, axes, None, case_id="case1")
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"


def test_solution_and_mesh_binding_uses_real_study_solver_and_tuple_mesh(monkeypatch):
    from comsol_mcp import _g3_w16

    backend, executor = _configured_executor()
    model = _Model()
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    evidence = executor._verify_solver_and_mesh_binding(
        executor.source_ref, {"solution": "sol1", "study": "std1", "outer": 1, "inner": 1},
        {"study": "std1"})
    assert evidence["study_solver_sequences"] == ["seq1"]
    assert evidence["solution_info_solver_sequence"] == "seq1"
    assert evidence["solution_mesh"] == "mesh1"
    assert "SolutionInfo.getISol(outer, inner)" in evidence["evidence"]

    class WrongMesh(_Solution):
        def getMesh(self, _geometry, _object_index):
            return "mesh-other"

    class WrongList:
        def get(self, _tag):
            return WrongMesh()

    model.sol = lambda: WrongList()
    with pytest.raises(ExecutionContractError, match="different mesh") as exc:
        executor._verify_solver_and_mesh_binding(
            executor.source_ref, {"solution": "sol1", "study": "std1", "outer": 1, "inner": 1},
            {"study": "std1"})
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"


# --- synthetic Parametric solution binding (sol2 read through dset2) --------
# javap com.comsol.model (installed COMSOL 6.4.0.293, apiplugins/
# com.comsol.api_1.0.0.jar):
#   Study.getSolverSequences(java.lang.String) -> java.lang.String[]
#   SolverSequence.study() -> String; getSolutioninfo() -> SolutionInfo
#   SolutionInfo.getSolverSequence(int) -> String
#   SolutionInfo.getISol(int, int) -> int[]
#   SolverSequence.getMesh(java.lang.String) / getMesh(java.lang.String, int)
# The offline 6.4 API docs read the getISol pair as the zero-based
# solution-object/within-object numbers and getMesh(String, iMulti) as taking
# that solution-object number.  These tests pin the software routing for a
# Parametric sweep whose study created a second solver sequence (sol2) read
# through a parametric dataset; whether the native Parametric store accepts
# getMesh per stored object remains a separate native gate.


class _ParametricStudy:
    def __init__(self, step, sequences):
        self.step = step
        self.sequences = list(sequences)

    def feature(self):
        return _FeatureList(self.step)

    def getSolverSequences(self, kind):
        assert kind == "SolverSequence"
        return list(self.sequences)


class _ParametricSolutionInfo:
    def __init__(self, solver_sequence="sol2"):
        self.solver_sequence = solver_sequence
        self.tuple_calls: list[tuple[int, int]] = []

    def getSolverSequence(self, outer):
        return self.solver_sequence

    def getISol(self, outer, inner):
        # The parametric outer level must select the stored solution object;
        # asserting the exact (outer, inner) call pins per-outer routing
        # instead of assuming the first stored object.
        self.tuple_calls.append((outer, inner))
        assert (outer, inner) == (2, 1)
        return [1, 0]


class _ParametricSolution:
    def __init__(self, meshes_by_object_index, info):
        self.meshes = dict(meshes_by_object_index)
        self.info = info

    def study(self):
        return "std1"

    def getSolutioninfo(self):
        return self.info

    def getMesh(self, geometry, object_index):
        assert geometry == "geom1"
        return self.meshes[object_index]


class _ParametricModel:
    def __init__(self, sequences, meshes_by_object_index, info):
        self.step = _Step()
        self.study_node = _ParametricStudy(self.step, sequences)
        self.solution = _ParametricSolution(meshes_by_object_index, info)

    def study(self, tag):
        assert tag == "std1"
        return self.study_node

    def sol(self):
        solution = self.solution

        class _SolList:
            def get(self, tag):
                assert tag == "sol2"
                return solution

        return _SolList()


@pytest.mark.parametrize("solver_sequence", ["sol1", "sol2"])
def test_parametric_sol2_binding_routes_outer_through_getISol_multisol(monkeypatch, solver_sequence):
    from comsol_mcp import _g3_w16

    _backend, executor = _configured_executor()
    info = _ParametricSolutionInfo(solver_sequence=solver_sequence)
    model = _ParametricModel([solver_sequence], {0: "mesh1", 1: "mesh1"}, info)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    evidence = executor._verify_solver_and_mesh_binding(
        executor.source_ref,
        {"solution": "sol2", "study": "std1", "outer": 2, "inner": 1},
        {"study": "std1"})
    assert info.tuple_calls == [(2, 1)]
    assert evidence["solution_study"] == "std1"
    assert evidence["solution_info_solver_sequence"] == solver_sequence
    assert evidence["study_solver_sequences"] == [solver_sequence]
    assert evidence["solution_indices"] == [1, 0]
    assert evidence["solution_mesh"] == "mesh1"


@pytest.mark.parametrize("actual_mesh", ["mesh1_stale", ""])
def test_parametric_stale_multisol_mesh_is_refused(monkeypatch, actual_mesh):
    """An absent or stale mesh on the selected solution object must fail.

    Reading object 0, whose mesh still matches, would incorrectly pass.
    """
    from comsol_mcp import _g3_w16

    _backend, executor = _configured_executor()
    info = _ParametricSolutionInfo()
    model = _ParametricModel(["sol2"], {0: "mesh1", 1: actual_mesh}, info)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    with pytest.raises(ExecutionContractError, match="different mesh") as exc:
        executor._verify_solver_and_mesh_binding(
            executor.source_ref,
            {"solution": "sol2", "study": "std1", "outer": 2, "inner": 1},
            {"study": "std1"})
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["expected_mesh"] == "mesh1"
    assert exc.value.details["actual_mesh"] == actual_mesh
    assert exc.value.details["solution_indices"] == [1, 0]
    assert info.tuple_calls == [(2, 1)]


@pytest.mark.parametrize("solver_sequence", ["sol9", None])
def test_parametric_solution_without_matching_solver_sequence_is_refused(monkeypatch, solver_sequence):
    from comsol_mcp import _g3_w16

    _backend, executor = _configured_executor()
    info = _ParametricSolutionInfo(solver_sequence=solver_sequence)
    model = _ParametricModel(["sol2"], {0: "mesh1", 1: "mesh1"}, info)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    with pytest.raises(ExecutionContractError, match="solver sequence") as exc:
        executor._verify_solver_and_mesh_binding(
            executor.source_ref,
            {"solution": "sol2", "study": "std1", "outer": 2, "inner": 1},
            {"study": "std1"})
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["solver_sequence"] == solver_sequence
    assert exc.value.details["study_solver_sequences"] == ["sol2"]


def test_preflight_pins_checkpoint_and_validates_mesh_study_and_datasets_before_branch(monkeypatch, tmp_path):
    from comsol_mcp import _g3_w16
    from comsol_mcp import _g3_results

    backend, executor = _configured_executor()
    executor.plan = None
    executor.budget = None
    mesh_node = SimpleNamespace()
    study_node = SimpleNamespace()
    component = SimpleNamespace()
    dataset_node = SimpleNamespace()
    feature_list = SimpleNamespace()

    monkeypatch.setattr(_g2_checkpoint_ops, "checkpoint_input", lambda *_args: (
        {"checkpoint_id": "cp1", "source_binding": {"model_ref": SOURCE_REF, "revision": 3},
         "sha256": "b" * 64}, tmp_path / "cp1.mph"))
    monkeypatch.setattr(_g3_w16, "_mesh_sequence_context",
                        lambda *_args, **_kwargs: (MESH_PATH, mesh_node, "comp1", "mesh1"))
    monkeypatch.setattr(_g3_w16, "_require_component", lambda *_args: component)
    monkeypatch.setattr(_g3_w16, "_study_context",
                        lambda *_args, **_kwargs: (STUDY_PATH, study_node, "std1"))
    monkeypatch.setattr(_g3_w16, "_feature_rows",
                        lambda _study: [{"tag": "time1", "type_id": "Transient", "label": None}])
    monkeypatch.setattr(_g3_w16, "tag_list", lambda node: ["refine0"] if node is feature_list else ["geom1"])

    step = _Step()
    def call(node, method, *args):
        if node is mesh_node and method == "geom": return "geom1"
        if node is mesh_node and method == "feature": return feature_list
        if node is component and method == "geom": return object()
        if node is study_node and method == "feature": return feature_list
        if node is feature_list and method == "get": return step
        if node is step and method == "mesh": return step.mesh(*args)
        if node is dataset_node and method == "getType": return "Solution"
        raise AssertionError((node, method, args))

    monkeypatch.setattr(_g3_w16, "_call", call)
    monkeypatch.setattr(convergence, "_call", call)
    def resolve_dataset(_worker, _model_tag, path, **_kwargs):
        assert path == DATASET_PATH
        return DATASET_PATH, dataset_node

    monkeypatch.setattr(_g3_w16, "resolve_path", resolve_dataset)
    monkeypatch.setattr(_g3_results, "dataset_solution_indices", lambda *_args, **_kwargs: {})
    definition = {"mesh_path": MESH_PATH, "study_path": STUDY_PATH,
                  "source_checkpoint_id": "cp1",
                  "levels": [{"case_id": "one", "refinement": {"nrefine": 1}},
                             {"case_id": "two", "refinement": {"nrefine": 2}}]}
    result = executor.preflight(worker=executor.worker, model_tag="source", definition=definition,
                                metric_refs=[{"metric_id": "m1", "version": 1,
                                              "definition_sha256": METRIC_SHA,
                                              "definition": {"solution": {"dataset": "dset1"}}}],
                                source_checkpoint_id="cp1", level_count=2)
    assert result["status"] == "PREFLIGHTED"
    assert result["study"]["source_step_meshes"][0]["source_mesh_readback"] == "auto"
    assert result["metric_datasets"][METRIC_SHA]["path"] == DATASET_PATH
    assert set(executor.plan["refine_tags"]) == {"one", "two"}
    assert executor.budget.status()["max_cases"] == 2
    assert backend.service.calls == []


def test_execute_case_stops_and_freezes_after_study_run_uncertainty(monkeypatch):
    from comsol_mcp import _g3_ops, _g3_results, _g3_w16

    backend, executor = _configured_executor()
    model = _Model()
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    monkeypatch.setattr(convergence, "property_get", lambda *_args: {
        "properties": [{"name": "numrefine", "value": {"kind": "integer", "shape": [], "data": 1}}]})

    def run_owned(_backend, _operation, source_ref, body, _execution, _op_id, metadata, _path, _proof):
        assert body["checkpoint_id"] == "cp1"
        branch_mapping = {**source_ref.as_dict(), "model_tag": "branch_case1"}
        branch_ref = model_ref_from_mapping(branch_mapping)
        backend.service.ledger.states[branch_ref.model_tag] = _State(branch_ref)
        return {"success": True, "data": {"status": "SUCCEEDED", "complete": True,
                "checkpoint_id": "cp1", "branch_model_ref": branch_mapping, "branch_revision": 0,
                "admission_source_identity": {"model_ref": SOURCE_REF, "revision": 3},
                "source_pointer_restored": True, "source_unchanged_within_scope": True,
                "cleanup": {"policy": "persistent owned branch retained"},
                "evidence": {"checkpoint_after_sha256": metadata["sha256"],
                             "clone_after_sha256": metadata["sha256"]},
                "persistence": {"verified": True}}}

    monkeypatch.setattr(_g2_checkpoint_ops, "run_owned", run_owned)
    calls = []
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.feature_create",
                        lambda *_args: {"status": "APPLIED", "ok": True})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.build",
                        lambda *_args: calls.append("mesh.build") or {
                            "status": "APPLIED", "ok": True, "built_feature_range": ["mc_case1"]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.statistics",
                        lambda *_args: {"is_complete": True, "is_empty": False, "element_count": 100})
    monkeypatch.setitem(_g3_ops.DISPATCH, "study.run",
                        lambda *_args: calls.append("study.run") or {
                            "status": "DISPATCHED_UNVERIFIED", "ok": False,
                            "execution_state_unknown": True, "partial_change": True})
    # The producer chain classifies the branch axes before Study.run, so the
    # first read must be satisfied; any read after the unverified run means
    # solution binding continued past a dispatch-uncertain solve.
    pre_run_axes = {"binding_complete": True, "solution": "sol1", "study": "std1",
                    "dataset_binding": {"solution": "sol1"},
                    "solnum_pairs": [{"outer": 1, "inner": 1, "solnum": 1}]}
    axes_reads: list[int] = []

    def read_axes(*_args, **_kwargs):
        axes_reads.append(1)
        if len(axes_reads) == 1:
            return pre_run_axes
        return pytest.fail("metric binding must not continue after failed Study.run")

    monkeypatch.setattr(_g3_results, "dataset_solution_indices", read_axes)

    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(worker=executor.worker, source_model_ref=SOURCE_REF,
                              source_revision=3, source_checkpoint_id="cp1", mesh_path=MESH_PATH,
                              study_path=STUDY_PATH, case_id="case1", refinement={"nrefine": 1},
                              metric_refs=[{"metric_id": "m1", "version": 1,
                                            "definition_sha256": METRIC_SHA,
                                            "definition": {"solution": {"dataset": "dset1"}}}],
                              metric_sha256=[METRIC_SHA], operation_id="outer-op")
    assert exc.value.code == "EXECUTION_STATE_UNKNOWN"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "study_run", evidence.get("failure")
    assert evidence["branch_model_ref"]["model_tag"] == "branch_case1"
    assert evidence["checkpoint_id"] == "cp1"
    assert evidence["raw"]["study_run"]["status"] == "DISPATCHED_UNVERIFIED"
    assert evidence["run_budget"]["cases_evaluated"] == 1
    assert calls == ["mesh.build", "study.run"]
    assert backend.frozen and backend.frozen[0][0]["model_tag"] == "branch_case1"
    assert len(axes_reads) == 1


def test_source_identity_mismatch_before_first_branch_is_prewrite_refusal():
    backend, executor = _configured_executor()
    backend.service.ledger.states["source"].revision = 4

    with pytest.raises(PreWriteRefusal) as exc:
        executor.execute_case(worker=executor.worker, source_model_ref=SOURCE_REF,
                              source_revision=3, source_checkpoint_id="cp1", mesh_path=MESH_PATH,
                              study_path=STUDY_PATH, case_id="case1", refinement={"nrefine": 1},
                              metric_refs=[{"metric_id": "m1", "version": 1,
                                            "definition_sha256": METRIC_SHA,
                                            "definition": {"solution": {"dataset": "dset1"}}}],
                              metric_sha256=[METRIC_SHA], operation_id="outer-op")

    assert exc.value.code == "REVISION_CONFLICT"
    assert exc.value.stage == "validation"
    assert exc.value.details["phase"] == "source_identity"
    assert not executor.plan.get("branch_started")
    assert backend.frozen == []
    assert backend.service.calls == []


@pytest.mark.parametrize("readback,accepted", [
    ({"kind": "integer", "shape": [], "data": 1}, True),
    ({"kind": "int32", "shape": [], "data": 1}, True),
    ({"kind": "int64", "shape": [], "data": 1}, True),
    ({"kind": "float64", "shape": [], "data": 1.0}, True),
    ({"kind": "float64", "shape": [], "data": 1}, True),
    ({"kind": "float64", "shape": [], "data": 1.5}, False),
    ({"kind": "integer", "shape": [], "data": 2}, False),
    ({"kind": "float64", "shape": [], "data": 2.0}, False),
    ({"kind": "integer", "shape": [], "data": True}, False),
    ({"kind": "float64", "shape": [], "data": True}, False),
    ({"kind": "float64", "shape": [], "data": "1.0"}, False),
    ({"kind": "float64", "shape": [1], "data": [1.0]}, False),
    ({"kind": "float64", "shape": [], "data": float("nan")}, False),
    ({"kind": "float64", "shape": [], "data": float("inf")}, False),
])
def test_successful_case_binds_selected_mesh_on_owned_branch_and_records_real_tuple(monkeypatch, readback, accepted):
    from comsol_mcp import _g3_ops, _g3_results, _g3_w16

    backend, executor = _configured_executor()
    source_model = _Model()
    branch_model = _Model()
    models = {"source": source_model}
    calls = []
    axes = {"binding_complete": True, "solution": "sol1", "study": "std1",
            "dataset_binding": {"solution": "sol1"},
            "solnum_pairs": [{"outer": 1, "inner": 1, "solnum": 1}]}
    observation = {"observation_id": "obs_mesh_case1", "sha256": "c" * 64}

    def run_owned(_backend, _operation, source_ref, body, _execution, _op_id, metadata, _path, _proof):
        assert body["checkpoint_id"] == "cp1"
        branch_mapping = {**source_ref.as_dict(), "model_tag": "branch_case1"}
        branch_ref = model_ref_from_mapping(branch_mapping)
        models[branch_ref.model_tag] = branch_model
        backend.service.ledger.states[branch_ref.model_tag] = _State(branch_ref)
        return {"success": True, "data": {"status": "SUCCEEDED", "complete": True,
                "checkpoint_id": "cp1", "branch_model_ref": branch_mapping, "branch_revision": 0,
                "admission_source_identity": {"model_ref": SOURCE_REF, "revision": 3},
                "source_pointer_restored": True, "source_unchanged_within_scope": True,
                "cleanup": {"policy": "persistent owned branch retained"},
                "evidence": {"checkpoint_after_sha256": metadata["sha256"],
                             "clone_after_sha256": metadata["sha256"]},
                "persistence": {"verified": True}}}

    def study_run(_worker, model_tag, _arguments):
        assert model_tag == "branch_case1"
        calls.append("study.run")
        return {"status": "APPLIED", "ok": True, "solver_sequences": ["seq1"]}

    def evaluate(_worker, model_tag, args):
        assert model_tag == "branch_case1"
        assert args["solution"] == {"dataset": "dset1", "solution": "sol1", "outer": 1, "inner": 1}
        calls.append("metric.evaluate")
        return {"items": [{"definition_sha256": METRIC_SHA, "unit": "m",
                            "observation_ref": observation,
                            "values": [{"outer": 1, "inner": 1, "solnum": 1, "value": 2.5}]}]}

    monkeypatch.setattr(_g2_checkpoint_ops, "run_owned", run_owned)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, tag: models[tag])
    monkeypatch.setattr(convergence, "property_get", lambda *_args: {
        "properties": [{"name": "numrefine", "value": readback}]})
    monkeypatch.setattr(_g3_results, "dataset_solution_indices", lambda *_args, **_kwargs: axes)
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.feature_create",
                        lambda *_args: calls.append("mesh.feature_create") or {"status": "APPLIED", "ok": True})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.build",
                        lambda *_args: calls.append("mesh.build") or {
                            "status": "APPLIED", "ok": True,
                            "built_feature_range": [executor.plan["refine_tags"]["case1"]]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.statistics",
                        lambda *_args: {"is_complete": True, "is_empty": False, "element_count": 100})
    monkeypatch.setitem(_g3_ops.DISPATCH, "study.run", study_run)
    monkeypatch.setitem(_g3_ops.DISPATCH, "metric.evaluate", evaluate)

    try:
        result = executor.execute_case(worker=executor.worker, source_model_ref=SOURCE_REF,
                                       source_revision=3, source_checkpoint_id="cp1", mesh_path=MESH_PATH,
                                       study_path=STUDY_PATH, case_id="case1", refinement={"nrefine": 1},
                                       metric_refs=[{"metric_id": "m1", "version": 1,
                                                     "definition_sha256": METRIC_SHA,
                                                     "definition": {"solution": {"dataset": "dset1"}}}],
                                       metric_sha256=[METRIC_SHA], operation_id="outer-op")
    except ExecutionContractError as exc:
        if accepted:
            pytest.fail(f"successful branch case failed: {exc.code} details={exc.details!r}; cause={exc.__cause__!r}")
        assert exc.code == "READBACK_MISMATCH"
        assert exc.details["case_evidence"]["phase"] == "create_refine"
        assert calls == ["mesh.feature_create"]
        return

    assert accepted, f"invalid readback was accepted: {readback!r}"
    assert result["status"] == "SUCCEEDED"
    assert result["observations"][METRIC_SHA]["value"] == {"value": 2.5, "unit": "m"}
    assert result["study_readback"]["selected_solution_tuples"][METRIC_SHA]["actual_binding"]["solution_mesh"] == "mesh1"
    assert result["study_mesh_bindings"][0]["source_mesh"] == "auto"
    assert result["study_mesh_bindings"][0]["mesh_readback"] == "mesh1"
    assert source_model.step.selected_mesh == "auto"
    assert branch_model.step.selected_mesh == "mesh1"
    assert calls == ["mesh.feature_create", "mesh.build", "study.run", "metric.evaluate"]
    assert result["run_budget"]["cases_evaluated"] == 1


def _run_parametric_case(monkeypatch, meshes_by_object_index):
    """Full owned-branch case for a Parametric sweep: dset2 -> sol2, the
    registered selector picks outer=2, and the stored solution object for
    that outer level is resolved through SolutionInfo.getISol(2, 1)."""
    from comsol_mcp import _g2_checkpoint_ops, _g3_ops, _g3_results, _g3_w16

    backend, executor = _configured_executor()
    executor.plan["datasets"][METRIC_SHA] = {
        **executor.plan["datasets"][METRIC_SHA],
        "dataset": "dset2",
        "path": {"segments": [{"accessor": "result"}, {"collection": "dataset", "tag": "dset2"}]},
        "requested_outer": 2,
    }
    source_model = _Model()
    info = _ParametricSolutionInfo()
    branch_model = _ParametricModel(["sol2"], meshes_by_object_index, info)
    models = {"source": source_model}

    def run_owned(_backend, _operation, source_ref, body, _execution, _op_id, metadata, _path, _proof):
        assert body["checkpoint_id"] == "cp1"
        branch_mapping = {**source_ref.as_dict(), "model_tag": "branch_case1"}
        branch_ref = model_ref_from_mapping(branch_mapping)
        models[branch_ref.model_tag] = branch_model
        backend.service.ledger.states[branch_ref.model_tag] = _State(branch_ref)
        return {"success": True, "data": {"status": "SUCCEEDED", "complete": True,
                "checkpoint_id": "cp1", "branch_model_ref": branch_mapping, "branch_revision": 0,
                "admission_source_identity": {"model_ref": SOURCE_REF, "revision": 3},
                "source_pointer_restored": True, "source_unchanged_within_scope": True,
                "cleanup": {"policy": "persistent owned branch retained"},
                "evidence": {"checkpoint_after_sha256": metadata["sha256"],
                             "clone_after_sha256": metadata["sha256"]},
                "persistence": {"verified": True}}}

    axes = {"binding_complete": True, "solution": "sol2", "study": "std1",
            "dataset_binding": {"solution": "sol2"},
            "solnum_pairs": [{"outer": 1, "inner": 1, "solnum": 3},
                              {"outer": 2, "inner": 1, "solnum": 4}]}

    def evaluate(_worker, model_tag, args):
        assert model_tag == "branch_case1"
        assert args["solution"] == {"dataset": "dset2", "solution": "sol2",
                                     "outer": 2, "inner": 1}
        return {"items": [{"definition_sha256": METRIC_SHA, "unit": "m",
                            "observation_ref": {"observation_id": "obs_param_case1",
                                                "sha256": "d" * 64},
                            "values": [{"outer": 2, "inner": 1, "solnum": 4, "value": 3.5}]}]}

    monkeypatch.setattr(_g2_checkpoint_ops, "run_owned", run_owned)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, tag: models[tag])
    monkeypatch.setattr(_g3_w16, "_call",
                        lambda node, method, *args: getattr(node, method)(*args))
    monkeypatch.setattr(convergence, "property_get", lambda *_args: {
        "properties": [{"name": "numrefine",
                       "value": {"kind": "integer", "shape": [], "data": 1}}]})
    monkeypatch.setattr(_g3_results, "dataset_solution_indices", lambda *_args, **_kwargs: axes)
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.feature_create",
                        lambda *_args: {"status": "APPLIED", "ok": True})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.build", lambda *_args: {
        "status": "APPLIED", "ok": True,
        "built_feature_range": [executor.plan["refine_tags"]["case1"]]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.statistics",
                        lambda *_args: {"is_complete": True, "is_empty": False,
                                        "element_count": 100})
    monkeypatch.setitem(_g3_ops.DISPATCH, "study.run", lambda *_args: {
        "status": "APPLIED", "ok": True, "solver_sequences": ["sol2"]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "metric.evaluate", evaluate)
    return backend, executor, info


def _parametric_case_request(executor):
    return dict(worker=executor.worker, source_model_ref=SOURCE_REF, source_revision=3,
                source_checkpoint_id="cp1", mesh_path=MESH_PATH, study_path=STUDY_PATH,
                case_id="case1", refinement={"nrefine": 1},
                metric_refs=[{"metric_id": "m1", "version": 1,
                              "definition_sha256": METRIC_SHA,
                              "definition": {"solution": {"dataset": "dset2", "outer": 2}}}],
                metric_sha256=[METRIC_SHA], operation_id="outer-op")


def test_execute_case_parametric_dset2_selects_outer_and_binds_its_object(monkeypatch):
    _backend, executor, info = _run_parametric_case(monkeypatch, {0: "mesh1", 1: "mesh1"})
    result = executor.execute_case(**_parametric_case_request(executor))
    assert result["status"] == "SUCCEEDED"
    selected = result["study_readback"]["selected_solution_tuples"][METRIC_SHA]
    assert selected["dataset"] == "dset2"
    assert selected["solution"] == "sol2"
    assert (selected["outer"], selected["inner"], selected["solnum"]) == (2, 1, 4)
    assert selected["actual_binding"]["solution_indices"] == [1, 0]
    assert selected["actual_binding"]["solution_mesh"] == "mesh1"
    assert info.tuple_calls == [(2, 1)]
    assert result["observations"][METRIC_SHA]["selected_solution"] == {
        "dataset": "dset2", "solution": "sol2", "study": "std1",
        "outer": 2, "inner": 1, "solnum": 4}


def test_execute_case_parametric_stale_mesh_stops_case_and_freezes_branch(monkeypatch):
    backend, executor, info = _run_parametric_case(monkeypatch,
                                                    {0: "mesh1", 1: "mesh1_stale"})
    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(**_parametric_case_request(executor))
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "solution_binding"
    assert evidence["branch_model_ref"]["model_tag"] == "branch_case1"
    assert backend.frozen and backend.frozen[0][0]["model_tag"] == "branch_case1"
    assert info.tuple_calls == [(2, 1)]

# --- attached Stationary count-only route (live 6.4 shape) ---------------------
#
# Live probes on COMSOL 6.4.0.293 show an attached Stationary sequence publishing
# an empty SolutionInfo outer axis and an empty SolverSequence.getMesh(geometry)
# association even after an explicit StudyFeature.mesh binding.  These fixtures
# reproduce that readback shape in software only: no native acceptance is claimed.


class _StationarySolution:
    def __init__(self, stored_mesh="", *, sequences=("sol1",), study="std1",
                 sequence_type="SolverSequence", type_id="Stationary", attached=True):
        self.stored_mesh = stored_mesh
        self.sequences = list(sequences)
        self.study_tag = study
        self.sequence_type = sequence_type
        self.type_id = type_id
        self.attached = attached
        self.mesh_calls: list[tuple[Any, ...]] = []

    def study(self):
        return self.study_tag

    def getType(self):
        return self.type_id

    def getSequenceType(self):
        return self.sequence_type

    def isAttached(self):
        return self.attached

    def getMesh(self, geometry, *extra):
        assert not extra, "the stationary route must not invent a getMesh iMulti argument"
        self.mesh_calls.append((geometry,))
        return self.stored_mesh

    def getSolutioninfo(self):
        raise AssertionError("stationary count-only route must not read SolutionInfo tuple getters")


class _StationaryModel:
    def __init__(self, solution, sequences=("sol1",)):
        self.step = _Step()
        self.study_node = _StationaryStudy(self.step, sequences)
        self.solution = solution

    def study(self, tag):
        assert tag == "std1"
        return self.study_node

    def sol(self):
        solution = self.solution

        class _SolList:
            def get(self, tag):
                assert tag == "sol1"
                return solution

        return _SolList()


class _StationaryStudy:
    def __init__(self, step, sequences):
        self.step = step
        self.sequences = list(sequences)

    def feature(self):
        return _FeatureList(self.step)

    def getSolverSequences(self, kind):
        assert kind == "SolverSequence"
        return list(self.sequences)


def _stationary_axes(*, count=1, solution="sol1", study="std1", dataset="dset1",
                     binding_complete=True, membership="VERIFIED", attached=True,
                     solution_empty=False, solution_type="Stationary"):
    singleton = count == 1
    return {
        "binding_complete": False, "pair_mapping_complete": False, "solnum_pairs": [],
        "solution": solution, "study": study, "solution_empty": solution_empty,
        "dataset_binding": {"binding_complete": binding_complete, "solution": solution,
                            "dataset": dataset},
        "numeric_count_observation": {
            "status": ("VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT" if singleton
                       else "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"),
            "witness_kind": ("attached_stationary_count_only_singleton" if singleton
                             else "attached_stationary_count_only"),
            "numeric_solution_count": count,
            "solution_axes_pair_mapping_complete": False,
            "attached_study_membership": {"status": membership, "study": study},
            "observation": {"solution_type": solution_type, "sequence_type": "SolverSequence",
                            "attached": attached, "study": study,
                            "solution_identity_matches_dataset_study": True},
        },
    }


def _stationary_no_witness_axes():
    """A branch sequence with no stored solutions and no usable count witness."""
    axes = _stationary_axes(solution_empty=True)
    axes["numeric_count_observation"] = {
        "status": "UNVERIFIED", "numeric_solution_count": None,
        "solution_axes_pair_mapping_complete": False, "observation": None, "reasons":
        ["no stored solution data to observe"]}
    return axes


def _full_stationary_chain():
    return {"cleared_before_run": {"verified": True, "solutions": ["sol1"]},
            "fresh_run_receipt": True, "unique_attached_solver_sequence": False,
            "study_mesh_rechecked": True, "mesh_statistics_identity": True,
            "branch_revision_stable": True}


@pytest.mark.parametrize("axes_change", [
    {"count": 2},
    {"membership": "UNVERIFIED"},
    {"binding_complete": False},
    {"attached": False},
    {"study": "std2"},
])
def test_stationary_count_only_selection_requires_the_exact_singleton_witness(axes_change):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    kwargs = {"count": 1}
    kwargs.update(axes_change)
    axes = _stationary_axes(**kwargs)
    with pytest.raises(ExecutionContractError) as exc:
        executor._select_solution_tuple({}, {"dataset": "dset1"}, axes, None, case_id="case1")
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"


def test_stationary_count_only_selection_refuses_explicit_outer_selector():
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    with pytest.raises(ExecutionContractError) as exc:
        executor._select_solution_tuple({}, {"dataset": "dset1", "requested_outer": 1},
                                        _stationary_axes(), None, case_id="case1")
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["case_evidence"]["requested_outer"] == 1


def test_stationary_count_only_selection_publishes_no_invented_tuple():
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    selected = executor._select_solution_tuple({}, {"dataset": "dset1"}, _stationary_axes(),
                                               None, case_id="case1")
    assert selected["selection_mode"] == "stationary_count_only_singleton"
    assert (selected["outer"], selected["inner"], selected["solnum"]) == (None, None, None)
    assert selected["numeric_solution_count"] == 1
    assert selected["axes_scope"] == "numeric_count_only_outer_inner_unverified"


def _stationary_binding(executor, monkeypatch, solution, *, sequences=("sol1",), chain=None):
    from comsol_mcp import _g3_w16

    model = _StationaryModel(solution, sequences=sequences)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    selected = executor._select_solution_tuple({}, {"dataset": "dset1"}, _stationary_axes(),
                                               None, case_id="case1")
    return executor._verify_solver_and_mesh_binding(
        executor.source_ref, selected, _stationary_axes(),
        chain=_full_stationary_chain() if chain is None else chain, case_id="case1")


def test_stationary_binding_accepts_empty_mesh_readback_only_with_full_chain(monkeypatch):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    solution = _StationarySolution("")
    evidence = _stationary_binding(executor, monkeypatch, solution)
    assert evidence["study_solver_sequences"] == ["sol1"]
    assert evidence["solution_study"] == "std1"
    assert evidence["stored_mesh_name_readback"] == ""
    assert evidence["mesh_provenance"] == (
        "execution_producer_chain_only;engine_stored_mesh_name_not_exposed;"
        "no_direct_stored_mesh_identity_claim")
    assert evidence["producer_chain"]["unique_attached_solver_sequence"] is True
    assert solution.mesh_calls == [("geom1",)]
    assert "SolverSequence.getMesh(geometry)" in evidence["evidence"]


def test_stationary_binding_accepts_matching_engine_reported_mesh_name(monkeypatch):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    evidence = _stationary_binding(executor, monkeypatch, _StationarySolution("mesh1"))
    assert evidence["mesh_provenance"] == "engine_reported_stored_mesh_name_matches_selected_mesh"


@pytest.mark.parametrize("stored_mesh", ["mesh1_stale", "mesh_other"])
def test_stationary_binding_refuses_wrong_engine_reported_mesh_name(monkeypatch, stored_mesh):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    with pytest.raises(ExecutionContractError) as exc:
        _stationary_binding(executor, monkeypatch, _StationarySolution(stored_mesh))
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["actual_mesh"] == stored_mesh
    assert exc.value.details["expected_mesh"] == "mesh1"


@pytest.mark.parametrize("broken_link", ["cleared_before_run", "fresh_run_receipt",
                                         "study_mesh_rechecked", "mesh_statistics_identity",
                                         "branch_revision_stable"])
def test_stationary_binding_refuses_incomplete_producer_chain(monkeypatch, broken_link):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    chain = _full_stationary_chain()
    if broken_link == "cleared_before_run":
        chain["cleared_before_run"] = {"verified": False, "solutions": []}
    else:
        chain[broken_link] = False
    with pytest.raises(ExecutionContractError) as exc:
        _stationary_binding(executor, monkeypatch, _StationarySolution(""), chain=chain)
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert exc.value.details["missing_chain_links"]


@pytest.mark.parametrize("sequences,study_tag", [(["sol1", "sol2"], "std1"),
                                                 (["sol1"], "std2")])
def test_stationary_binding_refuses_non_unique_or_foreign_study_attachment(monkeypatch,
                                                                          sequences, study_tag):
    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    solution = _StationarySolution("", study=study_tag)
    with pytest.raises(ExecutionContractError) as exc:
        _stationary_binding(executor, monkeypatch, solution, sequences=sequences)
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert "unique solver sequence" in str(exc.value)


def test_empty_branch_sequence_probe_refuses_non_stationary_before_any_clear(monkeypatch):
    from comsol_mcp import _g3_w16

    _backend, executor = _configured_executor()
    executor.plan["branch_started"] = True
    solution = _StationarySolution("", type_id="Transient")
    model = _StationaryModel(solution)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, _tag: model)
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    probe = executor._probe_branch_sequence_stationary(executor.source_ref, "sol1")
    assert probe["verified"] is False
    assert probe["readback"]["solution_type"] == "Transient"

def _run_stationary_case(monkeypatch, *, axes=None, clear_verified=True, stored_mesh="",
                         sequences=("sol1",), sequence_type_id="Stationary", attached=True,
                         dataset=None):
    """Full owned-branch Stationary case; returns (backend, executor, solution, calls)."""
    from comsol_mcp import _g2_checkpoint_ops, _g3_ops, _g3_results, _g3_w16, _g3_solver_ops

    backend, executor = _configured_executor()
    if dataset is not None:
        executor.plan["datasets"][METRIC_SHA] = {**executor.plan["datasets"][METRIC_SHA], **dataset}
    axes = _stationary_axes(solution_empty=False) if axes is None else axes
    source_model = _Model()
    solution = _StationarySolution(stored_mesh, sequences=sequences,
                                   sequence_type=sequence_type_id, attached=attached)
    branch_model = _StationaryModel(solution, sequences=sequences)
    models = {"source": source_model}
    calls: list[str] = []

    def run_owned(_backend, _operation, source_ref, body, _execution, _op_id, metadata, _path, _proof):
        branch_mapping = {**source_ref.as_dict(), "model_tag": "branch_case1"}
        branch_ref = model_ref_from_mapping(branch_mapping)
        models[branch_ref.model_tag] = branch_model
        backend.service.ledger.states[branch_ref.model_tag] = _State(branch_ref)
        return {"success": True, "data": {"status": "SUCCEEDED", "complete": True,
                "checkpoint_id": "cp1", "branch_model_ref": branch_mapping, "branch_revision": 0,
                "admission_source_identity": {"model_ref": SOURCE_REF, "revision": 3},
                "source_pointer_restored": True, "source_unchanged_within_scope": True,
                "cleanup": {"policy": "persistent owned branch retained"},
                "evidence": {"checkpoint_after_sha256": metadata["sha256"],
                             "clone_after_sha256": metadata["sha256"]},
                "persistence": {"verified": True}}}

    def solution_clear(_worker, _model_tag, _arguments):
        calls.append("solver.solution_clear")
        return {"status": "CLEARED", "clear_dispatched": True,
                "after": {"values": {"isEmpty": clear_verified}}}

    def study_run(_worker, model_tag, _arguments):
        calls.append("study.run")
        return {"status": "APPLIED", "ok": True, "study_tag": "std1", "steps": ["stat"],
                "solver_sequences": list(sequences), "computation_before": -1,
                "computation_after": 1796743234308, "computation_timestamp_changed": True}

    def evaluate(_worker, model_tag, args):
        calls.append("metric.evaluate")
        assert args["solution"] == {"dataset": "dset1", "solution": "sol1"}
        return {"items": [{"definition_sha256": METRIC_SHA, "unit": "V",
                           "observation_ref": {"observation_id": "obs_stationary_case1",
                                               "sha256": "e" * 64},
                           "solution_axes_scope": "numeric_count_only_outer_inner_unverified",
                           "values": [{"outer": None, "inner": None, "solnum": None,
                                       "stored_solution": 1, "value": 2.5}]}]}

    monkeypatch.setattr(_g2_checkpoint_ops, "run_owned", run_owned)
    monkeypatch.setattr(_g3_w16, "bound_model", lambda _worker, tag: models[tag])
    monkeypatch.setattr(_g3_w16, "_call", lambda node, method, *args: getattr(node, method)(*args))
    monkeypatch.setattr(_g3_solver_ops, "solver_solution_clear", solution_clear)
    monkeypatch.setattr(_g3_results, "dataset_solution_indices", lambda *_args, **_kwargs: axes)
    monkeypatch.setattr(convergence, "property_get", lambda *_args: {
        "properties": [{"name": "numrefine",
                        "value": {"kind": "integer", "shape": [], "data": 1}}]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.feature_create",
                        lambda *_args: calls.append("mesh.feature_create") or {"status": "APPLIED", "ok": True})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.build", lambda *_args: calls.append("mesh.build") or {
        "status": "APPLIED", "ok": True, "built_feature_range": [executor.plan["refine_tags"]["case1"]]})
    monkeypatch.setitem(_g3_ops.DISPATCH, "mesh.statistics", lambda *_args: {
        "is_complete": True, "is_empty": False, "element_count": 100, "sdim": 2,
        "build_time_ms": 12, "elements_by_dimension": {2: 100}})
    monkeypatch.setitem(_g3_ops.DISPATCH, "study.run", study_run)
    monkeypatch.setitem(_g3_ops.DISPATCH, "metric.evaluate", evaluate)
    return backend, executor, solution, calls


def _stationary_case_request(executor):
    return dict(worker=executor.worker, source_model_ref=SOURCE_REF, source_revision=3,
                source_checkpoint_id="cp1", mesh_path=MESH_PATH, study_path=STUDY_PATH,
                case_id="case1", refinement={"nrefine": 1},
                metric_refs=[{"metric_id": "m1", "version": 1, "definition_sha256": METRIC_SHA,
                              "definition": {"solution": {"dataset": "dset1"}}}],
                metric_sha256=[METRIC_SHA], operation_id="outer-op")


def test_execute_case_stationary_clears_then_runs_and_metrics_the_singleton(monkeypatch):
    backend, executor, solution, calls = _run_stationary_case(monkeypatch)
    result = executor.execute_case(**_stationary_case_request(executor))
    assert result["status"] == "SUCCEEDED"
    assert calls == ["mesh.feature_create", "mesh.build", "solver.solution_clear",
                     "study.run", "metric.evaluate"]
    assert result["study_readback"]["solution_axes_mode"] == "stationary_count_only_singleton"
    selected = result["study_readback"]["selected_solution_tuples"][METRIC_SHA]
    assert selected["selection_mode"] == "stationary_count_only_singleton"
    assert (selected["outer"], selected["inner"], selected["solnum"]) == (None, None, None)
    assert selected["actual_binding"]["mesh_provenance"] == (
        "execution_producer_chain_only;engine_stored_mesh_name_not_exposed;"
        "no_direct_stored_mesh_identity_claim")
    assert result["observations"][METRIC_SHA]["value"] == {"value": 2.5, "unit": "V"}
    assert result["observations"][METRIC_SHA]["selected_solution"]["outer"] is None
    chain = result["producer_chain"]
    assert chain["cleared_before_run"] == {"verified": True, "solutions": ["sol1"]}
    assert chain["fresh_run_receipt"] is True and chain["study_mesh_rechecked"] is True
    assert chain["mesh_statistics_identity"] is True and chain["branch_revision_stable"] is True
    assert chain["unique_attached_solver_sequence"] is True
    assert result["fresh_run_receipt"]["computation_timestamp_changed"] is True
    assert [name for name, _effect, _rid in backend.service.calls].count("solver_solution_clear") == 1
    clear_index = [name for name, _effect, _rid in backend.service.calls].index("solver_solution_clear")
    run_index = [name for name, _effect, _rid in backend.service.calls].index("study_run")
    assert clear_index < run_index
    assert result["mesh_readback"]["element_count"] == 100


@pytest.mark.parametrize("axes", [
    # A witness that does not verify Study membership cannot authorize a clear.
    _stationary_axes(membership="UNVERIFIED"),
    # A sequence with no stored solutions and no usable witness: the direct
    # identity probe is the only gate, and the branch below is Transient.
    _stationary_no_witness_axes(),
])
def test_execute_case_stationary_refuses_before_clearing_unprovable_solutions(monkeypatch, axes):
    backend, executor, _solution, calls = _run_stationary_case(
        monkeypatch, axes=axes, sequence_type_id="Transient")
    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(**_stationary_case_request(executor))
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "solution_producer_chain"
    inner = evidence["failure"]["details"]["case_evidence"]
    assert inner.get("clear_issued", False) is False
    refusal_proof = inner.get("reason") or inner.get("identity_probe", {}).get("verified")
    assert refusal_proof is not None and refusal_proof is not True
    assert "solver.solution_clear" not in calls and "study.run" not in calls


def test_execute_case_stationary_refuses_explicit_outer_selector_before_clear(monkeypatch):
    _backend, executor, _solution, calls = _run_stationary_case(
        monkeypatch, dataset={"requested_outer": 1})
    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(**_stationary_case_request(executor))
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "solution_producer_chain"
    inner = evidence["failure"]["details"]["case_evidence"]
    assert inner["clear_issued"] is False
    assert "explicit outer/inner selector" in inner["reason"]
    assert "solver.solution_clear" not in calls and "study.run" not in calls


def test_execute_case_stationary_stops_when_clear_is_not_verified_empty(monkeypatch):
    backend, executor, _solution, calls = _run_stationary_case(monkeypatch, clear_verified=False)
    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(**_stationary_case_request(executor))
    assert exc.value.code == "EXECUTION_STATE_UNKNOWN"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "solution_producer_chain"
    assert "solver.solution_clear" in calls and "study.run" not in calls
    assert backend.frozen and backend.frozen[0][0]["model_tag"] == "branch_case1"


def test_execute_case_stationary_wrong_stored_mesh_name_stops_after_run(monkeypatch):
    backend, executor, _solution, calls = _run_stationary_case(monkeypatch, stored_mesh="mesh_old")
    with pytest.raises(ExecutionContractError) as exc:
        executor.execute_case(**_stationary_case_request(executor))
    assert exc.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    evidence = exc.value.details["case_evidence"]
    assert evidence["phase"] == "solution_binding"
    assert "solver.solution_clear" in calls and "study.run" in calls and "metric.evaluate" not in calls
    assert backend.frozen and backend.frozen[0][0]["model_tag"] == "branch_case1"
