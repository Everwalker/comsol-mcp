"""W17: Result System Acceptance and Regression Suite.

Covers:
- Dataset CRUD and lifecycle: dataset.list, dataset.create, dataset.inspect,
  dataset.update, dataset.remove, dataset.solution_indices
- SolutionSpec resolution and index bounds checking (T021)
- Complex field component extraction (preserve, real, imag, abs, phase) (T014)
- Measures and aggregations: global, integral, average, min, max, std, rms,
  and axisymmetric 2*pi*r weighting exactly once (T013)
- Point evaluation and coordinate readback verification (result.at_points)
- Probe / Derived values management (result.numerical_manage) with ephemeral cleanup
- Table management (result.table_manage)
- Field export, large data artifact pagination, and chunk verification (T049)
- Error handling, idempotency, and fail-closed state escalation (T033, T035, T038)
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest

from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp import _g3_results as results
from comsol_mcp import _g3_solver_ops as solver_ops
from comsol_mcp._g3_ops import (
    DISPATCH,
    EFFECTS,
    IMPLEMENTED_OPERATIONS,
    OPERATION_ORIGINS,
    REQUIRES_ISOLATION,
    dispatch,
)


def _result_node_path(collection: str, tag: str) -> dict[str, Any]:
    """Return the typed path used by result/dataset node operations."""
    return {"segments": [{"accessor": "result"}, {"collection": collection, "tag": tag}]}


# ---------------------------------------------------------------------------
# Fake Engine Fixtures for W17 Testing
# ---------------------------------------------------------------------------

class FakeEngineError(RuntimeError):
    def __init__(self, message: str, *, code: str = "ENGINE_CALL_FAILED") -> None:
        super().__init__(message)
        self.code = code
        self.reply = {"ok": False, "code": code, "message": message}
        self.failure = {"code": code, "message": message}


class FEntity:
    def __init__(self, *, unavailable: Sequence[str] = ()) -> None:
        self.unavailable = set(unavailable)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _guard(self, name: str, args: tuple[Any, ...]) -> None:
        self.calls.append((name, args))
        if name in self.unavailable:
            raise FakeEngineError(f"SecurityException: METHOD_REJECTED ({name})", code="METHOD_REJECTED")


class FSelection:
    """Minimal native selection object used by explicit numerical selections."""

    def __init__(self) -> None:
        self._entities: list[int] = []
        self.named_tag: str | None = None
        self.geometry: str | None = None
        self.dimension: int | None = None
        self.inheriting = False

    def set(self, *entities: Any) -> None:
        if len(entities) == 1 and isinstance(entities[0], Sequence) and not isinstance(entities[0], (str, bytes)):
            entities = tuple(entities[0])
        self._entities = [int(value) for value in entities]

    def all(self) -> None:
        self._entities = [1]

    def entities(self) -> list[int]:
        return list(self._entities)

    def geom(self, *args: Any) -> str | None:
        if args:
            self.geometry = str(args[0])
            if len(args) > 1:
                self.dimension = int(args[1])
        return self.geometry

    def dim(self) -> int | None:
        return self.dimension

    def named(self, *args: Any) -> str | None:
        if args:
            self.named_tag = str(args[0])
        return self.named_tag

    def isInheriting(self) -> bool:
        return self.inheriting


class FList(FEntity):
    def __init__(self, *, factory: Any = None, node_type: str = "Fake", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.items: dict[str, Any] = {}
        self.factory = factory
        self.node_type = node_type

    def tags(self) -> list[str]:
        self._guard("tags", ())
        return list(self.items)

    def get(self, tag: str) -> Any:
        self._guard("get", (tag,))
        if tag not in self.items:
            raise FakeEngineError(f"no such tag {tag}")
        return self.items[tag]

    def create(self, tag: str, *args: Any) -> Any:
        self._guard("create", (tag,) + args)
        if tag in self.items:
            raise FakeEngineError(f"tag {tag} already exists")
        node = self.factory(tag, *args) if self.factory else FNode(tag=tag, type_id=str(args[0]) if args else self.node_type)
        self.items[tag] = node
        return node

    def remove(self, tag: str) -> None:
        self._guard("remove", (tag,))
        if tag not in self.items:
            raise FakeEngineError(f"no such tag {tag}")
        del self.items[tag]


class FNode(FEntity):
    def __init__(self, tag: str = "node", type_id: str = "Node", *,
                 props: Mapping[str, Any] | None = None, collections: Mapping[str, Any] | None = None,
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.tag_ = tag
        self.type_id = type_id
        self.props: dict[str, Any] = dict(props or {})
        self.collections: dict[str, Any] = dict(collections or {})

    def tag(self) -> str:
        self._guard("tag", ())
        return self.tag_

    def getType(self) -> str:
        self._guard("getType", ())
        return self.type_id

    def properties(self) -> list[str]:
        self._guard("properties", ())
        return sorted(self.props)

    def getString(self, name: str) -> Any:
        self._guard("getString", (name,))
        return self.props.get(name)

    def set(self, name: str, value: Any) -> None:
        self._guard("set", (name, value))
        self.props[name] = value

    def _collection(self, name: str, args: tuple[Any, ...]) -> Any:
        self._guard(name, args)
        container = self.collections.get(name)
        if container is None:
            raise FakeEngineError(f"node has no collection {name}")
        if args:
            return container.get(str(args[0]))
        return container

    def __getattr__(self, name: str) -> Any:
        collections = self.__dict__.get("collections") or {}
        if name in collections:
            def accessor(*args: Any, _name: str = name) -> Any:
                return self._collection(_name, args)
            return accessor
        raise AttributeError(name)


class FNumericalFeature(FNode):
    def __init__(self, tag: str, type_id: str, *,
                 real_data: Any = None, imag_data: Any = None,
                 is_complex: bool = False, coordinates: Any = None,
                 fail_cleanup: bool = False, **kwargs: Any) -> None:
        super().__init__(tag=tag, type_id=type_id, **kwargs)
        self.real_data = real_data
        self.imag_data = imag_data
        self.is_complex_flag = is_complex
        self.coordinates = coordinates
        self.fail_cleanup = fail_cleanup
        self.selection_node = FSelection()
        self.selection = lambda: self.selection_node

    def run(self) -> None:
        self._guard("run", ())

    def getStringArray(self, name: str) -> list[str]:
        self._guard("getStringArray", (name,))
        if name == "expr":
            expressions = self.props.get("expr", [])
            if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes)):
                return [str(expression) for expression in expressions]
            return [str(expressions)] if expressions is not None else []
        if name == "unit":
            expressions = self.props.get("expr", [])
            count = len(expressions) if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes)) else 1
            rows = list(expressions) if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes)) else [expressions]
            return [
                "1" if str(expression).strip() == "1" or "arg(" in str(expression) else "K"
                for expression in rows[:count]
            ]
        return []

    def getInt(self, name: str) -> int:
        self._guard("getInt", (name,))
        return int(self.props[name])

    def getString(self, name: str) -> str | None:
        self._guard("getString", (name,))
        value = self.props.get(name)
        return str(value) if value is not None else None

    def isComplex(self, *args: Any) -> bool:
        self._guard("isComplex", args)
        return self.is_complex_flag

    def _single_expression_solution_rows(self, values: Any) -> Any:
        expressions = self.props.get("expr", [])
        expression_count = (
            len(expressions)
            if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes))
            else 1
        )
        if (expression_count != 1 or not isinstance(values, Sequence)
                or isinstance(values, (str, bytes)) or len(values) < 2):
            return values
        rows = list(values)
        if all(
            isinstance(row, Sequence) and not isinstance(row, (str, bytes))
            and len(row) == 1
            and not isinstance(row[0], Sequence)
            for row in rows
        ):
            # COMSOL getReal/getImag rows are expressions and columns are
            # solution numbers. A one-expression 3x1 fixture is a column
            # encoded backwards; return the native 1x3 matrix.
            return [[row[0] for row in rows]]
        return values

    def _standard_double_rows(self, values: Any, outer: Any) -> list[list[Any]]:
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            return [[values]]
        if not values:
            return []
        if self.type_id == "EvalPoint":
            # EvalPoint rows are points, not expressions. Keep the documented
            # point-by-solution matrix orientation, including singleton columns.
            return [
                list(row) if isinstance(row, Sequence) and not isinstance(row, (str, bytes))
                else [row]
                for row in values
            ]
        if not isinstance(values[0], Sequence) or isinstance(values[0], (str, bytes)):
            expressions = self.props.get("expr", [])
            expression_count = len(expressions) if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes)) else 1
            return [[value] for value in values] if len(values) == expression_count else [list(values)]

        expression_rows: list[Any] = list(values)
        if (expression_rows[0] and isinstance(expression_rows[0][0], Sequence)
                and not isinstance(expression_rows[0][0], (str, bytes))
                and expression_rows[0][0]
                and isinstance(expression_rows[0][0][0], Sequence)
                and not isinstance(expression_rows[0][0][0], (str, bytes))):
            outer_index = outer - 1 if type(outer) is int and outer > 0 else 0
            expression_rows = [row[outer_index] for row in expression_rows]

        expression_rows = self._single_expression_solution_rows(expression_rows)
        if not expression_rows:
            return []

        if (expression_rows[0] and isinstance(expression_rows[0][0], Sequence)
                and not isinstance(expression_rows[0][0], (str, bytes))):
            native_rows: list[list[Any]] = []
            for expression_row in expression_rows:
                native_row = []
                for value in expression_row:
                    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                        if len(value) != 1:
                            raise AssertionError(
                                "a standard spatial numerical feature must return one value per solution"
                            )
                        value = value[0]
                    native_row.append(value)
                native_rows.append(native_row)
            return native_rows

        # A two-dimensional input is already the native Java double[][]:
        # expression rows and solution columns.
        return [list(row) if isinstance(row, Sequence) and not isinstance(row, (str, bytes)) else [row]
                for row in expression_rows]

    def getData(self) -> Any:
        self._guard("getData", ())
        if self.type_id not in {"Eval", "Global", "Interp"}:
            raise FakeEngineError("getData is unavailable on a standard NumericalFeature", code="API_UNSUPPORTED")
        values = self.real_data
        expr = self.props.get("expr")
        expression_count = len(expr) if isinstance(expr, Sequence) and not isinstance(expr, (str, bytes)) else 1
        if "coord" in self.props:
            point_count = len(self.props["coord"][0]) if self.props["coord"] else 0
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                point_values = list(values)
                inner_count = len(point_values) or 1
            else:
                point_values = [values for _ in range(point_count)]
                inner_count = 3
            return [[list(point_values) for _ in range(inner_count)]]
        if expression_count > 1 and isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            expression_rows: list[Any] = []
            inner_count = len(values) or 1
            for row in values:
                if isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                    row_values = list(row)
                    if len(row_values) == inner_count:
                        expression_rows.append(row_values)
                    elif len(row_values) == 1:
                        expression_rows.append(row_values * inner_count)
                    else:
                        expression_rows.append([row_values[0] for _ in range(inner_count)])
                else:
                    expression_rows.append([row for _ in range(inner_count)])
            return expression_rows
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            return [list(values)]
        return [[values for _ in range(3)]]

    def getReal(self, *args: Any) -> Any:
        self._guard("getReal", args)
        if self.type_id not in {"Eval", "Global", "Interp"}:
            return self._standard_double_rows(
                self.real_data, args[-1] if args else None,
            )
        if len(args) == 2:
            values = self.real_data
            expr = self.props.get("expr")
            expression_count = len(expr) if isinstance(expr, Sequence) and not isinstance(expr, (str, bytes)) else 1
            if expression_count > 1 and isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                inner_count = len(values) or 1
                rows: list[Any] = []
                for row in values:
                    if isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                        row_values = list(row)
                        scalar = row_values[0] if row_values else 0.0
                        if isinstance(scalar, Sequence) and not isinstance(scalar, (str, bytes)):
                            scalar = list(scalar)[0] if list(scalar) else 0.0
                        rows.append([scalar for _ in range(inner_count)])
                    else:
                        rows.append([row for _ in range(inner_count)])
                return rows
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                if values and isinstance(values[0], Sequence) and not isinstance(values[0], (str, bytes)):
                    return self._single_expression_solution_rows(values)
                return [list(values)]
            inner_count = 3
            return [[values for _ in range(inner_count)]]
        return self._single_expression_solution_rows(self.real_data)

    def getImag(self, *args: Any) -> Any:
        self._guard("getImag", args)
        if self.type_id not in {"Eval", "Global", "Interp"}:
            return self._standard_double_rows(
                self.imag_data, args[-1] if args else None,
            )
        if len(args) == 1:
            values = self.imag_data
            expr = self.props.get("expr")
            expression_count = len(expr) if isinstance(expr, Sequence) and not isinstance(expr, (str, bytes)) else 1
            if expression_count > 1 and isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                inner_count = len(values) or 1
                rows: list[Any] = []
                for row in values:
                    if isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                        row_values = list(row)
                        scalar = row_values[0] if row_values else 0.0
                        if isinstance(scalar, Sequence) and not isinstance(scalar, (str, bytes)):
                            scalar = list(scalar)[0] if list(scalar) else 0.0
                        rows.append([scalar for _ in range(inner_count)])
                    else:
                        rows.append([row for _ in range(inner_count)])
                return rows
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                if values and isinstance(values[0], Sequence) and not isinstance(values[0], (str, bytes)):
                    return self._single_expression_solution_rows(values)
                return [list(values)]
            inner_count = 3
            return [[values for _ in range(inner_count)]]
        return self._single_expression_solution_rows(self.imag_data)

    def getImagData(self) -> Any:
        self._guard("getImagData", ())
        if self.type_id not in {"Eval", "Global", "Interp"}:
            raise FakeEngineError("getImagData is unavailable on a standard NumericalFeature", code="API_UNSUPPORTED")
        values = self.imag_data
        expr = self.props.get("expr")
        expression_count = len(expr) if isinstance(expr, Sequence) and not isinstance(expr, (str, bytes)) else 1
        if "coord" in self.props:
            point_count = len(self.props["coord"][0]) if self.props["coord"] else 0
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                point_values = list(values)
                inner_count = len(point_values) or 1
            else:
                point_values = [values for _ in range(point_count)]
                inner_count = 3
            return [[list(point_values) for _ in range(inner_count)]]
        if expression_count > 1 and isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            expression_rows: list[Any] = []
            inner_count = len(values) or 1
            for row in values:
                if isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                    row_values = list(row)
                    if len(row_values) == inner_count:
                        expression_rows.append(row_values)
                    elif len(row_values) == 1:
                        expression_rows.append(row_values * inner_count)
                    else:
                        expression_rows.append([row_values[0] for _ in range(inner_count)])
                else:
                    expression_rows.append([row for _ in range(inner_count)])
            return expression_rows
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            return [list(values)]
        return [[values for _ in range(3)]]

    def getCoordinates(self) -> Any:
        self._guard("getCoordinates", ())
        return self.coordinates

    def getCoordinatesShape(self) -> dict[str, Any]:
        self._guard("getCoordinatesShape", ())
        if not isinstance(self.coordinates, Sequence) or not self.coordinates:
            return {"shape": [0, 0], "point_count": 0}
        point_count = len(self.coordinates[0]) if isinstance(self.coordinates[0], Sequence) else 1
        return {"shape": [len(self.coordinates), point_count], "point_count": point_count}

    def setInterpolationCoordinates(self, coords: Any) -> None:
        self._guard("setInterpolationCoordinates", (coords,))
        self.props["coord"] = coords


class FTableFeature(FNode):
    def __init__(self, tag: str, type_id: str = "Table", **kwargs: Any) -> None:
        super().__init__(tag=tag, type_id=type_id, **kwargs)
        self.table_data: list[list[float]] = []
        self.headers: list[str] = []

    def getColumnHeaders(self) -> list[str]:
        self._guard("getColumnHeaders", ())
        return self.headers

    def getTableData(self) -> list[list[float]]:
        self._guard("getTableData", ())
        return self.table_data

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return False

    def setTableData(self, data: list[list[float]]) -> None:
        self._guard("setTableData", (data,))
        self.table_data = list(data)

    def clearTableData(self) -> None:
        self._guard("clearTableData", ())
        self.table_data.clear()


class FWiredTree:
    """Configurable fake model environment for W17 acceptance verification."""

    def __init__(self, *, sdim: int = 3, is_axisymmetric: bool = False,
                 numerical_real: Any = 42.0, numerical_imag: Any = None,
                 is_complex: bool = False, fail_numerical_remove: bool = False,
                 native_expression_units: Mapping[str, str] | None = None,
                 weight_minimum: Any = None) -> None:
        self.fail_numerical_remove = fail_numerical_remove
        self.native_expression_units = dict(native_expression_units or {})
        self.weight_minimum = weight_minimum

        # Geometry
        self.geom = FNode(tag="geom1", type_id="GeomSequence",
                          props={"lengthUnit": "m", "getSDim": sdim, "axisymmetric": is_axisymmetric})
        self.geom.getSDim = lambda *args: self.geom._guard("getSDim", args) or sdim
        self.geom.lengthUnit = lambda *args: self.geom._guard("lengthUnit", args) or "m"
        self.geom.isAxisymmetric = lambda *args: self.geom._guard("isAxisymmetric", args) or is_axisymmetric
        # COMSOL 6.4 GeomSequence publishes getNEntities(): the number of
        # geometric entities per entity dimension (Programming Reference,
        # Geometric Entity Counters).  The adapter's all-entity ROI coverage
        # proof reads it; this fake publishes one entity per level, matching
        # FSelection.all() == [1].
        self.geom.getNEntities = (
            lambda *args: self.geom._guard("getNEntities", args) or [1] * (sdim + 1))

        # Component
        self.component = FNode(tag="comp1", type_id="Component",
                               collections={"geom": FList(node_type="GeomSequence")})
        self.component.collections["geom"].items["geom1"] = self.geom
        self.component.geom = lambda *args: self.component._collection("geom", args)

        # Solver and Study
        self.solver = FNode(tag="sol1", type_id="SolverSequence",
                            props={"getPVals": [0.0, 0.1, 0.2],
                                   "getParamNames": ["p1", "p2"], "getParamVals": [[1.0, 2.0], [10.0, 20.0]]})
        # ``SolverSequence.study()`` is a *method* on the live engine
        # (``model.sol("sol1").study()`` -> ``"std1"``); the fake deliberately
        # does not publish it as a ``getString`` property, because the pre-fix
        # implementation read it that way and then classified every dataset as
        # steady, publishing no time axis for a solved transient solution.
        self.solver.study = lambda *args: self.solver._guard("study", args) or "std1"
        self.solver.getParamNames = lambda *args: self.solver._guard("getParamNames", args) or self.solver.props["getParamNames"]
        self.solver.getParamVals = lambda *args: self.solver._guard("getParamVals", args) or self.solver.props["getParamVals"]

        # SolutionInfo route (§4/F04): dataset.solution_indices reads the real
        # outer/inner axes through SolverSequence.getSolutioninfo(), so the fake
        # exposes the matching mapping and unit accessors. Supplemental
        # SolverSequence metadata below cannot certify a refused mapping.
        self.solution_info = FNode(tag="solutioninfo", type_id="SolutionInfo",
                                   props={"getOuterSolnum": [1], "getMaxInner": 3,
                                          "getLevelNames": ["outer", "inner"]})
        self.solution_info.getOuterSolnum = lambda *args: self.solution_info._guard("getOuterSolnum", args) or self.solution_info.props["getOuterSolnum"]
        self.solution_info.getMaxInner = lambda *args: self.solution_info._guard("getMaxInner", args) or self.solution_info.props["getMaxInner"]
        self.solution_info.getLevelNames = lambda *args: self.solution_info._guard("getLevelNames", args) or self.solution_info.props["getLevelNames"]
        def _inner_count() -> int:
            configured = int(self.solution_info.props["getMaxInner"])
            values = numerical_real
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                return len(values) if values else configured
            return configured

        # Direct SolverSequence observations supplement SolutionInfo; they do
        # not substitute for its outer/inner mapping. Keep the documented
        # no-argument time-vector and one-based parameter-row overloads apart.
        self.solver.getSequenceType = lambda: self.solver._guard("getSequenceType", ()) or "SolverSequence"
        self.solver.isAttached = lambda: self.solver._guard("isAttached", ()) or True
        self.solver.getSize = lambda: self.solver._guard("getSize", ()) or [100, _inner_count()]
        self.solver.getSizeMulti = lambda: self.solver._guard("getSizeMulti", ()) or [1, _inner_count()]
        self.solver.getPNames = lambda: self.solver._guard("getPNames", ()) or ["p1", "p2", "t"]

        def _parameter_values(solnum: int | None = None) -> list[float]:
            self.solver._guard("getPVals", () if solnum is None else (solnum,))
            if solnum is None:
                return list(self.solver.props["getPVals"])
            if type(solnum) is not int or not 1 <= solnum <= _inner_count():
                raise FakeEngineError("Unknown_solution")
            return [1.0, 2.0, (solnum - 1) * 0.1]

        def _imaginary_parameter_values(solnum: int) -> list[float]:
            self.solver._guard("getPValsImag", (solnum,))
            if type(solnum) is not int or not 1 <= solnum <= _inner_count():
                raise FakeEngineError("Unknown_solution")
            return [0.0, 0.0, 0.0]

        def _solnums(outer: int, strict: bool) -> list[int]:
            self.solution_info._guard("getSolnum", (outer, strict))
            if type(outer) is not int or outer not in self.solution_info.props["getOuterSolnum"]:
                raise FakeEngineError("Unknown_solution")
            return list(range(1, _inner_count() + 1))

        self.solver.getPVals = _parameter_values
        self.solver.getPValsImag = _imaginary_parameter_values
        self.solution_info.getSolnum = _solnums
        self.solution_info.getLevels = lambda: (
            self.solution_info._guard("getLevels", ()) or len(self.solution_info.props["getLevelNames"])
        )
        self.solution_info.getUnit = lambda name: (
            self.solution_info._guard("getUnit", (name,)) or {"p1": "1", "p2": "1", "t": "s"}[name]
        )
        self.solution_info.getPNames = lambda pairs: (
            self.solution_info._guard("getPNames", (pairs,))
            or [["p1", "p2", "t"] for _ in pairs]
        )
        self.solution_info.getPvals = lambda pairs: (
            self.solution_info._guard("getPvals", (pairs,))
            or [[1.0, 2.0, (float(pair[1]) - 1.0) * 0.1] for pair in pairs]
        )
        self.solution_info.getUnits = lambda pairs: (
            self.solution_info._guard("getUnits", (pairs,))
            or [["1", "1", "s"] for _ in pairs]
        )
        self.solver.getSolutioninfo = lambda *args: self.solver._guard("getSolutioninfo", args) or self.solution_info

        self.study_step = FNode(tag="time", type_id="Transient", props={"tlist": "range(0,0.1,0.2)", "tunit": "s"})
        self.study_features = FList(node_type="StudyFeature")
        self.study_features.items["time"] = self.study_step

        self.study = FNode(tag="std1", type_id="Study", collections={"feature": self.study_features})
        self.study.feature = lambda *args: self.study._collection("feature", args)

        # Datasets
        self.dataset_list = FList(node_type="Dataset")
        self.dset1 = FNode(tag="dset1", type_id="Solution",
                           props={"solution": "sol1", "data": "sol1", "comp": "comp1", "geom": "geom1"})
        self.dataset_list.items["dset1"] = self.dset1

        # Numerical Features
        def numerical_factory(tag: str, *args: Any) -> Any:
            feat_type = str(args[0]) if args else "EvalGlobal"
            feature_values = (
                self.weight_minimum
                if feat_type in {"MinLine", "MinSurface", "MinVolume"} and self.weight_minimum is not None
                else numerical_real
            )
            feature_imag = numerical_imag
            if (feat_type not in {"Eval", "Global", "Interp"}
                    and not isinstance(feature_values, Sequence)):
                # Standard NumericalFeature double[][] reads return one row
                # per expression and one column per stored solution.
                feature_values = [[feature_values for _ in range(_inner_count())]]
                if feature_imag is not None and not isinstance(feature_imag, Sequence):
                    feature_imag = [[feature_imag for _ in range(_inner_count())]]
            feature_rule_props = {}
            if feat_type in {"MinLine", "MinSurface", "MinVolume"}:
                feature_rule_props = {"points": "lagrange", "intorder": 4}
            elif feat_type in {"IntLine", "IntSurface", "IntVolume"}:
                feature_rule_props = {"method": "auto", "intorderactive": "off", "intorder": 4}
            return FNumericalFeature(
                tag=tag, type_id=feat_type,
                real_data=feature_values, imag_data=feature_imag,
                is_complex=is_complex, coordinates=[[0.0, 0.01], [0.0, 0.01], [0.0, 0.01]],
                props=(
                    {
                        **({"intvolume": "off", "intsurface": "off"} if is_axisymmetric else {}),
                        **feature_rule_props,
                    }
                ),
                fail_cleanup=self.fail_numerical_remove,
            )

        self.numerical_list = FList(factory=numerical_factory, node_type="Numerical")

        # Override remove on numerical_list to test cleanup failure
        orig_num_remove = self.numerical_list.remove
        def num_remove(tag: str) -> None:
            if self.fail_numerical_remove:
                raise FakeEngineError("Failed to remove numerical feature from server", code="CLEANUP_FAILED")
            orig_num_remove(tag)
        self.numerical_list.remove = num_remove

        # Tables
        self.table_list = FList(factory=lambda tag, *args: FTableFeature(tag=tag), node_type="Table")

        # Results Root
        self.results = FNode(
            tag="result", type_id="Results",
            collections={
                "dataset": self.dataset_list,
                "numerical": self.numerical_list,
                "table": self.table_list,
            }
        )
        self.results.dataset = lambda *args: self.results._collection("dataset", args)
        self.results.numerical = lambda *args: self.results._collection("numerical", args)
        self.results.table = lambda *args: self.results._collection("table", args)

        # Model Root
        self.model = FNode(
            tag="Model", type_id="ModelNode",
            collections={
                "result": self.results,
                "component": FList(node_type="Component"),
                "modelNode": FList(node_type="ModelNode"),
                "sol": FList(node_type="SolverSequence"),
                "study": FList(node_type="Study"),
            }
        )
        self.model.result = lambda *args: self.results
        self.model.collections["component"].items["comp1"] = self.component
        self.model.component = lambda *args: self.model._collection("component", args)
        self.model.collections["modelNode"].items["comp1"] = self.component
        self.model.modelNode = lambda *args: self.model._collection("modelNode", args)
        self.model.collections["sol"].items["sol1"] = self.solver
        self.model.sol = lambda *args: self.model._collection("sol", args)
        self.model.collections["study"].items["std1"] = self.study
        self.model.study = lambda *args: self.model._collection("study", args)
        self.parameter_node = FNode(tag="param", type_id="ParameterList")
        def evaluate_unit(expression: str) -> str:
            if expression not in self.native_expression_units:
                raise FakeEngineError("expression unit is unavailable")
            return self.native_expression_units[expression]
        self.parameter_node.evaluateUnit = evaluate_unit
        self.model.param = lambda *args: self.parameter_node

    @property
    def worker(self) -> Any:
        class FClient:
            def __init__(self, m: FNode) -> None:
                self.m = m
            def model(self, tag: str) -> FNode:
                return self.m

        class FWorker:
            def __init__(self, m: FNode) -> None:
                self._client = FClient(m)
            def client(self) -> FClient:
                return self._client

        return FWorker(self.model)


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

def test_w17_operations_catalog_effects_and_dispatch() -> None:
    """Check that all 12 W17 operations are registered with the catalog effects."""
    expected_effects = {
        "dataset.list": "READ",
        "dataset.create": "WRITE",
        "dataset.inspect": "READ",
        "dataset.update": "WRITE",
        "dataset.remove": "WRITE",
        "dataset.solution_indices": "READ",
        "result.evaluate": "EVALUATE",
        "result.at_points": "EVALUATE",
        "result.sample_path": "EVALUATE",
        "result.numerical_manage": "DYNAMIC",
        "result.table_manage": "DYNAMIC",
        "result.field_export": "FILE_WRITE",
    }
    for op_id, effect in expected_effects.items():
        assert op_id in results.OPERATIONS
        assert op_id in IMPLEMENTED_OPERATIONS
        assert OPERATION_ORIGINS[op_id] == "_g3_results"
        assert EFFECTS[op_id] == effect
        assert DISPATCH[op_id] is results.OPERATIONS[op_id]


def test_dataset_crud_lifecycle() -> None:
    """Test full CRUD lifecycle on dataset nodes."""
    tree = FWiredTree()
    worker = tree.worker

    # 1. list
    data = dispatch("dataset.list", worker, "Model", {})
    assert data["count"] == 1
    assert "dset1" in data["tags"]
    assert data["datasets"][0]["type_id"] == "Solution"
    assert data["datasets"][0]["solution"] == "sol1"

    # 2. create CutPoint3D
    create_res = dispatch("dataset.create", worker, "Model", {
        "tag": "cpt1",
        "type_id": "CutPoint3D",
        "definition": {"data": "dset1", "pointx": 0.005, "pointy": 0.005, "pointz": 0.0025},
    })
    assert create_res["created"] is True
    assert create_res["tag"] == "cpt1"
    assert "cpt1" in tree.dataset_list.tags()

    # 3. create with duplicate tag -> TAG_CONFLICT
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("dataset.create", worker, "Model", {
            "tag": "cpt1",
            "type_id": "CutPoint3D",
            "definition": {},
        })
    assert exc_info.value.code == "TAG_CONFLICT"

    # 4. create with unsupported type -> API_UNSUPPORTED
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("dataset.create", worker, "Model", {
            "tag": "invalid1",
            "type_id": "NonExistentDatasetType",
            "definition": {},
        })
    assert exc_info.value.code == "API_UNSUPPORTED"

    # 5. inspect
    inspect_res = dispatch("dataset.inspect", worker, "Model", {
        "path": {"segments": [{"accessor": "result"}, {"collection": "dataset", "tag": "cpt1"}]},
    })
    assert inspect_res["tag"] == "cpt1"
    assert inspect_res["type_id"] == "CutPoint3D"
    assert inspect_res["properties"]["pointx"] == 0.005

    # 6. inspect non-existent dataset -> NODE_NOT_FOUND
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("dataset.inspect", worker, "Model", {"path": _result_node_path("dataset", "nonexistent_dset")})
    assert exc_info.value.code == "NODE_NOT_FOUND"

    # 7. update
    update_res = dispatch("dataset.update", worker, "Model", {
        "path": _result_node_path("dataset", "cpt1"),
        "definition": {"pointx": 0.008},
    })
    assert any(step.get("property") == "pointx" for step in update_res["applied"])
    assert update_res["readback"]["properties"][0]["value"] == 0.008

    # 8. remove
    remove_res = dispatch("dataset.remove", worker, "Model", {"path": _result_node_path("dataset", "cpt1")})
    assert remove_res["removed"] is True
    assert remove_res["verified_removed"] is True
    assert "cpt1" not in tree.dataset_list.tags()

    # 9. remove non-existent dataset -> NODE_NOT_FOUND
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("dataset.remove", worker, "Model", {"path": _result_node_path("dataset", "cpt1")})
    assert exc_info.value.code == "NODE_NOT_FOUND"


def test_dataset_solution_indices() -> None:
    """Test reading inner/outer parameter indices and time values."""
    tree = FWiredTree()
    worker = tree.worker

    data = dispatch("dataset.solution_indices", worker, "Model", {"path": "dset1"})
    assert data["binding_complete"] is True
    assert data["solution"] == "sol1"
    assert data["time_values"] == [0.0, 0.1, 0.2]
    assert data["time_axis_source"] == "stored output times from SolverSequence.getPVals()"
    assert data["study"] == "std1"
    assert data["inner_indices"] == [1, 2, 3]
    assert "p1" in data["parameters"]
    # W26 consumes the exact per-pair SolutionInfo metadata.  Verify that the
    # production producer keeps transient time names and units through its
    # wire payload instead of relying on the legacy getPVals time vector.
    assert data["parameters"]["by_pair"]["1:2"] == {
        "names": ["p1", "p2", "t"], "values": [1.0, 2.0, 0.1],
        "units": ["1", "1", "s"], "solnum": 2,
    }
    inspected = solver_ops.solver_solution_inspect(tree.worker, "Model", {
        "solution": {"dataset": "dset1", "time": [{"value": 0.1, "unit": "s"}]},
    })
    assert inspected["selection_status"] == "MATCHED"
    assert inspected["selected_pairs"] == [{"outer": 1, "inner": 2, "solnum": 2}]

    # The associated study is read through the engine's ``study()`` method; a
    # solution that only publishes that method must still yield its stored times.
    refused = {entry.get("method") for entry in data["read_errors"]}
    assert "study" not in refused, data["read_errors"]

    # Unbound dataset
    unbound_dset = FNode(tag="dset_unbound", type_id="Solution", props={})
    tree.dataset_list.items["dset_unbound"] = unbound_dset
    with pytest.raises(PreWriteRefusal) as refusal_info:
        dispatch("dataset.solution_indices", worker, "Model", {"path": "dset_unbound"})

    refusal = refusal_info.value
    assert refusal.code == "DATASET_BINDING_INCOMPLETE"
    assert refusal.stage == "validation"
    assert refusal.details["binding_complete"] is False
    assert refusal.details["solution"] is None
    assert refusal.details["solution_count"] is None
    assert refusal.details["solution_count_status"] == "UNAVAILABLE"
    original_binding_error = {
        "code": "PROPERTY_MISSING",
        "message": "required property 'solution' is not published",
        "path": "dataset:dset_unbound.solution",
    }
    assert refusal.details["binding_error"] == original_binding_error
    assert refusal.details["dataset_binding"]["error"] == original_binding_error
    assert any(error["code"] == "SOLUTION_NOT_FOUND" for error in refusal.details["read_errors"])


def test_solution_inspect_does_not_infer_time_unit_from_unitted_solutioninfo_rows() -> None:
    tree = FWiredTree()
    tree.solution_info.getUnits = lambda pairs: (
        tree.solution_info._guard("getUnits", (pairs,))
        or [["1", "1", None] for _ in pairs]
    )
    inspected = solver_ops.solver_solution_inspect(tree.worker, "Model", {
        "solution": {"dataset": "dset1", "time": [{"value": 0.1, "unit": "s"}]},
    })
    assert inspected["selection_status"] == "UNVERIFIED"
    assert inspected["selected_pairs"] == []
    assert any("exact named, unit-bearing SolutionInfo value" in reason
               for reason in inspected["selection_unresolved"])


def test_solution_indices_never_invents_an_axis_when_the_engine_refuses_it() -> None:
    """§4/F04: a refused SolutionInfo read must not become ``outer_indices=[1]``.

    The pre-fix code returned ``binding_complete: True`` with a hardcoded
    ``outer_indices = [1]`` while both SolutionInfo calls were refused by the
    worker allow-list and the exception was swallowed, so the response claimed
    metadata it had never read.
    """
    tree = FWiredTree()
    tree.solver.unavailable.add("getSolutioninfo")

    data = dispatch("dataset.solution_indices", tree.worker, "Model", {"path": "dset1"})

    assert data["outer_indices"] == []
    assert data["inner_indices"] == []
    assert data["axis_metadata_complete"] is False
    refused = {entry["method"]: entry for entry in data["read_errors"]}
    assert "getSolutioninfo" in refused
    # The refusal is reported as an allow-list gap, never converted into a value.
    assert refused["getSolutioninfo"]["allowlist_entry_required"] == "getSolutioninfo"
    assert data["parameters_complete"] is False


def test_solution_indices_reads_the_outer_axis_from_the_engine() -> None:
    """The outer axis is engine-driven: two stored outer solutions appear as [1, 2]."""
    tree = FWiredTree()
    tree.solution_info.props["getOuterSolnum"] = [1, 2]
    tree.solution_info.props["getMaxInner"] = 2

    data = dispatch("dataset.solution_indices", tree.worker, "Model", {"path": "dset1"})

    assert data["outer_indices"] == [1, 2]
    assert data["inner_indices"] == [1, 2]
    assert data["axis_metadata_complete"] is True
    assert data["level_names"] == ["outer", "inner"]
    assert data["read_errors"] == []
    observed_methods = {name for name, _args in tree.solver.calls}
    assert {"getSequenceType", "isAttached", "getSize", "getSizeMulti", "getPNames"} <= observed_methods
    assert tree.solver.getPVals() == [0.0, 0.1, 0.2]
    assert tree.solver.getPVals(2) == [1.0, 2.0, 0.1]
    assert tree.solver.getPValsImag(2) == [0.0, 0.0, 0.0]
    with pytest.raises(FakeEngineError, match="Unknown_solution"):
        tree.solution_info.getSolnum(99, True)


def test_result_evaluate_complex_field_modes() -> None:
    """T014: Complex field evaluation with preserve, real, imag, abs, phase."""
    # z = 3.0 + 4.0i: abs = 5.0, phase = atan2(4, 3) ~ 0.927295 rad
    real_field = [[3.0, 6.0], [9.0, 12.0]]
    imag_field = [[4.0, 8.0], [12.0, 16.0]]
    tree = FWiredTree(numerical_real=real_field, numerical_imag=imag_field, is_complex=True)
    worker = tree.worker

    base_spec = {
        "expressions": ["Ez"],
        "solution": {"dataset": "dset1"},
        "aggregate": "none",
    }

    # 1. preserve mode (default for complex field)
    pres_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "complex_mode": "preserve"},
    })
    assert pres_res["is_complex"] is True
    assert pres_res["complex_mode"] == "preserve"
    assert pres_res["values"][0][0][0][0] == {"real": 3.0, "imag": 4.0}
    assert pres_res["values"][0][0][0][1] == {"real": 6.0, "imag": 8.0}

    # 2. real mode
    real_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "complex_mode": "real"},
    })
    assert real_res["values"][0][0][0][0] == 3.0

    # 3. imag mode
    imag_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "complex_mode": "imag"},
    })
    assert imag_res["values"][0][0][0][0] == 4.0

    # 4. abs mode
    abs_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "complex_mode": "abs"},
    })
    assert abs_res["values"][0][0][0][0] == 5.0
    assert abs_res["values"][0][0][0][1] == 10.0

    # 5. phase mode
    phase_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "complex_mode": "phase"},
    })
    expected_phase = math.atan2(4.0, 3.0)
    assert math.isclose(phase_res["values"][0][0][0][0], expected_phase, rel_tol=1e-7)

    # 6. Mathematical Consistency Verification
    r00 = real_res["values"][0][0][0][0]
    i00 = imag_res["values"][0][0][0][0]
    a00 = abs_res["values"][0][0][0][0]
    p00 = phase_res["values"][0][0][0][0]
    # abs^2 == real^2 + imag^2
    assert math.isclose(a00 ** 2, r00 ** 2 + i00 ** 2, rel_tol=1e-7)
    # real == abs * cos(phase)
    assert math.isclose(r00, a00 * math.cos(p00), rel_tol=1e-7)
    # imag == abs * sin(phase)
    assert math.isclose(i00, a00 * math.sin(p00), rel_tol=1e-7)


def test_strict_metric_evaluate_reads_back_transient_selection_and_solution_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the strict adapter path with the synthetic engine fixture only."""
    tree = FWiredTree(numerical_real=42.0)
    arguments = {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "integral",
            "complex_mode": "real",
            "selection": {
                "kind": "explicit", "component": "comp1", "geometry": "geom1",
                "entity_dimension": 3, "entities": [1, 2],
            },
            "storage": "inline",
        }
    }

    result = results.result_evaluate(
        tree.worker, "Model", arguments, strict_metric_evidence=True
    )
    evidence = result["strict_metric_evidence"]
    assert evidence["status"] == "VERIFIED"
    assert evidence["selection_membership_identical"] is True
    assert {row["role"] for row in evidence["selection_features"]} == {"primary", "selection_guard"}
    assert all(row["entities"] == [1, 2] for row in evidence["selection_features"])
    assert evidence["selected_solution_pairs"] == [
        {"outer": 1, "inner": index, "solnum": index} for index in (1, 2, 3)
    ]
    assert evidence["expression_unit_readback"] == {"T": "K"}

    # A native selection getter that reports different membership must fail
    # closed even when the requested explicit list itself is well-formed.
    monkeypatch.setattr(FSelection, "entities", lambda self: [1])
    numeric_reads = []

    def unexpected_numeric_read(self: FNumericalFeature, *args: Any) -> Any:
        numeric_reads.append((self.tag_, args))
        raise AssertionError("mismatched membership reached a numerical getter")

    monkeypatch.setattr(FNumericalFeature, "getData", unexpected_numeric_read)
    monkeypatch.setattr(FNumericalFeature, "getReal", unexpected_numeric_read)
    refused_tree = FWiredTree(numerical_real=42.0)
    with pytest.raises(ExecutionContractError, match="transient feature geometry/dimension/named/membership/inheritance differs") as exc_info:
        results.result_evaluate(
            refused_tree.worker,
            "Model",
            arguments,
            strict_metric_evidence=True,
        )
    assert exc_info.value.code == "SELECTION_READBACK_MISMATCH"
    assert numeric_reads == []
    assert refused_tree.numerical_list.tags() == []


