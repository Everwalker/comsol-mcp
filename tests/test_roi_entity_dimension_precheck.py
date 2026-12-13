"""Red/green for the aggregate ROI entity-dimension pre-write refusal.

Synthetic engine fakes only: no COMSOL, no network, no native action, and no
request is ever sent. The fake follows the one engine behaviour that the live
T27 trial recorded for an impossible ROI dimension, so the guard is tested
against the failure it exists to prevent rather than against an expectation
invented for it.

Layer note: the public 'metric.evaluate' operation builds its native spec in
comsol_mcp._g3_metrics.metric_evaluate and hands it unchanged to
comsol_mcp._g3_results.result_evaluate with strict_metric_evidence=True and
entity_dim equal to the definition selection's entity_dimension. The calls
below reproduce that hand-off, so the refusal is exercised on the public chain's
own implementation rather than on a stub of it.
"""
from __future__ import annotations

from typing import Any

import pytest

from comsol_mcp import _g3_results as results
from comsol_mcp._domain_outcome import DispatchWitness
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp._measure_spec import MeasureSpec

from tests.test_g3_w17 import FWiredTree, FakeEngineError

# The engine rejection recorded in the live trial's owned mphserver log when a
# volume aggregate feature was created against a two-dimensional dataset.
_NATIVE_DATASET_TYPE_REJECTION = "Invalid dataset type"

_AGGREGATE_ROI_DIMENSION = {
    "IntVolume": 3, "AvVolume": 3, "MinVolume": 3, "MaxVolume": 3,
    "IntSurface": 2, "AvSurface": 2, "MinSurface": 2, "MaxSurface": 2,
    "IntLine": 1, "AvLine": 1, "MinLine": 1, "MaxLine": 1,
}


def _native_spec(entity_dimension: int) -> dict[str, Any]:
    """The spec 'metric.evaluate' forwards for a stored metric definition."""
    selection = {
        "kind": "explicit", "component": "comp1", "geometry": "geom1",
        "entity_dimension": entity_dimension, "entities": [1],
    }
    return {"spec": {
        "expressions": ["T"],
        "solution": {"dataset": "dset1", "solution": "sol1"},
        "aggregate": "integral",
        "complex_mode": "real",
        "complex_transform_order": "before",
        "storage": "inline",
        "entity_dim": selection["entity_dimension"],
        "selection": dict(selection),
    }}


def _faithful_numerical_engine(tree: FWiredTree, geometry_dimension: int) -> None:
    """Make the fake numerical list behave like COMSOL 6.4 for a missing ROI.

    A feature that integrates over entities the geometry does not contain is
    rejected while its properties are set, so the request never becomes a clean
    evaluation. Everything the geometry does contain is created normally.
    """
    original_factory = tree.numerical_list.factory

    def factory(tag: str, *args: Any) -> Any:
        feature_type = str(args[0]) if args else ""
        if _AGGREGATE_ROI_DIMENSION.get(feature_type, 0) > geometry_dimension:
            raise FakeEngineError(_NATIVE_DATASET_TYPE_REJECTION + " - Tag: dset1")
        return original_factory(tag, *args)

    tree.numerical_list.factory = factory


def _engine_calls(tree: FWiredTree) -> list[tuple[str, tuple[Any, ...]]]:
    """Every fake engine method dispatched for this request."""
    nodes = [tree.geom, tree.component, tree.solver, tree.solution_info, tree.study,
             tree.study_step, tree.dataset_list, tree.dset1, tree.numerical_list]
    calls: list[tuple[str, tuple[Any, ...]]] = []
    for node in nodes:
        calls.extend(getattr(node, "calls", []))
    for feature in tree.numerical_list.items.values():
        calls.extend(getattr(feature, "calls", []))
        calls.extend(getattr(feature.selection_node, "calls", []))
    return calls


def _created_feature_types(tree: FWiredTree) -> list[str]:
    return ["+".join(str(part) for part in args[1:])
            for name, args in tree.numerical_list.calls if name == "create"]


def test_roi_dimension_the_geometry_cannot_contain_is_refused_before_any_write() -> None:
    """The trial's failing request: integral over a 3D ROI in a 2D geometry."""
    tree = FWiredTree(sdim=2, numerical_real=42.0)
    _faithful_numerical_engine(tree, geometry_dimension=2)

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", _native_spec(3),
                                strict_metric_evidence=True)

    assert raised.value.code == "INVALID_SELECTION"
    assert isinstance(raised.value, PreWriteRefusal)
    assert raised.value.stage == "validation"
    # Nothing was written: no numerical feature was created and none exists.
    assert _created_feature_types(tree) == []
    assert tree.numerical_list.tags() == []
    # The refusal states the metadata it read, never a guessed dimension.
    details = raised.value.details
    assert details["mutation_issued"] is False
    assert details["entity_dimension"] == 3
    assert details["geometry_space_dimension"] == 2
    assert details["component"] == "comp1" and details["geometry"] == "geom1"
    assert "cannot exist" in str(raised.value)


