"""Focused Fix Wave 14 coverage for EvalPoint numeric getters.

These are software fakes. The COMSOL 6.4 documentation supplied with the
task establishes one row per point and solution values in columns, but does
not establish ordered CutPoint coordinates. Tests retain the one-real-expression
single-read path and require refusal for EvalPoint cross-read cases when ordered
point identity is unavailable.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pytest

from comsol_mcp import _g3_ops, _g3_results as results
from comsol_mcp._domain_outcome import (
    STATE_PARTIAL,
    STATE_UNKNOWN,
    classify,
    current_witness,
    record_engine_method,
    witness_scope,
)
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._java_worker import JavaWorkerError
from comsol_mcp._measure_spec import MeasureSpec
from tests import test_g3_results as fixtures


class _UnknownNumericGetterError(RuntimeError):
    """Structured COMSOL-style failure with an unresolved execution state."""

    def __init__(self, message: str = "COMSOL numerical getter failed after dispatch") -> None:
        super().__init__(message)
        self.code = "ENGINE_CALL_FAILED"
        self.execution_state_unknown = True
        self.failure = {
            "code": self.code,
            "message": str(self),
            "execution_state_unknown": True,
        }
        self.reply = {"ok": False, "status": "FAILED", "failure": self.failure}


def _assert_unknown_numeric_cause(error: BaseException) -> None:
    cause = error
    while cause.__cause__ is not None:
        cause = cause.__cause__
    assert isinstance(cause, _UnknownNumericGetterError)
    assert cause.execution_state_unknown is True
    assert cause.failure["execution_state_unknown"] is True


def _managed_result_backend(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    tree: Any,
    *,
    operation: str = "result.evaluate",
) -> tuple[Any, Any]:
    """Use the production managed dispatch and ledger around the domain fake."""
    from tests import test_g3_domain_outcome as managed_fixtures
    from comsol_mcp import _observation_store

    service, _adapter, _ref = managed_fixtures._service(tmp_path)
    backend = managed_fixtures._backend(tmp_path, service, worker=tree.worker)
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    monkeypatch.setattr(_observation_store, "register_observation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(backend, "_external_function_present", lambda *_args, **_kwargs: False)
    dispatch = results.result_at_points if operation == "result.at_points" else results.result_evaluate
    monkeypatch.setitem(
        _g3_ops.DISPATCH,
        operation,
        lambda _worker, _model_tag, arguments: dispatch(tree.worker, "Model", arguments),
    )
    return managed_fixtures, backend


class _EvalPointSelection(fixtures._StationaryAggregateSelection):
    """All-vertex 0D selection matching the attached CutPoint2D fixture."""

    def __init__(self) -> None:
        super().__init__()
        self._dimension = 0

    def entities(self) -> list[int]:
        self._guard("entities", ())
        return [1, 2, 3]


class _EvalPointFeature(fixtures.FNode):
    """EvalPoint fake with numeric getters and deliberately no coordinate API."""

    def __init__(
        self,
        tag: str,
        *,
        real: Any,
        imag: Any = None,
        units: Sequence[str] = ("m",),
        unknown_real: bool = False,
        on_run: Callable[["_EvalPointFeature"], None] | None = None,
        after_real: Callable[["_EvalPointFeature"], None] | None = None,
        after_imag: Callable[["_EvalPointFeature"], None] | None = None,
    ) -> None:
        super().__init__(
            tag=tag,
            type_id="EvalPoint",
            props={"data": None, "expr": [], "unit": list(units)},
        )
        self.real_payload = real
        self.imag_payload = imag
        self.unknown_real = unknown_real
        self.on_run = on_run
        self.after_real = after_real
        self.after_imag = after_imag
        self.real_calls: list[tuple[tuple[str, ...], tuple[Any, ...]]] = []
        self.unknown_getdata_error = _UnknownNumericGetterError(
            "Only_supported_by_X,_Y_and_Z#Eval#Interp#Global",
        )
        self.unknown_getreal_error = _UnknownNumericGetterError(
            "EvalPoint.getReal failed after dispatch",
        )
        self.unknown_getimagdata_error = _UnknownNumericGetterError(
            "Only_supported_by_X,_Y_and_Z#Eval#Interp#Global",
        )
        self.selection_node = _EvalPointSelection()

    def selection(self, *args: Any) -> _EvalPointSelection:
        self._guard("selection", args)
        return self.selection_node

    def run(self) -> None:
        self._guard("run", ())
        if self.on_run is not None:
            self.on_run(self)

    def isComplex(self, *args: Any) -> bool:
        self._guard("isComplex", args)
        if isinstance(self.imag_payload, Mapping):
            expression = tuple(self.props.get("expr", []))
            return self.imag_payload.get(expression) is not None
        return self.imag_payload is not None

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        expression = tuple(self.props.get("expr", []))
        self.real_calls.append((expression, args))
        if self.unknown_real:
            raise self.unknown_getreal_error
        if self.after_real is not None:
            self.after_real(self)
        if isinstance(self.real_payload, Mapping):
            if expression not in self.real_payload:
                raise AssertionError(f"no EvalPoint payload is bound for {expression!r}")
            return self.real_payload[expression]
        return self.real_payload

    def getImag(self, *args: Any) -> Any:
        self._guard("getImag", args)
        if self.after_imag is not None:
            self.after_imag(self)
        if isinstance(self.imag_payload, Mapping):
            expression = tuple(self.props.get("expr", []))
            return self.imag_payload[expression]
        return self.imag_payload

    def getData(self) -> Any:
        self._guard("getData", ())
        raise self.unknown_getdata_error

    def getImagData(self) -> Any:
        self._guard("getImagData", ())
        raise self.unknown_getimagdata_error


class _MappedGetterFeature(fixtures.FNode):
    """Numeric getter fake for typed and raw route assertions."""

    def __init__(
        self,
        feature_kind: str,
        *,
        complex_mode: bool,
        unknown_real: bool = False,
        unknown_imag: bool = False,
    ) -> None:
        super().__init__(
            tag=f"mapped_{feature_kind}",
            type_id=feature_kind,
            props={"data": "dset1", "expr": ["T"], "unit": ["K"]},
        )
        self.complex_mode = complex_mode
        self.unknown_real = unknown_real
        self.unknown_imag = unknown_imag
        self.trace: list[tuple[Any, ...]] = []
        self.unknown_getreal_error = _UnknownNumericGetterError(
            "EvalGlobal.getReal failed after dispatch",
        )
        self.unknown_getimag_error = _UnknownNumericGetterError(
            "EvalGlobal.getImag failed after dispatch",
        )
        self.unknown_getdata_error = _UnknownNumericGetterError(
            "Only_supported_by_X,_Y_and_Z#Eval#Interp#Global",
        )
        self.unknown_getimagdata_error = _UnknownNumericGetterError(
            "Only_supported_by_X,_Y_and_Z#Eval#Interp#Global",
        )

    def isComplex(self, *args: Any) -> bool:
        self._guard("isComplex", args)
        self.trace.append(("isComplex", args))
        return self.complex_mode

    def getReal(self, *args: Any) -> list[list[float]]:
        self._guard("getReal", args)
        self.trace.append(("getReal", args))
        if self.unknown_real:
            raise self.unknown_getreal_error
        return [[2.5]]

    def getImag(self, *args: Any) -> list[list[float]]:
        self._guard("getImag", args)
        self.trace.append(("getImag", args))
        if self.unknown_imag:
            raise self.unknown_getimag_error
        return [[-0.75]]

    def getData(self) -> Any:
        self._guard("getData", ())
        self.trace.append(("getData", ()))
        raise self.unknown_getdata_error

    def getImagData(self) -> Any:
        self._guard("getImagData", ())
        self.trace.append(("getImagData", ()))
        raise self.unknown_getimagdata_error


class _ExpressionEvalPointFeature(_EvalPointFeature):
    """EvalPoint samples keyed by native expression for weighted route coverage."""

    def __init__(self, tag: str) -> None:
        super().__init__(tag, real=[], units=("K",))
        self.real_by_expression = {
            ("real((T))",): [[100.0], [200.0], [300.0]],
            ("1",): [[1.0], [1.0], [1.0]],
            ("(1)*(real((T)))",): [[100.0], [200.0], [300.0]],
        }
        self.real_reads: list[tuple[str, ...]] = []

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        expression = tuple(self.props.get("expr", []))
        self.real_reads.append(expression)
        value = self.real_by_expression[expression]
        if self.after_real is not None:
            self.after_real(self)
        return value

    def getStringArray(self, name: str) -> Any:
        self._guard("getStringArray", (name,))
        if name != "unit":
            return self._read(name)
        expression = tuple(self.props.get("expr", []))
        return ["1" if expression == ("1",) else "K"]


class _EvalGlobalCrudFeature(fixtures.FNode):
    """Persistent EvalGlobal fake; getData raises UNKNOWN if mistakenly called."""

    def __init__(
        self, tag: str, *, unknown_real: bool = False, real_payload: Any = [[42.0]],
    ) -> None:
        super().__init__(
            tag=tag,
            type_id="EvalGlobal",
            props={"data": None, "expr": [], "unit": []},
        )
        self.unknown_real = unknown_real
        self.real_payload = real_payload
        self.getdata_error = _UnknownNumericGetterError()

    def run(self) -> None:
        self._guard("run", ())

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return False

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        if self.unknown_real:
            raise _UnknownNumericGetterError()
        return self.real_payload

    def getImag(self, *args: Any) -> Any:
        self._guard("getImag", args)
        return [[0.0]]

    def getData(self) -> Any:
        self._guard("getData", ())
        raise self.getdata_error


class _LegacyEvalFeature(fixtures.FNode):
    """Older Eval API fake exposing getData and its shape witness only."""

    def __init__(self, tag: str) -> None:
        super().__init__(
            tag=tag,
            type_id="Eval",
            props={"data": None, "expr": [], "unit": ["1"]},
        )
        self.selection_node = fixtures._StationaryAggregateSelection()

    def selection(self, *args: Any) -> fixtures._StationaryAggregateSelection:
        self._guard("selection", args)
        return self.selection_node

    def run(self) -> None:
        self._guard("run", ())

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return False

    def getCoordinatesShape(self) -> dict[str, Any]:
        self._guard("getCoordinatesShape", ())
        return {"shape": [2, 1], "point_count": 1}

    def getData(self) -> Any:
        self._guard("getData", ())
        return [[[12.0]]]


class _EvalCrudApiOnlyFeature(fixtures.FNode):
    """API-only Eval fake whose getData payload is supplied by the test."""

    def __init__(self, tag: str, payload: Any) -> None:
        super().__init__(
            tag=tag,
            type_id="Eval",
            props={"data": None, "expr": [], "unit": ["1"]},
        )
        self.payload = payload

    def run(self) -> None:
        self._guard("run", ())

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return False

    def getData(self) -> Any:
        self._guard("getData", ())
        return self.payload


def _cutpoint_tree(count: int = 1):
    """Attached-Stationary count fixture with the requested cpt1 dataset."""
    tree = fixtures._stationary_count_tree(count)
    tree.solver.props.update({
        "getSize": [689, count],
        "getSizeMulti": [1, count],
        "getNU": count,
    })
    tree.datasets.items["cpt1"] = fixtures.FNode(
        tag="cpt1", type_id="CutPoint2D", props={"data": "dset1"},
    )
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def rejected_empty_diagnostic(args):
        info._guard("getSolnums", args)
        raise fixtures._UnknownSolutionFlError()

    info.getSolnums = rejected_empty_diagnostic
    return tree


def _complete_cutpoint_tree():
    tree = _cutpoint_tree()
    tree.solver.solution_info.props["getOuterSolnum"] = [1]
    return tree


def _record_same_count_point_identity_change(tree: Any, change: str) -> None:
    before = [[0.25, 0.0], [1.5, 0.0]]
    if change == "movement":
        after = [[0.25, 0.75], [1.5, 0.75]]
    elif change == "reorder":
        after = list(reversed(before))
    else:
        raise AssertionError(f"unknown synthetic point identity change: {change}")
    assert len(before) == len(after)
    tree.datasets.items["cpt1"].props["synthetic_coordinate_reads"] = {
        "before": before,
        "after": after,
    }


def _evalpoint_body(expressions: Sequence[str], units: Sequence[str] | None = None,
                    *, complex_mode: str = "real") -> dict[str, Any]:
    spec: dict[str, Any] = {
        "expressions": list(expressions),
        "solution": {"dataset": "cpt1", "solution": "sol1"},
        "aggregate": "none",
        "entity_dim": 0,
        "complex_mode": complex_mode,
    }
    if units is not None:
        spec["units"] = list(units)
    return {"spec": spec}


def _install_evalpoint(
    tree: Any,
    *,
    real: Any,
    imag: Any = None,
    units: Sequence[str] = ("m",),
    on_run: Callable[[_EvalPointFeature], None] | None = None,
    after_real: Callable[[_EvalPointFeature], None] | None = None,
    after_imag: Callable[[_EvalPointFeature], None] | None = None,
) -> list[_EvalPointFeature]:
    created: list[_EvalPointFeature] = []

    def factory(tag: str, *_args: Any) -> _EvalPointFeature:
        feature = _EvalPointFeature(
            tag,
            real=real,
            imag=imag,
            units=units,
            on_run=on_run,
            after_real=after_real,
            after_imag=after_imag,
        )
        created.append(feature)
        return feature

    tree.numerical.factory = factory
    return created


@pytest.mark.parametrize(
    ("feature_kind", "outer_getters"),
    [
        ("IntSurface", False),
        ("AvSurface", False),
        ("MinSurface", False),
        ("MaxSurface", False),
        ("EvalGlobal", False),
        ("EvalGlobal", True),
        ("EvalPoint", False),
    ],
)
@pytest.mark.parametrize("complex_mode", [False, True], ids=["real", "complex"])
def test_feature_components_selects_numeric_getters_and_rechecks_before_imaginary_read(
    feature_kind: str, outer_getters: bool, complex_mode: bool,
) -> None:
    """Exercise the helper's real/complex getter choice for every mapped kind."""
    feature = _MappedGetterFeature(feature_kind, complex_mode=complex_mode)
    events = feature.trace
    outer = 2 if outer_getters else None

    def pre_getdata_check() -> None:
        events.append(("pre_getdata_check", ()))

    def native_payload_guard(_feature: Any, stage: str, observed_outer: int | None) -> None:
        events.append(("native_payload_guard", stage, observed_outer))

    if feature_kind == "EvalPoint" and complex_mode:
        with pytest.raises(ExecutionContractError) as raised:
            results._feature_components(
                feature,
                feature_kind=feature_kind,
                num_expressions=1,
                outer=outer,
                use_outer_getters=outer_getters,
                pre_getdata_check=pre_getdata_check,
                native_payload_guard=native_payload_guard,
            )
        assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
        assert not ({"getReal", "getImag", "getData", "getImagData"} & feature.methods())
        return

    real, imag, is_complex, layout = results._feature_components(
        feature,
        feature_kind=feature_kind,
        num_expressions=1,
        outer=outer,
        use_outer_getters=outer_getters,
        pre_getdata_check=pre_getdata_check,
        native_payload_guard=native_payload_guard,
    )

    complex_args = (outer,) if outer_getters else ()
    real_args = (False, outer) if outer_getters else ()
    imag_args = (outer,) if outer_getters else ()
    expected_trace: list[tuple[Any, ...]] = [
        ("isComplex", complex_args),
        ("pre_getdata_check", ()),
        ("native_payload_guard", "before_primary_payload_read", outer),
        ("getReal", real_args),
    ]
    if complex_mode:
        expected_trace.extend([
            ("pre_getdata_check", ()),
            ("native_payload_guard", "before_secondary_payload_read", outer),
            ("getImag", imag_args),
        ])

    expected_real = [[[2.5]]] if feature_kind == "EvalPoint" else [[2.5]]
    expected_imag = (
        [[[-0.75]]] if feature_kind == "EvalPoint" else [[-0.75]]
    ) if complex_mode else None
    assert feature.trace == expected_trace
    assert (real, imag, is_complex) == (expected_real, expected_imag, complex_mode)
    assert layout == (
        "expression,solnum,point" if feature_kind == "EvalPoint" else "expression,solnum"
    )
    assert not ({"getData", "getImagData"} & feature.methods())
    assert feature.unknown_getdata_error.execution_state_unknown is True
    assert feature.unknown_getimagdata_error.execution_state_unknown is True


def test_evalglobal_unknown_real_getter_does_not_run_another_numeric_getter() -> None:
    feature = _MappedGetterFeature(
        "EvalGlobal", complex_mode=False, unknown_real=True,
    )
    events = feature.trace

    def pre_getdata_check() -> None:
        events.append(("pre_getdata_check", ()))

    with pytest.raises((ExecutionContractError, _UnknownNumericGetterError)) as raised:
        results._feature_components(
            feature,
            feature_kind="EvalGlobal",
            num_expressions=1,
            outer=2,
            use_outer_getters=True,
            pre_getdata_check=pre_getdata_check,
        )

    _assert_unknown_numeric_cause(raised.value)
    assert events == [
        ("isComplex", (2,)),
        ("pre_getdata_check", ()),
        ("getReal", (False, 2)),
    ]
    assert not ({"getImag", "getData", "getImagData"} & feature.methods())


def test_evalglobal_unknown_imag_getter_follows_secondary_guard_and_stops() -> None:
    feature = _MappedGetterFeature(
        "EvalGlobal", complex_mode=True, unknown_imag=True,
    )
    events = feature.trace

    def pre_getdata_check() -> None:
        events.append(("pre_getdata_check", ()))

    def native_payload_guard(_feature: Any, stage: str, selected_outer: int | None) -> None:
        events.append(("native_payload_guard", stage, selected_outer))

    with pytest.raises((ExecutionContractError, _UnknownNumericGetterError)) as raised:
        results._feature_components(
            feature,
            feature_kind="EvalGlobal",
            num_expressions=1,
            outer=2,
            use_outer_getters=True,
            pre_getdata_check=pre_getdata_check,
            native_payload_guard=native_payload_guard,
        )

    _assert_unknown_numeric_cause(raised.value)
    assert events == [
        ("isComplex", (2,)),
        ("pre_getdata_check", ()),
        ("native_payload_guard", "before_primary_payload_read", 2),
        ("getReal", (False, 2)),
        ("pre_getdata_check", ()),
        ("native_payload_guard", "before_secondary_payload_read", 2),
        ("getImag", (2,)),
    ]
    assert events.index(("native_payload_guard", "before_secondary_payload_read", 2)) < events.index(
        ("getImag", (2,)),
    )
    assert not ({"getData", "getImagData"} & feature.methods())


@pytest.mark.parametrize(
    ("expression", "samples"),
    [
        ("x", [[0.25], [1.5]]),
        ("y", [[-2.0], [3.25]]),
    ],
    ids=["x-coordinate-expression", "y-coordinate-expression"],
)
def test_cpt1_evalpoint_single_expression_multiple_points_uses_getreal_and_units(
    expression: str, samples: list[list[float]],
) -> None:
    tree = _cutpoint_tree()
    created = _install_evalpoint(tree, real=samples, units=("m",))

    result = results.result_evaluate(
        tree.worker, "Model", _evalpoint_body([expression], ["m"]),
    )

    assert result["status"]["ok"] is True, result["status"]
    assert result["dataset"] == "cpt1"
    assert result["values"] == [[[row[0] for row in samples]]]
    assert result["expression_units"] == {expression: "m"}
    assert len(created) == 1 and created[0].type_id == "EvalPoint"
    assert created[0].real_calls == [((expression,), ())]
    assert "getReal" in created[0].methods()
    assert "getData" not in created[0].methods()
    assert created[0].unknown_getdata_error.execution_state_unknown is True
    assert not ({"getCoordinates", "getCoordinatesShape"} & created[0].methods())
    assert not hasattr(created[0], "getCoordinates")
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("real", "imag", "expected_real", "expected_imag", "point_count"),
    [
        pytest.param(
            [[1.0]], [[0.25]], [[[1.0]]], [[[0.25]]], 1,
            id="one-point-one-solution",
        ),
        pytest.param(
            [[1.0], [2.0]], [[0.25], [0.5]], [[[1.0, 2.0]]], [[[0.25, 0.5]]], 2,
            id="multiple-points-one-solution",
        ),
        pytest.param(
            [[1.0, 2.0]], [[0.25, 0.5]], [[[1.0], [2.0]]], [[[0.25], [0.5]]], 1,
            id="one-point-multiple-solutions",
        ),
        pytest.param(
            [[1.0, 2.0], [3.0, 4.0]],
            [[0.25, 0.5], [0.75, 1.0]],
            [[[1.0, 3.0], [2.0, 4.0]]],
            [[[0.25, 0.75], [0.5, 1.0]]],
            2,
            id="multiple-points-and-solutions",
        ),
    ],
)
def test_evalpoint_normalizer_preserves_documented_two_dimensional_axes(
    real: list[list[float]],
    imag: list[list[float]],
    expected_real: list[list[list[float]]],
    expected_imag: list[list[list[float]]],
    point_count: int,
) -> None:
    real_out, imag_out, observed_points = results._normalise_evalpoint_components(
        real, imag, num_expressions=1,
    )

    assert real_out == expected_real
    assert imag_out == expected_imag
    assert observed_points == point_count


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(1.0, id="scalar"),
        pytest.param([1.0, 2.0], id="flat"),
        pytest.param([[1.0], [2.0, 3.0]], id="ragged-rows"),
        pytest.param([[1.0], 2.0], id="mixed-row-types"),
    ],
)
def test_evalpoint_normalizer_rejects_invalid_real_dimensions(payload: Any) -> None:
    with pytest.raises(ExecutionContractError) as raised:
        results._normalise_evalpoint_components(payload, None, num_expressions=1)

    assert raised.value.code == "FIELD_ARRAY_SHAPE_MISMATCH"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(0.25, id="scalar"),
        pytest.param([0.25, 0.5], id="flat"),
        pytest.param([[0.25], [0.5, 0.75]], id="ragged-rows"),
        pytest.param([[0.25], 0.5], id="mixed-row-types"),
    ],
)
def test_evalpoint_normalizer_rejects_invalid_imaginary_dimensions(payload: Any) -> None:
    with pytest.raises(ExecutionContractError) as raised:
        results._normalise_evalpoint_components([[1.0]], payload, num_expressions=1)

    assert raised.value.code == "COMPLEX_DATA_ERROR"


