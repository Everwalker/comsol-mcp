"""Focused regressions for the 13A stationary/derived dataset behavior."""
from __future__ import annotations

import re

import pytest

from comsol_mcp import _g3_results as results
from comsol_mcp._execution_contract import PreWriteRefusal
from comsol_mcp._managed_backend import ManagedBackend
from tests import test_g3_results as fixtures


def _stationary_cutpoint_tree():
    tree = fixtures._stationary_count_tree(1)
    # Match the inspected COMSOL witness: 689 DOFs and one stored solution.
    tree.solver.props["getSize"] = [689, 1]
    tree.solver.props["getSizeMulti"] = [1, 1]
    tree.solver.props["getNU"] = 1
    tree.datasets.items["cut1"] = fixtures.FNode(
        tag="cut1", type_id="CutPoint2D", props={"data": "dset1"},
    )
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]
    rejected_calls = []

    def rejected_get_solnums(args):
        rejected_calls.append(args)
        info._guard("getSolnums", args)
        raise fixtures._UnknownSolutionFlError()

    info.getSolnums = rejected_get_solnums
    return tree, info, rejected_calls


def _stationary_complete_pair_mapping_tree():
    tree, info, _rejected_calls = _stationary_cutpoint_tree()
    info.props["getOuterSolnum"] = [1]
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def empty_parameter_rows(method, pairs):
        info._guard(method, (pairs,))
        return [[] for _pair in pairs]

    info.getPNames = lambda pairs: empty_parameter_rows("getPNames", pairs)
    info.getPvals = lambda pairs: empty_parameter_rows("getPvals", pairs)
    info.getUnits = lambda pairs: empty_parameter_rows("getUnits", pairs)
    return tree


def _long_derived_chain(tree):
    tree.datasets.items["mid1"] = fixtures.FNode(
        tag="mid1", type_id="CutPoint2D", props={"data": "dset1"},
    )
    tree.datasets.items["cut1"] = fixtures.FNode(
        tag="cut1", type_id="CutLine2D", props={"data": "mid1"},
    )
    return results._resolve_dataset_binding(tree.model, "cut1", requested_solution="sol1")


def _multi_source_join_tree(*, second_solution="sol1"):
    tree = fixtures._stationary_count_tree(2)
    if second_solution != "sol1":
        other_solver = fixtures._stationary_count_tree(2).solver
        other_solver.tag_ = second_solution
        tree.model.collections["sol"].items[second_solution] = other_solver
    tree.datasets.items["dset2"] = fixtures.FNode(
        tag="dset2", type_id="Solution",
        props={"solution": second_solution, "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["join1"] = fixtures.FNode(
        tag="join1", type_id="Join",
        props={"data": "dset1", "data2": "dset2", "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["cut2"] = fixtures.FNode(
        tag="cut2", type_id="CutPoint2D", props={"data": "join1"},
    )
    return tree


def test_stationary_derived_indices_preserve_verified_count_without_inventing_axes():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    dataset_binding = results._resolve_dataset_binding(tree.model, "cut1")
    assert dataset_binding["binding_complete"] is True
    assert dataset_binding["dataset_chain"] == ["dset1", "cut1"]
    assert dataset_binding["provenance"]["dataset_chain_types"] == [
        {"tag": "dset1", "type": "Solution"},
        {"tag": "cut1", "type": "CutPoint2D"},
    ]
    assert dataset_binding["solution"] == "sol1"

    direct_data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    assert direct_data["solution_count"] == 1
    assert direct_data["numeric_count_observation"]["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert direct_data["inner_indices"] == direct_data["outer_indices"] == []
    assert direct_data["pair_mapping_complete"] is False

    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "cut1"})

    assert data["solution"] == "sol1"
    assert data["dataset_binding"]["dataset_chain"] == ["dset1", "cut1"]
    assert data["solution_count"] == 1
    assert data["solution_count_source"].startswith("verified attached stationary numeric count")
    assert data["numeric_count_observation"]["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert data["numeric_count_observation"]["numeric_solution_count"] == 1
    assert data["numeric_count_observation"]["observation"]["get_size"] == [689, 1]
    assert data["inner_indices"] == data["outer_indices"] == []
    assert data["solnum_pairs"] == []
    assert data["axis_metadata_complete"] is False
    assert data["pair_mapping_complete"] is False
    assert data["binding_complete"] is False
    assert rejected_calls == []


def test_dataset_solution_indices_refuses_solution_removed_after_complete_binding(monkeypatch):
    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    initial_binding = results._resolve_dataset_binding(tree.model, "cut1")
    assert initial_binding["binding_complete"] is True
    assert initial_binding["solution"] == "sol1"

    # Preserve the complete binding already observed above, then make the
    # subsequent live SolverSequence.tags() membership check lose that solution.
    monkeypatch.setattr(
        results, "_resolve_dataset_binding",
        lambda *_args, **_kwargs: initial_binding,
    )
    solver_list = tree.model.collections["sol"]
    tags_reads = []

    def tags_without_bound_solution():
        tags_reads.append(True)
        return []

    monkeypatch.setattr(solver_list, "tags", tags_without_bound_solution)

    with pytest.raises(PreWriteRefusal) as raised:
        results.dataset_solution_indices(tree.worker, "Model", {"path": "cut1"})

    assert raised.value.code == "DATASET_SOLUTION_UNAVAILABLE"
    assert raised.value.details["binding_complete"] is False
    assert raised.value.details["solution_count"] is None
    assert raised.value.details["solution_count_status"] == "UNAVAILABLE"
    assert tags_reads


def test_stationary_empty_outer_skips_diagnostic_when_numeric_count_is_incomplete():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]  # conflicts with getSize()[1] and getNU('Sol')

    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "cut1"})

    assert data["numeric_count_observation"]["status"] == "UNVERIFIED"
    assert data["numeric_count_observation"]["numeric_solution_count"] is None
    assert data["solution_count"] is None
    assert data["axis_metadata_complete"] is False
    assert data["pair_mapping_complete"] is False
    assert any(error.get("code") == "SOLUTION_AXIS_METADATA_UNAVAILABLE" for error in data["read_errors"])
    assert data.get("unsolved") is not True
    assert data.get("solution_empty") is not True
    assert data["numeric_count_observation"]["observation"]["interpretation"] == (
        "raw empty-string getPNames marker preserved exactly; not interpreted as a parameter name or unit"
    )
    assert rejected_calls == []


def test_stationary_parameterized_empty_outer_incomplete_count_skips_unknown_diagnostic():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]  # conflicting counts leave the stored count unresolved
    tree.solver.props["getPNames"] = ["freq"]
    info.props["getLevelNames"] = ["freq"]
    info.props["getLevels"] = 1

    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "cut1"})

    assert data["numeric_count_observation"]["status"] == "UNVERIFIED"
    assert data["solution_count"] is None
    assert data["outer_indices"] == data["inner_indices"] == []
    assert data["solnum_pairs"] == []
    assert data["pair_mapping_complete"] is False
    assert data["level_names"] == ["freq"]
    count_observation = data["numeric_count_observation"]["observation"]
    assert count_observation["pnames"] == ["freq"]
    assert count_observation["solution_info_count_scope"]["getLevelNames"] == ["freq"]
    assert count_observation["parameter_rows"] == []
    assert count_observation["parameters_complete"] is False
    assert count_observation["interpretation"] == (
        "real parameter names preserved as raw sequence metadata; no per-pair values or axes inferred"
    )
    parameter_observation = data["solver_sequence_parameter_observation"]
    assert parameter_observation["pnames"] == ["freq"]
    assert parameter_observation["parameter_rows"] == []
    assert parameter_observation["parameters_complete"] is False
    assert "getSolnums" not in info.methods()
    assert rejected_calls == []


@pytest.mark.parametrize("outer_axis", [None, (), []], ids=["none", "empty-tuple", "empty-list"])
@pytest.mark.parametrize("parameterized", [False, True])
def test_user_owned_stationary_incomplete_count_invalidates_ticket_before_interp_create(
        monkeypatch, parameterized, outer_axis):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from comsol_mcp import _ephemeral_result_ticket

    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    info.props["getOuterSolnum"] = outer_axis
    if parameterized:
        tree.solver.props["getPNames"] = ["freq"]
        info.props["getLevelNames"] = ["freq"]
        info.props["getLevels"] = 1
    created_features = []

    def interp_factory(tag, kind):
        feature = fixtures.FInterp(
            tag, kind, complex_=False,
            props={"data": None, "expr": [], "unit": ["K"], "coord": None},
        )
        created_features.append(feature)
        return feature

    tree.numerical.factory = interp_factory

    def set_coordinates(feature, values):
        feature._guard("setInterpolationCoordinates", (values,))
        feature.coords = values
        feature.values = [[[300.0]]]

    monkeypatch.setattr(fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False)
    monkeypatch.setattr(fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False)

    class UserOwnedScope:
        entered = True
        invalid = False
        binding = SimpleNamespace(intact=lambda: True)
        service = SimpleNamespace(ledger=SimpleNamespace(model_ownership={"Model": "user_owned"}))

        def enter_builtin(self, _worker, _tag, _arguments, _function):
            self.entered = True

        @contextmanager
        def supplemental_solution_info(self, _info):
            yield []

    scope = UserOwnedScope()
    monkeypatch.setattr(_ephemeral_result_ticket, "current_scope", lambda: scope)

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {"expressions": ["T"], "solution": {"dataset": "cut1", "solution": "sol1"}},
        })

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.details["mutation_issued"] is False
    assert raised.value.details["count_observation_status"] == "UNVERIFIED"
    assert raised.value.details["numeric_solution_count"] is None
    assert scope.invalid is True
    assert "getSolnums" not in info.methods()
    assert rejected_calls == []
    assert "create" not in tree.numerical.methods()
    assert all("run" not in feature.methods() for feature in created_features)
    assert all("getData" not in feature.methods() for feature in created_features)
    assert created_features == []
    assert tree.numerical.items == {}


@pytest.mark.parametrize("aggregate", sorted(results.AGGREGATE_MODES))
@pytest.mark.parametrize("dataset_tag", ["dset1", "cut1"], ids=["solution", "derived"])
def test_stationary_unverified_count_refuses_raw_and_every_aggregate_before_create(
        aggregate, dataset_tag):
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    created_features = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "Eval")
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = aggregate
    body["spec"]["solution"]["dataset"] = dataset_tag

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.details["mutation_issued"] is False
    assert raised.value.details["getdata_called"] is False
    assert "create" not in tree.numerical.methods()
    assert all("run" not in feature.methods() for feature in created_features)
    assert all("getData" not in feature.methods() for feature in created_features)
    assert created_features == []
    assert rejected_calls == []


def test_stationary_unverified_count_weighted_raw_refuses_before_create():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    created_features = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "Eval")
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="none", weight_expression="rho")

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "API_UNSUPPORTED"
    assert raised.value.stage == "validation"
    assert raised.value.details["mutation_issued"] is False
    assert "create" not in tree.numerical.methods()
    assert all("run" not in feature.methods() for feature in created_features)
    assert all("getData" not in feature.methods() for feature in created_features)
    assert created_features == []
    assert rejected_calls == []


def test_stationary_unverified_count_weighted_average_refuses_before_create():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    created_features = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="average", weight_expression="rho")

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.stage == "validation"
    assert raised.value.details["mutation_issued"] is False
    assert raised.value.details["count_observation_status"] == "UNVERIFIED"
    assert raised.value.details["numeric_solution_count"] is None
    assert created_features == []
    assert "create" not in tree.numerical.methods()
    assert rejected_calls == []


def test_stationary_unverified_count_raw_point_eval_refuses_before_create():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    created_features = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "EvalPoint")
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="none", entity_dim=0)
    body["spec"].pop("selection")

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.details["mutation_issued"] is False
    assert "create" not in tree.numerical.methods()
    assert all("run" not in feature.methods() for feature in created_features)
    assert all("getData" not in feature.methods() for feature in created_features)
    assert created_features == []
    assert rejected_calls == []