def test_refusal_carries_the_two_proofs_the_dispatcher_requires() -> None:
    """A clean refusal needs a validation stage plus a no-mutation witness.

    The witness is replayed over the fake engine calls this request really made,
    using the production classifier; a control shows the same witness flips as
    soon as a feature creation is dispatched.
    """
    tree = FWiredTree(sdim=2, numerical_real=42.0)
    _faithful_numerical_engine(tree, geometry_dimension=2)

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _native_spec(3),
                                strict_metric_evidence=True)

    assert raised.value.stage == "validation"
    witness = DispatchWitness()
    for method, args in _engine_calls(tree):
        witness.record(method, *args)
    assert witness.first_mutation is None, (
        "classifier treated a pre-refusal call as a write: " + str(witness.first_mutation))
    assert witness.mutation_issued is False

    control = DispatchWitness()
    control.record("create", "agg1", "IntVolume")
    assert control.mutation_issued is True


def test_unreadable_geometry_dimension_is_never_reported_as_invalid() -> None:
    """No real dimension read means no claim: the request keeps its old route."""
    tree = FWiredTree(sdim=2, numerical_real=42.0)
    _faithful_numerical_engine(tree, geometry_dimension=2)
    tree.geom.getSDim = lambda *args: tree.geom._guard("getSDim", args) or None

    with pytest.raises(BaseException) as raised:
        results.result_evaluate(tree.worker, "Model", _native_spec(2),
                                strict_metric_evidence=True)

    failure = raised.value
    assert not isinstance(failure, PreWriteRefusal)
    assert getattr(failure, "code", None) != "INVALID_SELECTION"


@pytest.mark.parametrize(("geometry_dimension", "entity_dimension"), [
    (2, 2),   # the whole 2D domain
    (2, 1),   # a boundary inside a 2D geometry
    (3, 3),   # a volume inside a 3D geometry
    (3, 2),   # a boundary inside a 3D geometry
    (1, 1),   # a domain inside a 1D geometry
])
def test_legit_roi_dimensions_still_reach_the_native_feature(geometry_dimension: int,
        entity_dimension: int) -> None:
    """The guard only rejects dimensions above the geometry's own dimension."""
    tree = FWiredTree(sdim=geometry_dimension, numerical_real=42.0)
    _faithful_numerical_engine(tree, geometry_dimension=geometry_dimension)

    outcome = results.result_evaluate(tree.worker, "Model", _native_spec(entity_dimension),
                                      strict_metric_evidence=True)

    assert outcome["status"]["ok"] is True
    assert outcome["cleanup"]["cleanup_failed"] is False
    expected_type = MeasureSpec(aggregate="integral", entity_dim=entity_dimension,
                                space_dim=geometry_dimension).feature_type
    assert expected_type in _created_feature_types(tree)


def test_axisymmetric_geometry_keeps_its_own_maximum_roi_dimension() -> None:
    """A 2D axisymmetric cross-section keeps its 2D ROI; a 3D ROI is refused."""
    tree = FWiredTree(sdim=2, is_axisymmetric=True, numerical_real=42.0)
    _faithful_numerical_engine(tree, geometry_dimension=2)

    outcome = results.result_evaluate(tree.worker, "Model", _native_spec(2),
                                      strict_metric_evidence=True)
    assert outcome["status"]["ok"] is True

    refused_tree = FWiredTree(sdim=2, is_axisymmetric=True, numerical_real=42.0)
    _faithful_numerical_engine(refused_tree, geometry_dimension=2)
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(refused_tree.worker, "Model", _native_spec(3),
                                strict_metric_evidence=True)
    assert raised.value.code == "INVALID_SELECTION"
    assert refused_tree.numerical_list.tags() == []


def test_the_impossible_request_was_the_native_rejection_route() -> None:
    """Bind the guard to the engine behaviour the fake reproduces.

    The requested ROI dimension selects the aggregate feature type, and that is
    the feature the faithful fake rejects for this geometry, which is what the
    live trial saw as an unresolved Worker reply. The legitimate ROI on the same
    two-dimensional geometry is still created normally.
    """
    feature_type = MeasureSpec(aggregate="integral", entity_dim=3, space_dim=2).feature_type
    assert _AGGREGATE_ROI_DIMENSION[feature_type] > 2

    allowed = FWiredTree(sdim=2, numerical_real=42.0)
    _faithful_numerical_engine(allowed, geometry_dimension=2)
    outcome = results.result_evaluate(allowed.worker, "Model", _native_spec(2),
                                      strict_metric_evidence=True)
    assert outcome["status"]["ok"] is True
    assert _created_feature_types(allowed) != []