@pytest.mark.parametrize(
    "imag",
    [
        pytest.param([[0.1, 0.2]], id="different-point-count"),
        pytest.param([[0.1], [0.2]], id="different-solution-count"),
    ],
)
def test_evalpoint_normalizer_rejects_imaginary_dimensions_that_differ_from_real(
    imag: list[list[float]],
) -> None:
    with pytest.raises(ExecutionContractError) as raised:
        results._normalise_evalpoint_components(
            [[1.0, 2.0], [3.0, 4.0]], imag, num_expressions=1,
        )

    assert raised.value.code == "COMPLEX_DATA_ERROR"


@pytest.mark.parametrize("binding_part", ["data", "expr", "roi", "unit"])
def test_evalpoint_rechecks_native_binding_after_iscomplex_before_getreal(
    binding_part: str,
) -> None:
    """A getter-side mutation cannot invalidate the binding before numeric read."""
    tree = _cutpoint_tree()
    created: list[_EvalPointFeature] = []

    def factory(tag: str, *_args: Any) -> _EvalPointFeature:
        feature = _EvalPointFeature(tag, real=[[300.0]], units=("K",))

        def mutate_during_complex_probe() -> bool:
            feature._guard("isComplex", ())
            if binding_part == "data":
                feature.props["data"] = "dset1"
            elif binding_part == "expr":
                feature.props["expr"] = ["unrequested_field"]
            elif binding_part == "roi":
                selection = feature.selection_node

                def changed_roi_entities() -> list[int]:
                    selection._guard("entities", ())
                    return [1, 2]

                selection.entities = changed_roi_entities
            elif binding_part == "unit":
                feature.props["unit"] = ["s"]
            return False

        feature.isComplex = mutate_during_complex_probe
        created.append(feature)
        return feature

    tree.numerical.factory = factory

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker, "Model", _evalpoint_body(["T"], ["K"]),
        )

    assert raised.value.code in {
        "NATIVE_RESULT_BINDING_DRIFT",
        "NATIVE_RESULT_BINDING_MISMATCH",
        "NATIVE_RESULT_BINDING_UNVERIFIED",
    }
    assert raised.value.details.get("publish_allowed") is False
    assert len(created) == 1
    assert "isComplex" in created[0].methods()
    assert "getReal" not in created[0].methods()
    assert not ({"getData", "getImagData", "getImag"} & created[0].methods())
    assert tree.numerical.items == {}


@pytest.mark.parametrize("same_count_change", ["movement", "reorder"])
def test_cpt1_evalpoint_complex_values_refuse_unwitnessed_point_pairing(
    same_count_change: str,
) -> None:
    tree = _cutpoint_tree()
    _record_same_count_point_identity_change(tree, same_count_change)
    attempted_change: list[str] = []

    def change_imaginary_point_identity(feature: _EvalPointFeature) -> None:
        attempted_change.append(same_count_change)
        if same_count_change == "movement":
            feature.imag_payload = [[-0.25], [-0.75]]
        else:
            feature.imag_payload = list(reversed(feature.imag_payload))

    created = _install_evalpoint(
        tree,
        real=[[1.25], [2.5]],
        imag=[[-0.5], [-0.25]],
        units=("V",),
        after_real=change_imaginary_point_identity,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["u"], ["V"], complex_mode="preserve"),
        )

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == "complex_real_imag"
    assert raised.value.details["publish_allowed"] is False
    assert "getReal" not in created[0].methods()
    assert "getImag" not in created[0].methods()
    assert "getData" not in created[0].methods()
    assert attempted_change == []
    assert tree.numerical.items == {}


def test_cpt1_evalpoint_temperature_single_expression_preserves_exact_kelvin_value() -> None:
    tree = _cutpoint_tree()
    exact_temperature = 291.41504074650055
    created = _install_evalpoint(tree, real=[[exact_temperature]], units=("K",))

    result = results.result_evaluate(
        tree.worker, "Model", _evalpoint_body(["T"], ["K"]),
    )

    assert result["status"]["ok"] is True, result["status"]
    assert result["values"] == [[[exact_temperature]]]
    assert result["expression_units"] == {"T": "K"}
    assert created[0].props["expr"] == ["T"]
    assert "getReal" in created[0].methods()
    assert "getData" not in created[0].methods()
    assert str(created[0].unknown_getdata_error) == (
        "Only_supported_by_X,_Y_and_Z#Eval#Interp#Global"
    )
    assert created[0].unknown_getdata_error.execution_state_unknown is True


def test_cpt1_evalpoint_weighted_average_refuses_unwitnessed_cross_read() -> None:
    tree = _cutpoint_tree()
    body = _evalpoint_body(["T"], ["K"])
    body["spec"].update(aggregate="average", weight_expression="1")

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == "weighted_numerator_denominator"
    assert raised.value.details["publish_allowed"] is False
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("aggregate", "weight_expression", "expected_path"),
    [
        ("integral", "w", "weighted_numerator_denominator"),
        ("average", "w", "weighted_numerator_denominator"),
        ("average", None, "point_sum_measure_denominator"),
        ("std", None, "centered_variance"),
        ("rms", None, "rms_square_integral"),
    ],
)
@pytest.mark.parametrize("same_count_change", ["movement", "reorder"])
def test_cpt1_evalpoint_cross_read_aggregates_refuse_unwitnessed_identity_change(
    aggregate: str,
    weight_expression: str | None,
    expected_path: str,
    same_count_change: str,
) -> None:
    """Same-count CutPoint movement/reordering cannot validate paired reads."""
    tree = _cutpoint_tree()
    # The dataset/feature fakes expose no ordered coordinate readback. Record
    # same-count coordinates that move or reorder between hypothetical reads.
    _record_same_count_point_identity_change(tree, same_count_change)
    created = _install_evalpoint(tree, real=[[2.0], [7.0]], units=("K",))
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["aggregate"] = aggregate
    if weight_expression is not None:
        body["spec"]["weight_expression"] = weight_expression

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == expected_path
    assert raised.value.details["point_identity_witness"] == "UNAVAILABLE"
    assert raised.value.details["publish_allowed"] is False
    assert raised.value.details["mutation_issued"] is False
    assert created == []
    assert tree.numerical.items == {}


def test_cpt1_evalpoint_unweighted_integral_keeps_single_point_payload_aggregate() -> None:
    tree = _cutpoint_tree()
    created = _install_evalpoint(tree, real=[[2.0], [3.5]], units=("K",))
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["aggregate"] = "integral"

    result = results.result_evaluate(tree.worker, "Model", body)

    assert result["status"]["ok"] is True, result["status"]
    assert result["values"] == [[[5.5]]]
    assert len(created) == 1
    assert created[0].real_calls == [(("real((T))",), ())]
    assert "getReal" in created[0].methods()
    assert "getImag" not in created[0].methods()
    assert "getData" not in created[0].methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("same_count_change", ["movement", "reorder"])
def test_cpt1_evalpoint_multiple_outer_reads_refuse_unwitnessed_point_order(
    monkeypatch: pytest.MonkeyPatch,
    same_count_change: str,
) -> None:
    tree = _cutpoint_tree()
    _record_same_count_point_identity_change(tree, same_count_change)
    created = _install_evalpoint(tree, real=[[1.0], [2.0]], units=("K",))
    original_binding = results._result_solution_binding

    def multiple_outer_binding(*args: Any, **kwargs: Any) -> Mapping[str, Any]:
        binding = dict(original_binding(*args, **kwargs))
        binding["outer_indices"] = [1, 2]
        binding["outer_count"] = 2
        return binding

    monkeypatch.setattr(results, "_result_solution_binding", multiple_outer_binding)

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker, "Model", _evalpoint_body(["T"], ["K"]),
        )

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == "multiple_outer_evalpoint_reads"
    assert raised.value.details["publish_allowed"] is False
    assert created == []
    assert tree.numerical.items == {}


@pytest.mark.parametrize("same_count_change", ["movement", "reorder"])
def test_cpt1_evalpoint_multiple_expressions_refuses_unwitnessed_point_order(
    same_count_change: str,
) -> None:
    tree = _cutpoint_tree()
    _record_same_count_point_identity_change(tree, same_count_change)
    created = _install_evalpoint(
        tree,
        real={("x",): [[0.75]], ("y",): [[-1.25]]},
        units=("m", "m"),
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["x", "y"], ["m", "m"]),
        )

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == "multi_expression_evalpoint"
    assert raised.value.details["publish_allowed"] is False
    assert created == []
    assert tree.numerical.items == {}


@pytest.mark.parametrize("mixed_complex", [False, True], ids=["real", "mixed-complex"])
def test_cpt1_evalpoint_multiple_expressions_and_solutions_refuse_point_order(
    mixed_complex: bool,
) -> None:
    tree = _cutpoint_tree(count=2)
    real = {
        ("x",): [[1.0, 2.0], [3.0, 4.0]],
        ("y",): [[10.0, 20.0], [30.0, 40.0]],
    }
    imag = {
        ("x",): None,
        ("y",): [[0.5, 1.5], [2.5, 3.5]],
    } if mixed_complex else None
    created = _install_evalpoint(tree, real=real, imag=imag, units=("m", "m"))

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["x", "y"], ["m", "m"], complex_mode="preserve"),
        )

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == "multi_expression_evalpoint"
    assert raised.value.details["publish_allowed"] is False
    assert created == []
    assert tree.numerical.items == {}


def test_cpt1_evalpoint_one_expression_multiple_solution_columns_remains_unmapped() -> None:
    tree = _cutpoint_tree(count=2)
    created = _install_evalpoint(tree, real=[[11.0, 22.0]], units=("Pa",))

    result = results.result_evaluate(
        tree.worker, "Model", _evalpoint_body(["p"], ["Pa"]),
    )

    assert result["status"]["ok"] is True, result["status"]
    assert result["values"] == [[[11.0], [22.0]]]
    axes = result["solution_axes"]
    assert axes["pair_mapping_complete"] is False
    assert axes["numeric_count_observation"]["numeric_solution_count"] == 2
    assert "getData" not in created[0].methods()


@pytest.mark.parametrize(
    ("drift", "expected_stage", "expected_getters"),
    [
        ("before_primary", "before_payload_read", set()),
        ("after_read", "after_payload_read", {"getReal"}),
    ],
    ids=["pre-primary-read", "post-single-read"],
)
def test_cpt1_evalpoint_binding_drift_guards_surround_numeric_getters(
    drift: str, expected_stage: str, expected_getters: set[str],
) -> None:
    tree = _cutpoint_tree()

    def mutate(feature: _EvalPointFeature) -> None:
        feature.props["data"] = "dset1"

    created = _install_evalpoint(
        tree,
        real=[[1.0]],
        on_run=mutate if drift == "before_primary" else None,
        after_real=mutate if drift == "after_read" else None,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["u"], ["V"]),
        )

    assert raised.value.code == "NATIVE_RESULT_BINDING_MISMATCH"
    assert raised.value.details["stage"] == expected_stage
    assert created[0].methods() & {"getReal", "getImag"} == expected_getters
    assert "getData" not in created[0].methods()


def _drift_cpt1_solution_count(tree: Any) -> None:
    tree.solver.props.update({
        "getSize": [689, 2],
        "getSizeMulti": [1, 2],
        "getNU": 2,
    })


@pytest.mark.parametrize(
    ("drift", "expected_stage", "expected_getters", "native_read_completed"),
    [
        ("before_getreal", "before_getdata", set(), False),
        ("after_read", "after_native_read", {"getReal"}, True),
    ],
    ids=["before-real", "after-single-read"],
)
def test_cpt1_evalpoint_solution_count_drift_is_fenced_at_each_read_boundary(
    drift: str,
    expected_stage: str,
    expected_getters: set[str],
    native_read_completed: bool,
) -> None:
    tree = _cutpoint_tree()

    def mutate_count(_feature: _EvalPointFeature) -> None:
        _drift_cpt1_solution_count(tree)

    created = _install_evalpoint(
        tree,
        real=[[1.0]],
        units=("V",),
        on_run=mutate_count if drift == "before_getreal" else None,
        after_real=mutate_count if drift == "after_read" else None,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["u"], ["V"]),
        )

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.stage == "post_dispatch"
    assert raised.value.details["stage"] == expected_stage
    assert raised.value.details["native_read_completed"] is native_read_completed
    assert raised.value.details["publish_allowed"] is False
    assert created[0].methods() & {"getReal", "getImag"} == expected_getters
    assert "getData" not in created[0].methods()
    assert tree.numerical.items == {}


def test_cpt1_evalpoint_solution_identity_drift_withholds_single_read_result() -> None:
    tree = _cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def mutate_solution_identity(_feature: _EvalPointFeature) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    created = _install_evalpoint(
        tree,
        real=[[1.0]],
        units=("V",),
        after_real=mutate_solution_identity,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["u"], ["V"]),
        )

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details["stage"] == "after_native_read"
    assert raised.value.details.get("publish_allowed") is False
    assert created[0].methods() & {"getReal", "getImag"} == {"getReal"}
    assert "getData" not in created[0].methods()
    assert tree.numerical.items == {}


def test_result_identity_error_projection_preserves_tuple_and_string_keys() -> None:
    identity = {(1, 2): "pair", "(1, 2)": "text", (1,): "single"}

    projected = results._result_identity_json_projection(identity)

    entries = projected["$g3_mapping_entries_v1"]
    assert len(entries) == 3
    assert entries[0] == {
        "key": {"type": "tuple", "items": [{"type": "int", "value": 1}, {"type": "int", "value": 2}]},
        "value": "pair",
    }
    assert entries[1] == {"key": {"type": "str", "value": "(1, 2)"}, "value": "text"}
    assert entries[2]["key"] == {"type": "tuple", "items": [{"type": "int", "value": 1}]}
    json.dumps(projected, allow_nan=False)
    assert identity == {(1, 2): "pair", "(1, 2)": "text", (1,): "single"}