def test_stationary_verified_singleton_still_allows_integral_count_only_read():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.numerical.factory = lambda tag, *args: fixtures._StationaryAggregateFeature(
        tag, str(args[0]) if args else "IntSurface")
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="integral")
    body["spec"]["solution"]["dataset"] = "cut1"

    data = results.result_evaluate(tree.worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    assert data["solution_axes"]["numeric_count_observation"]["status"] == (
        "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT")
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert data["solution_axes"]["outer"] == data["solution_axes"]["inner"] == []
    assert rejected_calls == []
    assert data["cleanup"]["removed"] is True


def test_stationary_count_read_unknown_is_preserved_without_empty_array_probe():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.raises["getSize"] = fixtures._UnknownSolutionFlError()
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"]["dataset"] = "cut1"

    with pytest.raises(fixtures._UnknownSolutionFlError):
        results.result_evaluate(tree.worker, "Model", body)

    assert "getSolnums" not in info.methods()
    assert rejected_calls == []
    assert not tree.numerical.methods()


def test_stationary_result_evaluate_accepts_other_derived_type_and_long_chain():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    binding = _long_derived_chain(tree)
    assert binding["binding_complete"] is True
    assert binding["dataset_chain"] == ["dset1", "mid1", "cut1"]
    assert binding["provenance"]["dataset_chain_types"] == [
        {"tag": "dset1", "type": "Solution"},
        {"tag": "mid1", "type": "CutPoint2D"},
        {"tag": "cut1", "type": "CutLine2D"},
    ]

    tree.numerical.factory = lambda tag, *args: fixtures._StationaryAggregateFeature(
        tag, str(args[0]) if args else "AvSurface")
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"]["dataset"] = "cut1"

    data = results.result_evaluate(tree.worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    assert data["solution_axes"]["numeric_count_observation"]["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert rejected_calls == []
    assert data["cleanup"]["removed"] is True


def test_stationary_derived_result_at_points_uses_cutpoint_binding_count_only(monkeypatch):
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    binding = results._resolve_dataset_binding(tree.model, "cut1", requested_solution="sol1")
    assert binding["binding_complete"] is True
    assert binding["dataset_chain"] == ["dset1", "cut1"]
    assert binding["solution"] == "sol1"
    node = fixtures.FInterp(
        "interp13a", "Interp", complex_=False,
        props={"data": None, "expr": [], "unit": ["K"], "coord": None},
    )
    tree.numerical.factory = lambda _tag, _kind: node

    def set_coordinates(feature, values):
        feature._guard("setInterpolationCoordinates", (values,))
        feature.coords = values
        feature.values = [[[300.0]]]

    monkeypatch.setattr(fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False)
    monkeypatch.setattr(fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False)

    data = results.result_at_points(tree.worker, "Model", {
        "points": [[0.005, 0.0]],
        "coordinate_unit": "m",
        "spec": {"expressions": ["T"], "solution": {"dataset": "cut1", "solution": "sol1"}},
    })

    assert data["status"]["ok"] is True, data["status"]
    assert data["solution_axes"]["numeric_count_observation"]["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert data["solution_axes"]["outer"] == data["solution_axes"]["inner"] == []
    assert data["values"] == [[[300.0]]]
    assert rejected_calls == []
    assert "getData" in node.methods()
    assert data["cleanup"]["removed"] is True


@pytest.mark.parametrize(
    ("operation", "target_iscomplex_call"),
    [
        ("at_points", 1),
        ("evaluate_raw", 1),
        ("evaluate_raw", 2),
        ("evaluate_aggregate", 1),
    ],
    ids=["at-points", "evaluate-raw-first", "evaluate-raw-final", "evaluate-aggregate"],
)
@pytest.mark.parametrize("drift", ["count", "identity"], ids=["count-drift", "identity-drift"])
def test_count_only_binding_is_rechecked_after_iscomplex_before_getter(
        monkeypatch, operation, target_iscomplex_call, drift):
    from comsol_mcp._execution_contract import ExecutionContractError

    node = None
    if operation == "at_points":
        tree, _info, _rejected_calls = _stationary_cutpoint_tree()
        node = fixtures.FInterp(
            "interp13a", "Interp", complex_=False,
            props={"data": None, "expr": [], "unit": ["K"], "coord": None},
        )
        node.values = [[[300.0]]]

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {"expressions": ["T"], "solution": {"dataset": "cut1", "solution": "sol1"}},
        }
        call = lambda: results.result_at_points(tree.worker, "Model", body)
    elif operation == "evaluate_raw":
        tree, _nodes = fixtures._raw_eval_stationary_fixture(
            monkeypatch, count=1, point_count=1,
        )
        body = fixtures._t07_stationary_aggregate_body()
        body["spec"].update(aggregate="none", solution={"dataset": "dset1", "solution": "sol1"})
        call = lambda: results.result_evaluate(tree.worker, "Model", body)
    else:
        tree, _info, _rejected_calls = _stationary_cutpoint_tree()
        node = fixtures._StationaryAggregateFeature("agg13a", "IntSurface")
        body = fixtures._t07_stationary_aggregate_body()
        body["spec"].update(aggregate="integral", solution={"dataset": "cut1", "solution": "sol1"})
        call = lambda: results.result_evaluate(tree.worker, "Model", body)

    if drift == "identity":
        other_solver = fixtures._stationary_count_tree(1).solver
        other_solver.tag_ = "sol2"
        tree.model.collections["sol"].items["sol2"] = other_solver

    created = []

    def install_drift(feature):
        iscomplex_calls = [0]
        original_iscomplex = feature.isComplex

        def iscomplex_then_drift():
            status = original_iscomplex()
            iscomplex_calls[0] += 1
            if iscomplex_calls[0] == target_iscomplex_call:
                if drift == "count":
                    tree.solver.props["getSizeMulti"] = [1, 2]
                else:
                    tree.datasets.items["dset1"].props["solution"] = "sol2"
            return status

        feature.isComplex = iscomplex_then_drift
        feature.getReal = lambda *args: feature._guard("getReal", args) or [[0.0]]
        created.append(feature)
        return feature

    if operation == "evaluate_raw":
        original_factory = tree.numerical.factory

        def feature_factory(tag, kind):
            return install_drift(original_factory(tag, kind))

        tree.numerical.factory = feature_factory
    else:
        tree.numerical.factory = lambda _tag, _kind: install_drift(node)

    with pytest.raises(ExecutionContractError) as raised:
        call()

    target_feature = created[0]
    assert sum(method == "isComplex" for method, _args in target_feature.calls) >= target_iscomplex_call
    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.stage == "post_dispatch"
    assert raised.value.details["stage"] == "before_getdata"
    assert raised.value.details["native_read_completed"] is False
    assert "getData" not in target_feature.methods()
    assert "getReal" not in target_feature.methods()


@pytest.mark.parametrize(
    "secondary_read",
    ["axisymmetric_cross_section", "centered_std"],
    ids=["axisymmetric-cross-section", "centered-std"],
)
@pytest.mark.parametrize("drift", ["count", "identity"], ids=["count-drift", "identity-drift"])
def test_count_only_stationary_secondary_read_rechecks_before_getter(
        secondary_read, drift):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    geometry = tree.model.collections["component"].items["comp1"].collections["geom"].items["geom1"]
    geometry.isAxisymmetric = lambda *args: geometry._guard("isAxisymmetric", args) or (
        secondary_read == "axisymmetric_cross_section"
    )

    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"]["dataset"] = "cut1"
    body["spec"]["aggregate"] = (
        "average" if secondary_read == "axisymmetric_cross_section" else "std"
    )
    created = []
    drifted = []
    drift_call_indices = []

    def install_drift(feature):
        original_iscomplex = feature.isComplex

        def iscomplex_then_drift():
            status = original_iscomplex()
            run_count = sum(method == "run" for method, _args in feature.calls)
            expressions = feature.props.get("expr")
            if (not drifted and feature.tag_.endswith("_meas") and run_count >= 2
                    and (
                        (secondary_read == "axisymmetric_cross_section"
                         and feature.props.get("intsurface") == "off")
                        or (secondary_read == "centered_std" and expressions != ["1"])
                    )):
                drifted.append(feature)
                drift_call_indices.append(len(feature.calls) - 1)
                if drift == "count":
                    tree.solver.props["getSizeMulti"] = [1, 2]
                else:
                    other_solver = fixtures._stationary_count_tree(1).solver
                    other_solver.tag_ = "sol2"
                    tree.model.collections["sol"].items["sol2"] = other_solver
                    tree.datasets.items["dset1"].props["solution"] = "sol2"
            return status

        feature.isComplex = iscomplex_then_drift
        feature.getReal = lambda *args: feature._guard("getReal", args) or [[42.0]]
        created.append(feature)
        return feature

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(
            tag, str(args[0]) if args else "IntSurface",
        )
        feature.props["intsurface"] = "on"
        return install_drift(feature)

    tree.numerical.factory = feature_factory

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert len(drifted) == 1
    assert len(drift_call_indices) == 1
    target_feature = drifted[0]
    assert target_feature.tag_.endswith("_meas")
    assert target_feature in created
    assert any(not feature.tag_.endswith("_meas") for feature in created)
    injected_iscomplex = drift_call_indices[0]
    assert target_feature.calls[injected_iscomplex][0] == "isComplex"
    assert any(
        method in {"getData", "getReal"}
        for method, _args in target_feature.calls[:injected_iscomplex]
    )
    assert all(
        method not in {"getData", "getReal"}
        for method, _args in target_feature.calls[injected_iscomplex + 1:]
    )
    if secondary_read == "axisymmetric_cross_section":
        assert target_feature.props["intsurface"] == "on"
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    "secondary_read",
    ["axisymmetric_cross_section", "centered_variance_per_pair"],
    ids=["axisymmetric-cross-section", "centered-variance-per-pair"],
)
@pytest.mark.parametrize(
    "drift_phase",
    ["secondary_run", "secondary_getter", "stable"],
    ids=["after-secondary-run", "before-secondary-getter", "stable-binding"],
)
def test_complete_pair_mapping_secondary_reads_recheck_identity(
        monkeypatch, secondary_read, drift_phase):
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = _stationary_complete_pair_mapping_tree()
    tree.parameter_node = fixtures.FNode(tag="param", type_id="ModelParam")
    tree.model.collections["param"] = tree.parameter_node
    geometry = tree.model.collections["component"].items["comp1"].collections["geom"].items["geom1"]
    geometry.isAxisymmetric = lambda *args: geometry._guard("isAxisymmetric", args) or (
        secondary_read == "axisymmetric_cross_section"
    )
    solver2 = fixtures._stationary_count_tree(1).solver
    solver2.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = solver2

    original_quotient_unit = InertRemoteWorker._quotient_unit

    def quotient_unit(numerator, denominator):
        if denominator == "m^2" and numerator in {"K*m^2", "K^2*m^2"}:
            return numerator.removesuffix("*m^2")
        return original_quotient_unit(numerator, denominator)

    monkeypatch.setattr(InertRemoteWorker, "_quotient_unit", staticmethod(quotient_unit))
    events = []
    drifted = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.props.update({
            "intsurface": "on",
            "innerinput": "all",
            "solrepresentation": "solutioninfo",
            "solnum": 1,
        })

        def set_units(name):
            feature._guard("getStringArray", (name,))
            if name == "unit":
                expressions = feature.props.get("expr") or []
                if expressions == ["1"]:
                    unit = "m^2"
                elif any("^2" in expression for expression in expressions):
                    unit = "K^2*m^2"
                else:
                    unit = "K"
                return [unit for _expression in expressions]
            return feature._read(name)

        def is_secondary():
            if secondary_read == "axisymmetric_cross_section":
                return (tag.endswith("_meas")
                        and feature.props.get("intsurface") == "off")
            return any("^2" in expression for expression in feature.props.get("expr", []))

        def is_complex(*args):
            feature._guard("isComplex", args)
            if drift_phase == "secondary_getter" and not drifted and is_secondary():
                drifted.append("secondary_getter")
                events.append(("drift", tag))
                tree.datasets.items["dset1"].props["solution"] = "sol2"
            return False

        original_run = feature.run

        def run():
            original_run()
            events.append(("run", tag, feature.props.get("expr"), feature.props.get("intsurface")))
            if drift_phase == "secondary_run" and not drifted and is_secondary():
                drifted.append("secondary_run")
                events.append(("drift", tag))
                tree.datasets.items["dset1"].props["solution"] = "sol2"

        def get_real(*args):
            feature._guard("getReal", args)
            expressions = list(feature.props.get("expr", []))
            events.append(("getReal", tag, expressions, feature.props.get("intsurface")))
            if expressions == ["1"]:
                value = 2.0
            elif any("^2" in expression for expression in expressions):
                value = 0.0
            else:
                value = 10.0
            return [[value]]

        feature.getStringArray = set_units
        feature.isComplex = is_complex
        feature.run = run
        feature.getReal = get_real
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = (
        "average" if secondary_read == "axisymmetric_cross_section" else "std"
    )
    worker = InertRemoteWorker(tree)

    if drift_phase == "stable":
        data = results.result_evaluate(worker, "Model", body)
        assert data["status"]["ok"] is True, data["status"]
        assert data["solution_axes"]["pair_mapping_complete"] is True
        assert drifted == []
        assert any(
            event[0] == "getReal"
            and (
                event[3] == "off" if secondary_read == "axisymmetric_cross_section"
                else any("^2" in expression for expression in event[2])
            )
            for event in events
        )
        return

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(worker, "Model", body)

    assert raised.value.code == "NATIVE_RESULT_BINDING_DRIFT"
    assert raised.value.details["publish_allowed"] is False
    assert drifted == [drift_phase]
    drift_index = next(i for i, event in enumerate(events) if event[0] == "drift")
    assert not any(event[0] == "getReal" for event in events[drift_index + 1:])
    assert tree.numerical.items == {}


def test_stationary_at_points_count_drift_after_getdata_withholds_result(monkeypatch):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    node = fixtures.FInterp(
        "interp13a", "Interp", complex_=False,
        props={"data": None, "expr": [], "unit": ["K"], "coord": None},
    )
    node.values = [[[300.0]]]

    def set_coordinates(feature, values):
        feature._guard("setInterpolationCoordinates", (values,))
        feature.coords = values

    original_getdata = node.getData

    def getdata_then_drift():
        value = original_getdata()
        tree.solver.props["getSizeMulti"] = [1, 2]
        return value

    node.getData = getdata_then_drift
    tree.numerical.factory = lambda _tag, _kind: node
    monkeypatch.setattr(
        fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
    )
    monkeypatch.setattr(
        fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {"expressions": ["T"], "solution": {"dataset": "cut1", "solution": "sol1"}},
        })

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details["stage"] == "after_native_read"
    assert raised.value.details["native_read_completed"] is True
    assert raised.value.details["publish_allowed"] is False
    assert "getData" in node.methods()


@pytest.mark.parametrize("drift", ["count", "solution"], ids=["count-1-to-2", "solution-sol1-to-sol2"])
def test_count_only_axisymmetric_measure_restore_rechecks_solution_identity(drift):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    geometry = tree.model.collections["component"].items["comp1"].collections["geom"].items["geom1"]
    geometry.isAxisymmetric = lambda *args: geometry._guard("isAxisymmetric", args) or True
    if drift == "solution":
        solver2 = fixtures._stationary_count_tree(1).solver
        solver2.tag_ = "sol2"
        tree.model.collections["sol"].items["sol2"] = solver2

    restored_runs = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(
            tag, str(args[0]) if args else "IntSurface",
        )
        feature.props["intsurface"] = "on"
        original_run = feature.run

        def run():
            original_run()
            run_count = sum(method == "run" for method, _ in feature.calls)
            if (tag.endswith("_meas") and run_count == 3
                    and feature.props.get("intsurface") == "on" and not restored_runs):
                restored_runs.append((run_count, feature.props["intsurface"], feature))
                if drift == "count":
                    tree.solver.props.update({
                        "getSize": [689, 2], "getSizeMulti": [1, 2], "getNU": 2,
                    })
                else:
                    tree.datasets.items["dset1"].props["solution"] = "sol2"

        feature.run = run
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"]["dataset"] = "cut1"
    body["spec"]["aggregate"] = "average"

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details["publish_allowed"] is False
    assert len(restored_runs) == 1
    run_count, restored_measure, measure_feature = restored_runs[0]
    assert (run_count, restored_measure) == (3, "on")
    restore_index = [i for i, (method, _args) in enumerate(measure_feature.calls) if method == "run"][2]
    assert not any(
        method in {"getData", "getImagData", "getReal"}
        for method, _args in measure_feature.calls[restore_index + 1:]
    )
    if drift == "count":
        assert raised.value.details["before"]["numeric_solution_count"] == 1
        assert raised.value.details["after"]["numeric_solution_count"] == 2
    else:
        assert raised.value.details["before"]["dataset_binding"]["solution"] == "sol1"
        assert raised.value.details["after"]["dataset_binding"]["solution"] == "sol2"
    assert tree.numerical.items == {}


@pytest.mark.parametrize("failure", ["restore_run", "binding_recheck"])
def test_axisymmetric_restore_preserves_error_boundary(monkeypatch, failure):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    geometry = tree.model.collections["component"].items["comp1"].collections["geom"].items["geom1"]
    geometry.isAxisymmetric = lambda *args: geometry._guard("isAxisymmetric", args) or True
    restored = []
    original_resolve = results._resolve_dataset_binding

    def resolve_binding(*args, **kwargs):
        if failure == "binding_recheck" and restored:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "synthetic binding read unknown")
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(results, "_resolve_dataset_binding", resolve_binding)

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "IntSurface")
        feature.props["intsurface"] = "on"
        original_run = feature.run

        def run():
            original_run()
            if (tag.endswith("_meas") and sum(method == "run" for method, _ in feature.calls) == 3
                    and feature.props.get("intsurface") == "on"):
                restored.append(True)
                if failure == "restore_run":
                    raise ExecutionContractError("SOLUTION_COUNT_DRIFT", "synthetic restoration failure")

        feature.run = run
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"]["dataset"] = "cut1"
    body["spec"]["aggregate"] = "average"

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert restored == [True]
    if failure == "restore_run":
        assert raised.value.code == "AXISYMMETRY_RESTORE_FAILED"
        assert raised.value.details["cause_code"] == "SOLUTION_COUNT_DRIFT"
    else:
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("refusal_getter", "expected_calls", "code"),
    [
        ("getData", ["getData"], "SOLUTION_IDENTITY_DRIFT"),
        ("getData", ["getData"], "API_UNSUPPORTED"),
        ("getImagData", ["getData", "getImagData"], "ENGINE_CALL_FAILED"),
        ("getImagData", ["getData", "getImagData"], "SOLUTION_IDENTITY_DRIFT"),
    ],
)
def test_contract_refusal_from_numeric_getters_never_enters_fallback(refusal_getter, expected_calls, code):
    from comsol_mcp._execution_contract import ExecutionContractError

    refusal = ExecutionContractError(code, "synthetic contract refusal")

    class Feature:
        def __init__(self):
            self.calls = []

        def isComplex(self):
            return refusal_getter in {"getImagData", "getImag"}

        def read(self, name):
            self.calls.append(name)
            if name == refusal_getter:
                raise refusal from RuntimeError("synthetic prior cause")
            return [[[1.0]]]

        def getData(self):
            return self.read("getData")

        def getReal(self):
            return self.read("getReal")

        def getImagData(self):
            return self.read("getImagData")

        def getImag(self):
            return self.read("getImag")

    feature = Feature()
    with pytest.raises(ExecutionContractError) as raised:
        results._feature_components(feature, pre_getdata_check=lambda: None)
    assert raised.value is refusal
    assert raised.value.code == code
    assert feature.calls == expected_calls


