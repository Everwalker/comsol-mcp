"""Software fixtures only. Exercise the real W17 Interp and W21 observation path."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from comsol_mcp import _w21_execution as execution
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp._observation_store import observation_context
from comsol_mcp._tools_w21 import stage_state_transfer
from test_g3_w17 import FList, FNode, FNumericalFeature, FWiredTree


UNIT = "mol/m^3"
POINTS = [[0.25, 0.25], [0.75, 0.5]]
MAPPED = [[0.75, 0.375], [0.25, 0.5]]


def request(dataset, solution, variable, points):
    return {"points": points, "frame": "spatial", "coordinate_unit": "m",
            "spec": {"expressions": [variable], "units": [UNIT],
                     "solution": {"dataset": dataset, "solution": solution}}}


@pytest.fixture
def stage(tmp_path):
    tree = FWiredTree(sdim=2, numerical_real=[0, 1])
    worker = tree.worker
    worker.project_root = tmp_path
    state = SimpleNamespace(tree=tree, reads=[], runs=0, initial=[14., 23.], order=2,
                            mapped=[14., 23.], records={})
    tree.geom.getBoundingBox = lambda: [0., 1., 0., 1.]
    tree.dset1.props["frametype"] = "spatial"
    state.dataset = tree.dataset_list.create("out", "Solution")
    state.dataset.props.update(tree.dset1.props, solution="solB", data="solB")
    for dataset in (tree.dset1, state.dataset):
        dataset.getDouble = {"scalefactor": 1., "phase": 0.}.__getitem__
    state.target = tree.model.sol().create("solB", "SolverSequence")
    state.study = tree.model.study().create("second", "Study")
    state.study.collections["feature"] = FList()
    state.step = state.study.feature().create("evolve", "Transient")
    state.step.props.update(tunit="s", useinitsol="off", initmethod="sol")
    state.step.isActive = lambda: True
    state.step.solveFor = lambda uri: uri == "/physics/receiver"
    tree.component.collections["physics"] = FList()
    physics = tree.component.physics().create("receiver", "CoefficientFormPDE")
    physics.isActive = lambda: True
    physics.collections["feature"] = FList()
    state.feature = physics.feature().create("seed", "InitialValues")
    state.feature.props["ion"] = "0"
    state.feature.isActive = lambda: True
    state.feature.getValueType = lambda key: "String"

    def run():
        state.runs += 1

    state.study.run = run
    state.target.isEmpty = lambda: not state.runs
    for study, solver, start, tag in [(tree.study, tree.solver, 0., "std1"),
                                      (state.study, state.target, 1., "second")]:
        study.getLastComputationVersion = lambda: "synthetic"
        study.getLastComputationDate = lambda tag=tag: 10 + (state.runs if tag == "second" else 0)
        study.getLastComputationTime = lambda: 1
        solver.study = lambda tag=tag: tag
        solver.isAttached = lambda: True
        solver.getPVals = lambda *args, start=start: [start, start + 1.] if not args else [start + args[0] - 1.]
        solver.getPNames = lambda: ["t"]
        solver.getSize = lambda: [10, 2]
        solver.getSizeMulti = lambda: [1, 2]
        info = FNode(type_id="SolutionInfo")
        info.getOuterSolnum = lambda: [1]
        info.getSolnum = lambda outer, strict: [1, 2]
        info.getPNames = lambda pairs: [["t"] for _ in pairs]
        info.getPvals = lambda pairs, start=start: [[start + i - 1.] for _, i in pairs]
        info.getUnits = lambda pairs: [["s"] for _ in pairs]
        solver.getSolutioninfo = lambda info=info: info

    def interp(tag, kind):
        assert kind == "Interp"
        node = FNumericalFeature(tag, kind)
        node.getCoordinates = lambda: node.props["coord"]
        node.setIndex = lambda *args: None
        node.getStringArray = lambda key: (
            node.props["expr"] if key == "expr" else
            ["1" if "shapeorder(" in expr else UNIT for expr in node.props["expr"]])

        def data():
            dataset, exprs = node.props["data"], node.props["expr"]
            points = list(map(list, zip(*node.props["coord"])))
            state.reads.append((dataset, exprs, points))
            rows = []
            for expr in exprs:
                if "shapeorder(" in expr:
                    rows.append([[state.order] * len(points)] * 2)
                elif dataset == "out":
                    assert state.runs == 1 and expr == "ion"
                    rows.append([state.initial, [90., 91.]])
                elif "withsol(" in expr:
                    rows.append([state.mapped, state.mapped])
                else:
                    assert dataset == "dset1" and expr == "salt"
                    rows.append([[0.] * len(points), [14., 23.] if points == MAPPED else [51., 52.]])
            return rows

        node.getData = data
        return node

    tree.numerical_list.factory = interp
    store = SimpleNamespace(
        get_operation=lambda op: {"status": "SUCCEEDED" if op == "produce" else "RUNNING"},
        persist_artifact=lambda key, row: state.records.update({key: deepcopy(row)}),
        get_metadata=lambda table, key: deepcopy(state.records[key]))
    ref = {"model_tag": "Model", "session_id": "sid", "server_instance_id": "srv", "generation": 1}
    with observation_context(store, ref, 3, "produce", project_id="one"):
        checkpoint = execution.op_stage_checkpoint_create(worker, "Model", {
            "stage_id": "one", "timestamp_s": 1., "units": {"salt": UNIT},
            "sample": request("dset1", "sol1", "salt", [[0., 0.], [1., 1.]])})
    state.reads.clear()
    state.args = dict(checkpoint_id=checkpoint["checkpoint_id"], target_stage_id="second",
                      target_step="evolve", initial_tolerance=1e-5, variable_mapping={"salt": "ion"},
                      target_sample=request("out", "solB", "ion", deepcopy(POINTS)),
                      target_initial={"component": "comp1", "physics": "receiver",
                                      "feature": "seed", "property": "ion"},
                      coordinate_mapping={"type": "diagonal_affine", "direction": "target_to_source",
                                          "frame": "spatial", "coordinate_unit": "m",
                                          "scale": [-1., 0.5], "offset": [1., 0.25]})
    state.transfer = lambda: execution.op_stage_state_transfer(worker, "Model", state.args)
    with observation_context(store, ref, 3, "consume", project_id="one"):
        yield state


def test_mapped_transfer_uses_live_terminal_values_and_fresh_initial_field(stage):
    result = stage.transfer()
    assert stage.runs == 1 and not stage.tree.numerical_list.items
    assert result["status"] == "COMPLETE" and result["initial_max_abs_error"] == 0.
    assert result["source_points"] == MAPPED and result["initial_abs_errors"] == [0., 0.]
    assert result["source_tuple"]["inner"] == 2 and result["target_tuple"]["inner"] == 1
    assert result["variable_mapping_applied"] is True and result["coverage_status"] == "PARTIAL"
    assert result["initialization_readback"]["expression"] == stage.feature.props["ion"]
    assert stage.feature.props["ion"] == (
        "withsol('sol1',comp1.at2_spatial((-1.0)*x+(1.0[m]),(0.5)*y+(0.25[m]),salt),setind(t,'last'))")
    assert stage.step.props["initmethod"] == "init" and stage.step.props["useinitsol"] == "on"
    assert stage.reads[0][0] == "dset1" and stage.reads[0][2] == MAPPED
    assert stage.reads[-1][0] == "out" and stage.reads[-1][2] == POINTS
    assert stage.records[result["observation_ref"]["observation_id"]]["solution"] == "solB"
    assert any(row.get("result") == result for row in stage.records.values())


def test_tool_preserves_explicit_mapping(stage):
    body = stage_state_transfer(**stage.args)
    assert body["coordinate_mapping"] == stage.args["coordinate_mapping"]
    assert body["target_initial"] == stage.args["target_initial"]


def _gateway_body(request):
    from mcp.server.fastmcp import FastMCP
    from comsol_mcp import _tools_w21
    from comsol_mcp._managed_backend import ManagedBackend
    from comsol_mcp._mcp_gateway import GatewayRegistry

    server = FastMCP("stage-transfer")
    calls = []

    def dispatch(operation, body, execution):
        calls.append((operation, body, execution))
        return {"success": True, "data": {}}

    _tools_w21.register(GatewayRegistry(server, dispatcher=dispatch))
    revision = {"expected_revision": 3}
    asyncio.run(server.call_tool("stage.state_transfer", dict(request, execution=revision)))
    (operation, args, execution), = calls
    assert operation == "stage.state_transfer" and execution == revision
    return ManagedBackend._g2_body(args, operation)


@pytest.mark.parametrize("wrapper", [{}, {"arguments": {}}])
def test_gateway_distinguishes_legacy_and_mapped_transfers(stage, wrapper):
    legacy = dict(stage.args, variable_mapping={"salt": "salt"}, **wrapper)
    del legacy["coordinate_mapping"], legacy["target_initial"]
    stage.args, mapped = _gateway_body(legacy), stage.args
    assert not {"coordinate_mapping", "target_initial", "arguments"}.intersection(stage.args)
    # The legacy handler must check same-point sampling before dispatch.
    with pytest.raises(PreWriteRefusal, match="Target verification must use source spatial points"):
        stage.transfer()
    assert not stage.runs
    stage.args = _gateway_body(dict(mapped, **wrapper))
    assert "arguments" not in stage.args
    assert stage.transfer()["variable_mapping_applied"] is True
    assert stage.runs == 1


def test_gateway_does_not_hide_partial_mapping_or_conflicting_history(stage):
    with pytest.raises(ExecutionContractError, match="Conflicting values"):
        _gateway_body(dict(stage.args, arguments={"reset_history": True}))
    del stage.args["target_initial"]
    stage.args = _gateway_body(stage.args)
    with pytest.raises(PreWriteRefusal, match="One explicit target initial value"):
        stage.transfer()
    assert not stage.runs and not stage.reads


def test_mapping_tool_default_cannot_erase_nested_history_reset(stage):
    stage.args = stage_state_transfer(**stage.args, arguments={"reset_history": True})
    with pytest.raises(PreWriteRefusal, match="History resets"):
        stage.transfer()
    assert not stage.reads and not stage.runs


def test_initial_error_is_measured_even_when_expression_readback_matches(stage):
    stage.initial[0] += 0.25
    result = stage.transfer()
    assert result["status"] == "FAILED" and result["initial_abs_errors"] == [0.25, 0.]
    assert result["variable_mapping_applied"] is False
    assert result["initial_max_abs_error"] == 0.25


@pytest.mark.parametrize("bad", ["reset", "legacy", "frame", "outside", "source_outside", "wrong_unit",
                                 "field", "foreign", "previous", "incomplete", "nonfinite", "tolerance",
                                 "wrong_step", "target_frame", "dataset", "unsupported", "forged",
                                 "scaled", "phase", "caller_source"])
def test_unprovable_request_cannot_change_target(stage, bad):
    args = stage.args
    if bad == "reset":
        args["reset_history"] = True
    elif bad == "legacy":
        del args["coordinate_mapping"], args["target_initial"]
    elif bad == "frame":
        del args["coordinate_mapping"]["frame"]
    elif bad == "outside":
        args["target_sample"]["points"][0][0] = -1e-9
    elif bad == "source_outside":
        args["coordinate_mapping"]["offset"][0] = 2.
    elif bad == "wrong_unit":
        args["target_sample"]["spec"]["units"] = ["kg"]
    elif bad == "field":
        args["target_initial"]["property"] = "other"
    elif bad == "foreign":
        stage.records[next(k for k in stage.records if k.startswith("obs_"))]["project_id"] = "two"
    elif bad == "previous":
        stage.target.isEmpty = lambda: False
    elif bad == "incomplete":
        stage.tree.solver.getSolutioninfo().getUnits = lambda pairs: [["ms"] for _ in pairs]
    elif bad == "nonfinite":
        args["coordinate_mapping"]["scale"][0] = float("inf")
    elif bad == "tolerance":
        args["initial_tolerance"] = True
    elif bad == "wrong_step":
        stage.step.solveFor = lambda uri: False
    elif bad == "target_frame":
        stage.dataset.props["frametype"] = "material"
    elif bad == "dataset":
        stage.dataset.props["solution"] = "sol1"
    elif bad == "unsupported":
        args["coordinate_mapping"]["direction"] = "source_to_target"
    elif bad == "scaled":
        stage.tree.dset1.getDouble = {"scalefactor": 2., "phase": 0.}.__getitem__
    elif bad == "phase":
        stage.dataset.getDouble = {"scalefactor": 1., "phase": 90.}.__getitem__
    elif bad == "caller_source":
        args["source_values"] = [14., 23.]
    else:
        args["target_sample"]["values"] = [14., 23.]
    with pytest.raises(ExecutionContractError):
        stage.transfer()
    assert not stage.runs and not stage.reads
    assert not any(name == "set" for node in (stage.step, stage.feature) for name, _ in node.calls)


@pytest.mark.parametrize("bad", ["outside_mesh", "interpolation", "setting", "unknown", "stale_time"])
def test_unverified_or_unknown_engine_state_cannot_publish(stage, bad):
    if bad == "outside_mesh":
        stage.order = 0
    elif bad == "interpolation":
        stage.mapped[1] += 1.
    elif bad == "setting":
        stage.feature.set = lambda *_: None
    elif bad == "unknown":
        def unresolved(*args):
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "disconnected")
        stage.step.set = unresolved
    else:
        stage.target.getPVals = lambda *args: [2., 3.]
    with pytest.raises(ExecutionContractError) as exc:
        stage.transfer()
    assert not isinstance(exc.value, PreWriteRefusal)
    if bad == "unknown":
        assert exc.value.code == "EXECUTION_STATE_UNKNOWN"
    if bad != "stale_time":
        assert not stage.runs
    if bad in {"outside_mesh", "interpolation"}:
        assert stage.feature.props["ion"] == "0"
    assert not any(row["kind"] == "w21transfer" for row in stage.records.values())


@pytest.mark.parametrize("where", ["indices", "solve"])
def test_returned_unknown_stops_all_further_sampling_and_publication(stage, monkeypatch, where):
    name = "dataset_solution_indices" if where == "indices" else "study_run"
    original = getattr(execution, name)

    def unresolved(*args):
        return dict(original(*args), execution_state_unknown=True)

    monkeypatch.setattr(execution, name, unresolved)
    with pytest.raises(ExecutionContractError) as exc:
        stage.transfer()
    assert exc.value.code == "EXECUTION_STATE_UNKNOWN" and not exc.value.safe_retry
    assert stage.runs == (0 if where == "indices" else 1)
    assert len(stage.reads) == (0 if where == "indices" else 2)
    assert not any(row["producer"] == "consume" for row in stage.records.values())


def test_second_setting_invalidates_first_before_run(stage):
    setter = stage.step.set

    def reset_previous(key, value):
        setter(key, value)
        if key == "initmethod":
            stage.step.props["useinitsol"] = "off"

    stage.step.set = reset_previous
    with pytest.raises(ExecutionContractError):
        stage.transfer()
    assert not stage.runs