@pytest.mark.parametrize(
    ("drift", "expected_stage", "expected_real_reads"),
    [
        ("run", "after_run", 0),
        ("real", "after_native_read", 1),
    ],
    ids=["run-rebind", "getreal-rebind"],
)
def test_complete_mapping_evalpoint_dataset_solution_drift_withholds_result(
    drift: str, expected_stage: str, expected_real_reads: int,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind_upstream(_feature: _EvalPointFeature) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    created = _install_evalpoint(
        tree,
        real=[[123.0]],
        units=("K",),
        on_run=rebind_upstream if drift == "run" else None,
        after_real=rebind_upstream if drift == "real" else None,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "NATIVE_RESULT_BINDING_DRIFT"
    assert raised.value.details["stage"] == expected_stage
    assert raised.value.details["publish_allowed"] is False
    before_binding = raised.value.details["before"]["dataset_binding"]
    after_binding = raised.value.details["after"]["dataset_binding"]
    assert before_binding["dataset_chain"] == after_binding["dataset_chain"] == ["dset1", "cpt1"]
    assert before_binding["solution"] == "sol1"
    assert after_binding["solution"] == "sol2"
    json.dumps(raised.value.as_dict(), allow_nan=False)
    for side in ("before", "after"):
        pairs = raised.value.details[side]["selected_solution"]["solnum_by_pair"]
        entries = pairs["$g3_mapping_entries_v1"]
        assert entries
        assert all(
            entry["key"]["type"] == "tuple"
            and isinstance(entry["key"]["items"], list)
            and "value" in entry
            for entry in entries
        )
    assert len(created) == 1
    assert len(created[0].real_calls) == expected_real_reads
    assert "getData" not in created[0].methods()
    assert tree.numerical.items == {}
    if drift == "run":
        assert "getReal" not in created[0].methods()


def test_complete_mapping_evalpoint_stable_binding_keeps_single_real_read() -> None:
    tree = _complete_cutpoint_tree()
    created = _install_evalpoint(tree, real=[[123.0]], units=("K",))
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}

    result = results.result_evaluate(tree.worker, "Model", body)

    assert result["status"]["ok"] is True, result["status"]
    assert result["solution"] == "sol1"
    assert result["dataset_binding"]["solution"] == "sol1"
    assert result["solution_axes"]["pair_mapping_complete"] is True
    assert result["values"] is not None
    assert result["field_array"] is not None
    assert len(created) == 1
    assert len(created[0].real_calls) == 1
    assert "getData" not in created[0].methods()


def test_complete_mapping_evalpoint_preserves_unknown_binding_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    unknown_after_run = {"value": False}
    original_resolver = results._resolve_dataset_binding

    def resolve_with_unknown(*args: Any, **kwargs: Any) -> Mapping[str, Any] | None:
        binding = original_resolver(*args, **kwargs)
        if not unknown_after_run["value"] or not isinstance(binding, Mapping):
            return binding
        unresolved = dict(binding)
        errors = list(unresolved.get("read_errors") or [])
        errors.append({
            "code": "EXECUTION_STATE_UNKNOWN",
            "execution_state_unknown": True,
        })
        unresolved["read_errors"] = errors
        return unresolved

    def become_unknown(_feature: _EvalPointFeature) -> None:
        unknown_after_run["value"] = True

    monkeypatch.setattr(results, "_resolve_dataset_binding", resolve_with_unknown)
    created = _install_evalpoint(
        tree,
        real=[[123.0]],
        units=("K",),
        on_run=become_unknown,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["execution_state_unknown"] is True
    assert len(created) == 1
    assert created[0].real_calls == []
    assert "getReal" not in created[0].methods()
    assert "getData" not in created[0].methods()


@pytest.mark.parametrize("resolver_name", ["_resolve_dataset_binding", "_result_solution_binding"])
@pytest.mark.parametrize("stage", ["run", "real"])
@pytest.mark.parametrize("signal", [
    {"code": "UNKNOWN"},
    {"status": {"ok": True, "status": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": False}},
], ids=["unknown-code", "nested-unknown-token"])
def test_complete_mapping_recheck_preserves_unknown_tokens(
    monkeypatch: pytest.MonkeyPatch, resolver_name: str, stage: str, signal: Mapping[str, Any],
) -> None:
    tree = _complete_cutpoint_tree()
    triggered = {"value": False}
    original = getattr(results, resolver_name)

    def resolve(*args: Any, **kwargs: Any) -> Any:
        binding = original(*args, **kwargs)
        if triggered["value"] and isinstance(binding, Mapping):
            binding = dict(binding)
            binding["read_errors"] = [*(binding.get("read_errors") or []), dict(signal)]
        return binding

    def become_unknown(_feature: _EvalPointFeature) -> None:
        triggered["value"] = True

    monkeypatch.setattr(results, resolver_name, resolve)
    created = _install_evalpoint(
        tree, real=[[123.0]], units=("K",),
        on_run=become_unknown if stage == "run" else None,
        after_real=become_unknown if stage == "real" else None,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["execution_state_unknown"] is True
    json.dumps(raised.value.as_dict(), allow_nan=False)
    assert len(created[0].real_calls) == (0 if stage == "run" else 1)


@pytest.mark.parametrize(
    ("drift", "expected_stage"),
    [("run", "after_run"), ("real", "after_native_read")],
    ids=["managed-run-rebind", "managed-getreal-rebind"],
)
def test_complete_mapping_evalpoint_drift_is_partial_failure_through_backend_and_ledger(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
    expected_stage: str,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind_upstream(_feature: _EvalPointFeature) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    def record_run(_feature: _EvalPointFeature) -> None:
        record_engine_method("run", receiver="temporary-evalpoint")
        if drift == "run":
            rebind_upstream(_feature)

    created = _install_evalpoint(
        tree,
        real=[[123.0]],
        units=("K",),
        on_run=record_run,
        after_real=rebind_upstream if drift == "real" else None,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    result = managed_fixtures._invoke(
        backend, "result.evaluate", body=body, request_id=f"fix14-{drift}",
    )

    assert result["success"] is False
    assert result["error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    data = result["data"]
    assert data["partial_change"] is True
    assert data["execution_state_unknown"] is False
    assert data["domain_outcome"]["state"] == STATE_PARTIAL
    assert data["domain_outcome"]["execution_state_unknown"] is False
    assert data["error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    details = data["error"]["details"]
    assert details["stage"] == expected_stage
    assert details["before"]["dataset_binding"]["solution"] == "sol1"
    assert details["after"]["dataset_binding"]["solution"] == "sol2"
    witness = data["witness"]
    assert witness["mutation_issued"] is True
    assert any(
        row.get("method") == "run" and row.get("is_mutation") is True
        for row in witness["dispatches"]
    )
    assert "values" not in data
    assert "field_array" not in data
    assert "values" not in details
    assert "field_array" not in details
    error_json = json.dumps(result, allow_nan=False)
    assert "123.0" not in error_json
    for side in ("before", "after"):
        pairs = details[side]["selected_solution"]["solnum_by_pair"]
        entries = pairs["$g3_mapping_entries_v1"]
        assert entries and all(entry["key"]["type"] == "tuple" for entry in entries)
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 1
    assert len(created[0].real_calls) == (0 if drift == "run" else 1)
    assert tree.numerical.items == {}
    assert sum(name == "remove" for name, _args in tree.numerical.calls) == 1


def test_managed_result_drift_cleanup_failure_remains_unknown(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind_and_record_run(feature: _EvalPointFeature) -> None:
        record_engine_method("run", receiver="temporary-evalpoint")
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    created = _install_evalpoint(
        tree, real=[[123.0]], units=("K",), on_run=rebind_and_record_run,
    )

    def fail_remove(_tag: str) -> None:
        raise RuntimeError("synthetic temporary feature remove failure")

    tree.numerical.remove = fail_remove
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(backend, "result.evaluate", body=body, request_id="fix14-cleanup-fail")

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["cleanup"]["cleanup_failed"] is True
    assert raised.value.details["operation_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert any(
        row.get("method") == "run" and row.get("is_mutation") is True
        for row in raised.value.details["witness"]["dispatches"]
    )
    json.dumps(raised.value.as_dict(), allow_nan=False)
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)
    assert created and created[0].real_calls == []


@pytest.mark.parametrize("unresolved", ["active_request", "unknown_reply"])
def test_actual_binding_drift_with_unresolved_worker_witness_stays_unknown(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    unresolved: str,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind_with_unresolved_witness(_feature: _EvalPointFeature) -> None:
        record_engine_method("run", receiver="temporary-evalpoint")
        witness = current_witness()
        assert witness is not None
        if unresolved == "active_request":
            witness.active_worker_requests.add("worker-request-in-flight")
        else:
            witness.unknown_worker_replies += 1
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    created = _install_evalpoint(
        tree, real=[[123.0]], units=("K",), on_run=rebind_with_unresolved_witness,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(
            backend, "result.evaluate", body=body, request_id=f"fix14-unresolved-{unresolved}",
        )

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["cause_code"] == "NATIVE_RESULT_BINDING_DRIFT"
    witness = raised.value.details["witness"]
    if unresolved == "active_request":
        assert witness["active_worker_requests"] == ["worker-request-in-flight"]
    else:
        assert witness["unknown_worker_replies"] == 1
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)
    assert created and tree.numerical.items == {}


def test_result_evaluate_before_publish_drift_after_verified_cleanup_is_partial(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver
    created = _install_evalpoint(
        tree, real=[[123.0]], units=("K",),
        on_run=lambda _feature: record_engine_method("run", receiver="temporary-evalpoint"),
    )
    original_remove = tree.numerical.remove

    def remove_then_rebind(tag: str) -> None:
        original_remove(tag)
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    tree.numerical.remove = remove_then_rebind
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    result = managed_fixtures._invoke(
        backend, "result.evaluate", body=body, request_id="fix14-before-publish",
    )

    assert result["success"] is False
    assert result["error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert result["data"]["error"]["details"]["stage"] == "before_publish"
    assert result["data"]["partial_change"] is True
    assert result["data"]["execution_state_unknown"] is False
    assert any(row.get("method") == "run" and row.get("is_mutation") is True
               for row in result["data"]["witness"]["dispatches"])
    assert tree.numerical.items == {}
    assert created and len(created[0].real_calls) == 1
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)


def test_result_binding_drift_post_snapshot_failure_remains_unknown(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind_after_run(_feature: _EvalPointFeature) -> None:
        record_engine_method("run", receiver="temporary-evalpoint")
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    _install_evalpoint(tree, real=[[123.0]], units=("K",), on_run=rebind_after_run)
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)
    original_snapshot = backend.service.adapter.model_snapshot
    snapshots = {"count": 0}

    def fail_after_dispatch(model_tag: str) -> Mapping[str, Any]:
        snapshots["count"] += 1
        if snapshots["count"] == 2:
            raise RuntimeError("synthetic post-dispatch snapshot failure")
        return original_snapshot(model_tag)

    monkeypatch.setattr(backend.service.adapter, "model_snapshot", fail_after_dispatch)

    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(
            backend, "result.evaluate", body=body, request_id="fix14-post-snapshot-fail",
        )

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert snapshots["count"] == 2
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)


def test_managed_result_true_binding_unknown_is_not_relabelled_as_drift(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    unknown_after_run = {"value": False}
    original_resolver = results._resolve_dataset_binding

    def resolve_with_unknown(*args: Any, **kwargs: Any) -> Mapping[str, Any] | None:
        binding = original_resolver(*args, **kwargs)
        if not unknown_after_run["value"] or not isinstance(binding, Mapping):
            return binding
        unresolved = dict(binding)
        unresolved["read_errors"] = list(unresolved.get("read_errors") or []) + [
            {"code": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True}
        ]
        return unresolved

    def become_unknown(_feature: _EvalPointFeature) -> None:
        record_engine_method("run", receiver="temporary-evalpoint")
        unknown_after_run["value"] = True

    monkeypatch.setattr(results, "_resolve_dataset_binding", resolve_with_unknown)
    created = _install_evalpoint(
        tree, real=[[123.0]], units=("K",), on_run=become_unknown,
    )
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(backend, "result.evaluate", body=body, request_id="fix14-true-unknown")

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details.get("cause_code") != "NATIVE_RESULT_BINDING_DRIFT"
    assert "getReal" not in created[0].methods()
    json.dumps(raised.value.as_dict(), allow_nan=False)
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)
    assert not any(name == "remove" for name, _args in tree.numerical.calls)
    assert len(tree.numerical.items) == 1


@pytest.mark.parametrize("active_request", [False, True], ids=["forged-code", "active-worker-request"])
def test_managed_backend_does_not_accept_a_matching_drift_code_as_proof(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    active_request: bool,
) -> None:
    tree = _complete_cutpoint_tree()
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    def forged_drift(_worker: Any, _model_tag: str, _arguments: Mapping[str, Any]) -> Any:
        record_engine_method("run", receiver="unowned-feature")
        witness = current_witness()
        if active_request:
            assert witness is not None
            witness.active_worker_requests.add("worker-request-in-flight")
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT",
            "request-supplied behavior can imitate the public error code",
            stage="post_dispatch",
            details={"stage": "after_run", "publish_allowed": False},
        )

    monkeypatch.setitem(_g3_ops.DISPATCH, "result.evaluate", forged_drift)
    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(
            backend, "result.evaluate", body={"spec": {"expressions": ["T"]}},
            request_id=f"fix14-forged-{active_request}",
        )

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["cause_code"] == "NATIVE_RESULT_BINDING_DRIFT"
    if active_request:
        assert raised.value.details["witness"]["active_worker_requests"] == ["worker-request-in-flight"]
    json.dumps(raised.value.as_dict(), allow_nan=False)
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)


def test_managed_backend_rejects_drift_proof_from_another_callback(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver

    def rebind(_feature: _EvalPointFeature) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    _install_evalpoint(tree, real=[[123.0]], units=("K",), on_run=rebind)
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    with pytest.raises(ExecutionContractError) as observed:
        results.result_evaluate(tree.worker, "Model", body)
    assert observed.value.code == "NATIVE_RESULT_BINDING_DRIFT"

    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    def replay(_worker: Any, _model_tag: str, _arguments: Mapping[str, Any]) -> Any:
        record_engine_method("run", receiver="unrelated-feature")
        raise observed.value

    monkeypatch.setitem(_g3_ops.DISPATCH, "result.evaluate", replay)
    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(backend, "result.evaluate", body=body, request_id="fix14-replayed-proof")

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["cause_code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)


def test_managed_result_stable_complete_mapping_remains_successful(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    created = _install_evalpoint(tree, real=[[123.0]], units=("K",))
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"] = {"dataset": "cpt1"}
    managed_fixtures, backend = _managed_result_backend(tmp_path, monkeypatch, tree)

    result = managed_fixtures._invoke(
        backend, "result.evaluate", body=body, request_id="fix14-stable-binding",
    )

    assert result["success"] is True
    assert result["data"]["solution"] == "sol1"
    assert result["data"]["values"] is not None
    assert len(created[0].real_calls) == 1


def test_result_at_points_binding_drift_gets_proof_only_after_interp_cleanup(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver
    created: list[Any] = []

    def factory(tag: str, type_id: str) -> Any:
        feature = fixtures.FInterp(
            tag, type_id, complex_=False,
            props={"data": None, "expr": [], "unit": ["K"], "coord": None},
        )

        def run() -> None:
            feature._guard("run", ())
            record_engine_method("run", receiver="temporary-interp")
            tree.datasets.items["dset1"].props["solution"] = "sol2"

        def set_interpolation_coordinates(values: Any) -> None:
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values

        feature.run = run
        feature.setInterpolationCoordinates = set_interpolation_coordinates
        created.append(feature)
        return feature

    tree.numerical.factory = factory
    managed_fixtures, backend = _managed_result_backend(
        tmp_path, monkeypatch, tree, operation="result.at_points",
    )
    body = {
        "points": [[0.25, 1.5]],
        "coordinate_unit": "m",
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "cpt1", "solution": "sol1"},
            "complex_mode": "real",
        },
    }

    result = managed_fixtures._invoke(
        backend, "result.at_points", body=body, request_id="fix14-at-points-run-drift",
    )

    assert result["success"] is False
    assert result["error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert result["data"]["partial_change"] is True
    assert result["data"]["execution_state_unknown"] is False
    assert result["data"]["error"]["details"]["stage"] == "after_run"
    assert any(row.get("method") == "run" and row.get("is_mutation") is True
               for row in result["data"]["witness"]["dispatches"])
    assert created and tree.numerical.items == {}
    assert sum(name == "remove" for name, _args in tree.numerical.calls) == 1
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)


def test_result_at_points_cleanup_failure_keeps_binding_drift_unknown(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _complete_cutpoint_tree()
    other_solver = fixtures._stationary_count_tree(1).solver
    other_solver.tag_ = "sol2"
    tree.model.collections["sol"].items["sol2"] = other_solver
    created: list[Any] = []

    def factory(tag: str, type_id: str) -> Any:
        feature = fixtures.FInterp(tag, type_id, props={"data": None, "expr": [], "unit": ["K"]})

        def run() -> None:
            feature._guard("run", ())
            record_engine_method("run", receiver="temporary-interp")
            tree.datasets.items["dset1"].props["solution"] = "sol2"

        def set_interpolation_coordinates(values: Any) -> None:
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values

        feature.run = run
        feature.setInterpolationCoordinates = set_interpolation_coordinates
        created.append(feature)
        return feature

    tree.numerical.factory = factory

    def fail_remove(_tag: str) -> None:
        raise RuntimeError("synthetic Interp removal failure")

    tree.numerical.remove = fail_remove
    managed_fixtures, backend = _managed_result_backend(
        tmp_path, monkeypatch, tree, operation="result.at_points",
    )
    body = {
        "points": [[0.25, 1.5]], "coordinate_unit": "m",
        "spec": {"expressions": ["T"], "solution": {"dataset": "cpt1", "solution": "sol1"}},
    }

    with pytest.raises(ExecutionContractError) as raised:
        managed_fixtures._invoke(
            backend, "result.at_points", body=body, request_id="fix14-at-points-cleanup-fail",
        )

    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["operation_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert raised.value.details["cleanup"]["cleanup_failed"] is True
    assert managed_fixtures._dirty_and_revision(backend) == (True, 1)
    assert created and len(tree.numerical.items) == 1


def test_cpt1_evalpoint_unit_drift_is_fenced_around_single_real_read() -> None:
    tree = _cutpoint_tree()

    def mutate_unit(feature: _EvalPointFeature) -> None:
        feature.props["unit"] = ["A"]

    created = _install_evalpoint(
        tree,
        real=[[1.0]],
        units=("V",),
        after_real=mutate_unit,
    )

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(
            tree.worker,
            "Model",
            _evalpoint_body(["u"], ["V"]),
        )

    assert raised.value.code == "NATIVE_RESULT_BINDING_DRIFT"
    assert raised.value.details["stage"] == "after_payload_read"
    assert raised.value.details["publish_allowed"] is False
    assert created[0].methods() & {"getReal", "getImag"} == {"getReal"}
    assert "getData" not in created[0].methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize(
    ("aggregate", "entity_dim", "feature_type"),
    [
        ("global", None, "EvalGlobal"),
        ("none", 0, "EvalPoint"),
        ("integral", 2, "IntSurface"),
        ("average", 2, "AvSurface"),
        ("minimum", 2, "MinSurface"),
        ("maximum", 2, "MaxSurface"),
    ],
)
def test_standard_result_evaluate_feature_variants_remain_mapped(
    aggregate: str, entity_dim: int | None, feature_type: str,
) -> None:
    measure = MeasureSpec(
        aggregate=aggregate,
        entity_dim=entity_dim,
        space_dim=2,
        is_axisymmetric=False,
    )
    assert measure.feature_type == feature_type


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("unknown_real", [False, True], ids=["success", "unknown-real"])
def test_evalglobal_numerical_crud_uses_typed_getters_and_fails_closed(
    action: str, unknown_real: bool,
) -> None:
    tree = fixtures.build_tree()
    _prepare_direct_crud_solution_mapping(tree, solution_count=1)
    created_nodes: list[_EvalGlobalCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _EvalGlobalCrudFeature:
        node = _EvalGlobalCrudFeature(tag, unknown_real=unknown_real)
        created_nodes.append(node)
        return node

    tree.numerical.factory = factory
    created = results.result_numerical_manage(tree.worker, "Model", {
        "action": "create",
        "definition": {
            "tag": "evalglobal14",
            "type_id": "EvalGlobal",
            "data": "dset1",
            "expr": ["x"],
        },
    })
    assert created["created"] is True
    assert created["type_id"] == "EvalGlobal"

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action,
        "path": created["path"],
    })

    feature = created_nodes[0]
    assert "run" in feature.methods()
    assert "getData" not in feature.methods()
    if unknown_real:
        assert result["status"]["ok"] is False
        assert result["status"]["execution_state_unknown"] is True
        assert "getReal" in feature.methods()
        assert "getImag" not in feature.methods()
    else:
        assert result["status"] == {"ok": True, "execution_state_unknown": False}
        assert result["data"] == [[42.0]]
        assert "getReal" in feature.methods()


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("feature_type", ["EvalGlobal", "Eval"])
@pytest.mark.parametrize(
    ("value", "finite"),
    [
        pytest.param(float("nan"), False, id="nan"),
        pytest.param(float("inf"), False, id="positive-infinity"),
        pytest.param(float("-inf"), False, id="negative-infinity"),
        pytest.param(1.25, True, id="finite-array"),
    ],
)
def test_numerical_crud_validates_json_finiteness_and_preserves_finite_shapes(
    action: str, feature_type: str, value: float, finite: bool,
) -> None:
    tree = fixtures.build_tree()
    _prepare_direct_crud_solution_mapping(tree, solution_count=2)
    raw_matrix = [[value, 2.0], [3.0, 4.0]]
    payload = raw_matrix if feature_type == "EvalGlobal" else [raw_matrix]
    created_nodes: list[Any] = []

    def factory(tag: str, *_args: Any) -> Any:
        node = (
            _EvalGlobalCrudFeature(tag, real_payload=payload)
            if feature_type == "EvalGlobal"
            else _EvalCrudApiOnlyFeature(tag, payload)
        )
        created_nodes.append(node)
        return node

    tree.numerical.factory = factory
    created = results.result_numerical_manage(tree.worker, "Model", {
        "action": "create",
        "definition": {
            "tag": "badnumeric14", "type_id": feature_type,
            "data": "dset1",
            "expr": ["u", "v"] if feature_type == "EvalGlobal" else ["u"],
        },
    })
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action,
        "path": created["path"],
    })

    assert created["created"] is True
    json.dumps(result, allow_nan=False)
    getter = "getReal" if feature_type == "EvalGlobal" else "getData"
    assert getter in created_nodes[0].methods()
    if feature_type == "EvalGlobal":
        assert "getData" not in created_nodes[0].methods()
    else:
        assert "getReal" not in created_nodes[0].methods()
    if finite:
        assert result["status"] == {"ok": True, "execution_state_unknown": False}
        assert result["data"] == payload
    else:
        assert result["status"] == {
            "ok": False,
            "execution_state_unknown": False,
            "engine_error": {
                "code": "INVALID_JSON_RESULT",
                "message": "numerical feature result is not finite JSON",
            },
        }
        assert "data" not in result


def _create_evalpoint_crud_feature(
    tree: Any,
    *,
    real: Any,
    imag: Any = None,
    expressions: Sequence[str] = ("T",),
    units: Sequence[str] = ("K",),
    unknown_real: bool = False,
    on_run: Callable[[_EvalPointFeature], None] | None = None,
    after_real: Callable[[_EvalPointFeature], None] | None = None,
) -> tuple[_EvalPointFeature, dict[str, Any]]:
    created_nodes: list[_EvalPointFeature] = []

    def factory(tag: str, *_args: Any) -> _EvalPointFeature:
        feature = _EvalPointFeature(
            tag, real=real, imag=imag, units=units,
            unknown_real=unknown_real,
            on_run=on_run, after_real=after_real,
        )
        created_nodes.append(feature)
        return feature

    tree.numerical.factory = factory
    created = results.result_numerical_manage(tree.worker, "Model", {
        "action": "create",
        "definition": {
            "tag": "evalpoint14",
            "type_id": "EvalPoint",
            "data": "cpt1",
            "expr": list(expressions),
            "unit": list(units),
        },
    })
    assert created["created"] is True
    assert len(created_nodes) == 1
    return created_nodes[0], created["path"]


@pytest.mark.parametrize("action", ["run", "evaluate"])
def test_evalpoint_numerical_crud_preserves_one_real_matrix_without_getdata(action: str) -> None:
    tree = _cutpoint_tree(count=2)
    matrix = [[11.0, 12.0], [21.0, 22.0]]
    feature, path = _create_evalpoint_crud_feature(tree, real=matrix)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action,
        "path": path,
    })

    assert result["status"] == {"ok": True, "execution_state_unknown": False}
    assert result["data"] == matrix
    assert feature.methods() & {"run", "isComplex", "getReal"} == {"run", "isComplex", "getReal"}
    assert "getData" not in feature.methods()
    assert "getImag" not in feature.methods()


def test_evalpoint_numerical_crud_preserves_unknown_real_getter_state() -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(
        tree, real=[[1.0]], unknown_real=True,
    )

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is True
    assert "data" not in result
    assert "getReal" in feature.methods()
    assert "getData" not in feature.methods()


def test_evalpoint_numerical_crud_preserves_unknown_dataset_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(tree, real=[[1.0]])
    monkeypatch.setattr(results, "_resolve_dataset_binding", lambda *_args, **_kwargs: {
        "dataset": "cpt1",
        "binding_complete": False,
        "read_errors": [{
            "code": "EXECUTION_STATE_UNKNOWN",
            "execution_state_unknown": True,
        }],
    })

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is True
    assert result["status"]["engine_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert "data" not in result
    assert "run" not in feature.methods()
    assert "getReal" not in feature.methods()
    assert "getData" not in feature.methods()


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(2.5, id="scalar"),
        pytest.param([1.0, 2.0], id="flat"),
        pytest.param([[1.0], [2.0, 3.0]], id="ragged"),
        pytest.param([], id="empty"),
    ],
)
def test_evalpoint_numerical_crud_rejects_nonmatrix_real_payloads(payload: Any) -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(tree, real=payload)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "FIELD_ARRAY_SHAPE_MISMATCH"
    assert "data" not in result
    assert "getReal" in feature.methods()
    assert "getData" not in feature.methods()


@pytest.mark.parametrize("value", [float("nan"), float("inf")], ids=["nan", "infinity"])
def test_evalpoint_numerical_crud_rejects_nonfinite_matrix_values(value: float) -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(tree, real=[[value]])

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "INVALID_JSON_RESULT"
    assert "data" not in result
    assert "getData" not in feature.methods()


def test_evalpoint_numerical_crud_refuses_complex_output_without_point_identity() -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(
        tree, real=[[1.0]], imag=[[0.5]],
    )

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "POINT_IDENTITY_UNVERIFIED"
    assert "run" in feature.methods()
    assert "isComplex" in feature.methods()
    assert "getReal" not in feature.methods()
    assert "getImag" not in feature.methods()
    assert "getData" not in feature.methods()


def test_evalpoint_numerical_crud_refuses_multiple_expressions_without_point_identity() -> None:
    tree = _cutpoint_tree()
    feature, path = _create_evalpoint_crud_feature(
        tree, real=[[1.0], [2.0]], expressions=("u", "v"), units=("V", "A"),
    )

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "POINT_IDENTITY_UNVERIFIED"
    assert "run" not in feature.methods()
    assert "getReal" not in feature.methods()
    assert "getData" not in feature.methods()


@pytest.mark.parametrize(
    ("field", "stage"),
    [
        pytest.param("data", "before_read", id="dataset-before-read"),
        pytest.param("expr", "after_read", id="expression-after-read"),
        pytest.param("unit", "after_read", id="unit-after-read"),
        pytest.param("type", "after_read", id="feature-type-after-read"),
    ],
)
def test_evalpoint_numerical_crud_withholds_values_when_binding_drifts(
    field: str, stage: str,
) -> None:
    tree = _cutpoint_tree()

    def mutate(feature: _EvalPointFeature) -> None:
        if field == "data":
            feature.props["data"] = "dset1"
        elif field == "expr":
            feature.props["expr"] = ["other"]
        elif field == "unit":
            feature.props["unit"] = ["V"]
        else:
            feature.type_id = "EvalGlobal"

    feature, path = _create_evalpoint_crud_feature(
        tree,
        real=[[1.0]],
        on_run=mutate if stage == "before_read" else None,
        after_real=mutate if stage == "after_read" else None,
    )

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "data" not in result
    assert ("getReal" in feature.methods()) is (stage == "after_read")
    assert "getData" not in feature.methods()


def test_cutpoint1d_without_entity_dim_selects_evalpoint() -> None:
    tree = _cutpoint_tree()
    tree.datasets.items["cpt1"].type_id = "CutPoint1D"
    created = _install_evalpoint(
        tree, real=[[1.0]], units=("V",),
    )
    body = _evalpoint_body(["u"], ["V"])
    body["spec"].pop("entity_dim")

    result = results.result_evaluate(tree.worker, "Model", body)

    feature = created[0]
    assert result["status"]["ok"] is True, result["status"]
    assert result["values"] == [[[1.0]]]
    assert feature.type_id == "EvalPoint"
    assert "getData" not in feature.methods()
    assert "getReal" in feature.methods()


def test_cutpoint1d_without_entity_dim_cannot_bypass_identity_guard() -> None:
    tree = _cutpoint_tree()
    tree.datasets.items["cpt1"].type_id = "CutPoint1D"
    created = _install_evalpoint(
        tree, real=[[1.0], [2.0]], units=("V", "V"),
    )
    body = _evalpoint_body(["u", "v"], ["V", "V"])
    body["spec"].pop("entity_dim")

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["publish_allowed"] is False
    assert created == []
    assert tree.numerical.items == {}


def test_legacy_eval_getdata_route_remains_available_without_getreal() -> None:
    tree = fixtures._stationary_count_tree(count=1)
    created: list[_LegacyEvalFeature] = []

    def factory(tag: str, *_args: Any) -> _LegacyEvalFeature:
        feature = _LegacyEvalFeature(tag)
        created.append(feature)
        return feature

    tree.numerical.factory = factory
    body = {
        "spec": {
            "expressions": ["u"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "none",
            "entity_dim": 2,
            "complex_mode": "real",
        }
    }

    result = results.result_evaluate(tree.worker, "Model", body)

    assert result["status"]["ok"] is True, result["status"]
    assert result["values"] == [[[12.0]]]
    assert len(created) == 1
    assert "getData" in created[0].methods()
    assert "getReal" not in created[0].methods()
    assert not hasattr(created[0], "getReal")
    assert "selection" in created[0].methods()
    assert {"geom", "dim", "all", "entities"} <= created[0].selection_node.methods()
    assert created[0].selection_node.dim() == 2
    assert created[0].selection_node.entities() == [1]


class _ManagedStandardCrudFeature(_EvalGlobalCrudFeature):
    """Standard numerical feature with explicit real/imaginary payloads."""

    def __init__(
        self,
        tag: str,
        feature_type: str,
        *,
        real_payload: Any = [[42.0]],
        imag_payload: Any = None,
        complex_mode: bool = False,
    ) -> None:
        super().__init__(tag, real_payload=real_payload)
        self.type_id = feature_type
        self.imag_payload = imag_payload
        self.complex_mode = complex_mode

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return self.complex_mode

    def getImag(self, *args: Any) -> Any:
        self._guard("getImag", args)
        return self.imag_payload


class _ManagedApiOnlyCrudFeature(_EvalCrudApiOnlyFeature):
    """API-only numerical feature with COMSOL-style separate complex data."""

    def __init__(self, tag: str, real_payload: Any, imag_payload: Any) -> None:
        super().__init__(tag, real_payload)
        self.imag_payload = imag_payload

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return True

    def getImagData(self) -> Any:
        self._guard("getImagData", ())
        return self.imag_payload


def _prepare_direct_crud_solution_mapping(tree: Any, *, solution_count: int) -> None:
    """Give dataset-bound CRUD fakes a complete, shape-consistent solution map."""
    if type(solution_count) is not int or solution_count < 1:
        raise AssertionError("direct CRUD fixtures need a positive solution count")

    solver = tree.solver
    info = solver.solution_info
    if info is None:
        info = fixtures.FSolutionInfo({}, props={})
        solver.solution_info = info
        tree.entities.append(info)
    info.units.clear()
    info.props.update({
        "getLevelNames": [],
        "getLevels": 0,
        "getOuterSolnum": [1],
    })
    solver.props.update({
        "getPNames": [],
        "getSize": [100, solution_count],
        "getSizeMulti": [1, solution_count],
        "getNU": solution_count,
    })
    solver.parameter_rows = {}

    def install(name: str, fn: Callable[..., Any]) -> None:
        def observed(*args: Any) -> Any:
            info._guard(name, args)
            return fn(*args)
        setattr(info, name, observed)

    def mapped_solnums(outer: int, strict: bool) -> list[int]:
        return list(range(1, solution_count + 1)) if outer == 1 and strict is True else []

    def empty_parameter_rows(pairs: Sequence[Sequence[int]]) -> list[list[Any]]:
        return [[] for _pair in pairs]

    install("getSolnum", mapped_solnums)
    install("getPNames", empty_parameter_rows)
    install("getPvals", empty_parameter_rows)
    install("getUnits", empty_parameter_rows)
    install("getSolverSequence", lambda outer: solver.tag_ if outer == 1 else "")
    install(
        "getISol",
        lambda outer, inner: [0, inner - 1]
        if outer == 1 and type(inner) is int and 1 <= inner <= solution_count
        else [-1, -1],
    )


def _create_direct_numerical_feature(
    tree: Any,
    feature_type: str,
    factory: Callable[..., Any],
    *,
    solution_count: int | None = None,
) -> dict[str, Any]:
    if solution_count is not None:
        _prepare_direct_crud_solution_mapping(tree, solution_count=solution_count)
        tree.numerical.factory = factory
    elif tree.solver.solution_info is None:
        # The legacy generic CRUD tree has no mapping. Infer the solution axis
        # from the feature's primary fake payload after its factory runs.
        def feature_with_inferred_mapping(tag: str, *args: Any) -> Any:
            feature = factory(tag, *args)
            if tree.solver.solution_info is None:
                try:
                    namespace = object.__getattribute__(feature, "__dict__")
                except (AttributeError, TypeError):
                    namespace = {}
                numeric_payload = namespace.get("real_payload")
                if numeric_payload is None:
                    numeric_payload = namespace.get("payload")
                inferred_count: int | None = None
                if (isinstance(numeric_payload, Sequence)
                        and not isinstance(numeric_payload, (str, bytes, Mapping))
                        and numeric_payload):
                    first_axis = numeric_payload[0]
                    if (isinstance(first_axis, Sequence)
                            and not isinstance(first_axis, (str, bytes, Mapping))
                            and first_axis):
                        inferred_count = len(first_axis)
                _prepare_direct_crud_solution_mapping(
                    tree, solution_count=inferred_count if inferred_count is not None else 1,
                )
            return feature

        tree.numerical.factory = feature_with_inferred_mapping
    else:
        # Existing mappings, including intentionally incomplete ones, are
        # fixture evidence and must not be replaced by payload inference.
        tree.numerical.factory = factory
    created = results.result_numerical_manage(tree.worker, "Model", {
        "action": "create",
        "definition": {
            "tag": "fix14_direct",
            "type_id": feature_type,
            "data": "dset1",
            "expr": ["u"],
        },
    })
    assert created["created"] is True
    return created


def _contains_nested_payload(value: Any, expected: Any) -> bool:
    if value == expected:
        return True
    if isinstance(value, Mapping):
        return any(_contains_nested_payload(item, expected) for item in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_contains_nested_payload(item, expected) for item in value)
    return False


_DIRECT_STANDARD_TYPES = (
    "EvalGlobal", "IntVolume", "IntSurface", "IntLine", "IntPoint",
    "AvVolume", "AvSurface", "AvLine", "AvPoint",
    "MinVolume", "MinSurface", "MinLine", "MinPoint",
    "MaxVolume", "MaxSurface", "MaxLine", "MaxPoint",
)
_DIRECT_API_ONLY_TYPES = ("Eval", "Global", "Interp")


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("feature_type", _DIRECT_STANDARD_TYPES + _DIRECT_API_ONLY_TYPES)
def test_numerical_crud_complex_results_preserve_both_components(
    action: str, feature_type: str,
) -> None:
    tree = fixtures.build_tree()
    standard = feature_type in _DIRECT_STANDARD_TYPES
    real = [[1.25, 2.5]] if standard else [[[1.25, 2.5]]]
    imag = [[-0.5, -0.75]] if standard else [[[-0.5, -0.75]]]
    created_nodes: list[Any] = []

    def factory(tag: str, *_args: Any) -> Any:
        node = (
            _ManagedStandardCrudFeature(
                tag, feature_type, real_payload=real,
                imag_payload=imag, complex_mode=True,
            )
            if standard
            else _ManagedApiOnlyCrudFeature(tag, real, imag)
        )
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=2 if standard else 1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action, "path": created["path"],
    })

    feature = created_nodes[0]
    calls = [name for name, _args in feature.calls]
    assert "isComplex" in calls
    real_getter = "getReal" if standard else "getData"
    imag_getter = "getImag" if standard else "getImagData"
    assert real_getter in calls
    assert imag_getter in calls
    assert calls.index(real_getter) < calls.index(imag_getter)
    if standard:
        assert "getData" not in calls

    assert result["action"] == action
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["ok"] is True
    assert _contains_nested_payload(result["data"], real)
    assert (
        _contains_nested_payload(result["data"], imag)
        or result.get("imaginary") == imag
    )


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("feature_type", ["EvalGlobal", "Eval"])
@pytest.mark.parametrize(
    "imag_case",
    ["nonfinite", "none", "scalar", "flat", "ragged", "mapping", "shape-mismatch"],
)
def test_numerical_crud_complex_imaginary_component_is_validated(
    action: str, feature_type: str, imag_case: str,
) -> None:
    tree = fixtures.build_tree()
    api_only = feature_type == "Eval"
    real = [[1.0, 2.0]] if not api_only else [[[1.0, 2.0]]]
    if imag_case == "nonfinite":
        imag = [[float("nan"), float("nan")]] if not api_only else [[[float("nan"), float("nan")]]]
    elif imag_case == "none":
        imag = None
    elif imag_case == "scalar":
        imag = 3.5
    elif imag_case == "flat":
        imag = [1.0, 2.0]
    elif imag_case == "ragged":
        imag = [[1.0], [2.0, 3.0]] if not api_only else [[[1.0], [2.0, 3.0]]]
    elif imag_case == "mapping":
        imag = {"unexpected": 1.0}
    else:
        imag = [[9.0]] if not api_only else [[[9.0]]]

    created_nodes: list[Any] = []

    def factory(tag: str, *_args: Any) -> Any:
        node = (
            _ManagedApiOnlyCrudFeature(tag, real, imag)
            if api_only
            else _ManagedStandardCrudFeature(
                tag, feature_type, real_payload=real,
                imag_payload=imag, complex_mode=True,
            )
        )
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1 if api_only else 2,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action, "path": created["path"],
    })

    feature = created_nodes[0]
    assert "isComplex" in feature.methods()
    assert ("getReal" if not api_only else "getData") in feature.methods()
    assert ("getImag" if not api_only else "getImagData") in feature.methods()
    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert "engine_error" in result["status"]
    assert "data" not in result


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("feature_type", _DIRECT_STANDARD_TYPES)
def test_standard_numerical_crud_uses_real_getter_without_getdata(
    action: str, feature_type: str,
) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_ManagedStandardCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _ManagedStandardCrudFeature:
        node = _ManagedStandardCrudFeature(tag, feature_type, real_payload=[[42.0]])
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action, "path": created["path"],
    })

    feature = created_nodes[0]
    assert result["status"] == {"ok": True, "execution_state_unknown": False}
    assert result["data"] == [[42.0]]
    assert "isComplex" in feature.methods()
    assert "getReal" in feature.methods()
    assert "getData" not in feature.methods()
    assert "getImag" not in feature.methods()


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="none"),
        pytest.param(3.5, id="scalar"),
        pytest.param([1.0, 2.0], id="flat"),
        pytest.param([[1.0], [2.0, 3.0]], id="ragged"),
        pytest.param({"unexpected": 1.0}, id="mapping"),
    ],
)
def test_evalglobal_numerical_crud_rejects_malformed_real_matrices(
    action: str, payload: Any,
) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_ManagedStandardCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _ManagedStandardCrudFeature:
        node = _ManagedStandardCrudFeature(
            tag, "EvalGlobal", real_payload=payload,
        )
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, "EvalGlobal", factory, solution_count=1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action, "path": created["path"],
    })

    feature = created_nodes[0]
    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "FIELD_ARRAY_SHAPE_MISMATCH"
    assert "data" not in result
    assert "isComplex" in feature.methods()
    assert "getReal" in feature.methods()
    assert "getData" not in feature.methods()