def test_method_rejected_getdata_uses_rechecked_getreal_fallback():
    from comsol_mcp._execution_contract import ExecutionContractError

    events = []

    class Feature:
        def isComplex(self):
            return False

        def getData(self):
            events.append("getData")
            raise ExecutionContractError("METHOD_REJECTED", "synthetic method rejection")

        def getReal(self):
            events.append("getReal")
            return [[3.0]]

    real, imag, complex_status, layout = results._feature_components(
        Feature(), pre_getdata_check=lambda: events.append("recheck"),
    )

    assert events == ["recheck", "getData", "recheck", "getReal"]
    assert (real, imag, complex_status, layout) == ([[3.0]], None, False, "expression,solnum")


@pytest.mark.parametrize(
    ("getter_outcome", "expected_getter"),
    [("success", "getImagData"), ("method_rejected", "getReal")],
    ids=["successful-getdata-before-imag", "method-rejected-getdata-before-real-fallback"],
)
def test_stationary_at_points_count_drift_after_getter_refusal_stops_before_next_getter(
        monkeypatch, getter_outcome, expected_getter):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    node = fixtures.FInterp(
        "interp13a", "Interp", complex_=(getter_outcome == "success"),
        props={"data": None, "expr": [], "unit": ["K"], "coord": None},
    )
    node.values = [[[300.0]]]
    observations = []

    def set_coordinates(feature, values):
        feature._guard("setInterpolationCoordinates", (values,))
        feature.coords = values

    def drift_count():
        tree.solver.props.update({
            "getSize": [689, 2], "getSizeMulti": [1, 2], "getNU": 2,
        })

    if getter_outcome == "success":
        original_getdata = node.getData

        def getdata_then_drift():
            value = original_getdata()
            drift_count()
            observations.append(("getData-returned", tree.solver.props["getSizeMulti"]))
            return value

        node.getData = getdata_then_drift
    else:
        def getdata_then_fail_and_drift():
            node._guard("getData", ())
            drift_count()
            observations.append(("getData-failed", tree.solver.props["getSizeMulti"]))
            raise ExecutionContractError("METHOD_REJECTED", "synthetic method rejection")

        node.getData = getdata_then_fail_and_drift

    def get_imag_data():
        node._guard("getImagData", ())
        observations.append(("getImagData-entered", tree.solver.props["getSizeMulti"]))
        return [[[0.0]]]

    def get_real():
        node._guard("getReal", ())
        observations.append(("getReal-entered", tree.solver.props["getSizeMulti"]))
        return [[300.0]]

    node.getImagData = get_imag_data
    node.getReal = get_real
    tree.numerical.factory = lambda _tag, _kind: node
    monkeypatch.setattr(
        fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
    )
    monkeypatch.setattr(
        fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
    )

    call = lambda: results.result_at_points(tree.worker, "Model", {
        "points": [[0.005, 0.0]],
        "coordinate_unit": "m",
        "spec": {
            "expressions": ["T"], "complex_mode": "preserve",
            "solution": {"dataset": "cut1", "solution": "sol1"},
        },
    })
    with pytest.raises(ExecutionContractError) as raised:
        if getter_outcome == "success":
            call()
        else:
            ManagedBackend._dispatch_with_witness(
                "result.at_points", call, effect="project_write",
            )

    if getter_outcome == "success":
        assert raised.value.code == "SOLUTION_COUNT_DRIFT"
        assert observations == [("getData-returned", [1, 2])]
        assert [method for method, _ in node.calls if method in {"getData", expected_getter}] == ["getData"]
    else:
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert raised.value.details["cause_code"] == "SOLUTION_COUNT_DRIFT"
        assert observations == [("getData-failed", [1, 2])]
        assert [method for method, _ in node.calls if method in {"getData", expected_getter}] == ["getData"]
    assert raised.value.details["publish_allowed"] is False
    assert raised.value.details["before"]["numeric_solution_count"] == 1
    assert raised.value.details["after"]["numeric_solution_count"] == 2


def test_derived_binding_with_mismatched_upstream_solution_fails_closed():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.model.collections["sol"].items["sol2"] = fixtures.FNode(tag="sol2", type_id="Stationary")
    tree.datasets.items["dset2"] = fixtures.FNode(
        tag="dset2", type_id="Solution",
        props={"solution": "sol2", "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["cut1"].props["data"] = "dset2"

    binding = results._resolve_dataset_binding(tree.model, "cut1", requested_solution="sol1")
    count = results._single_stored_solution_count_observation(tree.model, binding, "sol1")

    assert binding["binding_complete"] is False
    assert binding["error"]["code"] == "SOLUTION_MISMATCH"
    assert count["status"] == "UNVERIFIED"
    assert count["numeric_solution_count"] is None
    assert rejected_calls == []


def test_explicit_inner_first_still_refuses_before_derived_result_mutation():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.0, 0.0]],
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "cut1", "outer": 1, "inner": "first"},
            },
        })

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.stage == "validation"
    assert rejected_calls == []
    assert not tree.numerical.methods()


def test_managed_result_evaluate_reports_failed_axis_metadata_outcome():
    tree, info, rejected_calls = _stationary_cutpoint_tree()
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["solution"].update(outer=1, inner="first")

    envelope = ManagedBackend._dispatch_with_witness(
        "result.evaluate",
        lambda: results.result_evaluate(tree.worker, "Model", body),
        effect="evaluate",
    )

    assert envelope["success"] is False
    assert envelope["error"]["code"] == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert envelope["error"]["stage"] == "validation"
    assert envelope["domain_outcome"]["state"] == "failed"
    assert rejected_calls == []
    assert not tree.numerical.methods()