@pytest.mark.parametrize("fault", ["geometry", "dimension"])
def test_strict_metric_rejects_selection_identity_drift_before_numeric_read(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    tree = FWiredTree(numerical_real=42.0)
    original_geom = FSelection.geom
    if fault == "geometry":
        def wrong_geometry(self: FSelection, *args: Any) -> str | None:
            return original_geom(self, *args) if args else "other_geometry"
        monkeypatch.setattr(FSelection, "geom", wrong_geometry)
    else:
        monkeypatch.setattr(FSelection, "dim", lambda self: 2)
    numeric_reads = []

    def unexpected_numeric_read(self: FNumericalFeature, *args: Any) -> Any:
        numeric_reads.append((self.tag_, args))
        raise AssertionError("mismatched selection identity reached a numerical getter")

    monkeypatch.setattr(FNumericalFeature, "getData", unexpected_numeric_read)
    monkeypatch.setattr(FNumericalFeature, "getReal", unexpected_numeric_read)
    with pytest.raises(ExecutionContractError, match="transient feature geometry/dimension/named/membership/inheritance differs") as exc_info:
        results.result_evaluate(tree.worker, "Model", {"spec": {
            "expressions": ["T"], "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "integral", "complex_mode": "real", "storage": "inline",
            "selection": {"kind": "explicit", "component": "comp1", "geometry": "geom1",
                          "entity_dimension": 3, "entities": [1, 2]},
        }}, strict_metric_evidence=True)
    assert exc_info.value.code == "SELECTION_READBACK_MISMATCH"
    assert numeric_reads == []
    assert tree.numerical_list.tags() == []


def test_strict_weighted_metric_keeps_global_unit_readback_out_of_roi_scope_and_cleans_up() -> None:
    tree = FWiredTree(native_expression_units={"w": "1"}, weight_minimum=0.5)
    arguments = {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "average",
            "complex_mode": "real",
            "weight_expression": "w",
            "selection": {
                "kind": "explicit", "component": "comp1", "geometry": "geom1",
                "entity_dimension": 3, "entities": [1, 2],
            },
            "storage": "inline",
        }
    }

    result = results.result_evaluate(tree.worker, "Model", arguments, strict_metric_evidence=True)
    weight = result["strict_metric_evidence"]["weight_validation"]
    assert result["status"]["ok"] is True
    assert weight["status"] == "UNVERIFIED"
    assert weight["unit_evidence"]["status"] == "UNVERIFIED"
    assert weight["unit_evidence"]["global_parameter_context_unit_readback"] == {
        "status": "UNAVAILABLE", "unit": None, "expression": "w",
        "source": "Model.param().evaluateUnit(expression)",
        "scope": "global_parameter_context",
        "unavailable_reason": "evaluateUnit_is_not_in_the_fixed_typed_read_chain",
    }
    # The fixed Model.param()/ParamBase.evaluate(String,String) conversion
    # adapter does not turn a global parameter unit into ROI dimensionality.
    assert weight["unit_evidence"]["roi_context_dimensionality"] == {
        "status": "UNVERIFIED",
        "expression": "w",
        "scope": "selected_numerical_feature_expression_over_dataset_and_selection",
        "reason": "no unit evaluator binds the expression to the selected numerical-feature context",
    }
    # This property is retained as configuration/default provenance only.
    assert weight["unit_evidence"]["feature_unit_property_readback"] == {
        "value": "K", "source": "NumericalFeature.getStringArray('unit')",
        "interpretation": "configuration_readback_or_model_dependent_default",
        "dimensionality_verified": False,
    }
    assert weight["minimum"]["sampling"] == {
        "method": "native_minimum_at_integration_points",
        "points_property_readback": "integration",
        "minimum_intorder_readback": 4,
        "sampling_order": "Gauss_integration_points_intorder_4",
        "scope": "sampled_integration_points_only",
        "continuous_roi_nonnegativity": "NOT_PROVEN",
        "integral_rule_configuration": {
            "status": "VERIFIED_MATCHING_METHOD_AND_ORDER_READBACKS",
            "minimum_points": "integration",
            "minimum_intorder": 4,
            "numerator": {
                "source": "native_numerical_feature_property_set_and_readback",
                "method": "integration", "intorderactive": "on", "intorder": 4,
            },
            "denominator": {
                "source": "native_numerical_feature_property_set_and_readback",
                "method": "integration", "intorderactive": "on", "intorder": 4,
            },
            "actual_gauss_point_set_identity": "UNVERIFIED_NATIVE_POINT_IDENTITIES_NOT_EXPOSED",
        },
        "actual_sample_coverage": "UNVERIFIED_NATIVE_GAUSS_POINT_IDENTITIES_NOT_EXPOSED",
    }
    assert weight["status"] != "VERIFIED"
    assert weight["minimum"]["by_solution"] == [
        {"outer": 1, "inner": inner, "solnum": inner, "minimum": 0.5}
        for inner in (1, 2, 3)
    ]
    assert weight["denominator"]["strictly_positive_finite"] is True
    assert [row["value"] for row in weight["denominator"]["by_solution"]] == [42.0, 42.0, 42.0]
    from comsol_mcp._g3_metrics import _verified_weight_evidence
    with pytest.raises(ExecutionContractError) as unit_scope:
        _verified_weight_evidence(
            result,
            {"weight": {"expression": "w"}, "selection": arguments["spec"]["selection"]},
            result["strict_metric_evidence"]["selected_solution_pairs"],
        )
    assert unit_scope.value.code == "WEIGHT_UNIT_UNVERIFIED"

    evidence = result["strict_metric_evidence"]
    roles = {row["role"]: row for row in evidence["selection_features"]}
    for role in ("primary", "weight_validation", "denominator", "numerator"):
        row = roles[role]
        assert row["entities"] == [1, 2]
        assert row["native_selection_readback"]["entities"] == [1, 2]
        cleanup_rows = [result["cleanup"], *result["cleanup"]["children"]]
        cleanup = next(record for record in cleanup_rows if record["tag"] == row["feature_tag"])
        assert cleanup["created"] and cleanup["removed"] and cleanup["verified_removed"]
        assert cleanup["cleanup_failed"] is False