class _MethodRejectedEvalCrudFeature(_EvalCrudApiOnlyFeature):
    """API-only fake whose getData refusal permits deterministic real fallback."""

    def __init__(self, tag: str) -> None:
        super().__init__(tag, [[42.0]])

    def getData(self) -> Any:
        self._guard("getData", ())
        raise fixtures.FakeEngineError(
            "synthetic unsupported", code="METHOD_REJECTED",
        )

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        return [[42.0]]


class _UnknownEvalCrudFeature(_EvalCrudApiOnlyFeature):
    """API-only fake whose dispatched getData failure must not be retried."""

    def __init__(self, tag: str) -> None:
        super().__init__(tag, [[42.0]])

    def getData(self) -> Any:
        self._guard("getData", ())
        raise _UnknownNumericGetterError("Eval.getData outcome is unresolved")

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        return [[42.0]]


class _UnavailableComplexEvalCrudFeature(_EvalCrudApiOnlyFeature):
    """API-only fake that deterministically refuses the complex-status read."""

    def __init__(self, tag: str) -> None:
        super().__init__(tag, [[42.0]])
        self.unavailable.add("isComplex")

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        return [[42.0]]


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
def test_api_only_numerical_crud_retries_method_rejected_getdata_with_verified_real_route(
    feature_type: str,
) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_MethodRejectedEvalCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _MethodRejectedEvalCrudFeature:
        node = _MethodRejectedEvalCrudFeature(tag)
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": created["path"],
    })

    feature = created_nodes[0]
    calls = [name for name, _args in feature.calls]
    assert calls.index("isComplex") < calls.index("getData")
    assert calls.index("getData") < calls.index("getReal")
    assert result["status"] == {"ok": True, "execution_state_unknown": False}
    assert result["data"] == [[42.0]]
    assert "getImag" not in feature.methods()
    assert "getImagData" not in feature.methods()


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
def test_api_only_numerical_crud_does_not_retry_unknown_getdata_failure(feature_type: str) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_UnknownEvalCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _UnknownEvalCrudFeature:
        node = _UnknownEvalCrudFeature(tag)
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": created["path"],
    })

    feature = created_nodes[0]
    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is True
    assert result["status"]["engine_error"]["code"] == "ENGINE_CALL_FAILED"
    assert "data" not in result
    assert "isComplex" in feature.methods()
    assert "getData" in feature.methods()
    assert "getReal" not in feature.methods()
    assert "getImag" not in feature.methods()
    assert "getImagData" not in feature.methods()


def test_api_only_numerical_crud_does_not_assume_real_when_complex_status_is_unavailable() -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_UnavailableComplexEvalCrudFeature] = []

    def factory(tag: str, *_args: Any) -> _UnavailableComplexEvalCrudFeature:
        node = _UnavailableComplexEvalCrudFeature(tag)
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, "Eval", factory, solution_count=1,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": created["path"],
    })

    feature = created_nodes[0]
    assert result["status"]["ok"] is False
    assert "data" not in result
    assert "isComplex" in feature.methods()
    assert "getData" not in feature.methods()
    assert "getReal" not in feature.methods()
    assert "getImag" not in feature.methods()
    assert "getImagData" not in feature.methods()


@pytest.mark.parametrize("action", ["run", "evaluate"])
@pytest.mark.parametrize("kind", ["roi", "count"])
@pytest.mark.parametrize("stage", ["run", "data"])
def test_evalpoint_numerical_crud_fences_roi_and_solution_count_drift(
    action: str, kind: str, stage: str,
) -> None:
    tree = _cutpoint_tree(count=1)

    def drift(_feature: _EvalPointFeature) -> None:
        if kind == "roi":
            _feature.selection_node._geometry = "geom2"
        else:
            _drift_cpt1_solution_count(tree)

    feature, path = _create_evalpoint_crud_feature(
        tree,
        real=[[42.0]],
        on_run=drift if stage == "run" else None,
        after_real=drift if stage == "data" else None,
    )
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action, "path": path,
    })

    expected_code = "NATIVE_RESULT_BINDING_DRIFT" if kind == "roi" else "SOLUTION_COUNT_DRIFT"
    assert result["status"]["ok"] is False
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == expected_code
    assert "data" not in result
    assert "run" in feature.methods()
    assert "getData" not in feature.methods()
    assert ("getReal" in feature.methods()) is (stage == "data")
    assert "selection" in feature.methods()
    assert feature.selection_node.calls.count(("geom", ())) >= 2


def test_evalpoint_single_selected_entity_does_not_prove_sample_identity() -> None:
    tree = _cutpoint_tree(count=1)
    feature, path = _create_evalpoint_crud_feature(
        tree, real=[[1.0], [2.0]], imag=[[3.0], [4.0]],
    )

    def one_entity() -> list[int]:
        feature.selection_node._guard("entities", ())
        return [1]

    feature.selection_node.entities = one_entity
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    assert result["status"]["ok"] is False
    assert result["status"]["engine_error"]["code"] == "POINT_IDENTITY_UNVERIFIED"
    assert "data" not in result
    assert "getImag" not in feature.methods()


# R34 regression probes. These helpers are local to this test module so the
# existing fixtures imported by reviewer probes retain their original shape.
class _R34DispatchObservedMixin:
    def _guard(self, name: str, args: tuple[Any, ...]) -> None:
        trace = object.__getattribute__(self, "__dict__").setdefault("trace", [])
        trace.append(name)
        record_engine_method(name, *args, receiver=getattr(self, "type_id", None))
        super()._guard(name, args)


def _r34_determinate_failure(kind: str, code: str = "ENGINE_CALL_FAILED") -> BaseException:
    message = f"synthetic determinate {code} from {kind}"
    failure = {"code": code, "message": message, "execution_state_unknown": False}
    if kind == "worker":
        return JavaWorkerError(message, reply={
            "ok": False,
            "status": "FAILED",
            "execution_state_unknown": False,
            "failure": failure,
        })
    error = RuntimeError(message)
    error.code = code  # type: ignore[attr-defined]
    error.execution_state_unknown = False  # type: ignore[attr-defined]
    error.failure = failure  # type: ignore[attr-defined]
    return error


def _r34_manage_with_witness(tree: Any, path: Any) -> tuple[dict[str, Any], Any]:
    with witness_scope() as witness:
        response = results.result_numerical_manage(tree.worker, "Model", {
            "action": "evaluate", "path": path,
        })
    return response, witness


def _r34_assert_partial_after_run(response: Mapping[str, Any], witness: Any) -> None:
    outcome = classify("result.numerical.manage", response, witness=witness)
    assert outcome.state == STATE_PARTIAL
    assert outcome.execution_state_unknown is False
    assert outcome.dirty is True
    assert outcome.witness is not None
    assert outcome.witness["mutation_issued"] is True
    assert outcome.witness["mutation_method"] == "run"


class _R34ExplicitPointSelection(_EvalPointSelection):
    def __init__(self) -> None:
        super().__init__()
        self._selected_entities = [1, 2, 3]

    def set(self, entities: Sequence[int]) -> None:
        self._guard("set", (entities,))
        self._selected_entities = list(entities)

    def entities(self) -> list[int]:
        self._guard("entities", ())
        return list(self._selected_entities)


def _r34_install_evalpoint(
    tree: Any, *, real: Any, imag: Any, units: Sequence[str], explicit_points: bool,
) -> list[_EvalPointFeature]:
    created: list[_EvalPointFeature] = []

    def factory(tag: str, *_args: Any) -> _EvalPointFeature:
        feature = _EvalPointFeature(tag, real=real, imag=imag, units=units)
        if explicit_points:
            feature.selection_node = _R34ExplicitPointSelection()
        created.append(feature)
        return feature

    tree.numerical.factory = factory
    return created


@pytest.mark.parametrize("dataset_case", ["solution", "geometry_points"])
@pytest.mark.parametrize("read_case", ["complex_components", "multiple_expressions"])
def test_r34_evalpoint_reordered_solution_and_geometry_point_reads_are_refused(
    dataset_case: str, read_case: str,
) -> None:
    """Equal-sized rows labelled p1,p2,p3 and p3,p2,p1 cannot be combined."""
    tree = _cutpoint_tree()
    if read_case == "complex_components":
        created = _r34_install_evalpoint(
            tree,
            real=[[1.0], [2.0], [3.0]],
            imag=[[30.0], [20.0], [10.0]],
            units=("K",),
            explicit_points=dataset_case == "geometry_points",
        )
        body = _evalpoint_body(["T"], ["K"], complex_mode="preserve")
    else:
        created = _r34_install_evalpoint(
            tree,
            real={
                ("x",): [[1.0], [2.0], [3.0]],
                ("y",): [[30.0], [20.0], [10.0]],
            },
            imag=None,
            units=("K", "K"),
            explicit_points=dataset_case == "geometry_points",
        )
        body = _evalpoint_body(["x", "y"], ["K", "K"], complex_mode="preserve")
    body["spec"]["solution"]["dataset"] = "dset1"
    if dataset_case == "geometry_points":
        body["spec"]["selection"] = [1, 2, 3]

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert all(
        "getReal" not in feature.methods() and "getImag" not in feature.methods()
        for feature in created
    )