def test_empty_outer_parameterized_mapping_is_preserved():
    tree = fixtures.build_tree(
        solver_parameter_names=("freq",),
        solver_parameter_rows={1: ((193.4e12,), (0.0,))},
        solver_parameter_units={"freq": "Hz"},
        solver_size=(689, 1), solver_size_multi=(1, 1),
        solver_level_names=("freq",), solver_levels=1,
        solver_outer_solnums=(), solver_type="Parametric",
    )
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]
    info.getSolnums = lambda names: info._guard("getSolnums", (names,)) or [[1, 1]]
    info.getPNames = lambda pairs: info._guard("getPNames", (pairs,)) or [["freq"]]
    info.getPvals = lambda pairs: info._guard("getPvals", (pairs,)) or [[193.4e12]]
    info.getUnits = lambda pairs: info._guard("getUnits", (pairs,)) or [["Hz"]]

    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})

    assert data["outer_indices"] == [1]
    assert data["inner_indices"] == [1]
    assert data["solnum_pairs"] == [{"outer": 1, "inner": 1, "solnum": 1}]
    assert data["solution_count"] == 1
    assert data["pair_mapping_complete"] is True
    assert data["parameters_complete"] is True
    assert data["parameters"]["by_pair"]["1:1"] == {
        "names": ["freq"], "values": [193.4e12], "units": ["Hz"], "solnum": 1,
    }
    assert ("getSolnums", ([],)) in info.calls


@pytest.mark.parametrize("ownership", [None, "user_owned", "mcp_owned"],
                         ids=["unscoped", "user-ticket", "mcp-ticket"])
def test_at_points_non_unknown_type_read_failure_refuses_before_interp_create(
        monkeypatch, ownership):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from comsol_mcp import _ephemeral_result_ticket

    tree, info, rejected_calls = _stationary_cutpoint_tree()
    tree.solver.props["getSizeMulti"] = [1, 2]
    tree.solver.raises["getType"] = fixtures.FakeEngineError("getType unavailable")
    info.getSolnums = lambda names: info._guard("getSolnums", (names,)) or []
    created_features = []

    def interp_factory(tag, kind):
        feature = fixtures.FInterp(
            tag, kind, complex_=False,
            props={"data": None, "expr": [], "unit": ["K"], "coord": None},
        )
        created_features.append(feature)
        return feature

    tree.numerical.factory = interp_factory
    scope = None
    if ownership is not None:
        @contextmanager
        def supplemental_solution_info(_info):
            yield []

        scope = SimpleNamespace(
            entered=True,
            invalid=False,
            binding=SimpleNamespace(intact=lambda: True),
            service=SimpleNamespace(ledger=SimpleNamespace(
                model_ownership={"Model": ownership},
            )),
            supplemental_solution_info=supplemental_solution_info,
            enter_builtin=lambda *_args: None,
        )
        monkeypatch.setattr(_ephemeral_result_ticket, "current_scope", lambda: scope)

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {"expressions": ["T"],
                     "solution": {"dataset": "cut1", "solution": "sol1"}},
        })

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.details["mutation_issued"] is False
    assert raised.value.details["numeric_solution_count"] is None
    if ownership == "user_owned":
        assert scope.invalid is True
    assert "create" not in tree.numerical.methods()
    assert created_features == []
    assert rejected_calls == []


def test_at_points_unknown_solution_type_read_stays_unknown_before_create():
    tree, _info, _rejected_calls = _stationary_cutpoint_tree()
    tree.solver.raises["getType"] = fixtures._UnknownSolutionFlError()

    with pytest.raises(fixtures._UnknownSolutionFlError):
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {"expressions": ["T"],
                     "solution": {"dataset": "cut1", "solution": "sol1"}},
        })

    assert "create" not in tree.numerical.methods()


def _count_only_selector_feature(
        *, ignore_set=None, set_error=None, int_readback_error=None,
        string_readback_error=None):
    class SelectorFeature:
        def __init__(self):
            self.props = {
                "innerinput": "all",
                "solrepresentation": "solutioninfo",
                "solnum": 1,
            }

        def set(self, name, value):
            if set_error is not None:
                raise set_error
            if name != ignore_set:
                self.props[name] = value

        def getString(self, name):
            if string_readback_error is not None:
                raise string_readback_error
            return self.props[name]

        def getInt(self, name):
            if int_readback_error is not None:
                raise int_readback_error
            return self.props[name]

    return SelectorFeature()


@pytest.mark.parametrize("ignored_property", ["innerinput", "solrepresentation", "solnum"])
def test_count_only_inner_selector_readback_mismatch_fails_closed(ignored_property):
    from comsol_mcp._execution_contract import ExecutionContractError

    feature = _count_only_selector_feature(ignore_set=ignored_property)
    with pytest.raises(ExecutionContractError) as caught:
        results._set_strict_count_only_inner_selector(feature, 2)
    assert caught.value.code == "SOLUTION_SELECTION_MISMATCH"


@pytest.mark.parametrize("failure_phase", ["set", "readback"])
def test_count_only_inner_selector_preserves_unknown_readback(failure_phase):
    from comsol_mcp._execution_contract import ExecutionContractError

    unknown = fixtures._UnknownSolutionFlError()
    feature = _count_only_selector_feature(
        set_error=unknown if failure_phase == "set" else None,
        int_readback_error=unknown if failure_phase == "readback" else None,
    )
    with pytest.raises(ExecutionContractError) as caught:
        results._set_strict_count_only_inner_selector(feature, 2)
    assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    assert caught.value.stage == "post_dispatch"
    assert caught.value.details["selector_phase"] == failure_phase
    assert caught.value.details["worker_failure_code"] == "ENGINE_CALL_FAILED"
    causes = []
    cause = caught.value.__cause__
    while cause is not None and cause not in causes:
        causes.append(cause)
        cause = cause.__cause__
    assert any(type(cause).__name__ == "_UnknownSolutionFlError" for cause in causes)


@pytest.mark.parametrize(
    ("failure_phase", "expected_code"),
    [("set", "SOLUTION_SELECTION_FAILED"),
     ("readback", "SOLUTION_SELECTION_READBACK_FAILED")],
)
def test_count_only_inner_selector_keeps_deterministic_failure_code(failure_phase, expected_code):
    from comsol_mcp._execution_contract import ExecutionContractError

    feature = _count_only_selector_feature(
        set_error=RuntimeError("deterministic setter rejection") if failure_phase == "set" else None,
        int_readback_error=RuntimeError("deterministic getter rejection") if failure_phase == "readback" else None,
    )
    with pytest.raises(ExecutionContractError) as caught:
        results._set_strict_count_only_inner_selector(feature, 2)
    assert caught.value.code == expected_code