def test_strict_weighted_metric_does_not_use_unit_property_as_dimension_evidence() -> None:
    tree = FWiredTree(weight_minimum=0.5)
    arguments = {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "average",
            "complex_mode": "real",
            "weight_expression": "w",
            "selection": {
                "kind": "explicit", "component": "comp1", "geometry": "geom1",
                "entity_dimension": 3, "entities": [1, 2],
            },
            "storage": "inline",
        }
    }
    result = results.result_evaluate(tree.worker, "Model", arguments, strict_metric_evidence=True)
    weight = result["strict_metric_evidence"]["weight_validation"]
    assert weight["status"] == "UNVERIFIED"
    assert weight["unit_evidence"]["global_parameter_context_unit_readback"]["status"] == "UNAVAILABLE"
    assert weight["unit_evidence"]["roi_context_dimensionality"]["status"] == "UNVERIFIED"
    assert weight["unit_evidence"]["feature_unit_property_readback"]["dimensionality_verified"] is False


def test_strict_weighted_metric_rejects_negative_sampled_minimum_and_nonpositive_denominator() -> None:
    base_spec = {
        "expressions": ["T"],
        "solution": {"dataset": "dset1", "solution": "sol1"},
        "aggregate": "average",
        "complex_mode": "real",
        "weight_expression": "w",
        "selection": {
            "kind": "explicit", "component": "comp1", "geometry": "geom1",
            "entity_dimension": 3, "entities": [1, 2],
        },
        "storage": "inline",
    }
    with pytest.raises(ExecutionContractError) as negative:
        results.result_evaluate(
            FWiredTree(native_expression_units={"w": "1"}, weight_minimum=-0.1).worker,
            "Model", {"spec": base_spec}, strict_metric_evidence=True,
        )
    assert negative.value.code == "NEGATIVE_WEIGHT_READBACK"

    with pytest.raises(ExecutionContractError) as denominator:
        results.result_evaluate(
            FWiredTree(native_expression_units={"w": "1"}, numerical_real=0.0, weight_minimum=0.5).worker,
            "Model", {"spec": base_spec}, strict_metric_evidence=True,
        )
    assert denominator.value.code == "ZERO_OR_INVALID_MEASURE"