def test_r34_solution_evalpoint_single_real_expression_uses_one_read() -> None:
    tree = _cutpoint_tree()
    created = _install_evalpoint(tree, real=[[1.0], [2.0], [3.0]], units=("K",))
    body = _evalpoint_body(["T"], ["K"])
    body["spec"]["solution"]["dataset"] = "dset1"

    response = results.result_evaluate(tree.worker, "Model", body)

    assert response["status"]["ok"] is True
    assert response["values"] == [[[1.0, 2.0, 3.0]]]
    assert [name for name, _ in created[0].calls if name in {"getReal", "getImag"}] == ["getReal"]


class _R34MissingStandardRealGetter(_R34DispatchObservedMixin, _ManagedStandardCrudFeature):
    def __init__(self, tag: str) -> None:
        super().__init__(tag, "EvalGlobal")

    def __getattribute__(self, name: str) -> Any:
        if name == "getReal":
            namespace = object.__getattribute__(self, "__dict__")
            namespace.setdefault("trace", []).append("getReal_missing")
            namespace["missing_getter_attempted"] = True
            raise AttributeError("synthetic missing EvalGlobal.getReal")
        return super().__getattribute__(name)


class _R34RejectedStandardRealGetter(_R34DispatchObservedMixin, _ManagedStandardCrudFeature):
    def __init__(self, tag: str) -> None:
        super().__init__(tag, "EvalGlobal")

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        raise _r34_determinate_failure("worker", "METHOD_REJECTED")


class _R34UnknownStandardRealGetter(_R34DispatchObservedMixin, _ManagedStandardCrudFeature):
    def __init__(self, tag: str) -> None:
        super().__init__(tag, "EvalGlobal")

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        raise _UnknownNumericGetterError("standard getter outcome is unresolved")


def _r34_create_standard_feature(tree: Any, factory: Callable[..., Any]) -> dict[str, Any]:
    return _create_direct_numerical_feature(
        tree, "EvalGlobal", factory, solution_count=1,
    )


def test_r34_missing_standard_real_accessor_is_determinate_after_successful_run() -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34MissingStandardRealGetter] = []

    def factory(tag: str, *_args: Any) -> _R34MissingStandardRealGetter:
        node = _R34MissingStandardRealGetter(tag)
        created_nodes.append(node)
        return node

    created = _r34_create_standard_feature(tree, factory)
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is False
    assert response["status"]["engine_error"]["code"] == "API_UNSUPPORTED"
    assert "data" not in response
    assert feature.missing_getter_attempted is True
    assert feature.trace.index("run") < feature.trace.index("getReal_missing")
    assert "getData" not in feature.methods()
    _r34_assert_partial_after_run(response, witness)


def test_r34_determinate_worker_method_rejection_is_partial_not_unknown() -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34RejectedStandardRealGetter] = []

    def factory(tag: str, *_args: Any) -> _R34RejectedStandardRealGetter:
        node = _R34RejectedStandardRealGetter(tag)
        created_nodes.append(node)
        return node

    created = _r34_create_standard_feature(tree, factory)
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is False
    assert response["status"]["engine_error"]["code"] in {"ENGINE_CALL_FAILED", "METHOD_REJECTED"}
    assert "data" not in response
    assert feature.trace.index("run") < feature.trace.index("getReal")
    assert "getData" not in feature.methods()
    _r34_assert_partial_after_run(response, witness)


def test_r34_genuine_unknown_standard_getter_remains_unknown_after_successful_run() -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34UnknownStandardRealGetter] = []

    def factory(tag: str, *_args: Any) -> _R34UnknownStandardRealGetter:
        node = _R34UnknownStandardRealGetter(tag)
        created_nodes.append(node)
        return node

    created = _r34_create_standard_feature(tree, factory)
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is True
    assert "data" not in response
    assert feature.trace.index("run") < feature.trace.index("getReal")
    assert "getData" not in feature.methods()
    outcome = classify("result.numerical.manage", response, witness=witness)
    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert outcome.witness is not None
    assert outcome.witness["mutation_issued"] is True
    assert outcome.witness["mutation_method"] == "run"


class _R34RealGetterFailure(_R34DispatchObservedMixin, _EvalCrudApiOnlyFeature):
    def __init__(self, tag: str, failure_kind: str) -> None:
        super().__init__(tag, [[[42.0]]])
        self.failure_kind = failure_kind

    def getData(self) -> Any:
        self._guard("getData", ())
        raise _r34_determinate_failure(self.failure_kind)

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        return [[42.0]]


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
@pytest.mark.parametrize("failure_kind", ["local", "worker"], ids=["engine-error", "worker-reply"])
def test_r34_api_only_determinate_engine_failure_does_not_fallback_or_publish_real_data(
    feature_type: str, failure_kind: str,
) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34RealGetterFailure] = []

    def factory(tag: str, *_args: Any) -> _R34RealGetterFailure:
        node = _R34RealGetterFailure(tag, failure_kind)
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is False
    assert response["status"]["engine_error"]["code"] == "ENGINE_CALL_FAILED"
    assert "data" not in response
    assert feature.trace.index("run") < feature.trace.index("getData")
    assert "getReal" not in feature.methods()
    assert "getImagData" not in feature.methods()
    assert "getImag" not in feature.methods()
    _r34_assert_partial_after_run(response, witness)


class _R34ImaginaryGetterFailure(_R34DispatchObservedMixin, _ManagedApiOnlyCrudFeature):
    def __init__(self, tag: str, failure_kind: str) -> None:
        super().__init__(tag, [[[42.0]]], [[[2.0]]])
        self.failure_kind = failure_kind

    def getData(self) -> Any:
        self._guard("getData", ())
        raise fixtures.FakeEngineError("synthetic unsupported getter", code="METHOD_REJECTED")

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        return [[42.0]]

    def getImagData(self) -> Any:
        self._guard("getImagData", ())
        if self.failure_kind == "method-rejected":
            raise fixtures.FakeEngineError("synthetic unsupported imaginary getter", code="METHOD_REJECTED")
        if self.failure_kind == "unknown":
            raise _UnknownNumericGetterError("imaginary getter outcome is unresolved")
        raise _r34_determinate_failure(self.failure_kind)

    def getImag(self, *args: Any) -> Any:
        self._guard("getImag", args)
        return [[2.0]]


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
@pytest.mark.parametrize("failure_kind", ["local", "worker"], ids=["engine-error", "worker-reply"])
def test_r34_api_only_determinate_engine_failure_does_not_fallback_or_publish_imaginary_data(
    feature_type: str, failure_kind: str,
) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34ImaginaryGetterFailure] = []

    def factory(tag: str, *_args: Any) -> _R34ImaginaryGetterFailure:
        node = _R34ImaginaryGetterFailure(tag, failure_kind)
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is False
    assert response["status"]["engine_error"]["code"] == "ENGINE_CALL_FAILED"
    assert "data" not in response
    assert "imaginary" not in response
    assert feature.trace.index("run") < feature.trace.index("getData")
    assert feature.trace.index("getData") < feature.trace.index("getReal")
    assert feature.trace.index("getReal") < feature.trace.index("getImagData")
    assert "getImag" not in feature.methods()
    _r34_assert_partial_after_run(response, witness)


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
def test_r34_api_only_imaginary_method_rejection_uses_verified_fallback(feature_type: str) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34ImaginaryGetterFailure] = []

    def factory(tag: str, *_args: Any) -> _R34ImaginaryGetterFailure:
        node = _R34ImaginaryGetterFailure(tag, "method-rejected")
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is True
    assert response["status"]["execution_state_unknown"] is False
    assert response["data"] == [[42.0]]
    assert response["imaginary"] == [[2.0]]
    assert response["is_complex"] is True
    assert feature.trace.index("run") < feature.trace.index("getData")
    assert feature.trace.index("getData") < feature.trace.index("getReal")
    assert feature.trace.index("getImagData") < feature.trace.index("getImag")
    assert "getImag" in feature.methods()
    outcome = classify("result.numerical.manage", response, witness=witness)
    assert outcome.success is True
    assert outcome.execution_state_unknown is False
    assert outcome.witness is not None
    assert outcome.witness["mutation_issued"] is True
    assert outcome.witness["mutation_method"] == "run"


@pytest.mark.parametrize("feature_type", _DIRECT_API_ONLY_TYPES)
def test_r34_api_only_unknown_imaginary_failure_does_not_retry_or_publish(feature_type: str) -> None:
    tree = fixtures.build_tree()
    created_nodes: list[_R34ImaginaryGetterFailure] = []

    def factory(tag: str, *_args: Any) -> _R34ImaginaryGetterFailure:
        node = _R34ImaginaryGetterFailure(tag, "unknown")
        node.type_id = feature_type
        created_nodes.append(node)
        return node

    created = _create_direct_numerical_feature(
        tree, feature_type, factory, solution_count=1,
    )
    response, witness = _r34_manage_with_witness(tree, created["path"])
    feature = created_nodes[0]

    assert response["status"]["ok"] is False
    assert response["status"]["execution_state_unknown"] is True
    assert "data" not in response
    assert "imaginary" not in response
    assert feature.trace.index("run") < feature.trace.index("getImagData")
    assert "getImag" not in feature.methods()
    outcome = classify("result.numerical.manage", response, witness=witness)
    assert outcome.state == STATE_UNKNOWN
    assert outcome.execution_state_unknown is True
    assert outcome.witness is not None
    assert outcome.witness["mutation_issued"] is True
    assert outcome.witness["mutation_method"] == "run"


# Fix 14.5C regression probes.  The Java source is read only to obtain the
# exact immutable METHODS set; these tests never compile or modify the Worker.
_FIX145C_FORBIDDEN_METHODS = frozenset({"isValid", "getSol", "getPvalsImag"})
_FIX145C_REQUIRED_METHODS = frozenset({
    "getSolutioninfo", "getReal", "getImag", "getData", "getImagData",
    "isComplex", "run", "getString", "getStringArray", "getType",
    "get", "tags", "result", "dataset", "numerical", "sol",
})


def _fix145c_worker_methods() -> frozenset[str]:
    worker_source = (
        Path(__file__).absolute().parents[1]
        / "comsol_mcp" / "worker_java" / "PersistentComsolWorker.java"
    )
    assert not worker_source.is_symlink(), "Worker METHODS source must be a regular file"
    source = worker_source.read_text(encoding="utf-8")
    start = source.index("private static final Set<String> METHODS")
    end = source.index("private static final Set<String> MODEL_UTIL", start)
    declaration_source = re.sub(
        r"/\*.*?\*/|//[^\n]*", "", source[start:end], flags=re.S,
    )
    declaration = re.search(
        r"private\s+static\s+final\s+Set<String>\s+METHODS\s*=\s*"
        r"new\s+HashSet<>\s*\(\s*Arrays\.asList\s*\((.*?)\)\s*\)\s*;",
        declaration_source,
        flags=re.S,
    )
    assert declaration is not None, "could not read the actual Java METHODS declaration"
    methods = frozenset(re.findall(r'"([^"\\]+)"', declaration.group(1)))
    assert _FIX145C_REQUIRED_METHODS <= methods
    assert _FIX145C_FORBIDDEN_METHODS.isdisjoint(methods)
    return methods


def _fix145c_encoded_handles(value: Any) -> list[Any]:
    """Mirror Worker.encode: recurse through containers, handle other objects."""
    if isinstance(value, fixtures.Entity):
        return [value]
    if value is None or isinstance(value, (str, bytes, bytearray, bool, int, float)):
        return []
    if isinstance(value, Mapping):
        handles: list[Any] = []
        for nested in value.values():
            handles.extend(_fix145c_encoded_handles(nested))
        return handles
    if isinstance(value, Collection):
        handles = []
        for nested in value:
            handles.extend(_fix145c_encoded_handles(nested))
        return handles
    # PersistentComsolWorker.encode() creates a handle for every other object.
    return [value]


def _fix145c_fixture_value_type(entity: Any, name: str) -> str:
    """Expose the allowlisted PropFeature.getValueType surface on FNode fakes."""
    entity._guard("getValueType", (name,))
    value = entity.props[name]
    if type(value) is str:
        return "String"
    if isinstance(value, (list, tuple)):
        if not value or all(type(item) is str for item in value):
            return "StringArray"
        if all(type(item) is int for item in value):
            return "IntArray"
        if all(type(item) in (int, float) for item in value):
            return "DoubleArray"
    raise fixtures.FakeEngineError(f"unsupported synthetic property type for {name!r}")


class _Fix145CWorkerEncodeAudit:
    """Record external fake API calls and every handle-like encoded return."""

    def __init__(self, allowed_methods: frozenset[str]) -> None:
        self.allowed_methods = allowed_methods
        self.method_calls: Counter[str] = Counter()
        self.handle_creating_calls: Counter[str] = Counter()
        self.handles_by_method_and_type: dict[str, Counter[str]] = {}
        self.unobserved_calls: list[str] = []
        self.forbidden_lookups: list[str] = []
        self._depth = 0
        self._guard_calls = 0

    @staticmethod
    def _handle_type(value: Any) -> str:
        if isinstance(value, fixtures.Entity):
            namespace = object.__getattribute__(value, "__dict__")
            type_id = namespace.get("type_id")
            if type_id:
                return f"{type(value).__name__}[{type_id}]"
        return type(value).__name__

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        audit = self
        original_getattribute = fixtures.Entity.__getattribute__
        original_guard = fixtures.Entity._guard

        def observe_getattribute(entity: Any, name: str) -> Any:
            if name in _FIX145C_FORBIDDEN_METHODS:
                audit.forbidden_lookups.append(name)
            value = original_getattribute(entity, name)
            if name not in audit.allowed_methods or not callable(value):
                return value

            def invoke(*args: Any, **kwargs: Any) -> Any:
                outer_call = audit._depth == 0
                guard_count_before = audit._guard_calls
                audit._depth += 1
                try:
                    result = value(*args, **kwargs)
                finally:
                    audit._depth -= 1
                if outer_call:
                    if audit._guard_calls == guard_count_before:
                        audit.unobserved_calls.append(name)
                    handles = _fix145c_encoded_handles(result)
                    if handles:
                        audit.handle_creating_calls[name] += 1
                        by_type = audit.handles_by_method_and_type.setdefault(name, Counter())
                        for handle in handles:
                            by_type[audit._handle_type(handle)] += 1
                return result

            return invoke

        def observe_guard(entity: Any, name: str, args: tuple[Any, ...]) -> None:
            # depth 0 catches an attempted non-allowlisted method; depth 1 is
            # the public fake method's guard. Nested fake implementation calls
            # are not separate Worker dispatches and are deliberately omitted.
            if audit._depth <= 1:
                audit.method_calls[name] += 1
                audit._guard_calls += 1
            original_guard(entity, name, args)

        monkeypatch.setattr(fixtures.Entity, "__getattribute__", observe_getattribute)
        monkeypatch.setattr(fixtures.Entity, "_guard", observe_guard)

        def fixture_get_value_type(entity: Any, name: str) -> str:
            return _fix145c_fixture_value_type(entity, name)

        monkeypatch.setattr(fixtures.FNode, "getValueType", fixture_get_value_type, raising=False)

    def snapshot(self) -> dict[str, Any]:
        by_method = {
            method: dict(sorted(type_counts.items()))
            for method, type_counts in sorted(self.handles_by_method_and_type.items())
        }
        handle_creating_calls = dict(sorted(self.handle_creating_calls.items()))
        return {
            "getSolutioninfo_calls": self.method_calls.get("getSolutioninfo", 0),
            "method_calls": dict(sorted(self.method_calls.items())),
            "handle_creating_call_count": sum(self.handle_creating_calls.values()),
            "handle_creating_calls_by_method": handle_creating_calls,
            "total_handles": sum(
                sum(type_counts.values())
                for type_counts in self.handles_by_method_and_type.values()
            ),
            "handles_by_method_and_type": by_method,
            "unobserved_calls": list(self.unobserved_calls),
            "forbidden_lookups": list(self.forbidden_lookups),
        }


def _fix145c_start_worker_audit(monkeypatch: pytest.MonkeyPatch) -> _Fix145CWorkerEncodeAudit:
    audit = _Fix145CWorkerEncodeAudit(_fix145c_worker_methods())
    audit.install(monkeypatch)
    return audit


def _fix145c_assert_worker_methods_are_allowlisted(
    audit: _Fix145CWorkerEncodeAudit,
) -> None:
    observed = set(audit.method_calls)
    unlisted = observed - audit.allowed_methods
    assert not unlisted, f"fake exercised methods absent from Java METHODS: {sorted(unlisted)}"
    assert _FIX145C_FORBIDDEN_METHODS.isdisjoint(observed)
    assert not audit.forbidden_lookups, audit.forbidden_lookups
    assert not audit.unobserved_calls, f"fake API calls bypassed _guard: {audit.unobserved_calls}"


def test_fix145c_remotejava_allowlisted_gettype_uses_real_rpc_envelope() -> None:
    """Exercise an allowlisted RemoteJava call without invoking any other method."""
    from comsol_mcp._java_worker import RemoteJava

    methods = _fix145c_worker_methods()
    assert "getType" in methods
    calls: list[tuple[str, dict[str, Any]]] = []

    class WorkerStub:
        generation = 71

        def submit(self, command: str, payload: Mapping[str, Any], **_kwargs: Any) -> dict[str, Any]:
            calls.append((command, dict(payload)))
            return {
                "ok": True,
                "status": "SUCCEEDED",
                "type": command,
                "request_id": "synthetic-remotejava-audit",
                "result": "EvalGlobal",
            }

    remote = RemoteJava(WorkerStub(), "synthetic-feature", 71, "EvalGlobal")
    assert remote.getType() == "EvalGlobal"
    assert calls == [("call", {
        "handle": "synthetic-feature",
        "generation": 71,
        "method": "getType",
        "args": [],
    })]

    # This synthetic name is inspected against the static METHODS inventory
    # only; no callable is requested or invoked for it. The full-path strict
    # fake likewise audits only that production dispatched allowlisted names.
    unlisted_name = "codexSyntheticNonAllowlistedMethod"
    assert unlisted_name not in methods
    assert len(calls) == 1