@pytest.mark.parametrize("aggregate", ["integral", "average", "std", "rms"])
def test_stationary_bounded_multisolution_aggregate_keeps_rows_without_axes(aggregate, monkeypatch):
    tree = fixtures._stationary_count_tree(2)
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree.parameter_node = fixtures.FNode(tag="param", type_id="ModelParam")
    tree.model.collections["param"] = tree.parameter_node

    original_quotient_unit = InertRemoteWorker._quotient_unit

    def quotient_unit(numerator, denominator):
        if denominator == "m^2" and numerator in {"K*m^2", "K^2*m^2"}:
            return numerator.removesuffix("*m^2")
        return original_quotient_unit(numerator, denominator)

    monkeypatch.setattr(InertRemoteWorker, "_quotient_unit", staticmethod(quotient_unit))
    created_features = []
    native_reads = []
    solution_values = [10.0, 20.0]
    measure_values = [2.0, 4.0] if aggregate in {"std", "rms"} else [1.0, 1.0]
    all_solution_order = [1, 0] if aggregate == "std" else [0, 1]

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.values = [[[value] for value in solution_values]]
        # COMSOL 6.4 defaults innerinput to all; solnum is ignored until
        # manual is selected. The fixture must model that contract.
        feature.props["innerinput"] = "all"
        feature.props["solrepresentation"] = "solutioninfo"

        def get_int_readback(name):
            feature._guard("getInt", (name,))
            value = feature._read(name)
            if type(value) is not int:
                raise AssertionError(f"expected integer selector readback, got {value!r}")
            return value

        feature.getInt = get_int_readback

        def get_unit_readback(name):
            feature._guard("getStringArray", (name,))
            if name != "unit":
                return feature._read(name)
            expressions = list(feature.props.get("expr", []))
            if expressions == ["1"]:
                unit = "m^2"
            elif any("^2" in expression for expression in expressions):
                unit = "K^2*m^2"
            elif aggregate == "integral":
                unit = "K*m^2"
            else:
                unit = "K"
            return [unit for _expression in expressions]

        feature.getStringArray = get_unit_readback

        def get_real(*args):
            feature._guard("getReal", args)
            expressions = list(feature.props.get("expr", []))
            expression = " ".join(expressions)
            if expressions == ["1"]:
                values = measure_values
            elif "-" in expression and "^2" in expression:
                if aggregate == "std":
                    literals = re.findall(
                        r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\[K\]",
                        expression,
                    )
                    assert len(literals) == 1, expression
                    center = float(literals[0])
                    values = [
                        measure_values[index] * (value - center) ** 2
                        for index, value in enumerate(solution_values)
                    ]
                else:
                    values = [0.0, 0.0]
            elif "^2" in expression:
                values = [measure_values[index] * value * value
                          for index, value in enumerate(solution_values)]
            else:
                values = solution_values
            innerinput = feature.props.get("innerinput", "all")
            solrepresentation = feature.props.get("solrepresentation")
            solution_number = feature.props.get("solnum")
            order = [1, 0] if aggregate == "rms" and expressions == ["1"] else all_solution_order
            ordered_values = [values[index] for index in order]
            returned_values = ordered_values
            selector_readbacks = []
            if innerinput == "manual":
                if (type(solution_number) is not int
                        or not 1 <= solution_number <= len(values)):
                    raise AssertionError(f"invalid manual solnum selector: {solution_number!r}")
                returned_values = [values[solution_number - 1]]
                selector_set = max(
                    i for i, call in enumerate(feature.calls)
                    if call == ("set", ("solnum", solution_number))
                )
                selector_readbacks = [
                    (method, args[0]) for method, args in feature.calls[selector_set + 1:]
                    if method in {"getString", "getInt"} and args
                ]
            native_reads.append({
                "expressions": expressions,
                "innerinput": innerinput,
                "solrepresentation": solrepresentation,
                "solnum": solution_number,
                "values": list(returned_values),
                "selector_readbacks": selector_readbacks,
            })
            if innerinput == "manual":
                return [[returned_values[0]]]
            return [ordered_values]

        feature.getReal = get_real
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = aggregate

    worker = InertRemoteWorker(tree)
    data = results.result_evaluate(worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    count = data["solution_axes"]["numeric_count_observation"]
    assert count["status"] == "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert count["numeric_solution_count"] == 2
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert data["solution_axes"]["outer"] == data["solution_axes"]["inner"] == []
    assert data["solution_axes"]["axis_metadata_status"] == "UNVERIFIED"
    assert data["field_array"] is None
    assert "units" not in body["spec"]
    expected_values = {
        "integral": [[[10.0], [20.0]]],
        "average": [[[10.0], [20.0]]],
        "std": [[[0.0], [0.0]]],
        "rms": [[[10.0], [20.0]]],
    }
    assert data["values"] == expected_values[aggregate]
    native_unit_rows = [
        row for row in data["native_result_binding_evidence"]["readbacks"]
        if row["stage"] == "after_payload_read"
    ]
    assert native_unit_rows
    assert all(
        isinstance(row["unit_readback"], dict)
        and row["unit_readback"]
        and all(isinstance(unit, str) and unit for unit in row["unit_readback"].values())
        for row in native_unit_rows
    )
    expected_primary_unit = "K*m^2" if aggregate == "integral" else "K"
    assert data["expression_units"] == {"u": expected_primary_unit}
    assert data["native_expression_units"] == {"u": expected_primary_unit}
    if aggregate in {"std", "rms"}:
        observed_units = {
            unit
            for row in native_unit_rows
            for unit in row["unit_readback"].values()
        }
        assert {"K", "m^2", "K^2*m^2"} <= observed_units
        conversion = data["unit_conversion_evidence"]
        assert conversion["status"] == "TYPED_PARAMBASE_EVALUATE_READBACKS_RETURNED"
        assert conversion["sdk_dispatches"] == len(worker.typed_evaluations) > 0
        assert worker.descriptor_reads == [
            "com.comsol.model.Model", "com.comsol.model.ModelParam",
        ]
        assert all(row["target_unit"] == "K" for row in worker.typed_evaluations)
        assert all(
            [argument["java_signature"] for argument in row["arguments"]]
            == ["java.lang.String", "java.lang.String"]
            for row in worker.typed_evaluations
        )
    if aggregate == "std":
        assert any(
            row["innerinput"] == "all"
            and row["values"] == [20.0, 10.0]
            for row in native_reads
        ), native_reads
        assert any(
            row["innerinput"] == "all"
            and row["expressions"] == ["1"]
            and row["values"] == [4.0, 2.0]
            for row in native_reads
        )
        mean_reads = [
            row for row in native_reads
            if row["innerinput"] == "manual"
            and row["expressions"] != ["1"]
            and not any("-" in expression or "^2" in expression
                        for expression in row["expressions"])
        ]
        assert {row["solnum"]: row["values"][0] for row in mean_reads} == {
            1: 10.0, 2: 20.0,
        }, native_reads
        denominator_reads = [
            row for row in native_reads
            if row["innerinput"] == "manual" and row["expressions"] == ["1"]
        ]
        assert {row["solnum"]: row["values"][0] for row in denominator_reads} == {
            1: 2.0, 2: 4.0,
        }
        centered_reads = [
            row for row in native_reads
            if row["solnum"] in (1, 2)
            and "-" in " ".join(row["expressions"])
            and "^2" in " ".join(row["expressions"])
        ]
        assert len(centered_reads) == 2
        assert {row["solnum"] for row in centered_reads} == {1, 2}
        assert {row["innerinput"] for row in centered_reads} == {"manual"}
        assert {row["solrepresentation"] for row in centered_reads} == {"solnum"}
        centered_means = {}
        for row in centered_reads:
            expression = " ".join(row["expressions"])
            literals = re.findall(
                r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\[K\]",
                expression,
            )
            assert len(literals) == 1, expression
            centered_means[row["solnum"]] = float(literals[0])
        assert centered_means == {1: 10.0, 2: 20.0}
    if aggregate == "rms":
        rms_square_reads = [
            row for row in native_reads
            if "^2" in " ".join(row["expressions"])
            and "-" not in " ".join(row["expressions"])
        ]
        assert len(rms_square_reads) == 2, native_reads
        assert {row["solnum"] for row in rms_square_reads} == {1, 2}
        assert {row["innerinput"] for row in rms_square_reads} == {"manual"}
        assert {row["solrepresentation"] for row in rms_square_reads} == {"solnum"}
        assert {row["solnum"]: row["values"] for row in rms_square_reads} == {
            1: [200.0], 2: [1600.0],
        }
        denominator_reads = [
            row for row in native_reads
            if row["expressions"] == ["1"] and row["innerinput"] == "manual"
        ]
        assert {row["solnum"]: row["values"] for row in denominator_reads} == {
            1: [2.0], 2: [4.0],
        }
        for row in rms_square_reads + denominator_reads:
            assert row["solrepresentation"] == "solnum"
            assert all(readback in row["selector_readbacks"] for readback in (
                ("getString", "innerinput"),
                ("getString", "solrepresentation"),
                ("getInt", "solnum"),
            ))
    assert created_features and all("getReal" in feature.methods() for feature in created_features)
    assert data["cleanup"]["removed"] is True
    assert tree.numerical.items == {}


def test_stationary_multisolution_std_publishes_nothing_when_selector_readback_mismatches():
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = fixtures._stationary_count_tree(2)
    tree.parameter_node = fixtures.FNode(tag="param", type_id="ModelParam")
    tree.model.collections["param"] = tree.parameter_node
    reads = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.props.update({
            "innerinput": "all",
            "solrepresentation": "solutioninfo",
            "solnum": 1,
        })

        def set_property(name, value):
            feature._guard("set", (name, value))
            if name == "solnum" and value == 2:
                return  # Simulate a native selector setter that ignores solnum.
            feature.props[name] = value

        def get_int(name):
            feature._guard("getInt", (name,))
            return feature.props[name]

        def get_string_array(name):
            feature._guard("getStringArray", (name,))
            expressions = list(feature.props.get("expr", []))
            if name != "unit":
                return feature.props.get(name)
            unit = "m^2" if expressions == ["1"] else "K^2*m^2" if any(
                "^2" in expression for expression in expressions
            ) else "K"
            return [unit for _expression in expressions]

        def get_real(*args):
            feature._guard("getReal", args)
            expressions = list(feature.props.get("expr", []))
            values = [1.0, 1.0] if expressions == ["1"] else [10.0, 20.0]
            innerinput = feature.props.get("innerinput", "all")
            solnum = feature.props.get("solnum")
            reads.append({"innerinput": innerinput, "solnum": solnum, "expressions": expressions})
            if innerinput == "manual":
                return [[values[solnum - 1]]]
            return [values]

        feature.set = set_property
        feature.getInt = get_int
        feature.getStringArray = get_string_array
        feature.getReal = get_real
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = "std"
    published = []

    with pytest.raises(ExecutionContractError) as caught:
        published.append(results.result_evaluate(InertRemoteWorker(tree), "Model", body))

    assert caught.value.code == "SOLUTION_SELECTION_MISMATCH"
    assert published == []
    assert not any(row["innerinput"] == "manual" and row["solnum"] == 2 for row in reads)
    assert tree.numerical.items == {}


@pytest.mark.parametrize("returned_solution_rows", [1, 3], ids=["short", "long"])
def test_stationary_count_only_aggregate_rejects_shape_not_equal_to_bounded_count(
        returned_solution_rows):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree = fixtures._stationary_count_tree(2)
    created_features = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.values = [[[float(index + 1)] for index in range(returned_solution_rows)]]
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = "average"

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "FIELD_ARRAY_SHAPE_MISMATCH"
    assert created_features
    assert "getReal" in created_features[0].methods()
    assert tree.numerical.items == {}


def _stationary_weighted_permutation_case(monkeypatch, aggregate, *, unknown_selector=False):
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = fixtures._stationary_count_tree(2)
    tree.parameter_node = fixtures.FNode(tag="param", type_id="ModelParam")
    tree.model.collections["param"] = tree.parameter_node

    original_quotient_unit = InertRemoteWorker._quotient_unit

    def quotient_unit(numerator, denominator):
        if denominator == "m^2" and numerator in {"K*m^2", "K^2*m^2"}:
            return numerator.removesuffix("*m^2")
        return original_quotient_unit(numerator, denominator)

    monkeypatch.setattr(InertRemoteWorker, "_quotient_unit", staticmethod(quotient_unit))

    reads = []
    features = []
    unknown_readbacks = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.props.update({
            "innerinput": "all",
            "solrepresentation": "solutioninfo",
            "solnum": 1,
        })
        selector_writes = {}
        selector_readback = {}
        selector_trace = []
        features.append({"tag": tag, "selector_trace": selector_trace})

        def set_property(name, value):
            feature._guard("set", (name, value))
            feature.props[name] = value
            if name in {"innerinput", "solrepresentation", "solnum"}:
                if name == "innerinput" and value == "manual":
                    selector_writes.clear()
                    selector_readback.clear()
                    selector_trace.clear()
                selector_writes[name] = value
                selector_trace.append(("set", name, value))

        def get_string(name):
            feature._guard("getString", (name,))
            value = feature._read(name)
            if name in {"innerinput", "solrepresentation"}:
                selector_readback[name] = value
                selector_trace.append(("getString", name, value))
            return value

        def get_int(name):
            feature._guard("getInt", (name,))
            if (unknown_selector and name == "solnum"
                    and feature.props.get("innerinput") == "manual"):
                selector_trace.append(("getInt", name, "UNKNOWN"))
                unknown_readbacks.append({
                    "tag": tag,
                    "dispatch_count": len(worker.dispatches),
                })
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "synthetic unresolved worker reply",
                )
            value = feature._read(name)
            if name == "solnum":
                selector_readback[name] = value
                selector_trace.append(("getInt", name, value))
            return value

        def get_units(name):
            feature._guard("getStringArray", (name,))
            if name != "unit":
                return feature._read(name)
            expressions = list(feature.props.get("expr", []))
            joined = " ".join(expressions)
            if expressions == ["rho"]:
                unit = "m^2"
            elif "abs(" in joined and "^2" in joined:
                unit = "K^2*m^2"
            elif "rho" in joined:
                unit = "K*m^2"
            else:
                unit = "K"
            return [unit for _expression in expressions]

        def get_real(*args):
            feature._guard("getReal", args)
            expressions = list(feature.props.get("expr", []))
            joined = " ".join(expressions)
            if expressions == ["rho"]:
                role, by_solution, all_order = "denominator", [2.0, 4.0], [1, 0]
            elif (aggregate == "std" and "rho" in joined
                  and "abs(" in joined and "^2" in joined):
                role, by_solution, all_order = "centered_variance", [8.0, 36.0], [1, 0]
            elif "abs(" in joined and "^2" in joined:
                role, by_solution, all_order = "rms_square", [200.0, 1600.0], [0, 1]
            elif "rho" in joined:
                role, by_solution, all_order = "weighted_numerator", [10.0, 24.0], [0, 1]
            else:
                role, by_solution, all_order = "primary", [10.0, 24.0], [0, 1]

            innerinput = feature.props.get("innerinput", "all")
            solnum = feature.props.get("solnum")
            source_indices = ([solnum - 1] if innerinput == "manual" else all_order)
            returned = [by_solution[index] for index in source_indices]
            reads.append({
                "tag": tag,
                "role": role,
                "innerinput": innerinput,
                "solnum": solnum,
                "values": returned,
                "selector_writes": dict(selector_writes),
                "selector_readback": dict(selector_readback),
                "selector_trace": list(selector_trace),
            })
            return [returned]

        feature.set = set_property
        feature.getString = get_string
        feature.getInt = get_int
        feature.getStringArray = get_units
        feature.getReal = get_real
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = aggregate
    body["spec"]["weight_expression"] = "rho"
    worker = InertRemoteWorker(tree)
    return tree, worker, body, reads, features, unknown_readbacks