def test_strict_weighted_metric_rejects_minimum_sampling_rule_readback_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = FWiredTree(native_expression_units={"w": "1"}, weight_minimum=0.5)
    spec = {
        "expressions": ["T"],
        "solution": {"dataset": "dset1", "solution": "sol1"},
        "aggregate": "average",
        "complex_mode": "real",
        "weight_expression": "w",
        "selection": {
            "kind": "explicit", "component": "comp1", "geometry": "geom1",
            "entity_dimension": 3, "entities": [1, 2],
        },
        "storage": "inline",
    }
    original_get_string = FNumericalFeature.getString

    def stale_minimum_rule(feature: FNumericalFeature, name: str) -> str | None:
        value = original_get_string(feature, name)
        if feature.type_id == "MinVolume" and name == "points":
            return "lagrange"
        return value

    monkeypatch.setattr(FNumericalFeature, "getString", stale_minimum_rule)
    with pytest.raises(ExecutionContractError) as mismatch:
        results.result_evaluate(tree.worker, "Model", {"spec": spec}, strict_metric_evidence=True)
    assert mismatch.value.code == "WEIGHT_SAMPLING_MISMATCH"
    # The adapter removes every temporary numerical feature even when a
    # configured native rule does not survive its readback.
    assert tree.numerical_list.tags() == []