class _Fix145CStandardCrudFeature(_ManagedStandardCrudFeature):
    def __init__(
        self,
        tag: str,
        feature_type: str,
        *,
        real_payload: Any,
        imag_payload: Any,
        complex_mode: bool,
        after_real: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__(
            tag,
            feature_type,
            real_payload=real_payload,
            imag_payload=imag_payload,
            complex_mode=complex_mode,
        )
        self.after_real = after_real

    def getReal(self, *args: Any) -> Any:
        value = super().getReal(*args)
        if self.after_real is not None:
            self.after_real(self)
        return value


class _Fix145CApiOnlyCrudFeature(_ManagedApiOnlyCrudFeature):
    def __init__(
        self,
        tag: str,
        real_payload: Any,
        imag_payload: Any,
        *,
        complex_mode: bool,
        after_data: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__(tag, real_payload, imag_payload)
        self.complex_mode = complex_mode
        self.after_data = after_data

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return self.complex_mode

    def getData(self) -> Any:
        self._guard("getData", ())
        payload = self.payload
        if self.after_data is not None:
            self.after_data(self)
        return payload


def _fix145c_tree() -> Any:
    # The one-solution fixture provides the documented SolutionInfo API while
    # avoiding any dependency on an unavailable native COMSOL installation.
    return fixtures._stationary_count_tree(1)


def _fix145c_add_second_dataset(tree: Any) -> None:
    original = tree.datasets.items["dset1"]
    tree.datasets.items["dset2"] = fixtures.FNode(
        tag="dset2",
        type_id=original.type_id,
        props=dict(original.props),
    )


def _fix145c_clone_solver(tree: Any, tag: str) -> Any:
    original = tree.model.collections["sol"].items["sol1"]
    original_info = original.solution_info
    assert original_info is not None
    replacement_info = fixtures.FSolutionInfo(
        dict(original_info.units),
        props=dict(original_info.props),
    )
    return fixtures.FSolver(
        tag=tag,
        type_id=original.type_id,
        props=dict(original.props),
        parameter_rows=dict(original.parameter_rows),
        solution_info=replacement_info,
    )


def _fix145c_clone_mapped_solver(tree: Any, tag: str) -> Any:
    """Clone a same-shape solver with a complete, Worker-allowlisted mapping."""
    solver = _fix145c_clone_solver(tree, tag)
    info = solver.solution_info
    assert info is not None
    solution_count = int(solver.props["getSize"][1])
    info.units.clear()
    info.props.update({"getLevelNames": [], "getLevels": 0, "getOuterSolnum": [1]})

    def install(name: str, fn: Callable[..., Any]) -> None:
        def observed(*args: Any) -> Any:
            info._guard(name, args)
            return fn(*args)
        setattr(info, name, observed)

    install("getSolnum", lambda outer, strict: list(range(1, solution_count + 1))
            if outer == 1 and strict is True else [])
    install("getPNames", lambda pairs: [[] for _pair in pairs])
    install("getPvals", lambda pairs: [[] for _pair in pairs])
    install("getUnits", lambda pairs: [[] for _pair in pairs])
    install("getSolverSequence", lambda outer: tag if outer == 1 else "")
    install("getISol", lambda outer, inner: [0, inner - 1]
            if outer == 1 and type(inner) is int and 1 <= inner <= solution_count
            else [-1, -1])
    return solver


def _fix145c_create_crud_feature(
    tree: Any,
    feature_type: str,
    *,
    complex_mode: bool,
    after_primary: Callable[[Any], None] | None = None,
) -> tuple[Any, dict[str, Any]]:
    standard = feature_type in _DIRECT_STANDARD_TYPES
    real = [[1.25]] if standard else [[[1.25]]]
    imag = [[-0.5]] if standard else [[[-0.5]]]
    solution_count = int(tree.solver.props["getSize"][1])
    real_columns = len(real[0]) if standard else len(real[0][0])
    imag_columns = len(imag[0]) if standard else len(imag[0][0])
    assert real_columns == imag_columns == solution_count
    created: list[Any] = []

    def factory(tag: str, *_args: Any) -> Any:
        if standard:
            feature = _Fix145CStandardCrudFeature(
                tag,
                feature_type,
                real_payload=real,
                imag_payload=imag,
                complex_mode=complex_mode,
                after_real=after_primary,
            )
        else:
            feature = _Fix145CApiOnlyCrudFeature(
                tag,
                real,
                imag,
                complex_mode=complex_mode,
                after_data=after_primary,
            )
        created.append(feature)
        return feature

    result = _create_direct_numerical_feature(tree, feature_type, factory)
    assert len(created) == 1
    return created[0], result["path"]


def _fix145c_result_has_primary_and_optional_secondary(
    result: Mapping[str, Any], feature: Any, *, feature_type: str, complex_mode: bool,
    real: Any, imag: Any,
) -> None:
    assert result["status"] == {"ok": True, "execution_state_unknown": False}, result
    if complex_mode:
        assert result["is_complex"] is True
    else:
        assert "is_complex" not in result
    assert _contains_nested_payload(result["data"], real)
    primary = "getReal" if feature_type in _DIRECT_STANDARD_TYPES else "getData"
    secondary = "getImag" if feature_type in _DIRECT_STANDARD_TYPES else "getImagData"
    assert primary in feature.methods()
    assert (secondary in feature.methods()) is complex_mode
    if complex_mode:
        assert (
            _contains_nested_payload(result.get("imaginary"), imag)
            or _contains_nested_payload(result["data"], imag)
        )
    else:
        assert "imaginary" not in result


@pytest.mark.parametrize(
    ("feature_type", "complex_mode"),
    [
        ("EvalGlobal", False), ("EvalGlobal", True),
        ("Global", False), ("Global", True),
        ("Eval", False), ("Eval", True),
        ("Interp", False), ("Interp", True),
        ("IntVolume", False), ("IntVolume", True),
    ],
)
def test_fix145c_stable_real_and_complex_result_controls_use_worker_methods(
    monkeypatch: pytest.MonkeyPatch,
    feature_type: str,
    complex_mode: bool,
) -> None:
    tree = _fix145c_tree()
    feature, path = _fix145c_create_crud_feature(
        tree, feature_type, complex_mode=complex_mode,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    real = [[1.25]] if feature_type in _DIRECT_STANDARD_TYPES else [[[1.25]]]
    imag = [[-0.5]] if feature_type in _DIRECT_STANDARD_TYPES else [[[-0.5]]]
    _fix145c_result_has_primary_and_optional_secondary(
        result, feature, feature_type=feature_type, complex_mode=complex_mode,
        real=real, imag=imag,
    )
    _fix145c_assert_worker_methods_are_allowlisted(audit)
    assert audit.method_calls.get("getSolutioninfo", 0) <= 6, audit.snapshot()


@pytest.mark.parametrize(
    ("feature_type", "complex_mode"),
    [
        ("EvalGlobal", False), ("EvalGlobal", True),
        ("EvalPoint", False),
        ("Eval", False), ("Eval", True),
    ],
)
def test_fix145c_successful_result_records_worker_encode_handle_counts(
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, str], None],
    feature_type: str,
    complex_mode: bool,
) -> None:
    tree = _cutpoint_tree(1) if feature_type == "EvalPoint" else _fix145c_tree()
    if feature_type == "EvalPoint":
        feature, path = _create_evalpoint_crud_feature(
            tree,
            real=[[1.25]],
            units=("K",),
        )
        real, imag = [[1.25]], None
        assert len(real[0]) == int(tree.solver.props["getSize"][1])
        secondary = "getImag"
    else:
        feature, path = _fix145c_create_crud_feature(
            tree, feature_type, complex_mode=complex_mode,
        )
        standard = feature_type in _DIRECT_STANDARD_TYPES
        real = [[1.25]] if standard else [[[1.25]]]
        imag = [[-0.5]] if standard else [[[-0.5]]]
        secondary = "getImag" if standard else "getImagData"

    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })
    if feature_type == "EvalPoint":
        assert result["status"] == {"ok": True, "execution_state_unknown": False}, result
        assert result["data"] == real
        assert "getReal" in feature.methods()
        assert "getImag" not in feature.methods()
    else:
        _fix145c_result_has_primary_and_optional_secondary(
            result, feature, feature_type=feature_type, complex_mode=complex_mode,
            real=real, imag=imag,
        )

    _fix145c_assert_worker_methods_are_allowlisted(audit)
    counts = audit.snapshot()
    # At most one SolutionInfo observation per binding boundary; returned
    # SolutionInfo objects are counted along with every other encoded handle.
    assert 1 <= counts["getSolutioninfo_calls"] <= 6, counts
    assert counts["total_handles"] <= 48, counts
    assert counts["handle_creating_call_count"] <= counts["total_handles"], counts
    assert sum(
        sum(type_counts.values())
        for type_counts in counts["handles_by_method_and_type"].values()
    ) == counts["total_handles"]
    if counts["getSolutioninfo_calls"]:
        assert counts["handles_by_method_and_type"]["getSolutioninfo"] == {
            "FSolutionInfo": counts["getSolutioninfo_calls"],
        }
    assert audit.method_calls.get(secondary, 0) == (1 if complex_mode else 0), counts
    record_property(
        f"fix145c_handle_audit_{feature_type}_{'complex' if complex_mode else 'real'}",
        json.dumps(counts, sort_keys=True),
    )


def _fix145c_expect_source_drift(result: Mapping[str, Any], feature: Any, secondary: str) -> None:
    assert result["status"]["ok"] is False, result
    assert result["status"]["execution_state_unknown"] is False, result
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT", result
    assert "data" not in result
    assert "imaginary" not in result
    assert secondary not in feature.methods()


def test_fix145c_r37_evalglobal_dataset_switch_between_real_and_imag_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _fix145c_tree()
    _fix145c_add_second_dataset(tree)

    def switch_dataset(feature: Any) -> None:
        feature.props["data"] = "dset2"

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=switch_dataset,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_source_drift(result, feature, "getImag")
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    _fix145c_assert_worker_methods_are_allowlisted(audit)


@pytest.mark.parametrize("feature_type", ["Global", "Eval"])
def test_fix145c_api_only_global_eval_dataset_drift_between_components_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
    feature_type: str,
) -> None:
    tree = _fix145c_tree()
    _fix145c_add_second_dataset(tree)

    def switch_dataset(feature: Any) -> None:
        feature.props["data"] = "dset2"

    feature, path = _fix145c_create_crud_feature(
        tree, feature_type, complex_mode=True, after_primary=switch_dataset,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_source_drift(result, feature, "getImagData")
    assert audit.method_calls.get("getData", 0) == 1
    assert audit.method_calls.get("getImagData", 0) == 0
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_upstream_solution_rebind_between_components_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _fix145c_tree()
    tree.model.collections["sol"].items["sol2"] = _fix145c_clone_solver(tree, "sol2")

    def switch_solution(_feature: Any) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=switch_solution,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_source_drift(result, feature, "getImag")
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_dynamic_dataset_capability_solution_rebind_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dynamically exposed dataset() still requires dataset and solver binding checks."""
    from inspect import getattr_static

    tree = _fix145c_tree()
    tree.model.collections["sol"].items["sol2"] = _fix145c_clone_mapped_solver(tree, "sol2")
    dynamic_results = fixtures.FNode(
        tag="results_dynamic", type_id="Results",
        collections={"dataset": tree.datasets, "numerical": tree.numerical},
    )
    tree.model.collections["result"] = dynamic_results
    with pytest.raises(AttributeError):
        getattr_static(dynamic_results, "dataset")
    assert callable(getattr(dynamic_results, "dataset"))

    def switch_dataset_solution(feature: Any) -> None:
        tree.datasets.items["dset1"].props["solution"] = "sol2"
        feature.imag_payload = [[-9.25]]

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=switch_dataset_solution,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_source_drift(result, feature, "getImag")
    assert tree.datasets.items["dset1"].props["solution"] == "sol2"
    assert feature.imag_payload == [[-9.25]]
    assert audit.method_calls.get("dataset", 0) >= 1
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_structured_unknown_during_dynamic_dataset_capability_lookup_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolved dynamic dataset capability cannot be treated as unavailable."""
    class UnknownDatasetCapabilityResults(fixtures.FNode):
        def __getattr__(self, name: str) -> Any:
            if name == "dataset":
                self._guard("dataset", ())
                raise _fix145c_unknown_worker_error()
            return super().__getattr__(name)

    tree = _fix145c_tree()
    unknown_results = UnknownDatasetCapabilityResults(
        tag="results_dataset_unknown", type_id="Results",
        collections={"numerical": tree.numerical},
    )
    tree.model.collections["result"] = unknown_results
    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    assert result["status"]["ok"] is False, result
    assert result["status"]["execution_state_unknown"] is True, result
    assert result["status"]["engine_error"]["code"] == "EXECUTION_STATE_UNKNOWN", result
    assert "data" not in result
    assert "imaginary" not in result
    assert audit.method_calls.get("dataset", 0) >= 1
    assert audit.method_calls.get("getReal", 0) == 0
    assert audit.method_calls.get("getImag", 0) == 0
    assert "getReal" not in feature.methods()
    assert "getImag" not in feature.methods()
    _fix145c_assert_worker_methods_are_allowlisted(audit)


@pytest.mark.parametrize(
    ("feature_type", "replacement"),
    [
        ("EvalGlobal", "dataset"),
        ("Eval", "dataset"),
        ("EvalGlobal", "solution"),
        ("Eval", "solution"),
    ],
)
def test_fix145c_same_tag_dataset_or_solution_replacement_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
    feature_type: str,
    replacement: str,
) -> None:
    tree = _fix145c_tree()

    def replace_source(_feature: Any) -> None:
        if replacement == "dataset":
            original = tree.datasets.items["dset1"]
            tree.datasets.items["dset1"] = fixtures.FNode(
                tag="dset1",
                type_id=original.type_id,
                props=dict(original.props),
            )
        else:
            tree.model.collections["sol"].items["sol1"] = _fix145c_clone_solver(tree, "sol1")

    feature, path = _fix145c_create_crud_feature(
        tree, feature_type, complex_mode=True, after_primary=replace_source,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    secondary = "getImag" if feature_type in _DIRECT_STANDARD_TYPES else "getImagData"
    _fix145c_expect_source_drift(result, feature, secondary)
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def _fix145c_unknown_worker_error() -> JavaWorkerError:
    failure = {
        "code": "ENGINE_CALL_FAILED",
        "message": "synthetic Worker source recheck outcome is unknown",
        "execution_state_unknown": True,
    }
    return JavaWorkerError(
        failure["message"],
        reply={
            "ok": False,
            "status": "FAILED",
            "execution_state_unknown": True,
            "failure": failure,
        },
    )


@pytest.mark.parametrize("feature_type", ["EvalGlobal", "Eval"])
def test_fix145c_unknown_binding_recheck_remains_unknown_and_withholds_components(
    monkeypatch: pytest.MonkeyPatch,
    feature_type: str,
) -> None:
    tree = _fix145c_tree()
    dataset = tree.datasets.items["dset1"]
    state = {"unknown": False}

    def get_string(name: str) -> Any:
        dataset._guard("getString", (name,))
        if state["unknown"] and name == "solution":
            raise _fix145c_unknown_worker_error()
        return dataset.props[name]

    dataset.getString = get_string

    def become_unknown(_feature: Any) -> None:
        state["unknown"] = True

    feature, path = _fix145c_create_crud_feature(
        tree, feature_type, complex_mode=True, after_primary=become_unknown,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    assert result["status"]["ok"] is False, result
    assert result["status"]["execution_state_unknown"] is True, result
    assert result["status"]["engine_error"]["code"] == "EXECUTION_STATE_UNKNOWN", result
    assert "data" not in result
    assert "imaginary" not in result
    secondary = "getImag" if feature_type == "EvalGlobal" else "getImagData"
    assert secondary not in feature.methods()
    assert state["unknown"] is True
    _fix145c_assert_worker_methods_are_allowlisted(audit)


class _Fix145CRemoteSelection(fixtures.Entity):
    """Native-shaped selection API required by Eval binding snapshots."""

    def geom(self, *args: Any) -> str:
        self._guard("geom", args)
        return "geom1"

    def dim(self) -> int:
        self._guard("dim", ())
        return 2

    def dimension(self) -> list[int]:
        self._guard("dimension", ())
        return [2]

    def named(self) -> None:
        self._guard("named", ())
        return None

    def entities(self, *args: Any) -> list[int]:
        self._guard("entities", args)
        return [1]

    def isInheriting(self) -> bool:
        self._guard("isInheriting", ())
        return False


class _Fix145CRemoteStandardFeature(_Fix145CStandardCrudFeature):
    def __init__(self, tag: str, *, complex_mode: bool, real: Any, imag: Any) -> None:
        super().__init__(
            tag, "EvalGlobal", real_payload=real, imag_payload=imag,
            complex_mode=complex_mode,
        )
        self.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})


class _Fix145CRemoteApiOnlyFeature(_Fix145CApiOnlyCrudFeature):
    def __init__(self, tag: str, *, complex_mode: bool, real: Any, imag: Any) -> None:
        super().__init__(tag, real, imag, complex_mode=complex_mode)
        self.type_id = "Eval"
        self.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
        self.selection_node = _Fix145CRemoteSelection()

    def selection(self, *args: Any) -> _Fix145CRemoteSelection:
        self._guard("selection", args)
        return self.selection_node

    def getCoordinates(self, *args: Any) -> list[list[float]]:
        self._guard("getCoordinates", args)
        return [[0.0]]


class _Fix145CRemoteEvalPointSelection(fixtures.Entity):
    """All-vertex 0D selection backed by the CutPoint2D synthetic geometry."""

    def geom(self, *args: Any) -> str:
        self._guard("geom", args)
        return "geom1"

    def dim(self) -> int:
        self._guard("dim", ())
        return 0

    def named(self) -> None:
        self._guard("named", ())
        return None

    def entities(self, *args: Any) -> list[int]:
        self._guard("entities", args)
        return [1, 2, 3]

    def isInheriting(self) -> bool:
        self._guard("isInheriting", ())
        return False


class _Fix145CRemoteEvalPointFeature(_EvalPointFeature):
    """Strict-RemoteJava EvalPoint with one expression and real-only data."""

    def __init__(self, tag: str, real: Any) -> None:
        super().__init__(tag, real=real, imag=None, units=("K",))
        self.props.update({"data": "cpt1", "expr": ["T"], "unit": ["K"]})
        self.selection_node = _Fix145CRemoteEvalPointSelection()


class _Fix145CStrictRemoteJavaWorker:
    """In-process RemoteJava transport enforcing the immutable Java METHODS set."""

    generation = 71

    def __init__(self, model: Any, allowed_methods: frozenset[str]) -> None:
        self.model_object = model
        self.allowed_methods = allowed_methods
        self.calls: list[dict[str, Any]] = []
        self.handles: dict[str, Any] = {}
        self.handle_records: list[dict[str, Any]] = []
        self._next_handle = 0
        self._active_rpc_index: int | None = None

    @staticmethod
    def _handle_type(value: Any) -> str:
        if isinstance(value, fixtures.Entity):
            namespace = object.__getattribute__(value, "__dict__")
            type_id = namespace.get("type_id")
            if type_id:
                return f"{type(value).__name__}[{type_id}]"
        return type(value).__name__

    def _new_handle(self, value: Any, origin: str) -> dict[str, Any]:
        self._next_handle += 1
        handle = f"synthetic-remote-{self._next_handle}"
        self.handles[handle] = value
        self.handle_records.append({
            "handle": handle,
            "origin": origin,
            "python_type": self._handle_type(value),
            "object_id": id(value),
            "rpc_index": self._active_rpc_index,
        })
        return {
            "$worker_handle": handle,
            "generation": self.generation,
            "java_type": self._handle_type(value),
        }

    def _encode(self, value: Any, origin: str) -> Any:
        # Mirror Worker.encode: primitives stay inline, containers recurse,
        # and every other returned object is represented by a new opaque handle.
        if value is None or isinstance(value, (str, bytes, bytearray, bool, int, float)):
            return value
        if isinstance(value, Mapping):
            return {str(key): self._encode(nested, origin) for key, nested in value.items()}
        if isinstance(value, Collection):
            return [self._encode(nested, origin) for nested in value]
        return self._new_handle(value, origin)

    @staticmethod
    def _reply(command: str, result: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "SUCCEEDED",
            "type": command,
            "request_id": "synthetic-strict-remotejava",
            "result": result,
        }

    @staticmethod
    def _unknown_reply(command: str, message: str) -> dict[str, Any]:
        failure = {
            "code": "EXECUTION_STATE_UNKNOWN",
            "message": message,
            "execution_state_unknown": True,
        }
        return {
            "ok": False,
            "status": "FAILED",
            "type": command,
            "request_id": "synthetic-strict-remotejava",
            "execution_state_unknown": True,
            "failure": failure,
        }

    @staticmethod
    def _value_type(target: fixtures.FNode, args: Sequence[Any]) -> str:
        if len(args) != 1 or type(args[0]) is not str or args[0] not in target.props:
            raise fixtures.FakeEngineError("synthetic getValueType property is absent")
        target._guard("getValueType", tuple(args))
        value = target.props[args[0]]
        if type(value) is str:
            return "String"
        if isinstance(value, (list, tuple)):
            if not value or all(type(item) is str for item in value):
                return "StringArray"
            if all(type(item) is int for item in value):
                return "IntArray"
            if all(type(item) in (int, float) for item in value):
                return "DoubleArray"
        raise fixtures.FakeEngineError("synthetic getValueType received an unsupported property")

    def _dispatch(self, method: str, target: Any, args: Sequence[Any]) -> Any:
        # RemoteJava's __getattr__ is intentionally open-ended. Enforce Java
        # METHODS before getattr so the fake models Worker-side rejection.
        if method not in self.allowed_methods:
            raise LookupError(f"method {method!r} is absent from Java METHODS")
        if method == "getValueType" and isinstance(target, fixtures.FNode):
            return self._value_type(target, args)
        callback = getattr(target, method)
        if not callable(callback):
            raise fixtures.FakeEngineError(f"synthetic receiver has no callable {method}()")
        return callback(*args)

    def client(self) -> Any:
        from comsol_mcp._java_worker import RemoteClient

        return RemoteClient(self)

    def submit(self, command: str, payload: Mapping[str, Any], **_kwargs: Any) -> dict[str, Any]:
        request = dict(payload)
        rpc_index = len(self.calls)
        call_record: dict[str, Any] = {"command": command, "payload": request, "rpc_index": rpc_index}
        self.calls.append(call_record)
        self._active_rpc_index = rpc_index
        if command == "model":
            if request.get("tag") != "Model":
                return self._unknown_reply(command, "synthetic model tag was not present")
            return self._reply(command, self._encode(self.model_object, "model"))
        if command == "call":
            method = request.get("method")
            call_record["method"] = method
            call_record["allowlisted"] = method in self.allowed_methods
            if method not in self.allowed_methods:
                return self._unknown_reply(command, f"method {method!r} is absent from Java METHODS")
            handle = request.get("handle")
            target = self.handles.get(str(handle))
            if target is None or request.get("generation") != self.generation:
                return self._unknown_reply(command, "synthetic receiver handle is unavailable")
            try:
                result = self._dispatch(method, target, request.get("args", []))
            except BaseException as exc:
                failure_code = "EXECUTION_STATE_UNKNOWN" if (
                    getattr(exc, "execution_state_unknown", False)
                    or getattr(getattr(exc, "failure", None), "get", lambda *_: None)("execution_state_unknown") is True
                ) else getattr(exc, "code", "ENGINE_CALL_FAILED")
                failure = {
                    "code": failure_code,
                    "message": str(exc),
                    "execution_state_unknown": failure_code == "EXECUTION_STATE_UNKNOWN",
                }
                return {
                    "ok": False,
                    "status": "FAILED",
                    "type": command,
                    "request_id": "synthetic-strict-remotejava",
                    "execution_state_unknown": failure["execution_state_unknown"],
                    "failure": failure,
                }
            return self._reply(command, self._encode(result, method))
        if command == "g2_entity_identity":
            left_handle, right_handle = request.get("left_handle"), request.get("right_handle")
            if request.get("generation") != self.generation or left_handle not in self.handles or right_handle not in self.handles:
                return self._unknown_reply(command, "synthetic identity handle is unavailable")
            return self._reply(command, {
                "same_reference": self.handles[left_handle] is self.handles[right_handle],
                "generation": self.generation,
                "identity_scope": "java_reference_identity",
            })
        return self._unknown_reply(command, f"synthetic command {command!r} is not implemented")

    def entity_identity(self, left: Any, right: Any, **_kwargs: Any) -> bool:
        from comsol_mcp._java_worker import RemoteJava

        if not isinstance(left, RemoteJava) or not isinstance(right, RemoteJava):
            raise JavaWorkerError("synthetic identity requires actual RemoteJava handles")
        reply = self.submit("g2_entity_identity", {
            "left_handle": left._handle,
            "right_handle": right._handle,
            "generation": self.generation,
        })
        if not reply.get("ok"):
            raise JavaWorkerError("synthetic identity result is unresolved", reply=reply)
        result = reply["result"]
        if set(result) != {"same_reference", "generation", "identity_scope"}:
            raise JavaWorkerError("synthetic identity result has invalid fields", reply=reply)
        return bool(result["same_reference"])

    def snapshot(self) -> dict[str, Any]:
        call_counts = Counter(
            str(row.get("method")) for row in self.calls
            if row.get("command") == "call"
        )
        handles_by_origin_and_type: dict[str, Counter[str]] = {}
        for row in self.handle_records:
            counts = handles_by_origin_and_type.setdefault(row["origin"], Counter())
            counts[row["python_type"]] += 1
        return {
            "rpc_call_count": len(self.calls),
            "java_method_call_count": sum(call_counts.values()),
            "java_method_calls": dict(sorted(call_counts.items())),
            "identity_dispatch_count": sum(row.get("command") == "g2_entity_identity" for row in self.calls),
            "total_handles": len(self.handle_records),
            "handle_creating_call_count": len({
                row["rpc_index"] for row in self.handle_records
            }),
            "handles_by_origin_and_type": {
                origin: dict(sorted(type_counts.items()))
                for origin, type_counts in sorted(handles_by_origin_and_type.items())
            },
            "handle_records": list(self.handle_records),
            "unallowlisted_calls": [
                row for row in self.calls
                if row.get("command") == "call" and row.get("allowlisted") is False
            ],
        }