@pytest.mark.parametrize(
    ("aggregate", "expected", "numerator_role"),
    [
        ("average", [[[5.0], [6.0]]], "weighted_numerator"),
        ("rms", [[[10.0], [20.0]]], "rms_square"),
    ],
    ids=["weighted-average", "weighted-rms"],
)
def test_stationary_weighted_aggregates_pair_independent_reads_by_strict_selector(
        monkeypatch, aggregate, expected, numerator_role):
    tree, worker, body, reads, _features, _unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, aggregate)
    )

    data = results.result_evaluate(worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    assert data["values"] == expected
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert data["solution_axes"]["numeric_count_observation"]["numeric_solution_count"] == 2

    # The all-solutions numerator and denominator intentionally use different
    # source-solution orders. Correct output must come from individually
    # selected reads, not positional division of those two arrays.
    for role in ("denominator", numerator_role):
        selected = [row for row in reads
                    if row["role"] == role and row["innerinput"] == "manual"]
        assert {row["solnum"] for row in selected} == {1, 2}
        for row in selected:
            expected_selector = {
                "innerinput": "manual",
                "solrepresentation": "solnum",
                "solnum": row["solnum"],
            }
            assert row["selector_writes"] == expected_selector
            assert row["selector_readback"] == expected_selector
            assert ("getString", "innerinput", "manual") in row["selector_trace"]
            assert ("getString", "solrepresentation", "solnum") in row["selector_trace"]
            assert ("getInt", "solnum", row["solnum"]) in row["selector_trace"]
    assert len({row["tag"] for row in reads
                if row["role"] in {"denominator", numerator_role}}) >= 2
    assert tree.numerical.items == {}


def test_stationary_weighted_std_pairs_reversed_rows_by_strict_selector(monkeypatch):
    tree, worker, body, reads, _features, _unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, "std")
    )

    data = results.result_evaluate(worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    assert data["values"] == [[[2.0], [3.0]]]
    assert data["solution_axes"]["pair_mapping_complete"] is False
    assert data["solution_axes"]["numeric_count_observation"]["numeric_solution_count"] == 2

    # The unselected denominator rows arrive in reverse order while the
    # numerator rows arrive in solution order. The standard deviation must
    # come from independently selected numerator/measure/variance triples.
    assert any(
        row["innerinput"] == "all" and row["role"] == "denominator"
        and row["values"] == [4.0, 2.0]
        for row in reads
    )
    assert any(
        row["innerinput"] == "all" and row["role"] == "weighted_numerator"
        and row["values"] == [10.0, 24.0]
        for row in reads
    )
    for role, expected in {
        "weighted_numerator": {1: 10.0, 2: 24.0},
        "denominator": {1: 2.0, 2: 4.0},
        "centered_variance": {1: 8.0, 2: 36.0},
    }.items():
        selected = [row for row in reads
                    if row["role"] == role and row["innerinput"] == "manual"]
        assert {row["solnum"]: row["values"][0] for row in selected} == expected, reads
        assert {row["solnum"] for row in selected} == {1, 2}
        for row in selected:
            expected_selector = {
                "innerinput": "manual",
                "solrepresentation": "solnum",
                "solnum": row["solnum"],
            }
            assert row["selector_writes"] == expected_selector
            assert row["selector_readback"] == expected_selector
    assert tree.numerical.items == {}


def _run_stationary_result_through_public_service(tmp_path, worker, body, *, request_id):
    from types import SimpleNamespace

    from comsol_mcp._execution_contract import SessionLedger, model_ref_from_mapping
    from comsol_mcp._execution_service import ExecutionService

    snapshot = lambda tag: {
        "model_tag": tag,
        "server_instance_id": "stationary-test-epoch",
        "fingerprint": "stable",
        "external_event_counter": 0,
    }
    service = ExecutionService(
        SessionLedger("stationary-test-session", "stationary-test-epoch"),
        SimpleNamespace(model_snapshot=snapshot),
        project_root=tmp_path,
    )
    service.ledger.permissions.update({"inspect", "project_write", "compute"})
    model_ref = model_ref_from_mapping(service.bind_model("Model")["execution"]["model_ref"])

    def callback(_args):
        return ManagedBackend._dispatch_with_witness(
            "result.evaluate",
            lambda: results.result_evaluate(worker, "Model", body),
            effect="evaluate",
        )

    return service.execute_legacy(
        "api_invoke",
        callback,
        body,
        model_ref=model_ref,
        expected_revision=0,
        effect="evaluate",
        request_id=request_id,
    )


@pytest.mark.parametrize("aggregate", ["none", "global"])
def test_stationary_unsupported_weight_modes_are_managed_prewrite_refusals(
        aggregate, monkeypatch, tmp_path):
    tree, worker, body, _reads, _features, _unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, "average")
    )
    body["spec"]["aggregate"] = aggregate

    response = _run_stationary_result_through_public_service(
        tmp_path, worker, body, request_id=f"unsupported-weight-{aggregate}",
    )

    assert response["success"] is False, response
    assert response["error"]["code"] == "API_UNSUPPORTED"
    assert worker.dispatches == []
    assert tree.numerical.items == {}


@pytest.mark.parametrize("aggregate", ["minimum", "maximum"])
def test_stationary_weighted_extrema_default_complex_mode_are_managed_prewrite_refusals(
        aggregate, monkeypatch, tmp_path):
    tree, worker, body, reads, features, _unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, aggregate)
    )
    body["spec"].pop("complex_mode", None)

    response = _run_stationary_result_through_public_service(
        tmp_path, worker, body, request_id=f"weighted-extrema-default-{aggregate}",
    )

    assert response["success"] is False, response
    assert response["error"]["code"] == "API_UNSUPPORTED"
    assert response["error"]["stage"] == "validation"
    assert worker.dispatches == []
    assert features == []
    assert reads == []
    assert tree.numerical.items == {}


def _assert_selector_unknown_stopped_worker_dispatch(worker, unknown_readbacks):
    assert unknown_readbacks
    dispatch_count = unknown_readbacks[0]["dispatch_count"]
    assert dispatch_count > 0
    assert worker.dispatches[dispatch_count - 1]["method"] == "getInt"
    assert worker.dispatches[dispatch_count - 1]["args"] == ["solnum"]
    assert len(worker.dispatches) == dispatch_count


@pytest.mark.parametrize("aggregate", ["average", "rms"], ids=["weighted-average", "weighted-rms"])
def test_stationary_weighted_aggregate_selector_readback_unknown_propagates(
        aggregate, monkeypatch, tmp_path):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, worker, body, reads, features, unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, aggregate, unknown_selector=True)
    )
    published = []

    with pytest.raises(ExecutionContractError) as raised:
        published.append(_run_stationary_result_through_public_service(
            tmp_path, worker, body, request_id=f"selector-unknown-{aggregate}",
        ))

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.stage == "post_dispatch"
    assert raised.value.details["cause_type"] == "JavaWorkerError"
    _assert_selector_unknown_stopped_worker_dispatch(worker, unknown_readbacks)
    assert published == []
    assert any(
        ("set", "innerinput", "manual") in item["selector_trace"]
        and ("set", "solrepresentation", "solnum") in item["selector_trace"]
        and ("set", "solnum", 1) in item["selector_trace"]
        and ("getInt", "solnum", "UNKNOWN") in item["selector_trace"]
        for item in features
    )
    assert not any(row["innerinput"] == "manual" for row in reads)


def _stationary_count_only_point_average_case(monkeypatch, *, unknown_selector=False):
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = fixtures._stationary_count_tree(2)
    tree.parameter_node = fixtures.FNode(tag="param", type_id="ModelParam")
    tree.model.collections["param"] = tree.parameter_node
    reads = []
    features = []
    unknown_readbacks = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        selection_node = feature.selection_node

        def get_point_entities(*args):
            selection_node._guard("entities", args)
            return [1, 2, 3]

        # The dim-0 all-selection spans all three vertices in this geometry.
        selection_node.entities = get_point_entities
        feature.props.update({
            "innerinput": "all",
            "solrepresentation": "solutioninfo",
            "solnum": 1,
        })
        selector_writes = {}
        selector_readback = {}
        selector_trace = []
        features.append({"tag": tag, "selector_trace": selector_trace})

        def set_property(name, value):
            feature._guard("set", (name, value))
            feature.props[name] = value
            if name in {"innerinput", "solrepresentation", "solnum"}:
                if name == "innerinput" and value == "manual":
                    selector_writes.clear()
                    selector_readback.clear()
                    selector_trace.clear()
                selector_writes[name] = value
                selector_trace.append(("set", name, value))

        def get_string(name):
            feature._guard("getString", (name,))
            value = feature._read(name)
            if name in {"innerinput", "solrepresentation"}:
                selector_readback[name] = value
                selector_trace.append(("getString", name, value))
            return value

        def get_int(name):
            feature._guard("getInt", (name,))
            if (unknown_selector and name == "solnum"
                    and feature.props.get("innerinput") == "manual"):
                selector_trace.append(("getInt", name, "UNKNOWN"))
                unknown_readbacks.append({
                    "tag": tag,
                    "dispatch_count": len(worker.dispatches),
                })
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "synthetic unresolved worker reply",
                )
            value = feature._read(name)
            if name == "solnum":
                selector_readback[name] = value
                selector_trace.append(("getInt", name, value))
            return value

        def get_units(name):
            feature._guard("getStringArray", (name,))
            if name != "unit":
                return feature._read(name)
            expressions = list(feature.props.get("expr", []))
            unit = "m^2" if expressions == ["1"] else "K"
            return [unit for _expression in expressions]

        def get_real(*args):
            feature._guard("getReal", args)
            expressions = list(feature.props.get("expr", []))
            role = "measure" if expressions == ["1"] else "numerator"
            # Native EvalPoint layout: one row per selected point and one
            # column per inner solution. The unweighted counting measure is
            # one at each fixed selected point, while numerator samples vary.
            # Its constant per-solution denominator cannot expose a numeric
            # row permutation by itself, so this regression also requires the
            # independent reads to use strict, read-back selectors.
            point_rows = ([[1.0, 1.0], [1.0, 1.0], [1.0, 1.0]]
                          if role == "measure"
                          else [[4.0, 5.0], [5.0, 6.0], [6.0, 7.0]])
            innerinput = feature.props.get("innerinput", "all")
            solnum = feature.props.get("solnum")
            if innerinput == "manual":
                point_rows = [[row[solnum - 1]] for row in point_rows]
            reads.append({
                "tag": tag,
                "role": role,
                "innerinput": innerinput,
                "solnum": solnum,
                "point_rows": [list(row) for row in point_rows],
                "selector_writes": dict(selector_writes),
                "selector_readback": dict(selector_readback),
                "selector_trace": list(selector_trace),
            })
            return point_rows

        feature.set = set_property
        feature.getString = get_string
        feature.getInt = get_int
        feature.getStringArray = get_units
        feature.getReal = get_real
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="average", entity_dim=0)
    body["spec"]["selection"]["entity_dimension"] = 0
    worker = InertRemoteWorker(tree)
    return tree, worker, body, reads, features, unknown_readbacks