def test_strict_weighted_metric_rejects_integral_rule_readback_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = FWiredTree(native_expression_units={"w": "1"}, weight_minimum=0.5)
    spec = {
        "expressions": ["T"],
        "solution": {"dataset": "dset1", "solution": "sol1"},
        "aggregate": "average",
        "complex_mode": "real",
        "weight_expression": "w",
        "selection": {
            "kind": "explicit", "component": "comp1", "geometry": "geom1",
            "entity_dimension": 3, "entities": [1, 2],
        },
        "storage": "inline",
    }
    original_set = FNode.set

    def ignore_integral_method(feature: FNode, name: str, value: Any) -> None:
        if feature.getType() == "IntVolume" and name == "method":
            feature._guard("set", (name, value))
            return
        original_set(feature, name, value)

    monkeypatch.setattr(FNode, "set", ignore_integral_method)
    with pytest.raises(ExecutionContractError) as mismatch:
        results.result_evaluate(tree.worker, "Model", {"spec": spec}, strict_metric_evidence=True)
    assert mismatch.value.code == "WEIGHT_SAMPLING_MISMATCH"
    assert tree.numerical_list.tags() == []


def test_result_evaluate_does_not_dereference_null_binding_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete resolver result legitimately carries ``error: None``.

    The solution mismatch guard must inspect that optional field only after
    proving it is a mapping; the old ``binding.get("error", {}).get(...)``
    expression raised ``AttributeError`` for an otherwise valid C04 request.
    """
    # The fake stores [expression][solution][aggregate point] values; two
    # expressions each retain both native solution rows.
    tree = FWiredTree(numerical_real=[[[2.0], [2.0]], [[3.0], [3.0]]])
    monkeypatch.setattr(
        results,
        "_resolve_dataset_binding",
        lambda *_args, **_kwargs: {
            "dataset": "dset1",
            "dataset_type": "Solution",
            "solution": "sol1",
            "component": "comp1",
            "geometry": "geom1",
            "binding_complete": True,
            "error": None,
            "read_errors": [],
        },
    )

    result = dispatch("result.evaluate", tree.worker, "Model", {
        "spec": {
            "expressions": ["2", "3"],
            "solution": {"dataset": "dset1"},
            "aggregate": "integral",
            "complex_mode": "real",
        }
    })

    assert result["values"] == [[[[2.0], [2.0]]], [[[3.0], [3.0]]]]


def test_result_evaluate_join_raw_is_refused_before_numerical_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw Eval is not a valid Join route and must not fall back upstream."""
    tree = FWiredTree()
    tree.dataset_list.items["join1"] = FNode(
        tag="join1",
        type_id="Join",
        props={"data": "dset1", "data2": "dset1"},
    )
    monkeypatch.setattr(
        results,
        "_resolve_dataset_binding",
        lambda *_args, **_kwargs: {
            "dataset": "join1",
            "dataset_type": "Join",
            "solution": "sol1",
            "component": "comp1",
            "geometry": "geom1",
            "binding_complete": True,
            "error": None,
            "read_errors": [],
        },
    )

    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.evaluate", tree.worker, "Model", {
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "join1"},
                "aggregate": "none",
                "complex_mode": "real",
            }
        })
    assert exc_info.value.code == "API_UNSUPPORTED"
    assert exc_info.value.details["mutation_issued"] is False
    assert tree.numerical_list.items == {}