def _fix145c_prepare_remote_tree(tree: Any) -> None:
    """Supply a complete one-solution, zero-parameter SolutionInfo mapping."""
    tree.solver.props["getPNames"] = []
    info = tree.solver.solution_info
    assert info is not None
    info.units.clear()
    info.props.update({"getLevelNames": [], "getLevels": 0, "getOuterSolnum": [1]})

    def install(name: str, fn: Callable[..., Any]) -> None:
        def observed(*args: Any) -> Any:
            info._guard(name, args)
            return fn(*args)
        setattr(info, name, observed)

    install("getSolnum", lambda outer, strict: [1] if (outer, strict) == (1, True) else [])
    install("getPNames", lambda _pairs: [[]])
    install("getPvals", lambda _pairs: [[]])
    install("getUnits", lambda _pairs: [[]])
    install("getSolverSequence", lambda outer: "sol1" if outer == 1 else "")
    install("getISol", lambda outer, inner: [0, 0] if (outer, inner) == (1, 1) else [-1, -1])


def _fix145c_prepare_mapped_identity_tree(
    tree: Any,
    state: dict[str, Any],
    *,
    parameterized: bool,
) -> Any:
    """Provide mutable but internally consistent SolutionInfo identity rows."""
    info = tree.solver.solution_info
    assert info is not None
    info.units.clear()
    info.props.update({
        "getLevelNames": [],
        "getLevels": 0,
        "getOuterSolnum": list(state["outer_indices"]),
    })
    if parameterized:
        state.setdefault("parameter_value", 2.5)
        tree.solver.props["getPNames"] = ["p"]
        info.units["p"] = "K"
        tree.solver.parameter_rows = {1: ([state["parameter_value"]], [0.0])}
    else:
        tree.solver.props["getPNames"] = []
        tree.solver.parameter_rows = {}

    def install(name: str, fn: Callable[..., Any]) -> None:
        def observed(*args: Any) -> Any:
            info._guard(name, args)
            return fn(*args)
        setattr(info, name, observed)

    def mapped_outer(outer: int) -> bool:
        return outer in state["outer_indices"]

    install("getSolnum", lambda outer, strict: [1] if strict is True and mapped_outer(outer) else [])
    install("getPNames", lambda pairs: [["p"] if parameterized else [] for _pair in pairs])
    install("getPvals", lambda pairs: [[state["parameter_value"]] if parameterized else [] for _pair in pairs])
    install("getUnits", lambda pairs: [["K"] if parameterized else [] for _pair in pairs])
    install("getSolverSequence", lambda outer: "sol1" if mapped_outer(outer) else "")
    install("getISol", lambda outer, inner: [0, inner - 1] if mapped_outer(outer) and inner == 1 else [-1, -1])
    return info


def _fix145c_expect_solution_drift(
    result: Mapping[str, Any],
    feature: Any,
    secondary: str,
    *,
    code: str,
) -> None:
    assert result["status"]["ok"] is False, result
    assert result["status"]["execution_state_unknown"] is False, result
    assert result["status"]["engine_error"]["code"] == code, result
    assert "data" not in result
    assert "imaginary" not in result
    assert secondary not in feature.methods()


@pytest.mark.parametrize("mutation", ["axis_mapping", "parameter_value"])
def test_fix145c_same_solution_count_with_axis_or_parameter_value_drift_withholds_imaginary(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    tree = _fix145c_tree()
    state: dict[str, Any] = {"outer_indices": [1]}
    info = _fix145c_prepare_mapped_identity_tree(
        tree, state, parameterized=mutation == "parameter_value",
    )
    same_solution = tree.solver
    same_solution_info = info

    def mutate_identity(_feature: Any) -> None:
        if mutation == "axis_mapping":
            state["outer_indices"] = [2]
            info.props["getOuterSolnum"] = [2]
        else:
            state["parameter_value"] = 7.5
            tree.solver.parameter_rows[1] = ([7.5], [0.0])

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=mutate_identity,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_solution_drift(
        result, feature, "getImag", code="NATIVE_RESULT_BINDING_DRIFT",
    )
    assert tree.solver is same_solution
    assert tree.solver.solution_info is same_solution_info
    assert tree.solver.props["getSize"][1] == 1
    assert tree.solver.props["getSizeMulti"] == [1, 1]
    assert tree.solver.props["getNU"] == 1
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    assert audit.method_calls.get("getSolutioninfo", 0) == 4
    if mutation == "axis_mapping":
        assert info.props["getOuterSolnum"] == [2]
        assert audit.method_calls.get("getSolnum", 0) >= 2
        assert audit.method_calls.get("getPValsImag", 0) == 0
    else:
        assert state["parameter_value"] == 7.5
        assert tree.solver.parameter_rows[1] == ([7.5], [0.0])
        # This is the exact allowlisted Java spelling; the unlisted
        # getPvalsImag spelling remains forbidden by the METHODS audit.
        assert "getPValsImag" in _fix145c_worker_methods()
        assert audit.method_calls.get("getPValsImag", 0) >= 1
        assert audit.method_calls.get("getPvalsImag", 0) == 0
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_count_change_on_same_solution_is_classified_as_solution_count_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    same_solution = tree.solver

    def change_count(_feature: Any) -> None:
        tree.solver.props["getSize"] = [100, 2]
        tree.solver.props["getSizeMulti"] = [1, 2]
        tree.solver.props["getNU"] = 2

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=change_count,
    )
    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_solution_drift(
        result, feature, "getImag", code="SOLUTION_COUNT_DRIFT",
    )
    assert tree.solver is same_solution
    assert tree.solver.props["getSize"][1] == 2
    assert tree.solver.props["getSizeMulti"] == [1, 2]
    assert tree.solver.props["getNU"] == 2
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    assert audit.method_calls.get("getSolutioninfo", 0) == 4
    _fix145c_assert_worker_methods_are_allowlisted(audit)


@pytest.mark.parametrize(
    ("feature_type", "complex_mode"),
    [("EvalGlobal", False), ("EvalGlobal", True), ("Eval", False), ("Eval", True)],
    ids=["evalglobal-real", "evalglobal-complex", "eval-real", "eval-complex"],
)
def test_fix145c_result_numerical_manage_full_remotejava_positive_controls(
    record_property: Callable[[str, str], None],
    feature_type: str,
    complex_mode: bool,
) -> None:
    """Exercise full result routing through RemoteJava and strict Worker-like RPC."""
    from comsol_mcp._java_worker import RemoteJava

    allowed_methods = _fix145c_worker_methods()
    assert {"getValueType", "getSolnum", "getPNames", "getPvals", "getUnits",
            "getSolverSequence", "getISol", "getCoordinates"} <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(allowed_methods)
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    real = [[1.25]] if feature_type == "EvalGlobal" else [[[1.25]]]
    imag = [[-0.5]] if feature_type == "EvalGlobal" else [[[-0.5]]]
    if feature_type == "EvalGlobal":
        feature = _Fix145CRemoteStandardFeature(
            "fix14_remote", complex_mode=complex_mode, real=real, imag=imag,
        )
    else:
        feature = _Fix145CRemoteApiOnlyFeature(
            "fix14_remote", complex_mode=complex_mode, real=real, imag=imag,
        )
    tree.numerical.items["fix14_remote"] = feature

    fake_worker = _Fix145CStrictRemoteJavaWorker(tree.model, allowed_methods)
    result = results.result_numerical_manage(fake_worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", "fix14_remote"),
    })

    assert result["status"] == {"ok": True, "execution_state_unknown": False}, result
    assert _contains_nested_payload(result["data"], real)
    if complex_mode:
        assert result["is_complex"] is True
        assert _contains_nested_payload(result["imaginary"], imag)
    else:
        assert "is_complex" not in result
        assert "imaginary" not in result
    method_calls = [
        row["payload"]["method"] for row in fake_worker.calls
        if row["command"] == "call"
    ]
    primary_getter = "getReal" if feature_type == "EvalGlobal" else "getData"
    assert primary_getter in method_calls
    if feature_type == "EvalGlobal":
        assert method_calls.count("getReal") == 1
        assert method_calls.count("getImag") == int(complex_mode)
    else:
        assert method_calls.count("getData") == 1
        assert method_calls.count("getImagData") == int(complex_mode)
    assert not {"isValid", "getSol", "getPvalsImag", "getPValsImag"}.intersection(method_calls)

    counts = fake_worker.snapshot()
    assert counts["unallowlisted_calls"] == []
    assert counts["java_method_call_count"] == len(method_calls)
    assert set(method_calls) <= allowed_methods
    assert not {"isValid", "getSol", "getPvalsImag", "getPValsImag"}.intersection(method_calls)
    assert {row["command"] for row in fake_worker.calls} <= {
        "model", "call", "g2_entity_identity",
    }
    assert counts["total_handles"] == len(counts["handle_records"])
    assert counts["total_handles"] >= counts["handle_creating_call_count"] >= 1
    assert counts["handle_creating_call_count"] == len({
        row["rpc_index"] for row in counts["handle_records"]
    })
    assert len({row["handle"] for row in counts["handle_records"]}) == counts["total_handles"]
    model_call_count = sum(row["command"] == "model" for row in fake_worker.calls)
    assert counts["handles_by_origin_and_type"]["model"] == {"FModel[Model]": model_call_count}
    assert sum(
        sum(by_type.values()) for origin, by_type in counts["handles_by_origin_and_type"].items()
    ) == counts["total_handles"]
    expected_solutioninfo_calls = 5 if complex_mode else 4
    assert method_calls.count("getSolutioninfo") == expected_solutioninfo_calls, counts
    assert counts["handles_by_origin_and_type"]["getSolutioninfo"] == {
        "FSolutionInfo": expected_solutioninfo_calls,
    }, counts
    assert counts["identity_dispatch_count"] >= 4, counts
    record_property(
        f"fix145c_remotejava_{feature_type}_{'complex' if complex_mode else 'real'}",
        json.dumps(counts, sort_keys=True),
    )


def test_fix145c_evalpoint_full_remotejava_real_only_positive_control(
    record_property: Callable[[str, str], None],
) -> None:
    """Exercise a safe one-expression EvalPoint read through strict RemoteJava."""
    from comsol_mcp._java_worker import RemoteJava

    allowed_methods = _fix145c_worker_methods()
    assert {
        "getValueType", "getSolnum", "getPNames", "getPvals", "getUnits",
        "getSolverSequence", "getISol", "selection", "entities", "geom",
        "dim", "named", "isInheriting", "getReal", "isComplex", "run",
    } <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(allowed_methods)

    tree = _cutpoint_tree(1)
    _fix145c_prepare_remote_tree(tree)
    tag = "fix14_evalpoint_remote"
    real = [[1.25], [2.5], [3.75]]
    feature = _Fix145CRemoteEvalPointFeature(tag, real)
    tree.numerical.items[tag] = feature
    fake_worker = _Fix145CStrictRemoteJavaWorker(tree.model, allowed_methods)

    result = results.result_numerical_manage(fake_worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", tag),
    })

    counts = fake_worker.snapshot()
    method_calls = [
        row["payload"]["method"] for row in fake_worker.calls
        if row["command"] == "call"
    ]
    record_property("fix145c_remotejava_evalpoint_real", json.dumps(counts, sort_keys=True))
    assert result["status"] == {"ok": True, "execution_state_unknown": False}, result
    assert result["data"] == real
    assert "is_complex" not in result
    assert "imaginary" not in result
    assert method_calls.count("run") == 1
    assert method_calls.count("isComplex") == 1
    assert method_calls.count("getReal") == 1
    assert method_calls.count("getImag") == 0
    assert not {"getData", "getImagData", "getCoordinates"}.intersection(method_calls)
    assert counts["unallowlisted_calls"] == []
    assert set(method_calls) <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(method_calls)
    assert counts["java_method_call_count"] == len(method_calls)
    assert counts["total_handles"] == len(counts["handle_records"]) == 45
    assert counts["handle_creating_call_count"] == len({
        row["rpc_index"] for row in counts["handle_records"]
    })
    assert method_calls.count("getSolutioninfo") == 4
    assert counts["handles_by_origin_and_type"]["getSolutioninfo"] == {
        "FSolutionInfo": 4,
    }
    assert sum(
        sum(by_type.values())
        for by_type in counts["handles_by_origin_and_type"].values()
    ) == counts["total_handles"]


@pytest.mark.parametrize("replacement", ["dataset", "solver"])
def test_fix145c_full_remotejava_collection_replacement_blocks_mixed_components(
    record_property: Callable[[str, str], None],
    replacement: str,
) -> None:
    """A replaced same-tag collection must not mix pre/post-read components."""
    from comsol_mcp._java_worker import RemoteJava

    allowed_methods = _fix145c_worker_methods()
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(allowed_methods)
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    replacement_collection: Any
    old_collection: Any
    old_items: dict[str, Any]
    old_entity: Any
    old_entity_props: dict[str, Any]

    if replacement == "dataset":
        old_collection = tree.datasets
        old_items = dict(old_collection.items)
        old_entity = old_items["dset1"]
        old_entity_props = dict(old_entity.props)
        solver_collection = tree.model.collections["sol"]
        sol2 = _fix145c_clone_mapped_solver(tree, "sol2")
        solver_collection.items["sol2"] = sol2
        changed_entity = fixtures.FNode(
            tag="dset1", type_id=old_entity.type_id,
            props={**old_entity_props, "solution": "sol2"},
        )
        replacement_collection = fixtures.FList()
        replacement_collection.items.update(old_items)
        replacement_collection.items["dset1"] = changed_entity

        def replace_after_real(_feature: Any) -> None:
            tree.results_node.collections["dataset"] = replacement_collection
            feature.imag_payload = [[-9.25]]

    else:
        old_collection = tree.model.collections["sol"]
        old_items = dict(old_collection.items)
        old_entity = old_items["sol1"]
        old_entity_props = dict(old_entity.props)
        changed_entity = _fix145c_clone_mapped_solver(tree, "sol1")
        changed_entity.props["getSequenceType"] = "ReplacementSequence"
        replacement_collection = fixtures.FList()
        replacement_collection.items["sol1"] = changed_entity

        def replace_after_real(_feature: Any) -> None:
            tree.model.collections["sol"] = replacement_collection
            feature.imag_payload = [[-9.25]]

    tag = "fix14_collection_replace"
    feature = _Fix145CStandardCrudFeature(
        tag, "EvalGlobal", real_payload=[[1.25]], imag_payload=[[-0.5]],
        complex_mode=True, after_real=replace_after_real,
    )
    feature.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
    tree.numerical.items[tag] = feature
    fake_worker = _Fix145CStrictRemoteJavaWorker(tree.model, allowed_methods)

    result = results.result_numerical_manage(fake_worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", tag),
    })

    counts = fake_worker.snapshot()
    method_calls = [
        row["payload"]["method"] for row in fake_worker.calls
        if row["command"] == "call"
    ]
    record_property(
        f"fix145c_remotejava_{replacement}_collection_replacement",
        json.dumps({"result": result, "counts": counts}, sort_keys=True),
    )
    assert counts["unallowlisted_calls"] == []
    assert set(method_calls) <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(method_calls)
    assert result["status"]["ok"] is False, (
        "whole-collection replacement published mixed real/imaginary components: "
        f"{result}"
    )
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "data" not in result
    assert "imaginary" not in result
    assert method_calls.count("getReal") == 1
    assert method_calls.count("getImag") == 0
    assert feature.imag_payload == [[-9.25]]
    assert old_collection.items == old_items
    assert old_entity.props == old_entity_props
    assert replacement_collection is not old_collection
    assert replacement_collection.items["dset1" if replacement == "dataset" else "sol1"] is changed_entity
    current_collection = (
        tree.results_node.collections["dataset"]
        if replacement == "dataset" else tree.model.collections["sol"]
    )
    assert current_collection is replacement_collection


def test_fix145c_full_remotejava_numerical_collection_replacement_blocks_mixed_components(
    record_property: Callable[[str, str], None],
) -> None:
    """A same-tag feature in a replacement numerical list cannot reuse stale identity."""
    from comsol_mcp._java_worker import RemoteJava

    allowed_methods = _fix145c_worker_methods()
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(allowed_methods)
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    tag = "fix14_numerical_collection_replace"
    old_collection = tree.numerical
    replacement_collection = fixtures.FList()
    feature: _Fix145CStandardCrudFeature

    def replace_after_real(_feature: Any) -> None:
        tree.results_node.collections["numerical"] = replacement_collection
        feature.imag_payload = [[-9.25]]

    feature = _Fix145CStandardCrudFeature(
        tag, "EvalGlobal", real_payload=[[1.25]], imag_payload=[[-0.5]],
        complex_mode=True, after_real=replace_after_real,
    )
    feature.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
    old_collection.items[tag] = feature
    old_items = dict(old_collection.items)
    old_feature_props = dict(feature.props)

    changed_feature = _Fix145CStandardCrudFeature(
        tag, "EvalGlobal", real_payload=[[8.0]], imag_payload=[[9.0]],
        complex_mode=True,
    )
    changed_feature.props.update({"data": "dset1", "expr": ["v"], "unit": ["1"]})
    replacement_collection.items.update(old_items)
    replacement_collection.items[tag] = changed_feature
    fake_worker = _Fix145CStrictRemoteJavaWorker(tree.model, allowed_methods)

    result = results.result_numerical_manage(fake_worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", tag),
    })

    counts = fake_worker.snapshot()
    method_calls = [
        row["payload"]["method"] for row in fake_worker.calls
        if row["command"] == "call"
    ]
    record_property(
        "fix145c_remotejava_numerical_collection_replacement",
        json.dumps({"result": result, "counts": counts}, sort_keys=True),
    )
    assert counts["unallowlisted_calls"] == []
    assert set(method_calls) <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(method_calls)
    assert result["status"]["ok"] is False, (
        "numerical collection replacement published mixed real/imaginary components: "
        f"{result}"
    )
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "data" not in result
    assert "imaginary" not in result
    assert method_calls.count("getReal") == 1
    assert method_calls.count("getImag") == 0
    assert feature.imag_payload == [[-9.25]]
    assert old_collection.items == old_items
    assert old_collection.items[tag] is feature
    assert feature.props == old_feature_props
    assert replacement_collection is not old_collection
    assert tree.results_node.collections["numerical"] is replacement_collection
    assert replacement_collection.items[tag] is changed_feature
    assert changed_feature is not feature
    assert changed_feature.props["expr"] == ["v"]