def test_stationary_count_only_point_average_refuses_unverified_cross_read(monkeypatch):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, worker, body, reads, features, _unknown_readbacks = (
        _stationary_count_only_point_average_case(monkeypatch)
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(worker, "Model", body)

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["publish_allowed"] is False
    assert raised.value.details["mutation_issued"] is False
    assert reads == []
    assert features == []
    assert tree.numerical.items == {}


def test_stationary_raw_direct_join_is_managed_api_unsupported_before_unknown_axis_probe(tmp_path):
    from comsol_mcp._domain_outcome import final_state
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = _multi_source_join_tree()
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def unknown_get_solnums(*args):
        info._guard("getSolnums", args)
        exc = fixtures._UnknownSolutionFlError()
        exc.execution_state_unknown = True
        raise exc

    info.getSolnums = unknown_get_solnums
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = "none"
    body["spec"]["solution"]["dataset"] = "join1"
    worker = InertRemoteWorker(tree)

    response = _run_stationary_result_through_public_service(
        tmp_path, worker, body, request_id="fix13a-raw-join-refusal",
    )

    assert response["success"] is False, response
    assert response["error"]["code"] == "API_UNSUPPORTED"
    assert response["error"]["stage"] == "validation"
    assert final_state(response)[0] == "failed"
    assert response["execution"]["dirty"] is False
    assert "getSolnums" not in info.methods()
    assert not any(call["method"] == "getSolnums" for call in worker.dispatches)
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("operation", ["evaluate", "at_points"], ids=["evaluate", "at-points"])
@pytest.mark.parametrize("dataset_tag", ["join1", "cut2"], ids=["direct-join", "derived-join"])
@pytest.mark.parametrize("explicit_solution", [False, True], ids=["omitted-solution", "explicit-solution"])
def test_distinct_solution_join_refuses_with_axis_diagnostic_and_binding_details(
        operation, dataset_tag, explicit_solution, monkeypatch):
    tree = _multi_source_join_tree(second_solution="sol2")
    source_bindings = [
        results._resolve_dataset_binding(tree.model, tag)
        for tag in ("dset1", "dset2")
    ]
    assert all(binding["binding_complete"] is True for binding in source_bindings)
    assert [binding["solution"] for binding in source_bindings] == ["sol1", "sol2"]

    requested_solution = "sol1" if explicit_solution else None
    binding = results._resolve_dataset_binding(
        tree.model, dataset_tag, requested_solution=requested_solution,
    )
    assert binding["binding_complete"] is False
    assert binding["error"]["code"] == "INCOMPATIBLE_DATASET_BINDING"

    solution = {"dataset": dataset_tag}
    if explicit_solution:
        solution["solution"] = "sol1"
    if operation == "evaluate":
        body = fixtures._t07_stationary_aggregate_body()
        body["spec"]["aggregate"] = "integral"
        body["spec"]["solution"] = solution
        call = results.result_evaluate
    else:
        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values
            feature.values = [[[300.0]]]

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": solution,
                "complex_mode": "real",
            },
        }
        call = results.result_at_points

    with pytest.raises(PreWriteRefusal) as raised:
        call(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.stage == "validation"
    reported_binding = raised.value.details["incompatible_dataset_binding"]
    assert reported_binding == binding
    assert reported_binding["error"]["code"] == "INCOMPATIBLE_DATASET_BINDING"
    assert any(
        error["code"] == "INCOMPATIBLE_DATASET_BINDING"
        and "incompatible solutions" in error["message"]
        for error in reported_binding["read_errors"]
    )
    join_sources = {
        edge["property"]: edge["to"]
        for edge in reported_binding["dataset_edges"]
        if edge["from"] == "join1" and edge["property"] in {"data", "data2"}
    }
    assert join_sources == {"data": "dset1", "data2": "dset2"}
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


def test_stationary_multisource_join_with_unverified_axes_refuses_before_feature_creation():
    tree = fixtures._stationary_count_tree(2)
    tree.datasets.items["dset2"] = fixtures.FNode(
        tag="dset2", type_id="Solution",
        props={"solution": "sol1", "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["join1"] = fixtures.FNode(
        tag="join1", type_id="Join",
        props={"data": "dset1", "data2": "dset2", "comp": "comp1", "geom": "geom1"},
    )
    binding = results._resolve_dataset_binding(
        tree.model, "join1", requested_solution="sol1",
    )
    witness = results._single_stored_solution_count_observation(
        tree.model, binding, "sol1",
    )
    assert binding["binding_complete"] is True
    assert witness["status"] == "UNVERIFIED"
    assert witness["numeric_solution_count"] is None

    created_features = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = "integral"
    body["spec"]["solution"]["dataset"] = "join1"

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.stage == "validation"
    assert created_features == []
    assert "create" not in tree.numerical.methods()


@pytest.mark.parametrize("dataset_tag", ["join1", "cut2"], ids=["direct-join", "derived-join"])
def test_incompatible_join_solution_count_is_explicitly_unavailable(dataset_tag):
    tree = _multi_source_join_tree(second_solution="sol2")

    with pytest.raises(PreWriteRefusal) as raised:
        results.dataset_solution_indices(tree.worker, "Model", {"path": dataset_tag})

    assert raised.value.details["solution_count"] is None
    assert raised.value.details["solution_count_status"] == "UNAVAILABLE"


@pytest.mark.parametrize("operation", ["evaluate", "at_points"], ids=["evaluate", "at-points"])
def test_stored_eigenvalue_singleton_witness_allows_evaluation_and_sampling_without_axes(
        operation, monkeypatch):
    tree = fixtures._stored_eigenfrequency_singleton_tree()
    tree.solver.type_id = "Eigenvalue"
    tree.solver.props["getSizeMulti"] = [1, 1]
    created_features = []

    if operation == "evaluate":
        def feature_factory(tag, *args):
            feature = fixtures._StationaryAggregateFeature(
                tag, str(args[0]) if args else "AvSurface",
            )
            feature.props["unit"] = ["K"]
            feature.values = [[[12.5]]]
            created_features.append(feature)
            return feature

        tree.numerical.factory = feature_factory
        body = fixtures._singleton_aggregate_body()
        call = results.result_evaluate
    else:
        def feature_factory(tag, kind):
            feature = fixtures.FInterp(
                tag, kind, complex_=False,
                props={"data": None, "expr": [], "unit": ["K"], "coord": None},
            )
            created_features.append(feature)
            return feature

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values
            feature.values = [[[300.0]]]

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        tree.numerical.factory = feature_factory
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "dset1", "solution": "sol1"},
                "complex_mode": "real",
            },
        }
        call = results.result_at_points

    data = call(tree.worker, "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    axes = data["solution_axes"]
    witness = axes["numeric_count_observation"]
    assert witness["status"] == "VERIFIED_SINGLE_STORED_NUMERIC_COUNT"
    assert witness["numeric_solution_count"] == 1
    assert witness["solution_axes_pair_mapping_complete"] is False
    assert witness["observation"]["solution_type"] == "Eigenvalue"
    assert witness["observation"]["sequence_type"] == "Stored"
    assert axes["pair_mapping_complete"] is False
    assert axes["outer"] == axes["inner"] == []
    assert data.get("field_array") is None
    expected_numeric_getter = "getReal" if operation == "evaluate" else "getData"
    assert created_features and expected_numeric_getter in created_features[0].methods()
    assert data["cleanup"]["removed"] is True
    assert tree.numerical.items == {}


@pytest.mark.parametrize("solution_type", ["Eigenfrequency", "Eigenvalue"], ids=["legacy", "documented"])
@pytest.mark.parametrize("operation", ["evaluate", "at_points"], ids=["evaluate", "at-points"])
def test_stored_singleton_with_contradictory_size_multi_refuses_before_feature_creation(
        operation, solution_type, monkeypatch):
    tree = fixtures._stored_eigenfrequency_singleton_tree()
    tree.solver.type_id = solution_type
    tree.solver.props["getSizeMulti"] = [1, 2]
    created_features = []

    if operation == "evaluate":
        def feature_factory(tag, *args):
            feature = fixtures._StationaryAggregateFeature(
                tag, str(args[0]) if args else "AvSurface",
            )
            created_features.append(feature)
            return feature

        tree.numerical.factory = feature_factory
        body = fixtures._singleton_aggregate_body()
        call = results.result_evaluate
    else:
        def feature_factory(tag, kind):
            feature = fixtures.FInterp(
                tag, kind, complex_=False,
                props={"data": None, "expr": [], "unit": ["K"], "coord": None},
            )
            created_features.append(feature)
            return feature

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values
            feature.values = [[[300.0]]]

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        tree.numerical.factory = feature_factory
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "dset1", "solution": "sol1"},
                "complex_mode": "real",
            },
        }
        call = results.result_at_points

    with pytest.raises(PreWriteRefusal) as raised:
        call(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert created_features == []
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("aggregate", ["minimum", "maximum"])
def test_stationary_weighted_extrema_refuse_before_feature_create_run_or_read(aggregate):
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = fixtures._stationary_count_tree(2)
    created_features = []

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate=aggregate, weight_expression="rho")

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(InertRemoteWorker(tree), "Model", body)

    assert raised.value.code == "API_UNSUPPORTED"
    assert raised.value.stage == "validation"
    assert raised.value.details["mutation_issued"] is False
    assert created_features == []
    assert "create" not in tree.numerical.methods()
    assert all("run" not in feature.methods() for feature in created_features)
    assert all("getData" not in feature.methods() for feature in created_features)
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("aggregate", "expected_values"),
    [
        ("minimum", [[[3.0], [7.0]]]),
        ("maximum", [[[30.0], [70.0]]]),
    ],
)
def test_stationary_unweighted_multisolution_extrema_return_native_extreme_per_solution(
        aggregate, expected_values):
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = fixtures._stationary_count_tree(2)
    created_features = []
    native_values = expected_values[0]

    def feature_factory(tag, kind):
        feature = fixtures._StationaryAggregateFeature(tag, kind)
        feature.props["unit"] = ["K"]

        def get_units(name):
            feature._guard("getStringArray", (name,))
            if name == "unit":
                return ["K" for _expression in feature.props.get("expr", [])]
            return feature._read(name)

        def get_real(*args):
            feature._guard("getReal", args)
            return [[row[0] for row in native_values]]

        feature.getStringArray = get_units
        feature.getReal = get_real
        created_features.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"]["aggregate"] = aggregate

    data = results.result_evaluate(InertRemoteWorker(tree), "Model", body)

    assert data["status"]["ok"] is True, data["status"]
    assert data["values"] == expected_values
    assert data["solution_axes"]["numeric_count_observation"]["numeric_solution_count"] == 2
    assert created_features
    assert all("getReal" in feature.methods() for feature in created_features)
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("readback_kind", "readback_value"),
    [("boolean", True), ("float", 1.0), ("non-string-innerinput", True)],
    ids=["bool-solnum", "float-solnum", "non-string-innerinput"],
)
def test_stationary_selector_readback_wrong_type_fails_through_public_service(
        monkeypatch, tmp_path, readback_kind, readback_value):
    tree, worker, body, _reads, _features, _unknown_readbacks = (
        _stationary_weighted_permutation_case(monkeypatch, "average")
    )
    original_factory = tree.numerical.factory
    injected_readbacks = []

    def feature_factory(tag, kind):
        feature = original_factory(tag, kind)
        original_set = feature.set
        original_get_int = feature.getInt
        original_get_string = feature.getString
        requested = {"solnum": None}

        def is_weighted_numerator():
            expressions = list(feature.props.get("expr", []))
            return any("rho" in expression and expression != "rho" for expression in expressions)

        def set_property(name, value):
            original_set(name, value)
            if name == "solnum":
                requested["solnum"] = value
                if value == 1 and is_weighted_numerator():
                    # Model a setter that leaves the numerator on solution 2.
                    feature.props["solnum"] = 2

        def get_int(name):
            if (readback_kind in {"boolean", "float"} and name == "solnum"
                    and requested["solnum"] == 1 and is_weighted_numerator()):
                injected_readbacks.append((readback_kind, readback_value))
                return readback_value
            return original_get_int(name)

        def get_string(name):
            if (readback_kind == "non-string-innerinput" and name == "innerinput"
                    and feature.props.get(name) == "manual" and is_weighted_numerator()):
                injected_readbacks.append((readback_kind, True))
                return True
            return original_get_string(name)

        feature.set = set_property
        feature.getInt = get_int
        feature.getString = get_string
        return feature

    tree.numerical.factory = feature_factory
    from comsol_mcp._execution_contract import ExecutionContractError

    published = []
    with pytest.raises(ExecutionContractError) as raised:
        published.append(_run_stationary_result_through_public_service(
            tmp_path, worker, body, request_id=f"reviewer28-selector-{readback_kind}",
        ))

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.stage == "post_dispatch"
    assert raised.value.details["cause_code"] == "SOLUTION_SELECTION_MISMATCH"
    assert published == []
    assert injected_readbacks == [(readback_kind, readback_value)]
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("operation", "dataset_tag"),
    [("evaluate", "cut2"), ("at_points", "join1"), ("at_points", "cut2")],
    ids=["evaluate-derived", "at-points-direct", "at-points-derived"],
)
def test_multisource_join_axis_error_is_consistent_for_derived_and_point_results(
        operation, dataset_tag, monkeypatch):
    tree = fixtures._stationary_count_tree(2)
    tree.datasets.items["dset2"] = fixtures.FNode(
        tag="dset2", type_id="Solution",
        props={"solution": "sol1", "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["join1"] = fixtures.FNode(
        tag="join1", type_id="Join",
        props={"data": "dset1", "data2": "dset2", "comp": "comp1", "geom": "geom1"},
    )
    tree.datasets.items["cut2"] = fixtures.FNode(
        tag="cut2", type_id="CutPoint2D", props={"data": "join1"},
    )
    created_features = []

    if operation == "evaluate":
        def feature_factory(tag, *args):
            feature = fixtures._StationaryAggregateFeature(
                tag, str(args[0]) if args else "IntSurface",
            )
            created_features.append(feature)
            return feature

        tree.numerical.factory = feature_factory
        body = fixtures._t07_stationary_aggregate_body()
        body["spec"]["aggregate"] = "integral"
        body["spec"]["solution"]["dataset"] = dataset_tag
        call = results.result_evaluate
    else:
        def feature_factory(tag, kind):
            feature = fixtures.FInterp(
                tag, kind, complex_=False,
                props={"data": None, "expr": [], "unit": ["K"], "coord": None},
            )
            created_features.append(feature)
            return feature

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values
            feature.values = [[[300.0]]]

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        tree.numerical.factory = feature_factory
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": dataset_tag, "solution": "sol1"},
                "complex_mode": "real",
            },
        }
        call = results.result_at_points

    with pytest.raises(PreWriteRefusal) as raised:
        call(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.stage == "validation"
    assert created_features == []
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    "solution_kind",
    ["stored-eigenvalue", "stored-eigenfrequency", "parametric"],
    ids=["stored-eigenvalue", "stored-eigenfrequency", "parametric-singleton"],
)
@pytest.mark.parametrize("operation", ["at_points", "evaluate"], ids=["at-points", "evaluate"])
def test_singleton_count_drift_during_feature_run_refuses_before_getdata(
        monkeypatch, solution_kind, operation):
    from comsol_mcp._execution_contract import ExecutionContractError

    if solution_kind == "parametric":
        tree = fixtures._attached_frequency_tree(geom_entity_counts=(3, 3, 1))
    else:
        tree = fixtures._stored_eigenfrequency_singleton_tree()
        tree.solver.type_id = (
            "Eigenvalue" if solution_kind == "stored-eigenvalue" else "Eigenfrequency"
        )

    created_features = []
    count_drifted = []

    def install_run_drift(feature):
        original_run = feature.run

        def run_then_drift():
            original_run()
            count_drifted.append(True)
            # Match the R30 probe: the observed singleton becomes a two-row
            # result during Interp/aggregate run, before the numeric getter.
            tree.solver.props["getSize"] = [100, 2]
            tree.solver.props["getSizeMulti"] = [1, 2]

        feature.run = run_then_drift
        return feature

    if operation == "at_points":
        def feature_factory(tag, kind):
            feature = fixtures.FInterp(
                tag, kind, complex_=False,
                props={"data": None, "expr": [], "unit": ["K"], "coord": None},
            )
            feature.values = [[[300.0]]]
            created_features.append(install_run_drift(feature))
            return feature

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values
            feature.values = [[[300.0]]]

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        tree.numerical.factory = feature_factory
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "dset1", "solution": "sol1"},
                "complex_mode": "real",
            },
        }
        call = results.result_at_points
    else:
        def feature_factory(tag, *args):
            feature = fixtures._StationaryAggregateFeature(
                tag, str(args[0]) if args else "AvSurface",
            )
            feature.props["unit"] = ["K"]
            feature.values = [[[12.5]]]
            created_features.append(install_run_drift(feature))
            return feature

        tree.numerical.factory = feature_factory
        body = fixtures._singleton_aggregate_body()
        call = results.result_evaluate

    with pytest.raises((PreWriteRefusal, ExecutionContractError)) as raised:
        call(tree.worker, "Model", body)

    assert raised.value.code in {
        "SOLUTION_COUNT_DRIFT", "SOLUTION_AXES_UNVERIFIED", "EXECUTION_STATE_UNKNOWN",
    }
    assert count_drifted
    assert created_features and any("run" in feature.methods() for feature in created_features)
    assert all(
        not ({"getData", "getImagData", "getReal", "getImag"} & feature.methods())
        for feature in created_features
    )