def test_complex_phase_std_transforms_before_statistics() -> None:
    """A constant phase field has zero std when arg(f) is the measured field."""
    theta = math.atan2(4.0, 3.0)
    tree = FWiredTree()
    original_factory = tree.numerical_list.factory
    created: list[Any] = []

    class _ExpressionAwareFeature(FNumericalFeature):
        def _expression(self) -> str:
            expr = self.props.get("expr")
            if isinstance(expr, Sequence) and expr:
                return str(expr[0])
            return str(expr or "")

        def isComplex(self, *args: Any) -> bool:
            expression = self._expression()
            return not any(token in expression for token in ("real(", "imag(", "abs(", "arg(", "1"))

        def _real_value(self) -> float:
            expression = self._expression()
            if expression == "1":
                return 2.0
            if "arg(" in expression and "^2" in expression:
                # The centered native expression evaluates to zero for this
                # constant-phase field.  A raw second moment would be
                # proportional to theta^2 and is intentionally not accepted.
                return 0.0 if "-0.927295218001612" in expression else 2.0 * theta * theta
            if "arg(" in expression:
                return theta
            if "^2" in expression:
                # The pre-fix implementation used abs(Ez)^2 here, mixing the
                # original complex field with the phase mean.
                return 50.0
            return 3.0

        def getReal(self, *args: Any) -> Any:
            value = self._real_value()
            return [[value, value, value]] if args else value

        def getImag(self, *args: Any) -> Any:
            return [[4.0, 4.0, 4.0]] if args else 4.0

    def factory(tag: str, *args: Any) -> Any:
        feature_type = str(args[0]) if args else "EvalGlobal"
        feature = _ExpressionAwareFeature(
            tag=tag,
            type_id=feature_type,
            real_data=3.0,
            imag_data=4.0,
            is_complex=True,
        )
        created.append(feature)
        return feature

    tree.numerical_list.factory = factory
    result = dispatch("result.evaluate", tree.worker, "Model", {
        "spec": {
            "expressions": ["Ez"],
            "solution": {"dataset": "dset1"},
            "aggregate": "std",
            "complex_mode": "phase",
        }
    })
    assert result["values"] == [[[[0.0], [0.0], [0.0]]]]
    assert result["complex_transform_order"] == "before"
    assert any("arg((Ez))" in str(feature.props.get("expr")) for feature in created)
    assert any("arg((Ez))" in str(feature.props.get("expr")) and "^2" in str(feature.props.get("expr")) for feature in created)


def test_result_evaluate_measures_and_axisymmetric() -> None:
    """T013: 1D/2D/3D/axisymmetric measures, average denominator and exactly once 2*pi*r."""
    # 1. 3D Standard Volume Integral
    tree_3d = FWiredTree(sdim=3, is_axisymmetric=False, numerical_real=150.0)
    res_3d = dispatch("result.evaluate", tree_3d.worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "integral",
            "complex_mode": "real",
        }
    })
    assert res_3d["axisymmetric"] is False
    assert res_3d["axisymmetric_factor_applied"] is False
    assert res_3d["values"] == [[[[150.0], [150.0], [150.0]]]]

    # 2. Axisymmetric Volume Integral (2*pi*r factor applied exactly once)
    tree_axi = FWiredTree(sdim=2, is_axisymmetric=True, numerical_real=300.0)
    res_axi = dispatch("result.evaluate", tree_axi.worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "integral",
            "complex_mode": "real",
        }
    })
    assert res_axi["axisymmetric"] is True
    assert res_axi["axisymmetric_factor_applied"] is True
    assert res_axi["axisymmetric_applied_count"] == 1

    # 3. Average with Denominator Measure
    res_avg = dispatch("result.evaluate", tree_3d.worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "average",
            "complex_mode": "real",
        }
    })
    assert res_avg["denominator_measure"] is not None
    assert res_avg["aggregate"] == "average"

    # 4. Extrema (min / max)
    res_max = dispatch("result.evaluate", tree_3d.worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "maximum",
            "complex_mode": "real",
        }
    })
    assert res_max["cleanup"]["type_id"] == "MaxVolume"


@pytest.mark.parametrize("weighted", [False, True], ids=["counting-measure", "weighted"])
def test_axisymmetric_point_average_refuses_unverified_cross_read(weighted: bool) -> None:
    """EvalPoint averages with independent reads need an ordered identity witness."""
    from comsol_mcp._execution_contract import ExecutionContractError

    tree = FWiredTree(sdim=2, is_axisymmetric=True, numerical_real=42.0)
    tree.solution_info.props["getMaxInner"] = 1
    tree.solver.getSizeMulti = lambda: tree.solver._guard("getSizeMulti", ()) or [1, 1]
    original = tree.numerical_list.factory
    created: list[Any] = []

    def factory(tag: str, *args: Any) -> Any:
        node = original(tag, *args)
        if args and args[0] == "EvalPoint":
            # The point feature exposes the documented point rows, without
            # spatial integration properties such as intvolume/intsurface.
            node.props.pop("intvolume", None)
            node.props.pop("intsurface", None)
            node.real_data = [[1.0], [1.0]] if tag.endswith("_meas") else [[2.0], [4.0]]
        created.append(node)
        return node

    tree.numerical_list.factory = factory
    spec = {
        "expressions": ["T"], "solution": {"dataset": "dset1"},
        "aggregate": "average", "entity_dim": 0, "complex_mode": "real",
    }
    if weighted:
        spec["weight_expression"] = "1"

    with pytest.raises(ExecutionContractError) as raised:
        dispatch("result.evaluate", tree.worker, "Model", {"spec": spec})

    assert raised.value.code == "POINT_IDENTITY_UNVERIFIED"
    assert raised.value.details["cross_read_path"] == (
        "weighted_numerator_denominator" if weighted else "point_sum_measure_denominator"
    )
    assert raised.value.details["point_identity_witness"] == "UNAVAILABLE"
    assert raised.value.details["publish_allowed"] is False
    assert raised.value.details["mutation_issued"] is False
    assert created == []
    assert not tree.numerical_list.items