def test_fix145c_full_remotejava_geometry_collection_replacement_blocks_mixed_components(
    record_property: Callable[[str, str], None],
) -> None:
    """A same-tag geometry in a new component geometry list cannot reuse stale identity."""
    allowed_methods = _fix145c_worker_methods()
    assert {"geom", "tags", "get", "getReal", "getImag"} <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(allowed_methods)

    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    component = tree.components.items["comp1"]
    old_collection = component.collections["geom"]
    old_items = dict(old_collection.items)
    old_geometry = old_items["geom1"]
    old_geometry_properties = dict(old_geometry.props)
    replacement_geometry = fixtures.FNode(
        tag="geom1", type_id=old_geometry.type_id,
        props=dict(old_geometry_properties),
    )
    replacement_collection = fixtures.FList()
    replacement_collection.items.update(old_items)
    replacement_collection.items["geom1"] = replacement_geometry

    def replace_after_real(feature: Any) -> None:
        component.collections["geom"] = replacement_collection
        feature.imag_payload = [[-9.25]]

    feature, path = _fix145c_create_crud_feature(
        tree, "EvalGlobal", complex_mode=True, after_primary=replace_after_real,
    )
    fake_worker = _Fix145CStrictRemoteJavaWorker(tree.model, allowed_methods)

    result = results.result_numerical_manage(fake_worker, "Model", {
        "action": "evaluate", "path": path,
    })

    counts = fake_worker.snapshot()
    method_calls = [
        row["payload"]["method"] for row in fake_worker.calls
        if row["command"] == "call"
    ]
    record_property(
        "fix145c_remotejava_geometry_collection_replacement",
        json.dumps({"result": result, "counts": counts}, sort_keys=True),
    )
    assert counts["unallowlisted_calls"] == []
    assert set(method_calls) <= allowed_methods
    assert not _FIX145C_FORBIDDEN_METHODS.intersection(method_calls)
    assert result["status"]["ok"] is False, (
        f"geometry collection replacement published mixed components: {result}"
    )
    assert result["status"]["execution_state_unknown"] is False
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "data" not in result
    assert "imaginary" not in result
    assert method_calls.count("getReal") == 1
    assert method_calls.count("getImag") == 0
    assert feature.imag_payload == [[-9.25]]
    assert old_collection.items == old_items
    assert old_collection.items["geom1"] is old_geometry
    assert old_geometry.props == old_geometry_properties
    assert replacement_geometry is not old_geometry
    assert replacement_geometry.tag_ == "geom1"
    assert replacement_geometry.props == old_geometry_properties
    assert component.collections["geom"] is replacement_collection
    real_rpc_index = next(
        row["rpc_index"] for row in fake_worker.calls
        if row["command"] == "call" and row.get("method") == "getReal"
    )
    assert any(
        row["origin"] == "geom"
        and row["object_id"] == id(replacement_collection)
        and row["rpc_index"] > real_rpc_index
        for row in counts["handle_records"]
    ), "the strict RemoteJava route did not re-read the current geometry collection"


def test_fix145c_static_worker_methods_gate_contains_no_forbidden_dispatches() -> None:
    """Audit the static gate without invoking any unlisted RemoteJava method."""
    methods = _fix145c_worker_methods()
    unlisted = "codexSyntheticNonAllowlistedMethod"
    assert unlisted not in methods
    assert _FIX145C_FORBIDDEN_METHODS.isdisjoint(methods)
    # If the positive route ever tries one, the strict in-process submit
    # dispatcher responds UNKNOWN and that route's success assertions fail.


@pytest.mark.parametrize(
    ("feature_type", "changed_field"),
    [("EvalGlobal", "data"), ("EvalGlobal", "expr"), ("Eval", "data"), ("Eval", "expr")],
    ids=["standard-data", "standard-expression", "api-only-data", "api-only-expression"],
)
def test_fix145c_node_binding_drift_without_dataset_collection_blocks_imaginary_read(
    monkeypatch: pytest.MonkeyPatch,
    feature_type: str,
    changed_field: str,
) -> None:
    """A lightweight adapter still rechecks data/expr before the imaginary getter."""
    tree = _fix145c_tree()
    # This model exposes result.numerical() but deliberately has no result.dataset().
    tree.model.collections["result"] = fixtures.FNode(
        tag="results_lite", type_id="Results", collections={"numerical": tree.numerical},
    )
    assert not hasattr(tree.model.collections["result"], "dataset")
    state = {"mutated": False}

    def drift(feature: Any) -> None:
        if changed_field == "data":
            feature.props["data"] = "other-dataset"
        else:
            feature.props["expr"] = ["v"]
        state["mutated"] = True

    if feature_type == "EvalGlobal":
        feature = _Fix145CStandardCrudFeature(
            "fix14_lite", "EvalGlobal", real_payload=[[1.25]],
            imag_payload=[[-0.5]], complex_mode=True, after_real=drift,
        )
        secondary = "getImag"
    else:
        feature = _Fix145CApiOnlyCrudFeature(
            "fix14_lite", [[[1.25]]], [[[-0.5]]], complex_mode=True,
            after_data=drift,
        )
        feature.type_id = "Eval"
        secondary = "getImagData"
    feature.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
    tree.numerical.items["fix14_lite"] = feature
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", "fix14_lite"),
    })

    _fix145c_expect_source_drift(result, feature, secondary)
    assert state["mutated"] is True
    primary = "getReal" if feature_type == "EvalGlobal" else "getData"
    assert audit.method_calls.get(primary, 0) == 1
    assert audit.method_calls.get(secondary, 0) == 0
    assert audit.method_calls.get("getSolutioninfo", 0) == 0
    assert audit.method_calls.get("sol", 0) == 0
    assert audit.method_calls.get("dataset", 0) == 0
    assert any(method == "getString" and args == ("data",) for method, args in feature.calls)
    assert any(method == "getStringArray" and args == ("expr",) for method, args in feature.calls)
    _fix145c_assert_worker_methods_are_allowlisted(audit)


@pytest.mark.parametrize("replacement_kind", ["entry", "collection"])
@pytest.mark.parametrize("feature_type", ["EvalGlobal", "Eval"])
def test_fix145c_no_dataset_same_tag_numerical_replacement_blocks_imaginary_read(
    monkeypatch: pytest.MonkeyPatch,
    replacement_kind: str,
    feature_type: str,
) -> None:
    """Rebind the current numerical feature without changing the old node's properties."""
    tree = _fix145c_tree()
    old_collection = tree.numerical
    lite_results = fixtures.FNode(
        tag="results_lite", type_id="Results",
        collections={"numerical": old_collection},
    )
    tree.model.collections["result"] = lite_results
    assert not hasattr(lite_results, "dataset")

    replacement: dict[str, Any] = {}

    def replace_current_feature(feature: Any) -> None:
        feature.imag_payload = [[-9.25]]
        if replacement_kind == "entry":
            old_collection.items[feature.tag_] = replacement["feature"]
        else:
            lite_results.collections["numerical"] = replacement["collection"]

    feature, path = _fix145c_create_crud_feature(
        tree, feature_type, complex_mode=True, after_primary=replace_current_feature,
    )
    tag = feature.tag_
    old_properties = dict(feature.props)
    original_items = dict(old_collection.items)
    if feature_type == "EvalGlobal":
        changed_feature = _Fix145CStandardCrudFeature(
            tag, feature_type, real_payload=[[8.25]], imag_payload=[[9.5]],
            complex_mode=True,
        )
        secondary = "getImag"
        primary = "getReal"
    else:
        changed_feature = _Fix145CApiOnlyCrudFeature(
            tag, [[[8.25]]], [[[9.5]]], complex_mode=True,
        )
        changed_feature.type_id = feature_type
        secondary = "getImagData"
        primary = "getData"
    changed_feature.props.update(old_properties)
    replacement["feature"] = changed_feature

    if replacement_kind == "collection":
        changed_collection = fixtures.FList()
        changed_collection.items.update(original_items)
        changed_collection.items[tag] = changed_feature
        replacement["collection"] = changed_collection

    audit = _fix145c_start_worker_audit(monkeypatch)
    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate", "path": path,
    })

    _fix145c_expect_source_drift(result, feature, secondary)
    assert feature.props == old_properties
    assert feature.imag_payload == [[-9.25]]
    assert changed_feature is not feature
    assert changed_feature.tag_ == tag
    assert changed_feature.props == old_properties
    assert audit.method_calls.get(primary, 0) == 1
    assert audit.method_calls.get(secondary, 0) == 0
    assert audit.method_calls.get("dataset", 0) == 0
    assert audit.method_calls.get("sol", 0) == 0
    if replacement_kind == "entry":
        assert lite_results.collections["numerical"] is old_collection
        assert old_collection.items[tag] is changed_feature
    else:
        assert old_collection.items == original_items
        assert old_collection.items[tag] is feature
        assert lite_results.collections["numerical"] is replacement["collection"]
        assert replacement["collection"].items[tag] is changed_feature
    _fix145c_assert_worker_methods_are_allowlisted(audit)


_FIX145C_BINDING_REFUSALS = frozenset({
    "NATIVE_RESULT_BINDING_UNVERIFIED",
    "NATIVE_RESULT_BINDING_DRIFT",
})


def _fix145c_assert_no_direct_result_payload(result: Mapping[str, Any]) -> None:
    status = result.get("status")
    assert isinstance(status, Mapping), result
    assert status.get("ok") is False, result
    assert status.get("execution_state_unknown") is False, result
    error = status.get("engine_error")
    assert isinstance(error, Mapping), result
    assert error.get("code") in _FIX145C_BINDING_REFUSALS, result
    assert "data" not in result
    assert "imaginary" not in result


def _fix145c_remotejava_method_calls(
    worker: _Fix145CStrictRemoteJavaWorker,
) -> list[str]:
    counts = worker.snapshot()
    calls = [
        row["payload"]["method"] for row in worker.calls
        if row["command"] == "call"
    ]
    assert counts["unallowlisted_calls"] == []
    assert set(calls) <= _fix145c_worker_methods()
    assert _FIX145C_FORBIDDEN_METHODS.isdisjoint(calls)
    return calls


@pytest.mark.parametrize(
    ("feature_type", "primary", "secondary"),
    [("EvalGlobal", "getReal", "getImag"), ("Eval", "getData", "getImagData")],
)
@pytest.mark.parametrize("data_state", ["empty", "absent"])
@pytest.mark.parametrize("action", ["run", "evaluate"])
def test_fix145c_non_evalpoint_crud_refuses_implicit_dataset_with_exposed_collection(
    feature_type: str,
    primary: str,
    secondary: str,
    data_state: str,
    action: str,
) -> None:
    """Empty or missing data cannot be published as if no dataset were bound."""
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    _fix145c_add_second_dataset(tree)
    tag = "fix14_implicit_non_evalpoint"
    if feature_type == "EvalGlobal":
        feature: Any = _Fix145CRemoteStandardFeature(
            tag, complex_mode=True, real=[[1.25]], imag=[[-0.5]],
        )
    else:
        feature = _Fix145CRemoteApiOnlyFeature(
            tag, complex_mode=True, real=[[[1.25]]], imag=[[[-0.5]]],
        )
    if data_state == "empty":
        feature.props["data"] = ""
    else:
        feature.props.pop("data")
    tree.numerical.items[tag] = feature
    worker = _Fix145CStrictRemoteJavaWorker(tree.model, _fix145c_worker_methods())

    result = results.result_numerical_manage(worker, "Model", {
        "action": action,
        "path": results._result_path("numerical", tag),
    })

    _fix145c_assert_no_direct_result_payload(result)
    calls = _fix145c_remotejava_method_calls(worker)
    assert {"dset1", "dset2"} <= set(tree.datasets.items)
    assert tree.model.collections["result"].collections["dataset"] is tree.datasets
    assert calls.count("run") == 0
    assert calls.count(primary) == 0
    assert calls.count(secondary) == 0
    assert (("getString", ("data",)) in feature.calls) is (data_state == "empty")


@pytest.mark.parametrize("data_state", ["empty", "absent"])
@pytest.mark.parametrize("action", ["run", "evaluate"])
def test_fix145c_evalpoint_direct_run_and_evaluate_refuse_unbound_dataset(
    data_state: str,
    action: str,
) -> None:
    """EvalPoint run/evaluate require readable data even with datasets available."""
    tree = _cutpoint_tree(1)
    tag = "fix14_implicit_evalpoint"
    feature = _Fix145CRemoteEvalPointFeature(
        tag, [[1.25], [2.5], [3.75]],
    )
    if data_state == "empty":
        feature.props["data"] = ""
    else:
        feature.props.pop("data")
    tree.numerical.items[tag] = feature
    worker = _Fix145CStrictRemoteJavaWorker(tree.model, _fix145c_worker_methods())

    result = results.result_numerical_manage(worker, "Model", {
        "action": action,
        "path": results._result_path("numerical", tag),
    })

    _fix145c_assert_no_direct_result_payload(result)
    calls = _fix145c_remotejava_method_calls(worker)
    assert "cpt1" in tree.datasets.items
    assert calls.count("run") == 0
    assert calls.count("getReal") == 0
    assert calls.count("getImag") == 0
    assert (("getString", ("data",)) in feature.calls) is (data_state == "empty")


def test_fix145c_implicit_empty_data_default_dataset_switch_withholds_mixed_components() -> None:
    """Reproduce the reviewed dset1-real/dset2-imag implicit-source sequence."""
    tree = _fix145c_tree()
    _fix145c_prepare_remote_tree(tree)
    _fix145c_add_second_dataset(tree)

    class ImplicitDatasetFeature(_Fix145CRemoteStandardFeature):
        def __init__(self) -> None:
            super().__init__(
                "fix14_implicit_default_switch", complex_mode=True,
                real=[[1.25]], imag=[[200.0]],
            )
            self.props["data"] = ""
            self.observed_sources: list[tuple[str, str]] = []

        def getReal(self, *args: Any) -> Any:
            self._guard("getReal", args)
            self.observed_sources.append(("real", next(iter(tree.datasets.items))))
            first = tree.datasets.items.pop("dset1")
            tree.datasets.items["dset1"] = first
            return [[1.25]]

        def getImag(self, *args: Any) -> Any:
            self._guard("getImag", args)
            self.observed_sources.append(("imaginary", next(iter(tree.datasets.items))))
            return [[200.0]]

    feature = ImplicitDatasetFeature()
    tree.numerical.items[feature.tag_] = feature
    worker = _Fix145CStrictRemoteJavaWorker(tree.model, _fix145c_worker_methods())

    result = results.result_numerical_manage(worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", feature.tag_),
    })

    _fix145c_assert_no_direct_result_payload(result)
    calls = _fix145c_remotejava_method_calls(worker)
    assert feature.observed_sources in ([], [("real", "dset1")])
    assert calls.count("getImag") == 0
    assert (("getString", ("data",)) in feature.calls)
    if feature.observed_sources:
        assert list(tree.datasets.items)[0] == "dset2"


def test_fix145c_dataset_collection_appearing_between_components_withholds_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late dataset() capability cannot retroactively witness the real read."""
    tree = _fix145c_tree()
    state: dict[str, Any] = {
        "accessor_absent_before_getreal": False,
        "appeared_after_getreal": False,
        "dataset_reads": 0,
        "dataset_collection": None,
    }

    class AppearingDatasetResults(fixtures.FNode):
        def __init__(self) -> None:
            super().__init__(
                tag="results_dataset_appears", type_id="Results",
                collections={"numerical": tree.numerical},
            )

    dynamic_results = AppearingDatasetResults()
    assert "dataset" not in type(dynamic_results).__dict__
    assert "dataset" not in vars(dynamic_results)
    assert not hasattr(dynamic_results, "dataset")
    tree.model.collections["result"] = dynamic_results

    def expose_dataset_collection(_feature: Any) -> None:
        late_datasets = fixtures.FList()
        late_datasets.items["dset1"] = tree.datasets.items["dset1"]
        late_datasets.items["dset2"] = fixtures.FNode(
            tag="dset2", type_id="Solution",
            props=dict(tree.datasets.items["dset1"].props),
        )
        state["dataset_collection"] = late_datasets

        def dataset(*args: Any) -> Any:
            dynamic_results._guard("dataset", args)
            state["dataset_reads"] += 1
            if args:
                return late_datasets.get(str(args[0]))
            return late_datasets

        dynamic_results.dataset = dataset
        state["appeared_after_getreal"] = True

    class AbsenceCheckingFeature(_Fix145CStandardCrudFeature):
        def getReal(self, *args: Any) -> Any:
            state["accessor_absent_before_getreal"] = (
                "dataset" not in type(dynamic_results).__dict__
                and "dataset" not in vars(dynamic_results)
                and not hasattr(dynamic_results, "dataset")
            )
            return super().getReal(*args)

    feature = AbsenceCheckingFeature(
        "fix14_dataset_appears", "EvalGlobal", real_payload=[[1.25]],
        imag_payload=[[-9.25]], complex_mode=True, after_real=expose_dataset_collection,
    )
    feature.props.update({"data": "", "expr": ["u"], "unit": ["1"]})
    tree.numerical.items[feature.tag_] = feature
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", feature.tag_),
    })

    _fix145c_assert_no_direct_result_payload(result)
    assert state["accessor_absent_before_getreal"] is True
    assert state["appeared_after_getreal"] is True
    assert state["dataset_collection"] is not None
    assert state["dataset_reads"] >= 1
    assert sum(name == "getReal" for name, _args in feature.calls) == 1
    assert not any(name == "getImag" for name, _args in feature.calls)
    assert "data" not in result
    assert "imaginary" not in result
    _fix145c_assert_worker_methods_are_allowlisted(audit)


@pytest.mark.parametrize("data_state", ["empty", "absent"], ids=["empty-data", "missing-data"])
@pytest.mark.parametrize("action", ["run", "evaluate"])
def test_fix145c_results_owner_replacement_after_getreal_blocks_mixed_components(
    action: str,
    data_state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new Results owner cannot retroactively witness the real component's source."""
    tree = _fix145c_tree()
    _fix145c_add_second_dataset(tree)
    original_numerical = tree.numerical
    original_results = fixtures.FNode(
        tag="fix14_datasetless_results", type_id="Results",
        collections={"numerical": original_numerical},
    )
    replacement_results = fixtures.FNode(
        tag="fix14_results_with_datasets", type_id="Results",
        collections={"numerical": original_numerical, "dataset": tree.datasets},
    )
    assert original_results is not replacement_results
    assert not hasattr(original_results, "dataset")
    assert hasattr(replacement_results, "dataset")
    tree.model.collections["result"] = original_results

    state = {"replaced_after_getreal": False}

    def replace_results_owner(_feature: Any) -> None:
        tree.model.collections["result"] = replacement_results
        state["replaced_after_getreal"] = True

    tag = "fix14_results_owner_replacement"
    feature = _Fix145CStandardCrudFeature(
        tag,
        "EvalGlobal",
        real_payload=[[1.25]],
        imag_payload=[[200.0]],
        complex_mode=True,
        after_real=replace_results_owner,
    )
    feature.props.update({"data": "", "expr": ["u"], "unit": ["1"]})
    if data_state == "absent":
        feature.props.pop("data")
    tree.numerical.items[tag] = feature
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": action,
        "path": results._result_path("numerical", tag),
    })

    _fix145c_assert_no_direct_result_payload(result)
    assert result["status"]["engine_error"]["code"] in _FIX145C_BINDING_REFUSALS
    assert state["replaced_after_getreal"] is True
    assert tree.model.collections["result"] is replacement_results
    assert original_results.collections["numerical"] is original_numerical
    assert replacement_results.collections["numerical"] is original_numerical
    assert tree.numerical.items[tag] is feature
    assert feature.real_payload == [[1.25]]
    assert feature.imag_payload == [[200.0]]
    assert audit.method_calls.get("run", 0) == 1
    assert audit.method_calls.get("getReal", 0) == 1
    assert audit.method_calls.get("getImag", 0) == 0
    assert "getImag" not in feature.methods()
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_declared_dataset_accessor_returning_none_refuses_before_numeric_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared but empty dataset accessor is not a node-only witness."""
    tree = _fix145c_tree()

    class NullDatasetResults(fixtures.FNode):
        def __init__(self) -> None:
            super().__init__(
                tag="results_dataset_none", type_id="Results",
                collections={"numerical": tree.numerical},
            )

        def dataset(self, *args: Any) -> None:
            self._guard("dataset", args)
            return None

    tree.model.collections["result"] = NullDatasetResults()
    feature = _Fix145CStandardCrudFeature(
        "fix14_dataset_none", "EvalGlobal", real_payload=[[1.25]],
        imag_payload=[[-9.25]], complex_mode=True,
    )
    feature.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
    tree.numerical.items[feature.tag_] = feature
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", feature.tag_),
    })

    _fix145c_assert_no_direct_result_payload(result)
    assert result["status"]["engine_error"]["code"] == "NATIVE_RESULT_BINDING_UNVERIFIED"
    assert {"run", "isComplex", "getReal", "getImag"}.isdisjoint(feature.methods())
    _fix145c_assert_worker_methods_are_allowlisted(audit)


def test_fix145c_declared_dataset_accessor_api_unsupported_preserves_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed declared Worker call retains API_UNSUPPORTED and UNKNOWN."""
    tree = _fix145c_tree()

    class UnsupportedDatasetResults(fixtures.FNode):
        def __init__(self) -> None:
            super().__init__(
                tag="results_dataset_unsupported", type_id="Results",
                collections={"numerical": tree.numerical},
            )

        def dataset(self, *args: Any) -> None:
            self._guard("dataset", args)
            raise ExecutionContractError(
                "API_UNSUPPORTED", "declared dataset collection is unavailable",
            )

    tree.model.collections["result"] = UnsupportedDatasetResults()
    feature = _Fix145CStandardCrudFeature(
        "fix14_dataset_unsupported", "EvalGlobal", real_payload=[[1.25]],
        imag_payload=[[-9.25]], complex_mode=True,
    )
    feature.props.update({"data": "dset1", "expr": ["u"], "unit": ["1"]})
    tree.numerical.items[feature.tag_] = feature
    audit = _fix145c_start_worker_audit(monkeypatch)

    result = results.result_numerical_manage(tree.worker, "Model", {
        "action": "evaluate",
        "path": results._result_path("numerical", feature.tag_),
    })

    status = result.get("status")
    assert isinstance(status, Mapping), result
    assert status.get("ok") is False, result
    assert status.get("execution_state_unknown") is True, result
    assert status.get("engine_error", {}).get("code") == "API_UNSUPPORTED", result
    assert "data" not in result
    assert "imaginary" not in result
    assert {"run", "isComplex", "getReal", "getImag"}.isdisjoint(feature.methods())
    _fix145c_assert_worker_methods_are_allowlisted(audit)