@pytest.mark.parametrize("dataset_tag", ["join1", "cut2"], ids=["direct-join", "derived-join"])
def test_incompatible_join_solution_indices_fail_managed_without_claiming_zero(
        tmp_path, dataset_tag):
    from types import SimpleNamespace

    from comsol_mcp._domain_outcome import final_state
    from comsol_mcp._execution_contract import SessionLedger, model_ref_from_mapping
    from comsol_mcp._execution_service import ExecutionService
    from tests.u06_stationary_measure_inert import InertRemoteWorker

    tree = _multi_source_join_tree(second_solution="sol2")
    expected_binding = results._resolve_dataset_binding(tree.model, dataset_tag)
    assert expected_binding["binding_complete"] is False
    assert expected_binding["error"]["code"] == "INCOMPATIBLE_DATASET_BINDING"

    worker = InertRemoteWorker(tree)
    epoch = "fix13a-join-index-epoch"
    service = ExecutionService(
        SessionLedger(f"fix13a-join-index-{dataset_tag}", epoch),
        SimpleNamespace(model_snapshot=lambda tag: {
            "model_tag": tag,
            "server_instance_id": epoch,
            "fingerprint": "stable",
            "external_event_counter": 0,
        }),
        project_root=tmp_path,
    )
    service.ledger.permissions.update({"inspect", "project_write", "compute"})
    model_ref = model_ref_from_mapping(service.bind_model("Model")["execution"]["model_ref"])
    body = {"path": dataset_tag}

    response = service.execute_legacy(
        "api_invoke",
        lambda _args: ManagedBackend._dispatch_with_witness(
            "dataset.solution_indices",
            lambda: results.dataset_solution_indices(worker, "Model", body),
            effect="inspect",
        ),
        body,
        model_ref=model_ref,
        expected_revision=0,
        effect="inspect",
        request_id=f"fix13a-join-index-{dataset_tag}",
    )

    def contains_exact_mapping(value, expected):
        if isinstance(value, dict):
            return value == expected or any(
                contains_exact_mapping(child, expected) for child in value.values()
            )
        if isinstance(value, (list, tuple)):
            return any(contains_exact_mapping(child, expected) for child in value)
        return False

    def claims_verified_zero(value):
        if isinstance(value, dict):
            if any(type(value.get(key)) is int and value[key] == 0
                   for key in ("solution_count", "numeric_solution_count")):
                return True
            return any(claims_verified_zero(child) for child in value.values())
        if isinstance(value, (list, tuple)):
            return any(claims_verified_zero(child) for child in value)
        return False

    assert response.get("success") is False, response
    assert final_state(response)[0] == "failed", response
    assert response.get("execution", {}).get("dirty") is False, response
    # Accept the managed service's failure envelope while requiring the exact
    # domain binding error (including its details) to survive inside it.
    assert contains_exact_mapping(response, expected_binding["error"]), response
    assert not claims_verified_zero(response), response


@pytest.mark.parametrize(
    "operation",
    ["result_evaluate", "result_at_points"],
    ids=["result-evaluate", "result-at-points"],
)
@pytest.mark.parametrize(
    "phase",
    ["before_read", "after_read"],
    ids=["unknown-before-numeric-read", "unknown-after-numeric-read"],
)
@pytest.mark.parametrize(
    "binding_complete",
    [True, False],
    ids=["complete-binding", "incomplete-binding"],
)
@pytest.mark.parametrize("unknown_source", ["error", "read_errors", "both"])
def test_stationary_reresolved_structured_binding_unknown_blocks_numeric_read_or_publication(
        monkeypatch, operation, phase, binding_complete, unknown_source):
    """A same-identity binding recheck must preserve its structured UNKNOWN."""
    from comsol_mcp._execution_contract import ExecutionContractError

    state = {"active": False, "baseline": None, "injected": [],
             "numeric_calls_at_unknown": None, "unknown_returned": False,
             "calls_after_unknown": []}
    numeric_getters = {"getData", "getImagData", "getReal", "getImag"}

    original_guard = fixtures.Entity._guard

    def track_sdk_call(receiver, name, args):
        if state["unknown_returned"]:
            state["calls_after_unknown"].append((type(receiver).__name__, name))
        return original_guard(receiver, name, args)

    monkeypatch.setattr(fixtures.Entity, "_guard", track_sdk_call)

    def numeric_calls(feature):
        return [method for method, _args in feature.calls if method in numeric_getters]

    def mark_unknown(feature):
        state["active"] = True
        state["numeric_calls_at_unknown"] = len(numeric_calls(feature))

    if operation == "result_evaluate":
        # Reuse the EvalPoint fixture because it exposes the exact run/read
        # boundaries used by the synthetic R33-3 probe.
        from tests import test_fix14_evalpoint as evalpoint

        tree = evalpoint._cutpoint_tree()
        on_run = mark_unknown if phase == "before_read" else None
        after_real = mark_unknown if phase == "after_read" else None
        created = evalpoint._install_evalpoint(
            tree, real=[[42.0]], units=("V",),
            on_run=on_run, after_real=after_real,
        )
        body = evalpoint._evalpoint_body(["u"], ["V"])
        call = lambda: results.result_evaluate(tree.worker, "Model", body)
    else:
        tree, _info, _rejected_calls = _stationary_cutpoint_tree()
        node = fixtures.FInterp(
            "interp13a", "Interp", complex_=False,
            props={"data": None, "expr": [], "unit": ["K"], "coord": None},
        )
        node.values = [[[300.0]]]

        def run(feature):
            feature._guard("run", ())
            if phase == "before_read":
                mark_unknown(feature)

        original_get_data = node.getData

        def get_data():
            value = original_get_data()
            if phase == "after_read":
                mark_unknown(node)
            return value

        node.run = lambda: run(node)
        node.getData = get_data

        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )
        tree.numerical.factory = lambda _tag, _kind: node
        created = [node]
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "cut1", "solution": "sol1"},
            },
        }
        call = lambda: results.result_at_points(tree.worker, "Model", body)

    original_resolve = results._resolve_dataset_binding

    def resolve_with_structured_unknown(*args, **kwargs):
        binding = original_resolve(*args, **kwargs)
        if state["baseline"] is None:
            state["baseline"] = dict(binding)
        if not state["active"]:
            return binding

        # Keep all resolved identity/provenance fields equal; attach only the
        # unresolved read evidence and requested completeness.
        unknown = {
            "code": "EXECUTION_STATE_UNKNOWN",
            "execution_state_unknown": True,
        }
        injected = dict(binding)
        if unknown_source in {"read_errors", "both"}:
            injected["read_errors"] = [
                *(binding.get("read_errors") or []), dict(unknown),
            ]
        if unknown_source in {"error", "both"}:
            injected["error"] = dict(unknown)
        injected["binding_complete"] = binding_complete
        state["injected"].append(injected)
        state["unknown_returned"] = True
        return injected

    monkeypatch.setattr(results, "_resolve_dataset_binding", resolve_with_structured_unknown)

    with pytest.raises(ExecutionContractError) as raised:
        call()

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.stage == "post_dispatch"
    assert raised.value.details["execution_state_unknown"] is True
    assert raised.value.details["worker_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert len(state["injected"]) == 1
    assert state["baseline"]["binding_complete"] is True
    baseline_identity = {
        key: value for key, value in state["baseline"].items()
        if key not in {"error", "read_errors", "binding_complete"}
    }
    for binding in state["injected"]:
        observed_identity = {
            key: value for key, value in binding.items()
            if key not in {"error", "read_errors", "binding_complete"}
        }
        assert observed_identity == baseline_identity
        assert binding["binding_complete"] is binding_complete
        if unknown_source in {"read_errors", "both"}:
            assert binding["read_errors"][-1]["execution_state_unknown"] is True
        if unknown_source in {"error", "both"}:
            assert binding["error"]["execution_state_unknown"] is True

    # The pre-read case must stop before any result getter. Once the first
    # getter itself has returned, UNKNOWN must prevent every later numeric
    # getter, publication, and ephemeral-feature removal.
    feature = created[0]
    assert state["numeric_calls_at_unknown"] == (0 if phase == "before_read" else 1)
    assert len(numeric_calls(feature)) == state["numeric_calls_at_unknown"]
    assert state["calls_after_unknown"] == []
    assert "remove" not in tree.numerical.methods()
    assert tree.numerical.items


@pytest.mark.parametrize("unknown_source", ["error", "read_errors", "both"])
def test_count_only_identity_snapshot_preserves_structured_binding_unknown(unknown_source):
    from comsol_mcp._execution_contract import ExecutionContractError

    error = {"code": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True}
    binding = {"dataset": "dset1", "solution": "sol1", "binding_complete": True}
    if unknown_source in {"error", "both"}:
        binding["error"] = dict(error)
    if unknown_source in {"read_errors", "both"}:
        binding["read_errors"] = [dict(error)]

    with pytest.raises(ExecutionContractError) as raised:
        results._count_only_identity_snapshot(binding, {"numeric_solution_count": 1})
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"


def test_stationary_singleton_weighted_strict_metric_refuses_before_create() -> None:
    """A weighted metric keeps its exact-tuple requirement on the stationary singleton."""
    tree, _info, rejected_calls = _stationary_cutpoint_tree()
    created = []

    def feature_factory(tag, *args):
        feature = fixtures._StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        created.append(feature)
        return feature

    tree.numerical.factory = feature_factory
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="average", weight_expression="rho")
    body["spec"]["selection"] = {"kind": "explicit", "component": "comp1", "geometry": "geom1",
                                 "entity_dimension": 2, "entities": [1]}

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body, strict_metric_evidence=True,
                                strict_count_only_metric_evidence=True)

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert "exact native (outer, inner, solnum) metadata" in str(raised.value)
    assert created == []
    assert not (tree.numerical.methods() & {"create", "remove"})
    assert rejected_calls == []


def test_stationary_singleton_derived_dataset_strict_metric_binds_count_only() -> None:
    """The strict count scope binds a single-source derived dataset witness too."""
    tree, _info, rejected_calls = _stationary_cutpoint_tree()
    tree.numerical.factory = lambda tag, *args: fixtures._StationaryAggregateFeature(
        tag, str(args[0]) if args else "IntSurface")
    body = fixtures._t07_stationary_aggregate_body()
    body["spec"].update(aggregate="integral")
    body["spec"]["solution"]["dataset"] = "cut1"
    body["spec"]["selection"] = {"kind": "explicit", "component": "comp1", "geometry": "geom1",
                                 "entity_dimension": 2, "entities": [1]}

    data = results.result_evaluate(tree.worker, "Model", body, strict_metric_evidence=True,
                                   strict_count_only_metric_evidence=True)

    assert data["status"]["ok"] is True, data["status"]
    assert data["dataset"] == "cut1"
    evidence = data["strict_metric_evidence"]
    assert evidence["status"] == "VERIFIED"
    assert evidence["solution_axes_scope"] == "numeric_count_only_outer_inner_unverified"
    assert "selected_solution_pairs" not in evidence
    assert evidence["count_witness"]["numeric_solution_count"] == 1
    assert data["field_array"]["axes"] == ["expression", "stored_solution", "point"]
    assert rejected_calls == []
    assert data["cleanup"]["removed"] is True