def test_pinned_selection_without_entities_is_refused() -> None:
    """C05/§3: a selection that matches no entity must not come back as a vacuous 0.

    COMSOL answers an out-of-range entity index with a healthy status and an empty
    aggregate, so an integral over domain 99 of a two-interval geometry used to arrive as
    ``0.0`` with ``ok: true`` -- a number that looks like a measurement but is not.  The
    adapter now reads the measure of the pinned selection and fails the call; the same
    read is recorded when the selection is real, so the receipt carries the measure.
    """
    tree = FWiredTree(sdim=1, is_axisymmetric=False, numerical_real=150.0)

    def factory(tag: str, *args: Any) -> Any:
        empty_guard = tag.endswith("_selmeasure")
        return FNumericalFeature(
            tag=tag,
            type_id=str(args[0]) if args else "EvalGlobal",
            real_data=[[0.0 if empty_guard else 150.0] * 3],
        )

    tree.numerical_list.factory = factory
    spec = {
        "expressions": ["1"],
        "solution": {"dataset": "dset1"},
        "aggregate": "integral",
        "complex_mode": "real",
        "selection": [99],
    }
    with pytest.raises(ExecutionContractError) as info:
        dispatch("result.evaluate", tree.worker, "Model", {"spec": dict(spec)})
    assert info.value.code == "SELECTION_MATCHED_NO_ENTITIES"
    assert info.value.details["selection"] == [99]
    assert info.value.details["aggregate"] == "integral"

    # A real selection is not refused, and its engine measure is part of the receipt.
    tree_ok = FWiredTree(sdim=1, is_axisymmetric=False, numerical_real=150.0)
    res = dispatch("result.evaluate", tree_ok.worker, "Model", {
        "spec": {
            "expressions": ["1"],
            "solution": {"dataset": "dset1"},
            "aggregate": "integral",
            "complex_mode": "real",
            "selection": [1],
        }
    })
    assert res["selection_measure"] == [[[[150.0], [150.0], [150.0]]]]
    assert res["selection_measure_source"].startswith("engine integral of 1 over the pinned selection")

    # A pinned 0D selection is witnessed by native EvalPoint samples summed
    # with counting measure; it must not be described as a spatial integral.
    tree_point = FWiredTree(sdim=2, is_axisymmetric=True, numerical_real=42.0)
    tree_point.solution_info.props["getMaxInner"] = 1
    tree_point.solver.getSizeMulti = lambda: tree_point.solver._guard("getSizeMulti", ()) or [1, 1]
    original_point_factory = tree_point.numerical_list.factory

    def point_factory(tag: str, *args: Any) -> Any:
        node = original_point_factory(tag, *args)
        if args and args[0] == "EvalPoint":
            node.props.pop("intvolume", None)
            node.props.pop("intsurface", None)
            node.real_data = [[1.0], [1.0]] if tag.endswith("_selmeasure") else [[2.0], [4.0]]
        return node

    tree_point.numerical_list.factory = point_factory
    point_guard = dispatch("result.evaluate", tree_point.worker, "Model", {
        "spec": {
            "expressions": ["T"], "solution": {"dataset": "dset1"},
            "aggregate": "integral", "entity_dim": 0, "complex_mode": "real",
            "selection": [1],
        }
    })
    assert point_guard["selection_measure_source"] == (
        "EvalPoint samples of 1 reduced by adapter counting-measure sum"
    )
    assert point_guard["axisymmetric_factor_applied"] is False


def test_result_evaluate_solution_spec_indices() -> None:
    """T021: SolutionSpec inner/outer index selection and error bounds checking."""
    # Multi-solution array: 3 solutions
    multi_sol_data = [10.0, 20.0, 30.0]
    tree = FWiredTree(numerical_real=multi_sol_data)
    worker = tree.worker

    base_spec = {
        "expressions": ["T"],
        "aggregate": "none",
        "complex_mode": "real",
    }

    # 1. inner = "first"
    res_first = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": "first"}},
    })
    assert res_first["values"] == [[[[10.0]]]]

    # 2. inner = "last"
    res_last = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": "last"}},
    })
    assert res_last["values"] == [[[[30.0]]]]

    # 3. inner = 2 (explicit 1-based index)
    res_idx2 = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": 2}},
    })
    assert res_idx2["values"] == [[[[20.0]]]]

    # 4. inner = [1, 3] (subset selection)
    res_sub = dispatch("result.evaluate", worker, "Model", {
        "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": [1, 3]}},
    })
    assert res_sub["values"] == [[[[10.0], [30.0]]]]

    # 5. Out of bounds index (inner = 0 or 99) -> INVALID_REQUEST
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.evaluate", worker, "Model", {
            "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": 0}},
        })
    assert exc_info.value.code == "INVALID_REQUEST"

    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.evaluate", worker, "Model", {
            "spec": {**base_spec, "solution": {"dataset": "dset1", "inner": 99}},
        })
    assert exc_info.value.code == "INVALID_REQUEST"


def test_result_at_points_and_coordinate_readback() -> None:
    """Point sampling with coordinate readback and verification status."""
    tree = FWiredTree(numerical_real=[300.0, 350.0])
    worker = tree.worker

    pts = [[0.0, 0.0, 0.0], [0.01, 0.01, 0.01]]
    res = dispatch("result.at_points", worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "complex_mode": "real",
        },
        "points": pts,
        "coordinate_unit": "m",
        "frame": "spatial",
    })
    assert res["point_count"] == 2
    assert res["dataset"] == "dset1"
    assert res["solution"] == "sol1"
    assert res["binding_source"] == "resolve_dataset_binding(model, dataset_tag)"
    assert res["dataset_binding"]["binding_complete"] is True
    assert res["dataset_binding"]["solution"] == "sol1"
    assert res["dataset_binding"]["component"] == "comp1"
    assert res["dataset_binding"]["geometry"] == "geom1"
    assert res["feature_readback"] == {
        "data": "dset1",
        "data_status": "VERIFIED",
        "source": "NumericalFeature.getString('data') after set('data')",
        "selection_application": {},
    }
    assert res["coordinate_readback"]["status"] == "VERIFIED"
    assert res["cleanup"]["type_id"] == "Interp"
    assert res["cleanup"]["removed"] is True


def test_result_at_points_rejects_aggregate_getreal_for_multiple_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After explicit getData rejection, aggregate getReal is not per-point data.

    API-only fallback is allowed for the explicit method-rejection condition;
    its aggregate result still cannot be attached to multiple coordinates.
    """
    tree = FWiredTree(numerical_real=[[42.0]])
    original = tree.numerical_list.factory
    numeric_reads = []

    class _AggregateOnlyFeature(FNumericalFeature):
        def getData(self) -> Any:
            self._guard("getData", ())
            numeric_reads.append("getData")
            raise FakeEngineError("getData method is rejected", code="METHOD_REJECTED")

        def getReal(self) -> Any:
            self._guard("getReal", ())
            numeric_reads.append("getReal")
            return [[42.0]]

    def factory(tag: str, *args: Any) -> Any:
        base = original(tag, *args)
        return _AggregateOnlyFeature(
            tag=base.tag_,
            type_id=base.type_id,
            real_data=base.real_data,
            imag_data=base.imag_data,
            is_complex=base.is_complex_flag,
            coordinates=base.coordinates,
        )

    tree.numerical_list.factory = factory
    binding = {
        "binding_source": "SolutionInfo.getSolnum(outer, strict)",
        "pair_mapping_complete": True,
        "outer_indices": [1],
        "inner_indices": [1],
        "inner_indices_by_outer": {1: [1]},
        "solnum_pairs": [{"outer": 1, "inner": 1, "solnum": 1}],
    }
    binding_calls = []

    def single_pair_binding(_model: Any, solution_tag: str, *,
                            _skip_empty_outer_tuple_diagnostic: bool = False,
                            _empty_outer_singleton_witness: Any = None) -> dict[str, Any]:
        binding_calls.append((solution_tag, _skip_empty_outer_tuple_diagnostic))
        return binding

    monkeypatch.setattr(results, "_result_solution_binding", single_pair_binding)

    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.at_points", tree.worker, "Model", {
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "dset1"},
                "complex_mode": "real",
            },
            "points": [[0.0, 0.0, 0.0], [0.01, 0.01, 0.01]],
            "coordinate_unit": "m",
            "frame": "spatial",
        })
    assert exc_info.value.code == "FIELD_ARRAY_SHAPE_MISMATCH"
    assert "getData/getImagData" in str(exc_info.value)
    assert numeric_reads == ["getData", "getReal"]
    assert len(binding_calls) >= 2
    assert all(call == ("sol1", False) for call in binding_calls)
    assert tree.numerical_list.tags() == []


@pytest.mark.parametrize("fault", ["wrong-outer", "missing-outer", "missing-inner"])
def test_result_at_points_does_not_accept_wrong_or_unavailable_axes(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    tree = FWiredTree(numerical_real=[300.0, 350.0])
    if fault == "missing-outer":
        tree.solution_info.unavailable.add("getOuterSolnum")
    elif fault == "missing-inner":
        tree.solution_info.unavailable.add("getSolnum")
    numeric_reads = []
    def unexpected_numeric_read(self: FNumericalFeature, *args: Any) -> Any:
        numeric_reads.append(self.tag_)
        raise AssertionError("unavailable solution axes reached a numerical getter")

    if fault != "wrong-outer":
        monkeypatch.setattr(FNumericalFeature, "getData", unexpected_numeric_read)
        monkeypatch.setattr(FNumericalFeature, "getReal", unexpected_numeric_read)
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.at_points", tree.worker, "Model", {
            "spec": {"expressions": ["T"], "complex_mode": "real",
                     "solution": {"dataset": "dset1", "outer": 99 if fault == "wrong-outer" else 1}},
            "points": [[0.0, 0.0, 0.0], [0.01, 0.01, 0.01]],
            "coordinate_unit": "m", "frame": "spatial",
        })
    if fault == "wrong-outer":
        assert exc_info.value.code == "INVALID_REQUEST"
        assert "outer index 99 out of range" in str(exc_info.value)
    else:
        assert exc_info.value.code == "ENGINE_CALL_FAILED"
        assert numeric_reads == []
    assert tree.numerical_list.tags() == []


def test_result_at_points_refuses_an_ignored_dataset_setter_and_cleans_up() -> None:
    """The Interp ``data`` target must be read back before native evaluation."""
    tree = FWiredTree()
    original = tree.numerical_list.factory

    class _IgnoredDataFeature(FNumericalFeature):
        def set(self, name: str, value: Any) -> None:
            self._guard("set", (name, value))
            if name != "data":
                self.props[name] = value

    def factory(tag: str, *args: Any) -> Any:
        base = original(tag, *args)
        return _IgnoredDataFeature(
            tag=base.tag_,
            type_id=base.type_id,
            real_data=base.real_data,
            imag_data=base.imag_data,
            is_complex=base.is_complex_flag,
            coordinates=base.coordinates,
            props=base.props,
        )

    tree.numerical_list.factory = factory
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.at_points", tree.worker, "Model", {
            "spec": {
                "expressions": ["T"],
                "solution": {"dataset": "dset1"},
                "complex_mode": "real",
            },
            "points": [[0.0, 0.0, 0.0]],
            "coordinate_unit": "m",
            "frame": "spatial",
        })
    assert exc_info.value.code == "EXECUTION_STATE_UNKNOWN"
    assert tree.numerical_list.tags() == []


def test_result_numerical_and_table_management(tmp_path: Path) -> None:
    """Manage Numerical/Probe features and Table features with cleanup escalation."""
    tree = FWiredTree()
    worker = tree.worker

    # 1. Numerical manage: create, list, run, remove
    num_create = dispatch("result.numerical_manage", worker, "Model", {
        "action": "create",
        "path": _result_node_path("numerical", "num1"),
        "definition": {"type_id": "EvalGlobal", "expr": ["T"]},
    })
    assert num_create["created"] is True
    assert "num1" in tree.numerical_list.tags()

    num_list = dispatch("result.numerical_manage", worker, "Model", {"action": "list"})
    assert num_list["count"] == 1
    assert num_list["features"][0]["tag"] == "num1"

    num_rem = dispatch("result.numerical_manage", worker, "Model", {
        "action": "remove",
        "path": _result_node_path("numerical", "num1"),
    })
    assert num_rem["removed"] is True

    # 2. Table manage: create, set, get, clear, remove
    tbl_create = dispatch("result.table_manage", worker, "Model", {
        "action": "create",
        "path": _result_node_path("table", "tbl1"),
        "definition": {"type_id": "Table"},
    })
    assert tbl_create["created"] is True
    assert "tbl1" in tree.table_list.tags()

    dispatch("result.table_manage", worker, "Model", {
        "action": "set",
        "path": _result_node_path("table", "tbl1"),
        "definition": {"data": [[1.0, 2.0], [3.0, 4.0]]},
    })
    tbl_get = dispatch("result.table_manage", worker, "Model", {
        "action": "get",
        "path": _result_node_path("table", "tbl1"),
    })
    assert tbl_get["data"] == [[1.0, 2.0], [3.0, 4.0]]

    dispatch("result.table_manage", worker, "Model", {"action": "clear", "path": _result_node_path("table", "tbl1")})
    tbl_cleared = dispatch("result.table_manage", worker, "Model", {"action": "get", "path": _result_node_path("table", "tbl1")})
    assert tbl_cleared["data"] == []

    dispatch("result.table_manage", worker, "Model", {"action": "remove", "path": _result_node_path("table", "tbl1")})
    assert "tbl1" not in tree.table_list.tags()


def test_ephemeral_cleanup_failure_escalates_to_unknown() -> None:
    """T033 / F05: Ephemeral node cleanup failure escalates status to UNKNOWN."""
    tree = FWiredTree(fail_numerical_remove=True)
    worker = tree.worker

    eval_res = dispatch("result.evaluate", worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "global",
            "complex_mode": "real",
        }
    })
    assert eval_res["cleanup"]["cleanup_failed"] is True
    assert eval_res["status"]["cleanup_failed"] is True
    assert eval_res["status"]["execution_state_unknown"] is True
    assert eval_res["status"]["ok"] is False


def test_field_export_large_data_and_chunk_verification(tmp_path: Path) -> None:
    """T049: Export large array, compute SHA256, verify chunk pagination byte-for-byte."""
    large_data = [float(i) * 1.5 for i in range(1500)]
    tree = FWiredTree(numerical_real=large_data)
    worker = tree.worker
    worker.paths = SimpleNamespace(project_root=tmp_path)

    dest_file = tmp_path / "exported_field.json"
    export_res = dispatch("result.field_export", worker, "Model", {
        "spec": {
            "expressions": ["T"],
            "solution": {"dataset": "dset1"},
            "aggregate": "none",
            "complex_mode": "real",
        },
        "format": "json",
        "destination": str(dest_file),
    })

    assert dest_file.is_file()
    assert export_res["total_elements"] == 1500
    assert export_res["sha256"] == hashlib.sha256(dest_file.read_bytes()).hexdigest()

    # Verify chunk pagination reproduces full file byte-for-byte with identical SHA256
    valid, actual_hash = results.verify_artifact_chunks(str(dest_file), chunk_size=512)
    assert valid is True
    assert actual_hash == export_res["sha256"]

    # Verify JSON content sort_keys
    content = json.loads(dest_file.read_text(encoding="utf-8"))
    assert content["values"] == [[[[value] for value in large_data]]]
    assert content["metadata"]["dataset"] == "dset1"


# ---------------------------------------------------------------------------
# §3 measure and §4 selection contracts (G3.3 remediation)
# ---------------------------------------------------------------------------


def test_the_measure_is_engine_read_and_never_substituted() -> None:
    """§3: a failed ``M = ∫w dμ`` read must fail the operation.

    The pre-fix code fell back to ``spec.denominator_measure`` and then to a
    hardcoded ``1.0``, so an average over a domain whose measure could not be
    read was still published as a successful number.
    """
    tree = FWiredTree(numerical_real=150.0)
    original = tree.numerical_list.factory

    def refusing_factory(tag: str, *args: Any) -> Any:
        if tag.endswith("_meas"):
            raise FakeEngineError("measure feature could not be created", code="ENGINE_CALL_FAILED")
        return original(tag, *args)

    tree.numerical_list.factory = refusing_factory

    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.evaluate", tree.worker, "Model", {
            "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                     "aggregate": "average", "complex_mode": "real"},
        })
    assert exc_info.value.code == "ZERO_OR_INVALID_MEASURE"
    assert "denominator" in str(exc_info.value)


def test_a_caller_supplied_denominator_is_refused() -> None:
    """§3: the denominator comes from the engine, so ``denominator_measure`` is refused."""
    tree = FWiredTree()
    with pytest.raises(ExecutionContractError) as exc_info:
        dispatch("result.evaluate", tree.worker, "Model", {
            "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                     "aggregate": "average", "denominator_measure": 1.0},
        })
    assert exc_info.value.code == "API_UNSUPPORTED"
    assert "denominator_measure" in str(exc_info.value)


def test_solution_selections_honor_supported_axes_and_refuse_unknown_matching() -> None:
    """§4: supported inner/outer axes select data; unknown matching keys raise."""
    tree = FWiredTree()
    for key in ("time", "frequency", "parameters"):
        with pytest.raises(ExecutionContractError) as exc_info:
            dispatch("result.evaluate", tree.worker, "Model", {
                "spec": {"expressions": ["T"], "solution": {"dataset": "dset1", key: 1}},
            })
        assert exc_info.value.code == "API_UNSUPPORTED", key
        assert key in str(exc_info.value)

    outer = dispatch("result.evaluate", tree.worker, "Model", {
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1", "outer": 1}},
    })
    inner = dispatch("result.evaluate", tree.worker, "Model", {
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1", "inner": 2}},
    })
    assert outer["field_array"]["axes"] == ["expression", "outer", "inner", "point"]
    assert inner["field_array"]["axes"] == ["expression", "outer", "inner", "point"]
    assert len(outer["values"][0]) == 1
    assert len(inner["values"][0][0]) == 1


def test_std_and_rms_fail_instead_of_degrading_to_zero_or_abs_mean() -> None:
    """§3: no silent ``std = 0.0`` / ``rms = |mean|`` when the integral cannot be read."""
    for aggregate in ("std", "rms"):
        tree = FWiredTree(numerical_real=150.0)
        original = tree.numerical_list.factory

        class _RefusingSecondRead(FNumericalFeature):
            def _refuse(self) -> None:
                expr = str(self.props.get("expr"))
                if "^2" in expr or "- (" in expr:
                    raise FakeEngineError("variance/square integral failed", code="ENGINE_CALL_FAILED")

            def getData(self) -> Any:
                self._refuse()
                return super().getData()

            def getReal(self, *args: Any) -> Any:
                self._refuse()
                return super().getReal(*args)

        def factory(tag: str, *args: Any, _original: Any = original) -> Any:
            feat = _original(tag, *args)
            if tag.endswith("_meas"):
                feat.__class__ = _RefusingSecondRead
            return feat

        tree.numerical_list.factory = factory

        with pytest.raises(ExecutionContractError) as exc_info:
            dispatch("result.evaluate", tree.worker, "Model", {
                "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                         "aggregate": aggregate, "complex_mode": "real"},
            })
        assert exc_info.value.code in {"ENGINE_CALL_FAILED", "INVALID_RESULT", "ZERO_OR_INVALID_MEASURE"}, (aggregate, exc_info.value)


def test_weighted_average_uses_the_weighted_measure_and_numerator() -> None:
    """§3: ``M = ∫w dμ`` and ``average = ∫w·f dμ / M`` are both read from the engine."""
    tree = FWiredTree(numerical_real=150.0)
    created: list[tuple[str, Any]] = []
    original = tree.numerical_list.factory

    def factory(tag: str, *args: Any) -> Any:
        feat = original(tag, *args)
        created.append((tag, feat))
        return feat

    tree.numerical_list.factory = factory

    data = dispatch("result.evaluate", tree.worker, "Model", {
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                 "aggregate": "average", "complex_mode": "real",
                 "weight_expression": "2"},
    })

    measure = next(feat for tag, feat in created if tag.endswith("_meas"))
    numerator = next(feat for tag, feat in created if tag.endswith("_num"))
    # The measure integrates w (not 1) and the numerator integrates w*f.
    assert measure.props["expr"] == ["2"]
    # Aggregates default to the native pre-statistics transform so the same
    # scalar field feeds the numerator, mean, and any second moment.
    assert numerator.props["expr"] == ["(2)*(real((T)))"]
    # The fake returns 150.0 for both integrals, so ∫w·f/∫w = 1.0.
    assert data["values"] == [[[[1.0], [1.0], [1.0]]]]
    assert data["denominator_measure"] == [[[[150.0], [150.0], [150.0]]]]
    assert "w='2'" in (data["denominator_source"] or "")


def test_weighted_average_differs_from_the_unweighted_one() -> None:
    """The weight changes the result, so a silent no-op would be visible."""
    unweighted = FWiredTree(numerical_real=150.0)
    unweighted_avg = dispatch("result.evaluate", unweighted.worker, "Model", {
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                 "aggregate": "average", "complex_mode": "real"},
    })
    weighted = FWiredTree(numerical_real=150.0)
    weighted_avg = dispatch("result.evaluate", weighted.worker, "Model", {
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1"},
                 "aggregate": "average", "complex_mode": "real",
                 "weight_expression": "2"},
    })
    # Unweighted: the Av* feature already returns the mean (150.0).  Weighted:
    # ∫w·f/∫w = 1.0 with this fixture, so the two paths are distinguishable.
    assert unweighted_avg["values"] == [[[[150.0], [150.0], [150.0]]]]
    assert weighted_avg["values"] == [[[[1.0], [1.0], [1.0]]]]
    assert unweighted_avg["denominator_source"] == "engine integral of 1 over the selection"
