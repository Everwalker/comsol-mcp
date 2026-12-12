"""``result.sample_path``: the minimal result-sampling adapter.

The adapter is W16 acceptance infrastructure for the goal document's §8 chains A
and B, so these tests do three things that ordinary unit tests cannot do alone:

* drive the real operation code against a fake COMSOL results tree that mirrors
  the *verified* API surface (``model.result().numerical().create(tag,"Interp")``,
  ``PropFeature.set/setIndex/getString/getStringArray/getDoubleArray/getType``,
  ``NumericalFeature.getData/isComplex``, ``Results.dataset/.numerical/.tags/
  .remove``, ``Model.sol(<tag>).getPVals()/.study()``, ``Study.feature()`` and
  ``StudyFeature.getType()`` with the transient ``tlist``/``tunit``);
* feed the produced payload through the **real** acceptance driver
  (``tools/phase4_run_mcp.py``: ``_extract_samples``, ``_sample_series``,
  ``_check_chain_a``, ``_check_chain_b``) so the row contract is checked by the
  code that will consume it, not by a restatement of it;
* check every engine method name the implementation actually calls against the
  Java worker's ``METHODS``/``MODEL_UTIL`` allow-list parsed from
  ``worker_java/PersistentComsolWorker.java``, and check that reported missing
  additions are genuinely missing there.
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

import pytest

from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal

from comsol_mcp import _g3_results as results
from comsol_mcp._g3_ops import (
    DISPATCH,
    EFFECTS,
    IMPLEMENTED_OPERATIONS,
    OPERATION_ORIGINS,
    REQUIRES_ISOLATION,
    dispatch,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
JAVA_WORKER = REPO_ROOT / "comsol_mcp" / "worker_java" / "PersistentComsolWorker.java"
DRIVER_PATH = REPO_ROOT / "tools" / "phase4_run_mcp.py"

#: Envelope fields the control plane owns; the domain layer accepts but ignores
#: them (``_g3_common.ENVELOPE_FIELDS``).
_ENVELOPE = {"model_ref": "m1", "session_id": "s1", "project_id": "p1", "idempotency_key": "k1"}


# ---------------------------------------------------------------------------
# fake engine (mirrors the verified API surface the adapter is allowed to use)
# ---------------------------------------------------------------------------


class FakeEngineError(RuntimeError):
    """Structured engine failure; ``code`` feeds ``error_code_of``/``_worker_failure_code``."""

    def __init__(self, message: str, *, code: str = "ENGINE_CALL_FAILED") -> None:
        super().__init__(message)
        self.code = code
        self.reply = {"ok": False, "code": code, "message": message}
        self.failure = {"code": code, "message": message}


def _refusal() -> FakeEngineError:
    return FakeEngineError("SecurityException: METHOD_REJECTED: not on the worker allow-list",
                           code="METHOD_REJECTED")


#: R46-1: the compiled ``PersistentComsolWorker`` publishes the whole
#: pre-invocation gate envelope whenever its own allow-list refuses a name.
#: A transport double that answers a refusal with nothing but ``METHOD_REJECTED``
#: never proves that nothing was dispatched, so it is now an unresolved reply.
_PRE_INVOCATION_REFUSAL_MARKERS = {
    "post_dispatch": False,
    "allowlist_rejected": True,
    "pre_invocation_refusal": True,
}


class Entity:
    """Common call/refusal bookkeeping for the fake list and node objects."""

    def __init__(self, *, unavailable: Sequence[str] = (), raises: Mapping[str, BaseException] | None = None) -> None:
        self.unavailable = set(unavailable)
        self.raises = dict(raises or {})
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _guard(self, name: str, args: tuple[Any, ...]) -> None:
        self.calls.append((name, args))
        if name in self.unavailable:
            raise _refusal()
        if name in self.raises:
            raise self.raises[name]

    def methods(self) -> set[str]:
        return {name for name, _ in self.calls}


class FList(Entity):
    """Stand-in for a COMSOL ``ModelEntityList``."""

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


class FNode(Entity):
    """Fake COMSOL node: identity, typed property readback, collections."""

    def __init__(self, tag: str = "node", type_id: str = "Node", *,
                 props: Mapping[str, Any] | None = None, collections: Mapping[str, Any] | None = None,
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.tag_ = tag
        self.type_id = type_id
        self.props: dict[str, Any] = dict(props or {})
        self.collections: dict[str, Any] = dict(collections or {})
        self.payloads: dict[str, Any] = {}

    # identity ------------------------------------------------------------
    def tag(self) -> str:
        self._guard("tag", ())
        return self.tag_

    def name(self) -> str:
        self._guard("name", ())
        return self.tag_

    def label(self, *args: Any) -> Any:
        self._guard("label", args)
        if args:
            self.tag_ = str(args[0])
            return None
        return self.tag_

    def getType(self) -> str:
        self._guard("getType", ())
        return self.type_id

    # property metadata / accessors ---------------------------------------
    def properties(self) -> list[str]:
        self._guard("properties", ())
        return sorted(self.props)

    def _read(self, name: str) -> Any:
        if name not in self.props:
            raise FakeEngineError(f"no such property {name!r}")
        return self.props[name]

    def getString(self, name: str) -> Any:
        self._guard("getString", (name,))
        return self._read(name)

    def getStringArray(self, name: str) -> Any:
        self._guard("getStringArray", (name,))
        return self._read(name)

    def getDoubleArray(self, name: str) -> Any:
        self._guard("getDoubleArray", (name,))
        return self._read(name)

    def getDoubleMatrix(self, name: str) -> Any:
        self._guard("getDoubleMatrix", (name,))
        return self._read(name)

    def set(self, name: str, value: Any) -> None:
        self._guard("set", (name, value))
        if isinstance(value, Mapping) and {"kind", "shape", "data"} <= set(value):
            self.payloads[name] = dict(value)
            self.props[name] = value["data"]
            return
        self.props[name] = value

    def setIndex(self, name: str, value: Any, index: int) -> None:
        self._guard("setIndex", (name, value, index))
        current = self.props.get(name)
        items = list(current) if isinstance(current, list) else []
        while len(items) <= int(index):
            items.append(None)
        items[int(index)] = value
        self.props[name] = items

    # collections ---------------------------------------------------------
    def _collection(self, name: str, args: tuple[Any, ...]) -> Any:
        self._guard(name, args)
        container = self.collections.get(name)
        if container is None:
            raise FakeEngineError(f"this node has no {name}()")
        if args:
            return container.get(str(args[0]))
        return container

    def __getattr__(self, name: str) -> Any:
        """Generate the collection accessors (``geom()``, ``feature()``, ...) a node exposes.

        Mirrors the COMSOL nodes: an accessor exists exactly when the fake node
        was registered with that collection, and every call is recorded so the
        allow-list test sees the real method name.
        """
        collections = self.__dict__.get("collections") or {}
        if name in collections:
            def accessor(*args: Any, _name: str = name) -> Any:
                return self._collection(_name, args)
            return accessor
        raise AttributeError(name)


class FModel(FNode):
    def result(self, *args: Any) -> Any:
        return self._collection("result", args)

    def component(self, *args: Any) -> Any:
        return self._collection("component", args)

    def sol(self, *args: Any) -> Any:
        return self._collection("sol", args)

    def study(self, *args: Any) -> Any:
        return self._collection("study", args)

    def modelNode(self, *args: Any) -> Any:
        # Solution binding validates explicit component names against the
        # native modelNode tag collection before resolving component geometry.
        return self._collection("modelNode", args)


class FResults(FNode):
    def dataset(self, *args: Any) -> Any:
        return self._collection("dataset", args)

    def numerical(self, *args: Any) -> Any:
        return self._collection("numerical", args)


class FSolver(FNode):
    def __init__(self, *args: Any, parameter_rows: Mapping[int, tuple[Sequence[float], Sequence[float]]] | None = None,
                 solution_info: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.parameter_rows = dict(parameter_rows or {})
        self.solution_info = solution_info

    def study(self, *args: Any) -> Any:  # SolverSequence.study() - no arguments
        return self._collection("study", args)

    def getPVals(self, *args: Any) -> Any:  # SolverSequence.getPVals() -> double[]
        self._guard("getPVals", args)
        if args:
            row = self.parameter_rows.get(int(args[0]))
            if row is None:
                raise FakeEngineError(f"missing real values for solnum {args[0]}")
            return list(row[0])
        return self._read("getPVals")

    def getPValsImag(self, *args: Any) -> Any:
        self._guard("getPValsImag", args)
        if len(args) != 1:
            raise FakeEngineError("getPValsImag requires a one-based solnum")
        row = self.parameter_rows.get(int(args[0]))
        if row is None:
            raise FakeEngineError(f"missing imaginary values for solnum {args[0]}")
        return list(row[1])

    def getNU(self, *args: Any) -> Any:
        self._guard("getNU", args)
        if args != ("Sol",):
            raise FakeEngineError("count witness requires the exact getNU('Sol') argument")
        return self._read("getNU")

    def getPNames(self) -> Any:
        self._guard("getPNames", ())
        return self._read("getPNames")

    def getSize(self) -> Any:
        self._guard("getSize", ())
        return self._read("getSize")

    def getSizeMulti(self) -> Any:
        self._guard("getSizeMulti", ())
        return self._read("getSizeMulti")

    def getSequenceType(self) -> Any:
        self._guard("getSequenceType", ())
        return self._read("getSequenceType")

    def isAttached(self) -> Any:
        self._guard("isAttached", ())
        return self._read("isAttached")

    def getSolutioninfo(self) -> Any:
        self._guard("getSolutioninfo", ())
        return self.solution_info


class FSolutionInfo(Entity):
    def __init__(self, units: Mapping[str, str], **kwargs: Any) -> None:
        props = kwargs.pop("props", None)
        super().__init__(**kwargs)
        self.units = dict(units)
        self.props = dict(props or {})

    def _read(self, name: str) -> Any:
        if name not in self.props:
            raise FakeEngineError(f"no such property {name!r}")
        return self.props[name]

    def getUnit(self, name: str) -> str:
        self._guard("getUnit", (name,))
        if name not in self.units:
            raise FakeEngineError(f"missing unit for parameter {name}")
        return self.units[name]

    def getLevelNames(self) -> Any:
        self._guard("getLevelNames", ())
        return self._read("getLevelNames")

    def getLevels(self) -> Any:
        self._guard("getLevels", ())
        return self._read("getLevels")

    def getOuterSolnum(self) -> Any:
        self._guard("getOuterSolnum", ())
        return self._read("getOuterSolnum")


class FInterp(FNode):
    """The ephemeral ``numerical().create(<tag>,"Interp")`` feature."""

    def __init__(self, tag: str, type_id: str = "Interp", *, times: Sequence[float] | None = None,
                 complex_: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("props", {"data": None, "expr": [], "unit": [], "coord": None, "t": list(times) if times else None})
        super().__init__(tag=tag, type_id=type_id, **kwargs)
        self.complex_ = complex_
        self.values: Any = None

    def getData(self) -> Any:
        self._guard("getData", ())
        return self.values

    def isComplex(self) -> bool:
        self._guard("isComplex", ())
        return self.complex_

    def run(self) -> None:
        self._guard("run", ())


class Tree:
    """A wired fake model plus the handles the tests assert on."""

    def __init__(self, *, model: FModel, results_node: FResults, datasets: FList, numerical: FList,
                 solver: FSolver, studies: FList, components: FList, entities: list[Entity]) -> None:
        self.model = model
        self.results_node = results_node
        self.datasets = datasets
        self.numerical = numerical
        self.solver = solver
        self.studies = studies
        self.components = components
        self.entities = entities

    @property
    def worker(self) -> Any:
        return FWorker(self.model)

    def engine_methods(self) -> set[str]:
        called: set[str] = set()
        for entity in self.entities:
            called |= entity.methods()
        return called

    def interp(self) -> FInterp | None:
        """The last created ephemeral feature (it is removed again by the adapter)."""
        node = getattr(self, "last_interp", None)
        return node if isinstance(node, FInterp) else None


class FClient:
    def __init__(self, models: Mapping[str, FNode]) -> None:
        self.models = dict(models)

    def model(self, tag: str) -> FNode:
        if tag not in self.models:
            raise KeyError(tag)
        return self.models[tag]


class FWorker:
    """Fake PersistentJavaWorker: only ``client().model(tag)`` is used."""

    def __init__(self, model: FNode, *, model_tag: str = "Model") -> None:
        self._client = FClient({model_tag: model})

    def client(self) -> FClient:
        return self._client


def build_tree(*, times: Sequence[float] | None = None, feature_times: Any = None,
               study_steps: Sequence[tuple[str, str]] = (("stat", "Stationary"),),
               dataset_props: Mapping[str, Any] | None = None, solver_values: Any = "auto",
               solver_parameter_names: Sequence[str] = (),
               solver_parameter_rows: Mapping[int, tuple[Sequence[float], Sequence[float]]] | None = None,
               solver_parameter_units: Mapping[str, str] | None = None,
               solver_size: Sequence[int] | None = None,
               solver_size_multi: Sequence[int] | None = None,
               solver_level_names: Sequence[str] | None = None,
               solver_levels: int | None = None,
               solver_outer_solnums: Sequence[int] | None = None,
               solver_type: str = "SolverSequence", solver_sequence_type: str = "SolverSequence",
               solver_attached: bool = True,
               sdim: int = 3, length_unit: str = "m", interp_kwargs: Mapping[str, Any] | None = None,
               numerical_kwargs: Mapping[str, Any] | None = None, solver_unavailable: Sequence[str] = (),
               dataset_tags: Sequence[str] = ("dset1",), component_tags: Sequence[str] = ("comp1",),
               solution_tag: str = "sol1", complex_: bool = False,
               geom_entity_counts: Sequence[int] | None = None) -> Tree:
    """Build a fake results tree with one dataset, one solution and one study."""
    entities: list[Entity] = []

    def register(entity: Entity) -> Entity:
        entities.append(entity)
        return entity

    geometry = register(FNode(tag="geom1", type_id="GeomSequence",
                              props={"lengthUnit": length_unit, "getSDim": sdim}))
    geometry.getSDim = lambda *args: geometry._guard("getSDim", args) or sdim  # type: ignore[assignment]
    geometry.lengthUnit = lambda *args: geometry._guard("lengthUnit", args) or length_unit  # type: ignore[assignment]
    # COMSOL 6.4's verified geometry truth accessor is required by the result
    # adapter; the fixture publishes the same read instead of relying on a
    # guessed coordinate-name fallback.
    geometry.isAxisymmetric = lambda *args: geometry._guard("isAxisymmetric", args) or False  # type: ignore[assignment]
    # COMSOL 6.4 GeomSequence publishes getNEntities(): per-entity-dimension
    # counters of the finalized geometry (Programming Reference, Geometric
    # Entity Counters).  The all-entity ROI binding proof reads this counter;
    # the fake publishes it only when the caller declares the geometry shape.
    if geom_entity_counts is not None:
        geometry.getNEntities = lambda *args: (
            geometry._guard("getNEntities", args) or list(geom_entity_counts))  # type: ignore[assignment]

    geometries = register(FList())
    geometries.items["geom1"] = geometry

    # The fake has no external functions, but it still exposes both inventory
    # collections so production can establish that fact rather than guessing.
    component_functions = register(FList())
    model_functions = register(FList())
    component = register(FNode(tag="comp1", type_id="Component", collections={"geom": geometries, "func": component_functions}))
    components = register(FList(factory=lambda tag, *args: component))
    for tag in component_tags:
        components.items[tag] = component
    model_nodes = register(FList())
    for tag in component_tags:
        model_nodes.items[tag] = component

    parameter_rows = dict(solver_parameter_rows or {})
    if solver_size is None:
        solver_size = (100, max(1, len(parameter_rows)))
    info = register(FSolutionInfo(solver_parameter_units or {}, props={
        "getLevelNames": list(solver_parameter_names if solver_level_names is None else solver_level_names),
        "getLevels": 1 if solver_levels is None else solver_levels,
        "getOuterSolnum": list([1] if solver_outer_solnums is None else solver_outer_solnums),
    })) if solver_parameter_units is not None else None
    if solver_size_multi is None:
        solver_size_multi = (1, int(solver_size[1]))
    solver = register(FSolver(tag=solution_tag, type_id=solver_type,
                              props={"getPVals": solver_values,
                                     "getPNames": list(solver_parameter_names),
                                     "getSize": list(solver_size),
                                     "getSizeMulti": list(solver_size_multi),
                                     "getNU": int(solver_size[1]),
                                     "getSequenceType": solver_sequence_type,
                                     "isAttached": solver_attached},
                              parameter_rows=parameter_rows, solution_info=info,
                              unavailable=solver_unavailable))
    solvers = register(FList())
    solvers.items[solution_tag] = solver

    features = register(FList())
    for step_tag, step_type in study_steps:
        features.items[step_tag] = register(FNode(
            tag=step_tag, type_id=step_type,
            props={"tlist": list(times) if times else [0.0, 1.0], "tunit": "s"},
        ))
    study = register(FNode(tag="std1", type_id="Study", collections={"feature": features}))
    studies = register(FList())
    studies.items["std1"] = study
    solver.collections["study"] = FNode(tag="study-ref", props={"value": "std1"})

    def solver_study(*args: Any) -> Any:
        solver._guard("study", args)
        return "std1"

    solver.study = solver_study  # type: ignore[assignment]

    dataset = register(FNode(tag="dset1", type_id="Solution", props=dict(dataset_props or {
        "solution": solution_tag, "comp": "comp1", "geom": "geom1",
    })))
    datasets = register(FList())
    for tag in dataset_tags:
        datasets.items[tag] = dataset

    default_numerical_kwargs = {"unavailable": tuple((numerical_kwargs or {}).get("unavailable", ()))}
    numerical = register(FList(factory=lambda tag, *args: _make_interp(tag, *args),
                               unavailable=default_numerical_kwargs["unavailable"]))

    results_node = register(FResults(tag="results", type_id="Results",
                                     collections={"dataset": datasets, "numerical": numerical}))
    model = register(FModel(tag="Model", type_id="Model", collections={
        "result": results_node, "component": components, "modelNode": model_nodes,
        "sol": solvers, "study": studies, "func": model_functions,
    }))

    tree = Tree(model=model, results_node=results_node, datasets=datasets, numerical=numerical,
                solver=solver, studies=studies, components=components, entities=entities)
    tree._times = list(times) if times else None  # type: ignore[attr-defined]
    tree._feature_times = list(feature_times) if feature_times else feature_times  # type: ignore[attr-defined]
    tree._interp_kwargs = dict(interp_kwargs or {})  # type: ignore[attr-defined]
    tree._complex = complex_  # type: ignore[attr-defined]

    def _make_interp(tag: str, *args: Any) -> FInterp:
        node = FInterp(tag, times=tree._feature_times, complex_=tree._complex,  # type: ignore[attr-defined]
                       **tree._interp_kwargs)  # type: ignore[attr-defined]
        entities.append(node)
        tree.last_interp = node  # type: ignore[attr-defined]
        return node

    numerical.factory = _make_interp
    return tree


def test_dataset_list_properties_inventory_guards_missing_derived_fields():
    tree = build_tree()
    cut = FNode(tag="cpt1", type_id="CutPoint2D", props={"data": "dset1"})
    tree.datasets.items["cpt1"] = cut

    listed = results.dataset_list(FWorker(tree.model), "Model", {})

    assert listed["count"] == 2
    assert listed["datasets"][1]["solution"] == "dset1"
    assert listed["datasets"][1]["component"] is None
    assert listed["datasets"][1]["geometry"] is None
    assert ("properties", ()) in cut.calls
    assert ("getString", ("solution",)) not in cut.calls
    assert ("getString", ("geom",)) not in cut.calls


def test_dataset_list_stops_when_has_property_worker_state_is_unknown():
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree()
    node = tree.datasets.items["dset1"]
    failure = JavaWorkerError("unresolved hasProperty", reply={"status": "FAILED", "failure": {
        "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True,
    }})

    def unresolved(name):
        node._guard("hasProperty", (name,))
        raise failure

    node.hasProperty = unresolved
    with pytest.raises(ExecutionContractError) as raised:
        ManagedBackend._dispatch_with_witness(
            "dataset.list", lambda: results.dataset_list(FWorker(tree.model), "Model", {}), effect="inspect",
        )
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert _worker_failure_unknown(raised.value)
    assert node.calls[-1] == ("hasProperty", ("solution",))
    assert not any(method == "getString" for method, _ in node.calls)


@pytest.mark.parametrize("mode", ["refused", "malformed", "absent", "unknown"])
def test_managed_dataset_list_property_existence_outcomes(tmp_path, mode):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._managed_backend import ManagedBackend
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []

    def handle(name):
        return {"$worker_handle": name, "generation": 71, "java_type": "Feature"}

    def transport(body, **_kwargs):
        kind, receiver, method, args = (body.get("type"), body.get("handle"),
                                        body.get("method"), body.get("args", []))
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model")
        elif (receiver, method) == ("model", "result"):
            value = handle("result")
        elif (receiver, method) == ("result", "dataset"):
            value = handle("datasets")
        elif (receiver, method) == ("datasets", "tags"):
            value = ["cut1"]
        elif (receiver, method) == ("datasets", "get"):
            value = handle("cut1")
        elif (receiver, method) == ("cut1", "getType"):
            value = "CutPoint2D"
        elif (receiver, method) == ("cut1", "hasProperty"):
            if args == ["solution"] and mode in {"refused", "unknown"}:
                unknown = mode == "unknown"
                return {**reply, "status": "FAILED", "ok": False,
                        "execution_state_unknown": unknown,
                        "failure": {"code": "ENGINE_CALL_FAILED" if unknown else "METHOD_REJECTED",
                                    "message": "synthetic terminal refusal",
                                    "execution_state_unknown": unknown,
                                    **({} if unknown else _PRE_INVOCATION_REFUSAL_MARKERS)}}
            value = "false" if args == ["solution"] and mode == "malformed" else False
        else:
            raise AssertionError((kind, receiver, method, args))
        return {**reply, "status": "SUCCEEDED", "ok": True, "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    run = lambda: ManagedBackend._dispatch_with_witness(
        "dataset.list", lambda: results.dataset_list(worker, "Model", {}), effect="inspect",
    )
    if mode == "unknown":
        with pytest.raises(ExecutionContractError) as raised:
            run()
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _worker_failure_unknown(raised.value)
        assert raised.value.details["witness"]["unknown_worker_replies"] == 1
        assert calls[-1][2:] == ("hasProperty", ["solution"])
    else:
        data = run()["data"]
        assert set(data) == {"datasets", "count", "tags", "read_errors"}
        assert data["count"] == 1 and data["datasets"][0]["solution"] is None
        if mode == "absent":
            assert data["read_errors"] == []
        else:
            assert len(data["read_errors"]) == 1
            error = data["read_errors"][0]
            assert (error["tag"], error["method"], error["property"]) == ("cut1", "hasProperty", "solution")
            assert error["code"] == ("METHOD_REJECTED" if mode == "refused" else "ENGINE_CALL_FAILED")
    assert not any(method == "getString" for _, _, method, _ in calls)


@pytest.mark.parametrize("target", ["tlist", "t"])
@pytest.mark.parametrize("mode", ["refused", "malformed", "unknown"])
def test_time_property_existence_failure_is_reported_without_getter(target, mode):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError

    tree = build_tree(study_steps=(("time", "Transient"),))
    node = (tree.studies.items["std1"].collections["feature"].items["time"]
            if target == "tlist" else FNode(tag="num1", type_id="Interp"))

    def has_property(name):
        node._guard("hasProperty", (name,))
        if name != target:
            return name in node.props
        if mode == "unknown":
            raise JavaWorkerError("unresolved", reply={"status": "FAILED", "failure": {
                "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}})
        if mode == "refused":
            raise _refusal()
        return "false"

    node.hasProperty = has_property
    errors = []
    run = (lambda: results._study_steps(tree.model, "std1", errors)) if target == "tlist" else (
        lambda: results._resolve_solution_axis(tree.model, node, {"solution": "sol1"}, 1, errors))
    if mode == "unknown":
        with pytest.raises(Exception) as raised:
            run()
        assert _worker_failure_unknown(raised.value)
    else:
        value = run()
        error = next(item for item in errors if item.get("property") == target)
        assert error["method"] == "hasProperty"
        if target == "tlist":
            assert value[0][0]["declared_output_times_error"] == error
        else:
            assert value["feature_times"] is None
    assert ("getDoubleArray", (target,)) not in node.calls


def test_numerical_list_exposes_failed_property_existence_check():
    tree = build_tree()
    node = FNode(tag="num1", type_id="Eval")
    node.hasProperty = lambda name: (_ for _ in ()).throw(_refusal()) if name == "expr" else False
    tree.numerical.items["num1"] = node

    listed = results.result_numerical_manage(tree.worker, "Model", {"action": "list"})

    assert listed["readback"]["readable"] is False
    assert [(error["tag"], error["property"]) for error in listed["read_errors"]] == [("num1", "expr")]
    assert not any(method == "getString" for method, _ in node.calls)


@pytest.mark.parametrize("operation", ["sample_path", "evaluate"])
def test_unreadable_solution_fallback_is_a_recorded_prewrite_refusal(monkeypatch, operation):
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree()
    node = tree.datasets.items["dset1"]
    node.hasProperty = lambda name: (_ for _ in ()).throw(_refusal())
    monkeypatch.setattr(results, "_resolve_dataset_binding", lambda *args, **kwargs: {
        "binding_complete": True, "dataset_type": "Solution", "solution": None,
    })
    if operation == "sample_path":
        call = lambda: results.sample_path(tree.worker, "Model", arguments(solution=None))
    else:
        call = lambda: results.result_evaluate(tree.worker, "Model", {"spec": {
            "expressions": ["T"], "solution": {"dataset": "dset1"},
        }})
    envelope = ManagedBackend._dispatch_with_witness(operation, call, effect="project_write")
    assert envelope["error"]["code"] == "DATASET_REFERENCE_UNREADABLE"
    assert envelope["error"]["details"]["read_errors"][0]["property"] == "solution"
    assert not any(method == "getString" for method, _ in node.calls)
    assert tree.numerical.items == {}


def test_evaluate_missing_solution_fallback_is_a_prewrite_refusal(monkeypatch):
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree()
    node = tree.datasets.items["dset1"]
    node.hasProperty = lambda name: False
    binding = {"binding_complete": True, "dataset_type": "Solution", "solution": None}
    monkeypatch.setattr(results, "_resolve_dataset_binding", lambda *args, **kwargs: binding)

    envelope = ManagedBackend._dispatch_with_witness(
        "result.evaluate", lambda: results.result_evaluate(tree.worker, "Model", {"spec": {
            "expressions": ["T"], "solution": {"dataset": "dset1"},
        }}), effect="project_write",
    )
    assert envelope["error"]["code"] == "DATASET_BINDING_INCOMPLETE"
    assert envelope["error"]["stage"] == "validation"
    assert envelope["error"]["details"]["dataset_binding"] == binding
    assert envelope["data"]["witness"]["mutation_issued"] is False
    assert ("getString", ("solution",)) not in node.calls
    assert tree.numerical.items == {}


@pytest.mark.parametrize("solution", [None, "sol1"])
def test_sample_path_does_not_probe_missing_derived_solution(solution):
    from comsol_mcp._java_worker import JavaWorkerError

    class StrictCut(FNode):
        def hasProperty(self, name):
            self._guard("hasProperty", (name,))
            return name in self.props

        def getString(self, name):
            self._guard("getString", (name,))
            if name not in self.props:
                raise JavaWorkerError("Unknown property", reply={"status": "FAILED", "failure": {
                    "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True,
                }})
            return self.props[name]

    tree = build_tree()
    cut = StrictCut(tag="cut1", type_id="CutPoint2D", props={"data": "missing"})
    tree.datasets.items["cut1"] = cut
    payload = arguments(samples=3, solution=solution)
    payload["spec"]["dataset"] = "cut1"
    with pytest.raises(PreWriteRefusal) as raised:
        call_sample(tree, payload)
    assert raised.value.code == ("INVALID_REQUEST" if solution is None else "DATASET_BINDING_INCOMPLETE")
    assert raised.value.stage == "validation"
    binding = raised.value.details["dataset_binding"]
    assert binding["binding_complete"] is False
    assert binding["dataset_edges"] == [{"property": "data", "from": "cut1", "to": "missing"}]
    assert any(error["code"] == "DATASET_REFERENCE_MISSING" for error in binding["read_errors"])
    assert ("hasProperty", ("solution",)) in cut.calls
    assert ("getString", ("solution",)) not in cut.calls


@pytest.mark.parametrize("inventory", ["dangling", "empty"])
@pytest.mark.parametrize("solution", [None, "sol1"])
@pytest.mark.parametrize("mode", ["absent", "refused", "malformed", "unknown"])
def test_managed_sample_path_missing_solution_witness(tmp_path, inventory, solution, mode):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._managed_backend import ManagedBackend
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []

    def handle(name):
        return {"$worker_handle": name, "generation": 71, "java_type": "Feature"}

    def transport(body, **_kwargs):
        kind, receiver, method, args = (body.get("type"), body.get("handle"),
                                        body.get("method"), body.get("args", []))
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model")
        elif (receiver, method) == ("model", "result"):
            value = handle("result")
        elif (receiver, method) == ("result", "dataset"):
            value = handle("datasets")
        elif (receiver, method) == ("datasets", "tags"):
            value = ["cut1"]
        elif (receiver, method) == ("datasets", "get") and args == ["cut1"]:
            value = handle("cut1")
        elif (receiver, method) == ("model", "sol"):
            value = handle("sols")
        elif (receiver, method) == ("sols", "tags"):
            value = ["sol1"]
        elif (receiver, method) == ("model", "modelNode"):
            value = handle("modelnodes")
        elif (receiver, method) == ("modelnodes", "tags"):
            value = []
        elif (receiver, method) == ("cut1", "getType"):
            value = "CutPoint2D"
        elif (receiver, method) == ("cut1", "properties"):
            value = ["data"] if inventory == "dangling" else []
        elif (receiver, method) == ("cut1", "getString") and args == ["data"]:
            value = "missing_dataset"
        elif (receiver, method) == ("cut1", "hasProperty") and args == ["solution"]:
            if mode in {"refused", "unknown"}:
                unknown = mode == "unknown"
                return {**reply, "status": "FAILED", "ok": False,
                        "execution_state_unknown": unknown,
                        "failure": {"code": "ENGINE_CALL_FAILED" if unknown else "METHOD_REJECTED",
                                    "message": "synthetic solution property check",
                                    "execution_state_unknown": unknown,
                                    **({} if unknown else _PRE_INVOCATION_REFUSAL_MARKERS)}}
            value = "false" if mode == "malformed" else False
        else:
            raise AssertionError((kind, receiver, method, args))
        return {**reply, "status": "SUCCEEDED", "ok": True, "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    run = lambda: ManagedBackend._dispatch_with_witness(
        "result.sample_path", lambda: results.sample_path(
            worker, "Model", arguments(dataset="cut1", solution=solution)), effect="project_write",
    )
    if mode == "unknown":
        with pytest.raises(ExecutionContractError) as raised:
            run()
        assert _worker_failure_unknown(raised.value)
        assert raised.value.details["witness"]["unknown_worker_replies"] == 1
        assert calls[-1][2:] == ("hasProperty", ["solution"])
    else:
        envelope = run()
        error = envelope["error"]
        expected = ("DATASET_BINDING_INCOMPLETE" if solution else
                    "INVALID_REQUEST" if mode == "absent" else "DATASET_REFERENCE_UNREADABLE")
        assert envelope["success"] is False and error["code"] == expected
        assert error["stage"] == "validation"
        witness = envelope["data"]["witness"]
        assert witness["mutation_issued"] is False and witness.get("unknown_worker_replies", 0) == 0
        binding = error["details"]["dataset_binding"]
        assert binding["dataset"] == "cut1" and binding["binding_complete"] is False
        assert any(item["code"] in {"DATASET_REFERENCE_MISSING", "PROPERTY_MISSING"}
                   for item in binding["read_errors"])
        if inventory == "dangling":
            assert binding["dataset_edges"] == [{"property": "data", "from": "cut1", "to": "missing_dataset"}]
        if mode in {"refused", "malformed"}:
            assert error["details"]["read_errors"][0]["property"] == "solution"
    assert not any(method == "getString" and args == ["solution"] for _, _, method, args in calls)
    assert not any(method in {"create", "set", "remove"} for _, _, method, _ in calls)


@pytest.mark.parametrize("operation", ["evaluate", "at_points"])
@pytest.mark.parametrize("inventory", ["dangling", "empty"])
@pytest.mark.parametrize("solution", [None, "sol1"])
def test_managed_evaluation_refuses_incomplete_derived_binding(operation, inventory, solution):
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree()
    cut = FNode(tag="cut1", type_id="CutPoint2D",
                props={"data": "missing_dataset"} if inventory == "dangling" else {})
    tree.datasets.items["cut1"] = cut
    spec = {"expressions": ["T"], "solution": {"dataset": "cut1", "solution": solution}}
    call = (lambda: results.result_evaluate(tree.worker, "Model", {"spec": spec})) if operation == "evaluate" else (
        lambda: results.result_at_points(tree.worker, "Model", {"spec": spec, "points": [[0.0, 0.0]]}))
    envelope = ManagedBackend._dispatch_with_witness(f"result.{operation}", call, effect="project_write")
    error = envelope["error"]
    assert error["code"] == "DATASET_BINDING_INCOMPLETE" and error["stage"] == "validation"
    binding = error["details"]["dataset_binding"]
    assert binding["binding_complete"] is False and binding["read_errors"]
    assert envelope["data"]["witness"]["mutation_issued"] is False
    assert ("getString", ("solution",)) not in cut.calls
    assert tree.numerical.items == {}


def test_solution_axis_skips_missing_numerical_time_property():
    tree = build_tree()
    feature = FNode(tag="num1", type_id="Interp", props={})
    axis = results._resolve_solution_axis(tree.model, feature, {"solution": "sol1"}, 1, [])
    assert axis["feature_times"] is None
    assert ("properties", ()) in feature.calls
    assert ("getDoubleArray", ("t",)) not in feature.calls


@pytest.mark.parametrize("method", ["getType", "properties", "getString"])
def test_dataset_graph_readers_preserve_unknown_worker_failure(method):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError

    failure = JavaWorkerError("unresolved graph read", reply={"status": "FAILED", "failure": {
        "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True,
    }})
    node = FNode(type_id="CutPoint2D", props={"data": "dset1"}, raises={method: failure})
    readers = {
        "getType": lambda: results._dataset_node_type(node),
        "properties": lambda: results._dataset_property_inventory(node),
        "getString": lambda: results._dataset_reference_value(node, "data", required=True),
    }
    with pytest.raises(ExecutionContractError) as raised:
        readers[method]()
    assert _worker_failure_unknown(raised.value)
    assert node.calls[-1][0] == method


def test_fake_function_inventory_is_explicit_and_missing_inventory_fails_closed():
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree()
    backend = object.__new__(ManagedBackend)
    assert backend._external_function_present("Model", bound_model=tree.model) is False
    tree.model.collections["func"].items["external1"] = FNode(tag="external1", type_id="External")
    assert backend._external_function_present("Model", bound_model=tree.model) is True
    tree.model.collections["func"].items.clear()
    del tree.components.items["comp1"].collections["func"]
    with pytest.raises(ExecutionContractError):
        backend._external_function_present("Model", bound_model=tree.model)


def default_values(expressions: Sequence[str] = ("T",), *, times: Sequence[float] | None = None,
                   profile: Any = None) -> Any:
    """A value matrix ``[expression][solnum][point]`` built from the coord payload.

    ``times`` is the set of *stored solutions* the fake engine returns: the
    matrix must have exactly one block per stored solution, because the adapter
    reads the time axis per stored solution.  ``tree_values`` below derives it
    from the tree so the fake data and the fake solution axis cannot disagree.
    """
    if profile is None:
        profile = lambda expression, index, x, time_value: 300.0 + 1000.0 * x  # noqa: E731

    def build(node: FInterp, coord: Any) -> Any:
        points = [list(column) for column in zip(*coord)] if coord else []
        solnums = list(times) if times else [0.0]
        out = []
        for expression_index, expression in enumerate(expressions):
            per_solution = []
            for time_value in solnums:
                per_solution.append(
                    [profile(expression, expression_index, point[0], time_value) for point in points]
                )
            out.append(per_solution)
        return out

    return build


def tree_values(tree: Tree, profile: Any = None, expressions: Sequence[str] = ("T",)) -> Any:
    """``default_values`` for ``tree``: one value block per stored solution it declares."""
    return default_values(expressions, times=tree._times, profile=profile)  # type: ignore[attr-defined]


@contextmanager
def install_values(builder: Any):
    """Hook the Interp computation to the coord payload the adapter sets."""
    original_set = FInterp.set

    def patched(self: FInterp, name: str, value: Any) -> None:
        original_set(self, name, value)
        if name == "coord":
            coord = value["data"] if isinstance(value, Mapping) else value
            if self.values is None:
                self.values = builder(self, coord)

    FInterp.set = patched  # type: ignore[assignment]
    try:
        yield
    finally:
        FInterp.set = original_set  # type: ignore[assignment]


def arguments(*, dataset: str = "dset1", solution: Any = "sol1", expressions: Sequence[str] = ("T",),
              start: Sequence[float] = (0.0, 0.005, 0.0025), end: Sequence[float] = (0.01, 0.005, 0.0025),
              samples: int = 21, **extra: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"expressions": expressions, "dataset": dataset, "solution": solution}
    spec.update(extra.pop("spec", {}))
    body: dict[str, Any] = {"spec": spec,
                            "path_definition": {"kind": "line", "start": list(start), "end": list(end),
                                                "samples": samples}}
    body.update(extra)
    return body


def call_sample(tree: Tree, body: Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    payload = arguments(**kwargs) if body is None else dict(body)
    return results.sample_path(tree.worker, "Model", payload)


def expect_error(code: str, body: Mapping[str, Any]) -> ExecutionContractError:
    with pytest.raises(ExecutionContractError) as info:
        results.sample_path(FWorker(FModel(tag="Model")), "Model", dict(body))
    assert info.value.code == code, f"expected {code}, got {info.value.code}: {info.value}"
    return info.value


def x_of(point: Sequence[float]) -> float:
    return float(point[0])


# ---------------------------------------------------------------------------
# registry / wiring
# ---------------------------------------------------------------------------


def test_operation_is_published_with_the_catalogue_effect() -> None:
    assert results.OPERATIONS["result.sample_path"] is results.sample_path
    assert "dataset.list" in results.OPERATIONS
    assert "result.evaluate" in results.OPERATIONS
    assert IMPLEMENTED_OPERATIONS >= {"result.sample_path"}
    assert OPERATION_ORIGINS["result.sample_path"] == "_g3_results"
    assert EFFECTS["result.sample_path"] == "EVALUATE"
    assert "result.sample_path" in REQUIRES_ISOLATION
    assert DISPATCH["result.sample_path"] is results.sample_path


def test_aggregator_dispatch_reaches_the_adapter() -> None:
    tree = build_tree(study_steps=(("stat", "Stationary"),))
    values = tree_values(tree)
    with install_values(values):
        data = dispatch("result.sample_path", tree.worker, "Model", arguments(samples=3))
    assert data["sample_count"] == 3
    assert data["status"]["status"] == "APPLIED"


def test_unknown_operation_is_refused_by_the_aggregator() -> None:
    with pytest.raises(ExecutionContractError) as info:
        dispatch("result.sample_path_typo", FWorker(FModel(tag="Model")), "Model", {})
    assert info.value.code == "UNSUPPORTED_OPERATION"


def test_accepted_spec_keys_match_the_published_evaluation_spec() -> None:
    """``common.schema.json`` owns the spec vocabulary; the adapter must not invent keys.

    The only accepted keys outside ``EvaluationSpec`` are the flat ``dataset`` the
    W16 driver itself sends and the per-solution selection keys that are refused
    explicitly (``API_UNSUPPORTED``) rather than ignored.
    """
    schema = json.loads((REPO_ROOT / "docs" / "comsol_mcp_design_v1" / "common.schema.json")
                        .read_text(encoding="utf-8"))
    evaluation = schema["$defs"]["EvaluationSpec"]
    assert evaluation["additionalProperties"] is False
    published = set(evaluation["properties"])
    extras = set(results.ACCEPTED_SPEC_KEYS) - published
    assert extras == {"dataset"} | set(results.REFUSED_SPEC_KEYS)
    assert set(results.ACCEPTED_SOLUTION_SPEC_KEYS) == set(schema["$defs"]["SolutionSpec"]["properties"])
    assert "dataset" in schema["$defs"]["SolutionSpec"]["required"]


# ---------------------------------------------------------------------------
# argument validation (nothing is written before the refusal)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"spec": {"expressions": ["T"], "dataset": "dset1", "solution": "sol1"}},
    {"path_definition": {"kind": "line", "start": [0, 0, 0], "end": [1, 1, 1], "samples": 2}},
    {"spec": {}, "path_definition": {"kind": "line", "start": [0, 0, 0], "end": [1, 1, 1], "samples": 2}},
])
def test_missing_required_fields_are_invalid_requests(body: Mapping[str, Any]) -> None:
    tree = build_tree()
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, body)
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == []
    assert tree.numerical.items == {}


def test_unknown_argument_key_is_refused() -> None:
    body = arguments()
    body["unexpected"] = 1
    expect_error("INVALID_REQUEST", body)


def test_unknown_spec_field_is_refused() -> None:
    expect_error("INVALID_REQUEST", arguments(spec={"mystery": 1}))


@pytest.mark.parametrize("expressions", [[], ["T", "T"], ["T", 1], "T"])
def test_bad_expression_lists_are_refused(expressions: Any) -> None:
    expect_error("INVALID_REQUEST", arguments(expressions=expressions))


def test_too_many_expressions_are_refused() -> None:
    expressions = [f"e{index}" for index in range(results.MAX_EXPRESSIONS + 1)]
    expect_error("INVALID_REQUEST", arguments(expressions=expressions))


@pytest.mark.parametrize("kind", ["arc", "curve", "polyline", "spiral", ""])
def test_unsupported_path_kinds_are_refused_before_any_engine_call(kind: str) -> None:
    tree = build_tree()
    body = arguments()
    body["path_definition"]["kind"] = kind
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, body)
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == []


@pytest.mark.parametrize("samples", [0, 1, -1, 1.5, "5", True, results.MAX_SAMPLE_POINTS + 1])
def test_invalid_sample_counts_are_refused(samples: Any) -> None:
    expect_error("INVALID_REQUEST", arguments(samples=samples))


@pytest.mark.parametrize("start,end", [
    ([0.0, 0.0], [1.0, 1.0, 1.0]),
    ([0.0, 0.0, 0.0], [1.0, 1.0, 1.0, 1.0]),
    ([], [1.0, 1.0, 1.0]),
    ("000", [1.0, 1.0, 1.0]),
    ([0.0, "x", 0.0], [1.0, 1.0, 1.0]),
    ([0.0, float("nan"), 0.0], [1.0, 1.0, 1.0]),
    ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]),
])
def test_bad_path_coordinates_are_refused(start: Any, end: Any) -> None:
    expect_error("INVALID_REQUEST", arguments(start=start, end=end))


def test_missing_dataset_is_refused() -> None:
    body = arguments()
    del body["spec"]["dataset"]
    expect_error("INVALID_REQUEST", body)


def test_units_count_must_match_the_expression_count() -> None:
    expect_error("INVALID_REQUEST", arguments(spec={"units": ["K", "K"]}))


@pytest.mark.parametrize("spec", [
    {"selection": {"kind": "all"}},
    {"aggregate": "integral"},
    {"complex_mode": "phase"},
    {"weight_expression": "1"},
    {"storage": "artifact"},
    {"inner": [1, 2]},
    {"time": [{"value": 1.0, "unit": "s"}]},
])
def test_unimplemented_evaluation_spec_options_are_refused(spec: Mapping[str, Any]) -> None:
    expect_error("API_UNSUPPORTED", arguments(spec=spec))


def test_aggregate_none_and_storage_inline_are_accepted() -> None:
    tree = build_tree()
    with install_values(tree_values(tree)):
        data = call_sample(tree, arguments(spec={"aggregate": "none", "complex_mode": "real", "storage": "inline"},
                                           samples=3))
    assert data["sample_count"] == 3


def test_solution_may_be_given_as_a_solution_spec_object() -> None:
    tree = build_tree()
    body = arguments()
    body["spec"]["solution"] = {"dataset": "dset1", "solution": "sol1"}
    with install_values(tree_values(tree)):
        data = call_sample(tree, body, samples=3)
    assert data["dataset"] == "dset1"
    assert data["solution"] == "sol1"


def test_solution_spec_object_with_unsupported_inner_is_refused() -> None:
    body = arguments()
    body["spec"]["solution"] = {"dataset": "dset1", "solution": "sol1", "inner": "first"}
    expect_error("API_UNSUPPORTED", body)


@pytest.mark.parametrize("expression", ["x", "y", "z", "solnum", "t", "time", "t "])
def test_expression_names_that_collide_exactly_with_an_owned_column_are_refused(expression: str) -> None:
    """These names are written by the adapter itself, so a value column would overwrite them."""
    tree = build_tree(times=[0.0, 1.0], study_steps=(("time", "Transient"),))
    with install_values(tree_values(tree)):
        with pytest.raises(ExecutionContractError) as info:
            call_sample(tree, arguments(expressions=[expression], samples=3))
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == [], "the refusal must happen before the ephemeral write"


def test_temperature_expression_is_accepted_on_a_time_dependent_dataset() -> None:
    """Chain B samples ``T`` on a transient dataset; a case-folded rule would break it."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["sample_count"] == 9
    assert "T" in data["samples"][0]


def test_case_variant_expression_collisions_are_refused() -> None:
    expect_error("INVALID_REQUEST", arguments(expressions=["T", "t_2", "T_2"]))


# ---------------------------------------------------------------------------
# identity resolution (still before the ephemeral write)
# ---------------------------------------------------------------------------


def test_unknown_dataset_is_refused_before_creating_anything() -> None:
    tree = build_tree()
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, arguments(dataset="dset9"))
    assert info.value.code == "NODE_NOT_FOUND"
    assert tree.numerical.calls == []


def test_unknown_solution_is_refused_before_creating_anything() -> None:
    tree = build_tree()
    body = arguments()
    body["spec"]["solution"] = "sol7"
    tree.datasets.items["dset1"].props["solution"] = "sol7"
    with install_values(tree_values(tree)):
        with pytest.raises(ExecutionContractError) as info:
            call_sample(tree, body, samples=3)
    assert info.value.code == "NODE_NOT_FOUND"
    assert tree.numerical.calls == []


def test_dataset_and_solution_mismatch_is_refused() -> None:
    tree = build_tree()
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, arguments(solution="sol2"))
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == []


def test_path_dimension_must_match_the_geometry() -> None:
    tree = build_tree(sdim=3)
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, arguments(start=(0.0, 0.0), end=(0.01, 0.0), samples=3))
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == []


def test_a_dataset_without_solution_property_needs_an_explicit_solution() -> None:
    tree = build_tree(dataset_props={"comp": "comp1", "geom": "geom1"})
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, arguments(solution=None))
    assert info.value.code == "INVALID_REQUEST"


def test_dataset_without_solution_property_rejects_even_an_explicit_solution() -> None:
    """A requested solution tag cannot prove which solution a dataset uses."""
    tree = build_tree(dataset_props={"comp": "comp1", "geom": "geom1"}, study_steps=(("stat", "Stationary"),))
    with install_values(tree_values(tree)):
        with pytest.raises(ExecutionContractError) as info:
            call_sample(tree, arguments(samples=3))
    assert info.value.code == "NODE_NOT_FOUND"
    assert tree.numerical.calls == []


def test_component_and_geometry_fall_back_to_the_single_component() -> None:
    tree = build_tree(dataset_props={})
    with install_values(tree_values(tree)):
        data = call_sample(tree, arguments(samples=3))
    assert data["points"]["coordinate_unit"] == "m"
    assert data["points"]["space_dimension"] == 3


# ---------------------------------------------------------------------------
# steady-state sampling (chain A shape)
# ---------------------------------------------------------------------------


def steady_tree(*, samples: int = 21, t0: float = 300.0, t1: float = 400.0, length: float = 0.01) -> Tree:
    def profile(expression: str, index: int, x: float, time_value: float) -> float:
        return t0 + (t1 - t0) * (x / length)

    return build_tree(study_steps=(("stat", "Stationary"),)), profile


def test_steady_state_rows_have_coordinates_and_no_time_column() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=21)
    rows = data["samples"]
    assert len(rows) == 21
    assert data["sample_count"] == 21
    assert set(rows[0]) == {"x", "y", "z", "solnum", "T"}
    assert "t" not in rows[0] and "time" not in rows[0]
    assert data["time_values"] is None and data["time_steps"] is None
    assert data["solution_axis"]["time_dependent"] is False
    assert [row["x"] for row in rows] == pytest.approx(
        [0.01 * index / 20 for index in range(21)])
    assert all(row["y"] == 0.005 and row["z"] == 0.0025 for row in rows)
    assert all(row["solnum"] == 1 for row in rows)
    assert rows[-1]["T"] == pytest.approx(400.0)


def test_steady_state_coordinate_payload_is_a_row_major_double_matrix() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        call_sample(tree, samples=3)
    interp = tree.interp()
    assert interp is not None
    payload = interp.payloads["coord"]
    assert payload["java_signature"] == "double[][]"
    assert payload["kind"] == "float64"
    assert payload["shape"] == [3, 3]
    assert payload["data"][0] == [0.0, 0.005, 0.01]      # x row first
    assert payload["data"][1] == [0.005, 0.005, 0.005]   # y row
    assert payload["data"][2] == [0.0025, 0.0025, 0.0025]
    assert interp.props["expr"] == ["T"]
    assert interp.props["data"] == "dset1"


def test_units_echo_the_model_length_unit_and_the_engine_expression_unit() -> None:
    tree, profile = steady_tree()
    interp_unit: dict[str, Any] = {}

    def builder(node: FInterp, coord: Any) -> Any:
        node.props["unit"] = ["K"]
        return tree_values(tree, profile)(node, coord)

    with install_values(builder):
        data = call_sample(tree, samples=3)
    assert data["units"]["x"] == "m"
    assert data["units"]["y"] == "m"
    assert data["units"]["z"] == "m"
    assert data["units"]["T"] == "K"
    assert data["points"]["coordinate_unit"] == "m"


def test_requested_expression_units_are_written_with_set_index() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        call_sample(tree, spec={"units": ["K"]}, samples=3)
    interp = tree.interp()
    assert interp is not None
    assert interp.props["unit"] == ["K"]
    assert ("setIndex", ("unit", "K", 0)) in interp.calls


def test_ephemeral_feature_is_created_read_and_removed() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=21)
    assert tree.numerical.items == {}
    assert data["cleanup"] == {"tag": "cmssp1", "type_id": "Interp", "created": True, "removed": True,
                               "verified_removed": True, "cleanup_failed": False, "error": None}
    assert data["status"]["status"] == "APPLIED"
    assert data["status"]["execution_state_unknown"] is False
    assert data["ephemeral_feature"]["tag"] == "cmssp1"
    assert data["ephemeral_feature"]["property_readback"]["data"] == "dset1"


def test_a_second_call_uses_the_next_free_ephemeral_tag() -> None:
    tree, profile = steady_tree()
    tree.numerical.items["cmssp1"] = FInterp("cmssp1")
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["cleanup"]["tag"] == "cmssp2"
    assert set(tree.numerical.items) == {"cmssp1"}


def test_complex_data_is_flagged_and_the_real_part_is_returned() -> None:
    tree, profile = steady_tree()
    tree._complex = True  # type: ignore[attr-defined]
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["complex"] is True
    assert data["complex_mode"] == "real"
    assert data["samples"][0]["T"] == pytest.approx(300.0)


# ---------------------------------------------------------------------------
# transient sampling (chain B shape)
# ---------------------------------------------------------------------------


def transient_tree(*, times: Sequence[float] = (0.0, 0.5, 1.0), t0: float = 300.0, delta: float = 20.0,
                   length: float = 0.01, alpha: float = 1e-3, solver_values: Any = "auto",
                   feature_times: Any = "auto", study_steps: Sequence[tuple[str, str]] = (("time", "Transient"),),
                   solver_unavailable: Sequence[str] = ()) -> tuple[Tree, Any]:
    def profile(expression: str, index: int, x: float, time_value: float) -> float:
        return t0 + delta * math.sin(math.pi * x / length) * math.exp(
            -alpha * (math.pi / length) ** 2 * time_value)

    tree = build_tree(times=times, study_steps=study_steps,
                      solver_values=list(times) if solver_values == "auto" else solver_values,
                      solver_unavailable=solver_unavailable,
                      feature_times=list(times) if feature_times == "auto" else feature_times)
    return tree, profile


def test_transient_rows_span_every_stored_solution_and_carry_the_time_column() -> None:
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=5)
    rows = data["samples"]
    assert len(rows) == 15  # 3 stored solutions x 5 path points
    assert data["time_steps"] == 3
    assert data["time_values"] == [0.0, 0.5, 1.0]
    assert set(rows[0]) == {"x", "y", "z", "solnum", "time", "T"}
    assert rows[0]["time"] == 0.0
    assert rows[5]["time"] == 0.5
    # C07a: the case-ambiguous 't' alias is gone; the column contract is the
    # published, order-independent way to resolve keys.
    roles = data["roles"]
    assert roles["time"] == "time"
    assert roles["solution_index"] == "solnum"
    assert roles["expressions"] == {"T": "T"}
    assert any(column["name"] == "time" and column["role"] == "time" for column in data["columns"])
    assert any(column["name"] == "T" and column["role"] == "expression" for column in data["columns"])
    assert [row["solnum"] for row in rows] == [1] * 5 + [2] * 5 + [3] * 5
    assert data["units"]["time"] == "s"
    assert data["solution_axis"]["time_dependent"] is True
    assert data["solution_axis"]["source"] == "numerical_feature.t"


def test_transient_time_axis_can_come_from_get_pvals() -> None:
    tree, profile = transient_tree(feature_times=None)
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["solution_axis"]["source"] == "solver_sequence.getPVals"
    assert data["time_values"] == [0.0, 0.5, 1.0]


def test_transient_time_axis_falls_back_to_the_declared_output_times() -> None:
    tree, profile = transient_tree(feature_times=None, solver_values=None)
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["solution_axis"]["source"] == "study_step.tlist"
    assert data["solution_axis"]["status"] == "declared"
    assert data["time_values"] == [0.0, 0.5, 1.0]


def test_transient_dataset_without_a_readable_axis_publishes_no_time_column() -> None:
    tree, profile = transient_tree(feature_times=None, solver_values=None)
    tree.studies.items["std1"].collections["feature"].items["time"].props["tlist"] = None
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["time_values"] is None
    assert data["time_steps"] is None
    assert all("t" not in row and "time" not in row for row in data["samples"])
    assert data["solution_axis"]["status"] == "unavailable"
    assert "no time column is published" in " ".join(data["notes"])


def test_multi_step_study_uses_the_feature_time_property_and_records_the_ambiguity() -> None:
    tree, profile = transient_tree(study_steps=(("stat", "Stationary"), ("time", "Transient")))
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["solution_axis"]["study_steps"] == [{"tag": "stat", "type": "Stationary"},
                                                    {"tag": "time", "type": "Transient"}]
    assert data["solution_axis"]["source"] == "numerical_feature.t"
    assert data["solution_axis"]["time_dependent"] is True


def test_multi_step_study_without_a_feature_time_property_is_unavailable() -> None:
    tree, profile = transient_tree(study_steps=(("stat", "Stationary"), ("time", "Transient")),
                                  feature_times=None)
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["solution_axis"]["status"] == "unavailable"
    assert "cannot attribute" in (data["solution_axis"]["reason"] or "")
    assert data["time_values"] is None


def test_stationary_step_with_a_feature_time_property_records_the_conflict() -> None:
    tree, profile = transient_tree(study_steps=(("stat", "Stationary"),))
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["solution_axis"]["time_dependent"] is False
    assert data["solution_axis"]["conflicts"], "the contradictory t readback must be recorded"
    assert data["time_values"] is None


# ---------------------------------------------------------------------------
# failure and cleanup reporting
# ---------------------------------------------------------------------------


def test_get_data_refused_by_the_worker_is_reported_with_its_allowlist_entry() -> None:
    tree, profile = steady_tree()
    tree._interp_kwargs["unavailable"] = ("getData",)  # type: ignore[attr-defined]
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["samples"] == []
    assert data["status"]["ok"] is False
    assert data["status"]["status"] in {"FAILED", "EXECUTION_STATE_UNKNOWN"}
    assert data["status"]["engine_error"]["code"] in {"ENGINE_CALL_FAILED", "API_UNSUPPORTED"}
    assert data["allowlist_entry_required"] == ["getData"]
    assert tree.numerical.items == {}, "the ephemeral node must still be removed"


def test_an_unknown_expression_rejected_by_the_engine_is_reported_not_invented() -> None:
    """COMSOL refuses an unknown expression; the adapter must report it, never fill rows."""
    tree, profile = steady_tree()
    tree._interp_kwargs["raises"] = {  # type: ignore[attr-defined]
        "getData": FakeEngineError("COMSOL: Unknown variable U", code="ENGINE_CALL_FAILED"),
    }
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, arguments(expressions=["U"], samples=3))
    assert data["samples"] == []
    assert data["sample_count"] == 0
    assert data["status"]["ok"] is False
    assert data["status"]["status"] in {"FAILED", "EXECUTION_STATE_UNKNOWN"}
    assert data["status"]["engine_error"]["code"] == "ENGINE_CALL_FAILED"
    assert "getData" in data["status"]["engine_error"]["message"]
    assert any(item["method"] == "getData" and item["code"] == "ENGINE_CALL_FAILED" for item in data["read_errors"])
    assert tree.numerical.items == {}, "the ephemeral node is removed even when getData fails"


def test_non_finite_sample_values_are_refused_instead_of_published() -> None:
    tree, profile = steady_tree()
    values = tree_values(tree, lambda expression, index, x, time_value: float("nan"))
    with install_values(values):
        data = call_sample(tree, samples=3)
    assert data["samples"] == []
    assert data["status"]["engine_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert "not finite" in data["status"]["engine_error"]["message"]
    assert tree.numerical.items == {}


def test_a_shorter_coordinate_vector_is_refused() -> None:
    tree, profile = steady_tree()

    def builder(node: FInterp, coord: Any) -> Any:
        return [[[1.0, 2.0]]]  # 2 values for 3 requested points

    with install_values(builder):
        data = call_sample(tree, samples=3)
    assert data["samples"] == []
    assert "coordinates for 3 requested path points" in data["status"]["engine_error"]["message"]
    assert tree.numerical.items == {}


def test_a_removal_failure_is_reported_as_an_unknown_execution_state() -> None:
    tree, profile = steady_tree()
    tree.numerical.unavailable = {"remove"}
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["cleanup"]["cleanup_failed"] is True
    assert data["cleanup"]["verified_removed"] is False
    assert data["status"]["execution_state_unknown"] is True
    assert data["status"]["status"] == "EXECUTION_STATE_UNKNOWN"
    assert data["status"]["partial_change"] is True
    assert data["engine_error"] is None, "the samples were read; only the cleanup failed"
    assert data["samples"], "the real samples are still reported next to the cleanup failure"
    assert "cmssp1" in tree.numerical.items, "the leftover node is visible to the caller"
    assert any(item["method"] == "remove" for item in data["read_errors"])


def test_a_create_failure_is_reported_without_claiming_a_change() -> None:
    tree, profile = steady_tree()
    tree.numerical.unavailable = {"create"}
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["cleanup"]["created"] is False
    assert data["status"]["status"] == "FAILED"
    assert data["status"]["engine_error"]["code"] in {"ENGINE_CALL_FAILED", "API_UNSUPPORTED"}
    assert "result.numerical.create(Interp)" in data["status"]["not_executed"]
    assert data["samples"] == []


def test_a_create_that_fails_but_still_creates_is_reconciled_and_removed() -> None:
    tree, profile = steady_tree()

    original_create = tree.numerical.create

    def failing_create(tag: str, *args: Any) -> Any:
        node = original_create(tag, *args)
        raise FakeEngineError("ENGINE_CALL_FAILED: connection lost after create")

    tree.numerical.create = failing_create  # type: ignore[assignment]
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["cleanup"]["created"] is True
    assert data["cleanup"]["reconciled"] is True
    assert data["cleanup"]["verified_removed"] is True
    assert tree.numerical.items == {}


def test_result_at_points_publishes_native_expression_units_and_verified_complex_coordinates(monkeypatch) -> None:
    tree = build_tree(
        sdim=2, length_unit="m",
        solver_parameter_names=["lambda"],
        solver_parameter_rows={1: ((193.4e12,), (-2.5e9,))},
        solver_parameter_units={"lambda": "1/m"},
        solver_size=(100, 1), solver_type="Eigenfrequency",
        solver_sequence_type="Stored", solver_attached=False,
    )
    real = [[[1.0, 2.0]]]
    imag = [[[0.5, -0.25]]]
    coordinates = [[0.0, 1.0], [0.0, 0.0]]

    def factory(tag: str, type_id: str) -> FInterp:
        return FInterp(tag, type_id, complex_=True,
                       props={"data": None, "expr": [], "unit": ["V/m"], "coord": None})

    tree.numerical.factory = factory

    def set_interpolation_coordinates(self: FInterp, values: Any) -> None:
        self._guard("setInterpolationCoordinates", (values,))
        self.coords = values
        self.values = real

    def get_imag_data(self: FInterp) -> Any:
        self._guard("getImagData", ())
        return imag

    def get_coordinates(self: FInterp) -> Any:
        self._guard("getCoordinates", ())
        return self.coords

    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", set_interpolation_coordinates,
                        raising=False)
    monkeypatch.setattr(FInterp, "getImagData", get_imag_data, raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", get_coordinates, raising=False)

    result = results.result_at_points(tree.worker, "Model", {
        "points": [[0.0, 0.0], [1.0, 0.0]], "coordinate_unit": "m",
        "spec": {"expressions": ["ewfd.Ez"],
                 "solution": {"dataset": "dset1"},
                 "complex_mode": "preserve"},
    })
    assert result["status"]["ok"] is True, result["status"]
    assert result["complex_mode"] == "preserve" and result["is_complex"] is True
    assert result["expression_units"] == {"ewfd.Ez": "V/m"}
    assert result["expression_unit_source"].startswith("NumericalFeature.getStringArray('unit')")
    assert result["coordinate_readback"] == {
        "status": "VERIFIED", "coordinates": coordinates, "unit": "m"}
    assert result["solution_axes"]["pair_mapping_complete"] is False
    count_observation = result["solution_axes"]["numeric_count_observation"]
    assert count_observation["status"] == "VERIFIED_SINGLE_STORED_NUMERIC_COUNT"
    assert count_observation["numeric_solution_count"] == 1
    assert result["solution_axes"]["inner"] == []
    assert result["field_array"] is None
    budget = result["result_budget"]["records"][0]
    assert budget["status"] == "PASS" and budget["allowed"] is True
    assert budget["solution_axes_verification_scope"] == "numeric_singleton_count_only"
    assert budget["solution_axes_pair_mapping_complete"] is False
    assert budget["solution_count_observation"]["source"] == count_observation["source"]
    assert result["values"] == [[[{"real": 1.0, "imag": 0.5},
                                  {"real": 2.0, "imag": -0.25}]]]
    methods, modelutil = java_allow_lists()
    assert {"getImagData", "getCoordinates", "setInterpolationCoordinates"} <= (methods | modelutil)


def _attached_frequency_tree(*, solver_size=(100, 1), solver_size_multi=(1, 1),
                             names=("freq",), levels=1, level_names=("freq",),
                             outer_solnums=(), dataset_solution="sol1",
                             geom_entity_counts=None):
    return build_tree(
        sdim=2, length_unit="m",
        dataset_props={"solution": dataset_solution, "comp": "comp1", "geom": "geom1"},
        solver_parameter_names=names,
        solver_parameter_rows={1: ((193414489032258.03,), (0.0,))},
        solver_parameter_units={name: "Hz" for name in names},
        solver_size=solver_size, solver_size_multi=solver_size_multi,
        solver_level_names=level_names, solver_levels=levels,
        solver_outer_solnums=outer_solnums,
        solver_type="Parametric", solver_sequence_type="SolverSequence",
        solver_attached=True, complex_=True,
        geom_entity_counts=geom_entity_counts,
    )


def test_result_at_points_allows_only_documented_attached_frequency_singleton(monkeypatch) -> None:
    tree = _attached_frequency_tree()
    real = [[[1.0, 2.0]]]
    imag = [[[0.5, -0.25]]]
    coordinates = [[0.0, 1.0], [0.0, 0.0]]
    tree.numerical.factory = lambda tag, kind: FInterp(
        tag, kind, complex_=True,
        props={"data": None, "expr": [], "unit": ["V/m"], "coord": None})

    def set_interpolation_coordinates(self, values):
        self._guard("setInterpolationCoordinates", (values,))
        self.coords = values
        self.values = real

    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", set_interpolation_coordinates,
                        raising=False)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: imag, raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", lambda self: self.coords, raising=False)
    result = results.result_at_points(tree.worker, "Model", {
        "points": [[0.0, 0.0], [1.0, 0.0]], "coordinate_unit": "m",
        "spec": {"expressions": ["ewfd.Ez"], "solution": {"dataset": "dset1"},
                 "complex_mode": "preserve"},
    })
    assert result["status"]["ok"] is True, result["status"]
    observation = result["solution_axes"]["numeric_count_observation"]
    assert observation["status"] == "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT"
    assert observation["witness_kind"] == "attached_parametric_frequency_singleton"
    assert observation["numeric_solution_count"] == 1
    assert observation["solution_axes_pair_mapping_complete"] is False
    assert observation["observation"]["get_size_multi"] == [1, 1]
    assert observation["observation"]["solution_info_count_scope"] == {
        "getLevelNames": ["freq"], "getLevels": 1, "getOuterSolnum": [],
        "getOuterSolnum_semantics": "empty means no outer parameter/values per official COMSOL 6.3/6.4 SolutionInfo API docs",
        "read_errors": [],
    }
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert result["field_array"] is None
    assert result["values"] == [[[{"real": 1.0, "imag": 0.5},
                                  {"real": 2.0, "imag": -0.25}]]]


def _stationary_count_tree(count: int = 2):
    tree = build_tree(
        sdim=2, length_unit="m",
        dataset_props={"solution": "sol1", "comp": "comp1", "geom": "geom1"},
        solver_parameter_names=("",), solver_parameter_units={"": ""},
        solver_size=(100, count), solver_size_multi=(1, count),
        solver_level_names=(), solver_levels=0, solver_outer_solnums=(),
        solver_type="Stationary", solver_sequence_type="SolverSequence",
        solver_attached=True, complex_=False,
        # One-triangle 2D geometry: [vertices, edges, domains]; the fake
        # aggregate/selection views expose exactly one dim-2 entity [1],
        # matching the live T07v2 smoke model (domain_count 1).
        geom_entity_counts=(3, 3, 1),
    )
    return tree


def _run_stationary_count_points(monkeypatch, tree):
    nodes = []
    def factory(tag, kind):
        node = FInterp(tag, kind, complex_=False,
                       props={"data": None, "expr": [], "unit": ["K"], "coord": None})
        nodes.append(node)
        return node
    tree.numerical.factory = factory
    tree.stationary_count_nodes = nodes
    def set_coordinates(self, values):
        self._guard("setInterpolationCoordinates", (values,))
        self.coords = values
        self.values = [[[300.0], [400.0]]]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", set_coordinates, raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", lambda self: self.coords, raising=False)
    result = results.result_at_points(tree.worker, "Model", {
        "points": [[0.005, 0.0]], "coordinate_unit": "m",
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1", "solution": "sol1"},
                 "complex_mode": "real"},
    })
    return result, nodes


def test_attached_stationary_multisolution_count_only_budget_does_not_invent_axes(monkeypatch):
    tree = _stationary_count_tree(2)
    result, nodes = _run_stationary_count_points(monkeypatch, tree)
    assert result["status"]["ok"] is True, result["status"]
    count = result["solution_axes"]["numeric_count_observation"]
    assert count["status"] == "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert count["numeric_solution_count"] == 2
    assert count["solution_axes_pair_mapping_complete"] is False
    assert count["axes_scope"] == "numeric_count_only_outer_inner_unverified"
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert result["solution_axes"]["outer"] == result["solution_axes"]["inner"] == []
    assert result["field_array"] is None
    assert result["values"] == [[[300.0], [400.0]]]
    budget = result["result_budget"]["records"][0]
    assert budget["status"] == "PASS" and budget["allowed"] is True
    assert budget["solution_axes_verification_scope"] == "numeric_count_only"
    assert budget["solution_axes_pair_mapping_complete"] is False
    assert budget["requested"]["inner_count"] == 2
    assert "getData" in nodes[0].methods()


@pytest.mark.parametrize("mutation", ["getnu_mismatch", "size_multi_mismatch", "zero", "oversized", "drift"])
def test_attached_stationary_count_malformed_or_drifting_refuses_before_getdata(monkeypatch, mutation):
    tree = _stationary_count_tree(2)
    if mutation == "getnu_mismatch":
        tree.solver.props["getNU"] = 3
    elif mutation == "size_multi_mismatch":
        tree.solver.props["getSizeMulti"] = [2, 2]
    elif mutation == "zero":
        tree.solver.props.update({"getNU": 0, "getSize": [100, 0], "getSizeMulti": [1, 0]})
    elif mutation == "oversized":
        tree.solver.props.update({"getNU": 4097, "getSize": [100, 4097], "getSizeMulti": [1, 4097]})
    elif mutation == "drift":
        reads = iter([2, 2, 3, 3])
        tree.solver.getNU = lambda *args: tree.solver._guard("getNU", args) or next(reads, 3)
    if mutation == "drift":
        with pytest.raises(ExecutionContractError) as info:
            _run_stationary_count_points(monkeypatch, tree)
        assert info.value.code == "SOLUTION_COUNT_DRIFT"
        nodes = tree.stationary_count_nodes
        assert nodes and not any("getData" in node.methods() for node in nodes)
        return
    with pytest.raises(PreWriteRefusal) as info:
        _run_stationary_count_points(monkeypatch, tree)
    assert info.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert info.value.details.get("mutation_issued") is False
    assert info.value.details.get("getdata_called") is False
    assert not tree.stationary_count_nodes
    assert "create" not in tree.numerical.methods()
    assert not any(node.methods() & {"run", "getData"} for node in tree.stationary_count_nodes)


@pytest.mark.parametrize("mutation", [
    {"solver_size_multi": (2, 1)},
    {"solver_size": (100, 2)},
    {"names": ("freq", "temperature")},
    {"levels": 2, "level_names": ("freq", "parameter")},
    {"outer_solnums": (1,)},
    {"dataset_solution": "missing_solution"},
])
def test_result_at_points_rejects_attached_frequency_multistate_or_wrong_binding_before_getdata(
    monkeypatch, mutation
) -> None:
    tree = _attached_frequency_tree(**mutation)
    created: list[FInterp] = []
    tree.numerical.factory = lambda tag, kind: created.append(FInterp(
        tag, kind, complex_=True,
        props={"data": None, "expr": [], "unit": ["V/m"], "coord": None})) or created[-1]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", lambda self, values: setattr(self, "coords", values), raising=False)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[]]], raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", lambda self: self.coords, raising=False)
    if mutation.get("dataset_solution") == "missing_solution":
        with pytest.raises(PreWriteRefusal, match="not in model.sol"):
            results.result_at_points(tree.worker, "Model", {
                "points": [[0.0, 0.0]], "coordinate_unit": "m",
                "spec": {"expressions": ["ewfd.Ez"], "solution": {"dataset": "dset1"},
                         "complex_mode": "preserve"},
            })
        assert not created
        return
    with pytest.raises(PreWriteRefusal) as refusal:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.0, 0.0]], "coordinate_unit": "m",
            "spec": {"expressions": ["ewfd.Ez"], "solution": {"dataset": "dset1"},
                     "complex_mode": "preserve"},
        })
    assert refusal.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert refusal.value.details.get("mutation_issued") is False
    assert not created
    assert "create" not in tree.numerical.methods()
    assert not any(node.methods() & {"run", "getData"} for node in created)


@pytest.mark.parametrize(
    ("sequence_type", "solver_type", "attached", "solver_size", "rows"),
    [
        ("Stored", "Eigenfrequency", False, (100, 2), {
            1: ((1.0,), (0.0,)), 2: ((2.0,), (0.0,)),
        }),
        ("SolverSequence", "Eigenfrequency", False, (100, 1), {
            1: ((1.0,), (0.0,)),
        }),
        ("Stored", "Eigenfrequency", True, (100, 1), {
            1: ((1.0,), (0.0,)),
        }),
    ],
)
def test_result_at_points_does_not_treat_non_single_stored_binding_as_axis_proof(
    monkeypatch, sequence_type, solver_type, attached, solver_size, rows
) -> None:
    tree = build_tree(
        sdim=2,
        solver_parameter_names=["lambda"],
        solver_parameter_rows=rows,
        solver_parameter_units={"lambda": "1/m"},
        solver_size=solver_size,
        solver_type=solver_type,
        solver_sequence_type=sequence_type,
        solver_attached=attached,
    )
    created: list[FInterp] = []

    def factory(tag: str, type_id: str) -> FInterp:
        feature = FInterp(tag, type_id, complex_=False,
                          props={"data": None, "expr": [], "unit": ["1"], "coord": None})
        created.append(feature)
        return feature

    tree.numerical.factory = factory
    def set_interpolation_coordinates(self: FInterp, values: Any) -> None:
        self._guard("setInterpolationCoordinates", (values,))
        self.coords = values

    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", set_interpolation_coordinates,
                        raising=False)
    with pytest.raises(PreWriteRefusal) as refusal:
        results.result_at_points(tree.worker, "Model", {
            "points": [[0.0, 0.0]], "coordinate_unit": "m",
            "spec": {"expressions": ["ewfd.normE"],
                     "solution": {"dataset": "dset1"}},
        })
    assert refusal.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert refusal.value.details.get("mutation_issued") is False
    assert not created
    assert "create" not in tree.numerical.methods()
    assert not any(node.methods() & {"run", "getData"} for node in created)


# ---------------------------------------------------------------------------
# the acceptance driver consumes the payload (chain A and chain B)
# ---------------------------------------------------------------------------

_driver_cache: Any = None


def driver_module() -> Any:
    global _driver_cache
    if _driver_cache is not None:
        return _driver_cache
    if not DRIVER_PATH.is_file():
        pytest.skip("the phase4 acceptance driver is not present in this tree")
    spec = importlib.util.spec_from_file_location("phase4_driver_for_g3_results", DRIVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _driver_cache = module
    return module


def envelope(data: Mapping[str, Any]) -> dict[str, Any]:
    """The ActionResult the control plane would wrap around the data."""
    return {"success": True, "data": dict(data), "operation": "result.sample_path"}


def chain_a_reference(driver: Any, tmp_path: Path) -> dict[str, Any]:
    """The driver's own chain A reference, completed with the keys its check reads.

    ``tools/phase4_run_mcp.py`` belongs to the acceptance harness and is not
    edited by this task.  It now publishes ``t0_k``/``length_m`` top-level (the
    two keys ``_check_chain_a()`` reads directly); this helper still completes
    them defensively from the same ``CHAIN_A`` config if an older driver copy
    omits them - nothing about the sampled data changes either way.
    """
    reference = driver._chain_a_reference(tmp_path)
    assert "temperature_difference_k" in reference and "relative_error_limit" in reference
    if "t0_k" not in reference or "length_m" not in reference:
        config = reference["config"]
        reference = {**reference, "t0_k": config["t0_k"], "length_m": config["length_m"]}
        reference["completed_keys"] = ["t0_k", "length_m"]
    return reference


def test_driver_extracts_the_sample_table_and_its_columns() -> None:
    driver = driver_module()
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=5)
    rows = driver._extract_samples(envelope(data))
    assert len(rows) == 15
    x_series = driver._sample_series(rows, ("x", "x_m", "x [m]"))
    t_series = driver._sample_series(rows, ("t", "time", "t_s", "time [s]"))
    temperature_series = driver._sample_series(rows, ("T", "T_k", "T [K]", "temp"))
    assert x_series == pytest.approx([0.0, 0.0025, 0.005, 0.0075, 0.01] * 3)
    assert t_series == [0.0] * 5 + [0.5] * 5 + [1.0] * 5
    assert temperature_series == pytest.approx(
        [profile("T", 0, x, time_value) for time_value in (0.0, 0.5, 1.0)
         for x in (0.0, 0.0025, 0.005, 0.0075, 0.01)])


def test_chain_a_check_passes_on_a_steady_payload(tmp_path: Path) -> None:
    driver = driver_module()
    reference = chain_a_reference(driver, tmp_path)
    config = driver.CHAIN_A
    count = int(config["sample_count"])
    delta = float(config["t1_k"]) - float(config["t0_k"])

    def profile(expression: str, index: int, x: float, time_value: float) -> float:
        return float(config["t0_k"]) + delta * (x / float(config["length_m"]))

    tree = build_tree(study_steps=(("stat", "Stationary"),))
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=count)
    verdict = driver._check_chain_a(envelope(data), reference)
    assert verdict[0] == "PASS", verdict
    assert verdict[2]["samples"] == count
    assert verdict[2]["max_relative_error"] == pytest.approx(0.0, abs=1e-12)
    assert data["time_values"] is None and "time" not in data["samples"][0]


def test_chain_b_check_passes_on_a_transient_payload(tmp_path: Path) -> None:
    driver = driver_module()
    reference = driver._chain_b_reference(tmp_path)
    config = driver.CHAIN_B
    times = [float(value) for value in config["time_points_s"]]
    length = float(config["length_m"])
    delta = float(reference["temperature_difference_k"])
    alpha = float(reference["alpha_m2_s"])
    t0 = float(reference["t0_k"])

    def profile(expression: str, index: int, x: float, time_value: float) -> float:
        return t0 + delta * math.sin(math.pi * x / length) * math.exp(
            -alpha * (math.pi / length) ** 2 * time_value)

    tree, _ = transient_tree(times=times, t0=t0, delta=delta, length=length, alpha=alpha)
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=5)
    verdict = driver._check_chain_b(envelope(data), reference)
    assert verdict[0] == "PASS", verdict
    assert verdict[2]["normalized_max_error"] == pytest.approx(0.0, abs=1e-12)
    assert data["time_values"] == times
    assert isinstance(data.get("time_values"), list) and len(data["time_values"]) >= 2


def test_chain_a_column_contract_survives_the_drivers_case_insensitive_lookup(tmp_path: Path) -> None:
    """The driver resolves row keys case-insensitively; ``T`` must win over ``t``/``time``."""
    driver = driver_module()
    reference = chain_a_reference(driver, tmp_path)
    config = driver.CHAIN_A
    count = int(config["sample_count"])
    delta = float(config["t1_k"]) - float(config["t0_k"])

    def profile(expression: str, index: int, x: float, time_value: float) -> float:
        return float(config["t0_k"]) + delta * (x / float(config["length_m"]))

    tree = build_tree(study_steps=(("stat", "Stationary"),))
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=count)
    row = data["samples"][0]
    assert list(row) == ["x", "y", "z", "solnum", "T"], "column order is part of the contract"
    verdict = driver._check_chain_a(envelope(data), reference)
    assert verdict[0] == "PASS", verdict


# ---------------------------------------------------------------------------
# worker allow-list
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["empty", "solved", "legacy", "malformed", "refused", "unknown", "solnums_unknown"])
@pytest.mark.parametrize("step_type", ["Stationary", "Transient"])
def test_dataset_solution_indices_checks_empty_solver_before_solution_info(tmp_path, mode, step_type):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError, RemoteJava
    from comsol_mcp._managed_backend import ManagedBackend
    from tests.test_stage_definition import _persistent_worker_with_stub

    tree = build_tree(solver_values=[1.0], solver_parameter_units={}, solver_outer_solnums=[],
                      study_steps=(("step1", step_type),))
    info = tree.solver.solution_info
    calls = []

    def get_all(args):
        calls.append(("getSolnums", args))
        if mode == "empty":
            raise AssertionError("empty solver must never call getSolnums")
        if mode == "solnums_unknown":
            raise JavaWorkerError("unresolved getSolnums", reply={"status": "FAILED", "failure": {
                "code": "ENGINE_CALL_FAILED", "execution_state_unknown": True}})
        return [[1, 1]]

    info.getSolnums = get_all
    info.getSolnum = lambda outer, strict: [1]

    def transport(body, **_kwargs):
        calls.append((body["method"], body.get("args", [])))
        reply = {"request_id": body["request_id"], "type": body["type"]}
        if mode in {"refused", "unknown"}:
            return {**reply, "ok": False, "status": "FAILED", "failure": {
                "code": "ENGINE_CALL_FAILED" if mode == "unknown" else "METHOD_REJECTED",
                "execution_state_unknown": mode == "unknown",
                **({} if mode == "unknown" else _PRE_INVOCATION_REFUSAL_MARKERS)}}
        return {**reply, "ok": True, "status": "SUCCEEDED",
                "result": {"empty": True, "solved": False, "malformed": "false", "solnums_unknown": False}[mode]}

    if mode != "legacy":
        remote = RemoteJava(_persistent_worker_with_stub(tmp_path, transport), "solver", 71, "SolverSequence")
        tree.solver.isEmpty = lambda: remote.isEmpty()
    run = lambda: ManagedBackend._dispatch_with_witness(
        "dataset.solution_indices",
        lambda: results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"}), effect="inspect")
    if mode in {"unknown", "solnums_unknown"}:
        with pytest.raises((ExecutionContractError, JavaWorkerError)) as raised:
            run()
        assert _worker_failure_unknown(raised.value)
        if mode == "solnums_unknown":
            assert ("getSolnums", []) in calls
    else:
        data = run()["data"]
        if mode == "empty":
            assert data["solution_count"] == 0
            assert data["unsolved"] is True and data["solution_empty"] is True
            assert data["inner_indices"] == data["outer_indices"] == data["read_errors"] == []
            assert ("getSolutioninfo", ()) not in tree.solver.calls
        elif mode in {"refused", "malformed"}:
            assert data["solution_count"] is None and data["solution_empty"] is None
            assert data["read_errors"][0]["method"] == "isEmpty"
            assert ("getSolutioninfo", ()) not in tree.solver.calls
        else:
            assert ("getSolutioninfo", ()) in tree.solver.calls
            assert ("getSolnums", []) in calls
            assert data["solnum_pairs"] == [{"outer": 1, "inner": 1, "solnum": 1}]
    if mode not in {"solved", "legacy", "solnums_unknown"}:
        assert not any(method == "getSolnums" for method, _ in calls)
        assert ("getSolutioninfo", ()) not in tree.solver.calls


def test_solver_sequence_complex_parameter_observation_is_supplemental_and_typed() -> None:
    tree = build_tree(
        solver_parameter_names=("freq", "lambda"),
        solver_parameter_rows={1: ((193.4e12, 1.5), (0.0, -2.0))},
        solver_parameter_units={"freq": "Hz", "lambda": "1/m"},
        solver_size=(420, 1),
    )
    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    observation = data["solver_sequence_parameter_observation"]

    assert observation["status"] == "OBSERVED_TYPED_COMPLEX_PARAMETER_VALUES"
    assert observation["get_size"] == [420, 1]
    assert observation["solution_number_count"] == 1
    assert observation["pnames"] == ["freq", "lambda"]
    assert observation["solution_values"][0]["solnum"] == 1
    assert observation["solution_values"][0]["real_getter"]["raw"] == [193.4e12, 1.5]
    assert observation["solution_values"][0]["imag_getter"]["raw"] == [0.0, -2.0]
    assert [(row["name"], row["unit"]) for row in observation["parameter_rows"]] == [
        ("freq", "Hz"), ("lambda", "1/m")]
    # Direct sequence observations do not repair or overwrite SolutionInfo's
    # actual tuple-mapping result, even when the raw complex values exist.
    assert data["parameters_complete"] is False
    assert data["axis_metadata_complete"] is False
    assert observation["parameters_complete"] is False


def test_solver_sequence_observation_fails_closed_on_vector_shape_or_unit_gaps() -> None:
    malformed = build_tree(
        solver_parameter_names=("freq", "lambda"),
        solver_parameter_rows={1: ((193.4e12,), (0.0,))},
        solver_parameter_units={"freq": "Hz", "lambda": "1/m"},
        solver_size=(420, 1),
    )
    data = results.dataset_solution_indices(malformed.worker, "Model", {"path": "dset1"})
    observation = data["solver_sequence_parameter_observation"]
    assert observation["status"] == "UNVERIFIED_WITH_READ_ERRORS"
    assert any(row.get("code") == "SOLVER_SEQUENCE_PARAMETER_SHAPE_MISMATCH"
               for row in observation["read_errors"])
    assert observation["parameter_rows"] == []
    assert data["parameters_complete"] is False

    no_units = build_tree(
        solver_parameter_names=("freq",),
        solver_parameter_rows={1: ((193.4e12,), (0.0,))},
        solver_size=(420, 1),
    )
    no_unit_data = results.dataset_solution_indices(no_units.worker, "Model", {"path": "dset1"})
    no_unit_observation = no_unit_data["solver_sequence_parameter_observation"]
    assert no_unit_observation["status"] == "OBSERVED_VALUES_UNITS_UNAVAILABLE"
    assert no_unit_observation["parameter_rows"][0]["unit"] is None
    assert no_unit_data["parameters_complete"] is False


@pytest.mark.parametrize(
    "names, real, units",
    [(("",), (0.0,), {}), (("k", ""), (2.0, 0.0), {"k": "1"})],
    ids=["stationary-placeholder", "named-parameter-trailing-placeholder"],
)
def test_solver_sequence_observation_accepts_trailing_placeholder(names, real, units):
    tree = build_tree(
        solver_parameter_names=names,
        solver_parameter_rows={1: (real, tuple(0.0 for _ in real))},
        solver_parameter_units=units,
        solver_size=(100, 1),
    )
    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    observation = data["solver_sequence_parameter_observation"]
    assert observation["pnames"] == list(names)
    assert observation["read_errors"] == []
    assert observation["status"] == "OBSERVED_VALUES_UNITS_UNAVAILABLE"
    assert [row["name"] for row in observation["parameter_rows"]] == list(names)
    assert observation["parameters_complete"] is False
    assert ("getUnit", ("",)) not in tree.solver.solution_info.calls
    assert all(row["name"] != "" for row in observation["unit_observations"])


@pytest.mark.parametrize(
    "names", [("freq", 7), ("", "freq"), ("freq", "", "lambda"), ("freq", "", "")],
    ids=["non-string", "leading-empty", "middle-empty", "repeated-empty"],
)
def test_solver_sequence_observation_rejects_malformed_parameter_names(names):
    tree = build_tree(
        solver_parameter_names=names,
        solver_parameter_rows={1: (tuple(1.0 for _ in names), tuple(0.0 for _ in names))},
        solver_size=(100, 1),
    )
    observation = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})[
        "solver_sequence_parameter_observation"]
    assert observation["status"] == "UNVERIFIED_WITH_READ_ERRORS"
    assert observation["pnames"] is None
    assert any(row.get("code") == "SOLVER_SEQUENCE_PARAMETER_NAMES_INVALID"
               for row in observation["read_errors"])


def test_solver_sequence_observation_rejects_non_array_parameter_names():
    tree = build_tree(solver_parameter_names=("freq",), solver_size=(100, 1))
    tree.solver.props["getPNames"] = "freq"
    observation = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})[
        "solver_sequence_parameter_observation"]
    assert observation["status"] == "UNVERIFIED_WITH_READ_ERRORS"
    assert observation["pnames"] is None
    assert any(row.get("code") == "SOLVER_SEQUENCE_PARAMETER_NAMES_SHAPE_INVALID"
               for row in observation["read_errors"])


def java_allow_lists() -> tuple[set[str], set[str]]:
    text = JAVA_WORKER.read_text(encoding="utf-8")
    methods_block = re.search(
        r"^\s*private static final Set<String> METHODS = new HashSet<>\(Arrays\.asList\((.*?)\)\);",
        text, re.S | re.M,
    )
    modelutil_block = re.search(
        r"^\s*private static final Set<String> MODEL_UTIL = new HashSet<>\(Arrays\.asList\((.*?)\)\);",
        text, re.S | re.M,
    )
    assert methods_block is not None and modelutil_block is not None
    extract = lambda block: set(re.findall(r'"([^"]+)"', block))  # noqa: E731
    return extract(methods_block.group(1)), extract(modelutil_block.group(1))


def test_every_engine_method_the_adapter_calls_is_on_the_worker_allow_list() -> None:
    methods, modelutil = java_allow_lists()
    allowed = methods | modelutil
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        call_sample(tree, samples=3)
    results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    transient, transient_profile = transient_tree()
    with install_values(tree_values(transient, transient_profile)):
        call_sample(transient, samples=3)
    results.dataset_solution_indices(transient.worker, "Model", {"path": "dset1"})
    called = tree.engine_methods() | transient.engine_methods()
    # the fake's own bookkeeping helpers are not engine methods
    called -= {"_read"}
    unexpected = sorted(name for name in called if name not in allowed)
    assert unexpected == [], f"engine methods outside the worker allow-list: {unexpected}"


@contextmanager
def install_coordinate_readback(matrix: Any) -> Any:
    """Publish ``getCoordinates()`` on the ephemeral Interp for one test.

    The method is *added* for the duration of the block, exactly like the
    engine would publish it once the worker allow-list carries it: with no
    method at all the adapter reports ``UNAVAILABLE`` (the real state of the
    Java worker, see ``ALLOWLIST_ADDITIONS``), so the tests cannot fake
    availability by a base-class stub that returns ``None``.
    """
    original = FInterp.__dict__.get("getCoordinates", None)
    absent = object()
    sentinel = absent if original is None else original

    def getCoordinates(self: FInterp) -> Any:
        self._guard("getCoordinates", ())
        return matrix

    FInterp.getCoordinates = getCoordinates  # type: ignore[attr-defined]
    try:
        yield
    finally:
        if sentinel is absent:
            del FInterp.getCoordinates  # type: ignore[attr-defined]
        else:
            FInterp.getCoordinates = sentinel  # type: ignore[attr-defined]


def path_matrix(start: Sequence[float], end: Sequence[float], samples: int) -> list[list[float]]:
    """``[coordinate][point]`` for the evenly spaced path the adapter requests."""
    points = [[value + (end[axis] - value) * index / (samples - 1) for axis, value in enumerate(start)]
              for index in range(samples)]
    return [[point[axis] for point in points] for axis in range(len(start))]


def test_the_time_column_alias_t_is_refused_while_T_stays_legal() -> None:
    """``T`` and the removed ``t`` alias differ only in case; only ``T`` is an expression."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert "T" in data["samples"][0]
    assert "t" not in data["samples"][0] and "time" in data["samples"][0]
    assert data["roles"]["time"] == "time"
    with pytest.raises(ExecutionContractError) as info:
        call_sample(tree, arguments(expressions=["t"], samples=3))
    assert info.value.code == "INVALID_REQUEST"


@pytest.mark.parametrize("expression", ["X", "Y", "Z", "Solnum", "Time", "TIME", " TIME "])
def test_case_variants_of_published_columns_are_refused_before_the_write(expression: str) -> None:
    """A case-insensitive reader would pick whichever key came first in the JSON object."""
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        with pytest.raises(ExecutionContractError) as info:
            call_sample(tree, arguments(expressions=[expression], samples=3))
    assert info.value.code == "INVALID_REQUEST"
    assert tree.numerical.calls == [], "the refusal must happen before the ephemeral write"


def test_published_row_keys_are_pairwise_distinct_under_case_folding() -> None:
    """The order-independence invariant: no two keys of a row fold to the same string."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    for row in data["samples"]:
        assert len({key.lower() for key in row}) == len(row), row
    assert [column["name"] for column in data["columns"]] == ["x", "y", "z", "solnum", "time", "T"]
    assert [column["role"] for column in data["columns"]] == ["coordinate", "coordinate", "coordinate",
                                                             "solution_index", "time", "expression"]


@pytest.mark.parametrize("reorder", [
    lambda row: dict(row),
    lambda row: dict(reversed(list(row.items()))),
    lambda row: dict(sorted(row.items())),
])
def test_columns_and_roles_locate_T_t_and_time_under_any_row_key_order(reorder: Any) -> None:
    """Row order is not part of the contract: the column map is."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    roles = data["roles"]
    columns = {column["role"]: column["name"] for column in data["columns"]}
    rows = [reorder(row) for row in data["samples"]]
    assert roles["time"] == columns["time"] == "time"
    assert roles["expressions"]["T"] == columns["expression"] == "T"
    assert [row[roles["time"]] for row in rows] == [0.0] * 3 + [0.5] * 3 + [1.0] * 3
    assert [row[roles["expressions"]["T"]] for row in rows] == pytest.approx(
        [profile("T", 0, x, time_value) for time_value in (0.0, 0.5, 1.0) for x in (0.0, 0.005, 0.01)])


def test_sort_keys_serialisation_keeps_every_column_resolvable() -> None:
    """``json.dumps(..., sort_keys=True)`` must not change what any column means."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, spec={"units": ["K"]}, samples=3)
    before = {key: [row[key] for row in data["samples"]] for key in data["samples"][0]}
    payload = json.loads(json.dumps(data, sort_keys=True))
    assert sorted(payload["samples"][0]) == sorted(before), "the key set survived the round trip"
    for row in payload["samples"]:
        assert list(row) == sorted(row), "sort_keys really reordered the object"
        for key, series in before.items():
            assert row[key] == before[key][payload["samples"].index(row)]
    # The consumer resolves through the column contract, not through key order.
    roles = payload["roles"]
    assert [row[roles["time"]] for row in payload["samples"]] == [0.0] * 3 + [0.5] * 3 + [1.0] * 3
    assert payload["units"]["time"] == "s" and payload["units"]["T"] == "K"


def test_the_driver_resolves_a_sort_keys_payload_through_the_column_contract() -> None:
    """The real consumer keeps working after a ``sort_keys`` re-serialisation.

    The driver's ``_sample_series()`` resolves a row key case-insensitively, so a
    candidate set that folds two published keys together (``"t"`` would match the
    expression ``"T"``) is inherently order-dependent.  That is exactly why the
    adapter publishes **one** time key (``time``) and refuses case-only
    collisions: with unambiguous candidate names the driver works under any key
    order, which is what this test pins.
    """
    driver = driver_module()
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    payload = json.loads(json.dumps(data, sort_keys=True))
    rows = driver._extract_samples(envelope(payload))
    assert driver._sample_series(rows, ("time", "time [s]")) == [0.0] * 3 + [0.5] * 3 + [1.0] * 3
    assert driver._sample_series(rows, ("T", "T_k")) == pytest.approx(
        [profile("T", 0, x, time_value) for time_value in (0.0, 0.5, 1.0) for x in (0.0, 0.005, 0.01)])
    assert driver._sample_series(rows, ("x", "x_m")) == pytest.approx([0.0, 0.005, 0.01] * 3)
    # The removed alias is what makes the table order-dependent for that reader:
    # after a sorted round trip "T" comes before "time", so a "t" candidate
    # resolves the temperature series as if it were the time axis.
    assert driver._sample_series(rows, ("t",)) == [row["T"] for row in payload["samples"]]
    assert list(payload["samples"][0])[0] == "T", "the sorted payload really puts T first"


def test_coordinate_readback_unavailable_is_reported_with_the_missing_allowlist_entry() -> None:
    """The Java worker does not publish ``getCoordinates()``: that is ``UNAVAILABLE``, not a pass."""
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    readback = data["coordinate_readback"]
    assert readback["status"] == "UNAVAILABLE"
    assert readback["attempted"] is True
    assert readback["coordinates"] is None and readback["max_deviation"] is None
    assert readback["allowlist_entry_required"] == "getCoordinates"
    assert readback["method"] == "result.numerical(<tag>).getCoordinates()"
    assert readback["reason"], "the refusal reason is recorded, never hidden"
    assert readback["error_code"] == "ENGINE_CALL_FAILED"
    assert data["verification_status"] == "NOT_RUN"
    assert data["verification"]["axis"] == "coordinate_readback"
    assert data["verification"]["detail"] == readback
    assert data["status"]["readback_match"] is None
    assert data["status"]["status"] == "APPLIED", "the sample read itself succeeded"
    assert any(item["method"] == "getCoordinates" for item in data["read_errors"])
    assert "getCoordinates" not in data["allowlist_additions"]
    assert data["coordinate_source"].startswith("the requested path_definition points")


def test_a_worker_allowlist_refusal_of_get_coordinates_names_the_missing_entry() -> None:
    """A ``METHOD_REJECTED`` refusal is what the live worker answers: name the entry."""
    tree, profile = steady_tree()

    @contextmanager
    def refusing() -> Any:
        def getCoordinates(self: FInterp) -> Any:
            self._guard("getCoordinates", ())
            raise _refusal()
        FInterp.getCoordinates = getCoordinates  # type: ignore[attr-defined]
        try:
            yield
        finally:
            del FInterp.getCoordinates  # type: ignore[attr-defined]

    with refusing():
        with install_values(tree_values(tree, profile)):
            data = call_sample(tree, samples=3)
    assert data["coordinate_readback"]["status"] == "UNAVAILABLE"
    assert data["coordinate_readback"]["error_code"] == "METHOD_REJECTED"
    assert data["coordinate_readback"]["allowlist_entry_required"] == "getCoordinates"
    assert data["allowlist_entry_required"] == ["getCoordinates"]
    assert tuple(data["read_errors"][-1][name] for name in ("method", "code", "allowlist_entry_required")) == \
        ("getCoordinates", "METHOD_REJECTED", "getCoordinates")
    assert data["verification_status"] == "NOT_RUN"
    assert data["status"]["ok"] is True
    assert tree.numerical.items == {}, "the ephemeral node is still removed"


def test_coordinate_readback_verified_marks_the_verification_passed() -> None:
    tree, profile = steady_tree()
    matrix = path_matrix((0.0, 0.005, 0.0025), (0.01, 0.005, 0.0025), 3)
    with install_coordinate_readback(matrix):
        with install_values(tree_values(tree, profile)):
            data = call_sample(tree, samples=3)
    readback = data["coordinate_readback"]
    assert readback["status"] == "VERIFIED"
    assert readback["coordinates"] == matrix
    assert readback["max_deviation"] == 0.0
    assert readback["allowlist_entry_required"] is None
    assert readback["reason"] is None
    assert data["verification_status"] == "PASSED"
    assert data["status"]["readback_match"] is True
    assert data["status"]["ok"] is True
    assert "result.numerical.getCoordinates(verified)" in data["status"]["applied"]
    assert data["status"]["failed"] == []


def test_coordinate_readback_mismatch_fails_verification_and_stays_in_status_failed() -> None:
    """The engine's own coordinates disagree: a failed *verification*, not a silent difference."""
    tree, profile = steady_tree()
    matrix = path_matrix((0.0, 0.005, 0.0025), (0.01, 0.005, 0.0025), 3)
    shifted = [[matrix[0][0] + 1e-3] + matrix[0][1:], matrix[1], matrix[2]]
    with install_coordinate_readback(shifted):
        with install_values(tree_values(tree, profile)):
            data = call_sample(tree, samples=3)
    readback = data["coordinate_readback"]
    assert readback["status"] == "MISMATCH"
    assert readback["max_deviation"] == pytest.approx(1e-3)
    assert readback["reason"] and "differs from the requested path points" in readback["reason"]
    assert readback["allowlist_entry_required"] is None
    assert data["verification_status"] == "FAILED"
    assert data["status"]["ok"] is False
    assert data["status"]["readback_match"] is False
    assert data["status"]["status"] == "PARTIAL_FAILURE"
    assert data["status"]["partial_change"] is True
    codes = [item["code"] for item in data["status"]["failed"]]
    assert "VERIFICATION_FAILED" in codes
    assert data["samples"], "the samples are still published next to the failed verification"
    assert data["status"]["engine_error"] is None, "the samples were read; only the verification failed"
    assert data["ephemeral_feature"]["property_readback"]["data"] == "dset1"


def test_coordinate_readback_with_the_wrong_shape_is_a_mismatch_with_its_own_code() -> None:
    tree, profile = steady_tree()
    with install_coordinate_readback([[0.0, 0.005], [0.005, 0.005], [0.0025, 0.0025]]):
        with install_values(tree_values(tree, profile)):
            data = call_sample(tree, samples=3)
    assert data["coordinate_readback"]["status"] == "MISMATCH"
    assert data["coordinate_readback"]["error_code"] == "EXECUTION_STATE_UNKNOWN"
    assert "coordinates for 3 path points" in data["coordinate_readback"]["reason"]
    assert data["verification_status"] == "FAILED"


def test_binding_block_binds_dataset_solution_geometry_and_the_stored_solution_axis() -> None:
    """The sampling must be attributable: dataset, solution, component, geometry and times."""
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, spec={"units": ["K"]}, samples=5)
    assert data["binding"] == {
        "dataset": "dset1",
        "solution": "sol1",
        "component": "comp1",
        "geometry": "geom1",
        "length_unit": "m",
        "space_dimension": 3,
        "content_context": "dataset.comp/dataset.geom",
        "stored_solutions": 3,
        "time_axis": {"time_dependent": True, "status": "verified", "source": "numerical_feature.t",
                      "unit": "s", "values": [0.0, 0.5, 1.0]},
        "revision_required": False,
    }
    assert data["binding"]["time_axis"]["values"] == data["time_values"]
    assert data["points"]["count"] == 5 and data["points"]["dimension"] == 3
    assert data["points"]["coordinate_unit"] == "m" and data["points"]["space_dimension"] == 3


def test_binding_records_the_content_context_that_resolved_component_and_geometry() -> None:
    tree = build_tree(dataset_props={"solution": "sol1", "comp": None, "geom": None})
    with install_values(tree_values(tree)):
        data = call_sample(tree, samples=3)
    assert data["binding"]["component"] == "comp1" and data["binding"]["geometry"] == "geom1"
    assert data["binding"]["content_context"] == "single component/geometry of the model"
    tree, profile = transient_tree(feature_times=None, solver_values=None)
    with install_values(tree_values(tree, profile)):
        declared = call_sample(tree, samples=3)
    assert declared["binding"]["time_axis"]["status"] == "declared"
    assert declared["binding"]["time_axis"]["source"] == "study_step.tlist"
    assert declared["binding"]["stored_solutions"] == 3


def test_unit_readback_names_every_unit_source_and_never_converts() -> None:
    tree, profile = transient_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, spec={"units": ["K"]}, samples=3)
    assert data["unit_readback"] == {
        "expression_units": {"T": "K"},
        "coordinate_unit": "m",
        "time_unit": "s",
        "source": "model.result().numerical(<tag>).getStringArray(\"unit\") and GeomSequence.lengthUnit()",
    }
    assert data["units"] == {"x": "m", "y": "m", "z": "m", "T": "K", "solnum": "one-based index", "time": "s"}
    assert data["expression_units"] == {"T": "K"}
    assert [column["unit"] for column in data["columns"]] == ["m", "m", "m", "one-based index", "s", "K"]


def test_unit_readback_reports_an_unknown_expression_unit_as_null_instead_of_guessing() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["unit_readback"]["expression_units"] == {"T": None}
    # The time unit is the *study step's* declared unit (``tunit``); no time
    # column is published for a steady dataset, so the unit is reported without
    # being attached to a column and no time value is invented.
    assert data["unit_readback"]["time_unit"] == "s"
    assert data["time_values"] is None and data["time_steps"] is None
    assert "time" not in data["units"] and all("time" not in row for row in data["samples"])
    assert data["units"]["solnum"] == "one-based index"
    assert [column["unit"] for column in data["columns"] if column["name"] == "T"] == [None]
    assert [column["name"] for column in data["columns"]] == ["x", "y", "z", "solnum", "T"]


def test_the_reported_allowlist_additions_are_really_missing() -> None:
    methods, modelutil = java_allow_lists()
    allowed = methods | modelutil
    missing = [name for name in results.ALLOWLIST_ADDITIONS if name in allowed]
    assert missing == [], f"these additions already exist and must be used instead of reported: {missing}"
    assert "getData" in methods, "getData is the sampling primitive and must stay allow-listed"
    assert "set" in methods and "setIndex" in methods and "getPVals" in methods


def test_the_available_but_unused_allowlist_entries_really_exist() -> None:
    methods, modelutil = java_allow_lists()
    allowed = methods | modelutil
    unknown = [name for name in results.ALLOWLIST_AVAILABLE_UNUSED if name not in allowed]
    assert unknown == [], f"these entries are not on the worker allow-list after all: {unknown}"


def test_allowlist_findings_and_unverified_paths_are_reported_in_the_operation_data() -> None:
    tree, profile = steady_tree()
    with install_values(tree_values(tree, profile)):
        data = call_sample(tree, samples=3)
    assert data["allowlist_additions"] == list(results.ALLOWLIST_ADDITIONS)
    assert data["allowlist_available_unused"] == list(results.ALLOWLIST_AVAILABLE_UNUSED)
    assert any(item["path"].startswith("coordinate readback") for item in data["unverified_paths"])
    assert any("SolutionInfo" in item["path"] or "solution" in item["path"] for item in data["unverified_paths"])
    assert isinstance(data["read_errors"], list) and isinstance(data["allowlist_entry_required"], list)



def _requested_unit_point_tree(monkeypatch):
    tree = _attached_frequency_tree()
    nodes = []
    def factory(tag, kind):
        node = FInterp(tag, kind, complex_=True,
                       props={"data": None, "expr": [], "unit": ["GHz"], "coord": None})
        nodes.append(node)
        return node
    tree.numerical.factory = factory
    def coords(self, matrix):
        self._guard("setInterpolationCoordinates", (matrix,))
        self.coords = matrix
        self.values = [[[193414489032258.03]]]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", coords, raising=False)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[0.0]]], raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", lambda self: self.coords, raising=False)
    args = {"points": [[0.0, 0.0]], "coordinate_unit": "m", "spec": {
        "expressions": ["freq"], "units": ["Hz"], "solution": {"dataset": "dset1"}, "complex_mode": "preserve"}}
    return tree, nodes, args


def test_actual_at_points_applies_requested_units_before_getdata_and_preserves_native_receipts(monkeypatch):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    result = results.result_at_points(tree.worker, "Model", args)
    assert result["status"]["ok"] is True
    assert result["expression_units"] == {"freq": "Hz"}
    proof = result["feature_readback"]["requested_unit_application"]
    assert proof["before"]["units"] == proof["after"]["units"] == ["Hz"]
    assert proof["before"]["expressions"] == proof["after"]["expressions"] == ["freq"]
    methods = [row[0] for row in nodes[0].calls]
    assert methods.index("setIndex") < methods.index("getData")
    assert tree.numerical.items == {}


def _mapped_result_axes(tree):
    info = tree.solver.solution_info
    info.props["getOuterSolnum"] = [4]
    info.getSolnum = lambda outer, strict: [3, 7]
    info.getPNames = lambda pairs: [["t", "T", "freq"] for _ in pairs]
    info.getPvals = lambda pairs: [[inner / 10, 300 + inner, 10 * inner] for _, inner in pairs]
    info.getUnits = lambda pairs: [["s", "K", "Hz"] for _ in pairs]
    return info


@pytest.mark.parametrize("short_units", [False, True])
def test_solution_indices_parameter_completeness_requires_every_pair_column(short_units):
    tree = _stationary_count_tree(2)
    info = _mapped_result_axes(tree)
    if short_units:
        info.getUnits = lambda pairs: [["s", "K", "Hz"], ["s", "K"]]
    result = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    assert result["pair_mapping_complete"] is True
    assert result["parameters_complete"] is (not short_units)
    assert result["parameters"]["by_pair"]["4:7"]["units"] == (
        ["s", "K"] if short_units else ["s", "K", "Hz"]
    )


def test_solution_indices_duplicate_inner_does_not_certify_a_unique_pair():
    tree = _stationary_count_tree(2)
    info = _mapped_result_axes(tree)
    info.getSolnum = lambda outer, strict: [3, 3]
    result = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    assert result["pair_mapping_complete"] is result["binding_complete"] is False
    assert result["parameters_complete"] is False
    assert any(error["code"] == "SOLUTION_METADATA_ERROR" for error in result["read_errors"])


def test_evaluate_reorders_solution_pair_metadata_with_noncontiguous_inner_labels(monkeypatch):
    tree, _ = _raw_eval_stationary_fixture(monkeypatch, count=2, point_count=1)
    _mapped_result_axes(tree)
    result = results.result_evaluate(tree.worker, "Model", {"spec": {
        "expressions": ["T"], "units": ["K"], "complex_mode": "real",
        "solution": {"dataset": "dset1", "outer": 4, "inner": [7, 3]},
    }})
    field = result["field_array"]
    assert result["values"] == [[[[100.0], [0.0]]]]
    assert field["coords"]["inner"] == [7, 3]
    assert [p["solnum"] for p in field["metadata"]["solution_pairs"]] == [7, 3]
    assert field["coords"]["time"] == [0.7, 0.3]
    assert field["coords"]["frequency"] == [70, 30]
    assert field["units"]["time"] == "s"
    assert [p["T"] for p in field["coords"]["parameters"]] == [307, 303]
    assert field["coords"]["params"] == field["coords"]["parameters"]


@pytest.mark.parametrize("operation,axis", [("evaluate", "inner"), ("at_points", "outer")])
def test_numeric_solution_label_never_falls_back_to_position(monkeypatch, operation, axis):
    if operation == "evaluate":
        tree, nodes = _raw_eval_stationary_fixture(monkeypatch, count=2, point_count=1)
        args = {"spec": {"expressions": ["T"], "units": ["K"], "solution": {"dataset": "dset1"}}}
    else:
        tree, nodes, args = _requested_unit_point_tree(monkeypatch)
        monkeypatch.setattr(FInterp, "getData", lambda self: [[[3.0], [7.0]]])
        monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[0.0], [0.0]]])
    _mapped_result_axes(tree)
    args["spec"]["solution"][axis] = 1
    with pytest.raises(PreWriteRefusal) as error:
        dispatch(f"result.{operation}", tree.worker, "Model", args)
    assert error.value.code == "INVALID_REQUEST"
    assert not nodes


def test_at_points_refuses_to_share_an_inner_axis_with_different_native_order(monkeypatch):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    info = _mapped_result_axes(tree)
    info.props["getOuterSolnum"] = [4, 6]
    info.getSolnum = lambda outer, strict: [3, 7] if outer == 4 else [7, 3]
    monkeypatch.setattr(FInterp, "getData", lambda self: [
        [[float(i)] for i in info.getSolnum(self.props["outersolnum"], True)]
    ])
    monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[0.0], [0.0]]])
    with pytest.raises(PreWriteRefusal) as error:
        results.result_at_points(tree.worker, "Model", args)
    assert error.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert not nodes


@pytest.mark.parametrize("mapped", [False, True])
def test_at_points_phase_separates_native_units_from_returned_angles(monkeypatch, mapped):
    tree, _, args = _requested_unit_point_tree(monkeypatch)
    args["spec"].update(expressions=["field_a", "field_b"], units=["V", "A"], complex_mode="phase")
    if mapped:
        _mapped_result_axes(tree)
        args["spec"]["solution"].update(outer=4, inner=7)
    real = [[[1.0], [3.0]], [[2.0], [0.0]]] if mapped else [[[3.0]], [[0.0]]]
    imag = [[[0.0], [4.0]], [[0.0], [-1.0]]] if mapped else [[[4.0]], [[-1.0]]]
    monkeypatch.setattr(FInterp, "getData", lambda self: real)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: imag)
    result = results.result_at_points(tree.worker, "Model", args)
    assert result["status"]["ok"] is True
    assert result["expression_unit_source"] == "PYTHON_MATH_ATAN2"
    assert result["expression_units"] == {"field_a": "rad", "field_b": "rad"}
    assert result["native_expression_units"] == {"field_a": "V", "field_b": "A"}
    assert result["feature_readback"]["requested_unit_application"]["after"]["units"] == ["V", "A"]
    angles = [math.atan2(4, 3), -math.pi / 2]
    if mapped:
        field = result["field_array"]
        assert field["values"] == result["values"] == [[[[x]]] for x in angles]
        assert field["units"]["expression"] == field["metadata"]["expression_units"] == result["expression_units"]
        assert field["metadata"]["native_expression_units"] == result["native_expression_units"]
        assert field["coords"]["time"] == [0.7]
        assert field["coords"]["frequency"] == [70]
        assert [p["solnum"] for p in field["metadata"]["solution_pairs"]] == [7]
    else:
        assert result["values"] == [[[x]] for x in angles]
        assert result["field_array"] is None


def test_at_points_phase_refuses_missing_imaginary_expression(monkeypatch):
    tree, _, args = _requested_unit_point_tree(monkeypatch)
    args["spec"].update(expressions=["field_a", "field_b"], units=["V", "A"], complex_mode="phase")
    monkeypatch.setattr(FInterp, "getData", lambda self: [[[3.0]], [[0.0]]])
    with pytest.raises(ExecutionContractError) as error:
        results.result_at_points(tree.worker, "Model", args)
    assert error.value.code == "COMPLEX_DATA_ERROR"
    assert tree.numerical.items == {}


@pytest.mark.parametrize("mode", ["setter_failure", "setter_ignored", "expr_missing", "expr_extra", "expr_wrong",
                                  "unit_missing", "unit_extra", "unit_getter_failure", "expr_getter_failure",
                                  "unit_after_drift", "expr_after_drift"])
def test_requested_unit_at_points_refuses_actual_setter_or_getter_failure_and_drift(monkeypatch, mode):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    old_set = FInterp.setIndex
    old_get = FInterp.getStringArray
    old_data = FInterp.getData
    def set_index(self, name, value, index):
        if mode == "setter_failure": raise FakeEngineError("unit setter failed")
        if mode == "setter_ignored": return
        old_set(self, name, value, index)
    def get_array(self, name):
        value = old_get(self, name)
        if name == "expr":
            if mode == "expr_missing": return []
            if mode == "expr_extra": return list(value) + ["f0"]
            if mode == "expr_wrong": return ["f0"]
            if mode == "expr_getter_failure": raise FakeEngineError("expr getter failed")
        if name == "unit":
            if mode == "unit_missing": return []
            if mode == "unit_extra": return list(value) + ["Hz"]
            if mode == "unit_getter_failure": raise FakeEngineError("unit getter failed")
        return value
    def get_data(self):
        value = old_data(self)
        if mode == "unit_after_drift": self.props["unit"] = ["GHz"]
        if mode == "expr_after_drift": self.props["expr"] = ["f0"]
        return value
    monkeypatch.setattr(FInterp, "setIndex", set_index)
    monkeypatch.setattr(FInterp, "getStringArray", get_array)
    monkeypatch.setattr(FInterp, "getData", get_data)
    with pytest.raises(results.ExecutionContractError, match="setIndex" if mode == "setter_failure" else "requested-unit"):
        results.result_at_points(tree.worker, "Model", args)
    if not mode.endswith("after_drift"):
        assert "getData" not in nodes[0].methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("units", [[], ["Hz", "Hz"], "Hz", [None]])
def test_requested_unit_array_is_validated_before_any_native_call(monkeypatch, units):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    args["spec"]["units"] = units
    with pytest.raises(results.ExecutionContractError):
        results.result_at_points(tree.worker, "Model", args)
    assert nodes == []


def test_at_points_without_units_retains_original_getter_semantics(monkeypatch):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    del args["spec"]["units"]
    result = results.result_at_points(tree.worker, "Model", args)
    assert result["status"]["ok"] is True
    assert result["expression_units"] == {"freq": "GHz"}
    assert "requested_unit_application" not in result["feature_readback"]
    assert "setIndex" not in nodes[0].methods()



@pytest.mark.parametrize("mutation", [None, "missing", "before_unit", "after_unit", "before_expr", "after_expr", "extra_unit", "missing_unit"])
def test_w23_decoder_consumes_actual_requested_unit_native_adapter_witness(monkeypatch, mutation):
    import copy
    from tools import w23_te_science_protocol as protocol
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    native = results.result_at_points(tree.worker, "Model", args)
    count = {"status": "PASS_EXACT_ATTACHED_MAIN_COUNT_SINGLETON", "dataset_tag": "dset1",
             "solver_sequence_tag": "sol1", "study_tag": "std1", "get_size": [100, 1],
             "raw_parameter": {"name": "freq", "real": 193414489032258.03, "imag": 0.0, "unit": "Hz"}}
    application = native["feature_readback"]["requested_unit_application"]
    if mutation == "missing": native["feature_readback"].pop("requested_unit_application")
    elif mutation == "before_unit": application["before"]["units"] = ["GHz"]
    elif mutation == "after_unit": application["after"]["units"] = ["GHz"]
    elif mutation == "before_expr": application["before"]["expressions"] = ["f0"]
    elif mutation == "after_expr": application["after"]["expressions"] = ["f0"]
    elif mutation == "extra_unit": application["after"]["units"] = ["Hz", "Hz"]
    elif mutation == "missing_unit": application["after"]["units"] = []
    def decode():
        return protocol.decode_production_complex_point_readback(native, dataset_tag="dset1", solution_tag="sol1",
            expressions=["freq"], expected_points=[[0.0,0.0]], expected_solution_count=1,
            plane_id="physical_frequency", expected_count_witness=count,
            expected_expression_units={"freq": "Hz"}, expected_requested_units=["Hz"], field_scheme="emw_down")
    if mutation:
        with pytest.raises(protocol.ScienceProtocolError, match="requested-unit"):
            decode()
    else:
        point = decode()
        physical = protocol.resolve_physical_frequency_point_readback(point, count)
        assert physical["frequency_hz"] == 193414489032258.03
        assert physical["getter_unit_conversion_applied"] is False
        malformed = copy.deepcopy(point)
        malformed["requested_unit_application"]["after"]["units"] = ["GHz"]
        with pytest.raises(protocol.ScienceProtocolError, match="requested-unit"):
            protocol.resolve_physical_frequency_point_readback(malformed, count)


def test_at_points_multiple_port2_expressions_apply_each_exact_unit_index(monkeypatch):
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    args["spec"]["expressions"] = ["ewfd.beta_2", "ewfd.neff_2", "ewfd.k0"]
    args["spec"]["units"] = ["1/m", "1", "1/m"]
    def coords(self, matrix):
        self._guard("setInterpolationCoordinates", (matrix,))
        self.coords = matrix
        self.values = [[[6.0e6]], [[1.5]], [[4.0e6]]]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", coords, raising=False)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[0.0]], [[0.0]], [[0.0]]], raising=False)
    native = results.result_at_points(tree.worker, "Model", args)
    assert native["status"]["ok"] is True
    assert native["expression_units"] == {"ewfd.beta_2": "1/m", "ewfd.neff_2": "1", "ewfd.k0": "1/m"}
    assert [arguments for method, arguments in nodes[0].calls if method == "setIndex"] == [
        ("unit", "1/m", 0), ("unit", "1", 1), ("unit", "1/m", 2)]
    proof = native["feature_readback"]["requested_unit_application"]
    assert proof["before"]["expressions"] == proof["after"]["expressions"] == args["spec"]["expressions"]
    assert proof["before"]["units"] == proof["after"]["units"] == args["spec"]["units"]


@pytest.mark.parametrize("mutation", [None, "missing", "nonbool", "imag", "field_route", "wrong_expr", "wrong_dataset"])
def test_real_only_frequency_uses_actual_production_adapter_and_narrow_decoder(monkeypatch, mutation):
    from tools import w23_te_science_protocol as protocol
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    original_factory = tree.numerical.factory
    def real_factory(tag, kind):
        node = original_factory(tag, kind)
        node.complex_ = False
        return node
    tree.numerical.factory = real_factory
    native = results.result_at_points(tree.worker, "Model", args)
    assert native["is_complex"] is False
    assert native["values"][0][0][0]["imag"] == 0
    count = {"status": "PASS_EXACT_ATTACHED_MAIN_COUNT_SINGLETON", "dataset_tag": "dset1",
             "solver_sequence_tag": "sol1", "study_tag": "std1", "get_size": [100, 1],
             "raw_parameter": {"name": "freq", "real": 193414489032258.03, "imag": 0.0, "unit": "Hz"}}
    if mutation == "missing": native.pop("is_complex")
    elif mutation == "nonbool": native["is_complex"] = 0
    elif mutation == "imag": native["values"][0][0][0]["imag"] = 1e-30
    expr = ["f0"] if mutation == "wrong_expr" else ["freq"]
    dataset = "dset2" if mutation == "wrong_dataset" else "dset1"
    def decode():
        return protocol.decode_production_complex_point_readback(native, dataset_tag=dataset, solution_tag="sol1",
            expressions=expr, expected_points=[[0.0,0.0]], expected_solution_count=1,
            plane_id="physical_frequency", expected_count_witness=count,
            expected_expression_units={"freq": "Hz"}, expected_requested_units=["Hz"],
            scalar_frequency=mutation != "field_route", field_scheme="emw_down")
    if mutation:
        with pytest.raises(protocol.ScienceProtocolError): decode()
    else:
        point = decode()
        assert point["native_is_complex"] is False
        assert point["real_only_scalar_route"] is True
        assert protocol.resolve_physical_frequency_point_readback(point, count)["frequency_hz"] == 193414489032258.03


@pytest.mark.parametrize("port", ["1", "2"])
@pytest.mark.parametrize("mutation", [None, "native_default", "wrong_port", "no_binding", "wrong_store", "imag", "missing", "nonbool"])
def test_real_only_port_scalars_require_actual_adapter_flag_and_exact_validated_binding(monkeypatch, port, mutation):
    from tools import w23_te_science_protocol as protocol
    tree, nodes, args = _requested_unit_point_tree(monkeypatch)
    original_factory = tree.numerical.factory
    def real_factory(tag, kind):
        node = original_factory(tag, kind)
        node.complex_ = False
        return node
    tree.numerical.factory = real_factory
    args["spec"]["expressions"] = list(protocol.bma_point_expressions(port, field_scheme="emw_down"))
    args["spec"]["units"] = ["1/m", "", "1/m"] if mutation == "native_default" else ["1/m", "1", "1/m"]
    def coords(self, matrix):
        self.coords = matrix
        self.values = [[[6e6]], [[1.5]], [[4e6]]]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", coords, raising=False)
    monkeypatch.setattr(FInterp, "getImagData", lambda self: [[[0.0]], [[0.0]], [[0.0]]], raising=False)
    native = results.result_at_points(tree.worker, "Model", args)
    assert native["is_complex"] is False
    if mutation is None:
        legacy_unit_proof = native["feature_readback"]["requested_unit_application"]
        assert legacy_unit_proof["requested_units"] == ["1/m", "1", "1/m"]
        # This is an actual adapter-produced explicit-unit proof. Historical
        # receipts do not carry the later optional native-default declaration.
        legacy_unit_proof.pop("native_default_unit_expressions")
    count = {"status": "PASS_EXACT_ATTACHED_MAIN_COUNT_SINGLETON", "dataset_tag": "dset1",
             "solver_sequence_tag": "sol1", "study_tag": "std1", "get_size": [100, 1],
             "raw_parameter": {"name": "freq", "real": 193414489032258.03, "imag": 0.0, "unit": "Hz"}}
    binding = {"status": "VERIFIED_STEP_STORE_DATASET_BINDING_ONLY", "port_name": port,
               "study_step_tag": {"1": "bmaInput", "2": "bmaOutput"}[port], "mode_frequency_expression": "f0",
               "dataset_tag": "dset1", "store_solution_reference": "sol1"}
    if mutation == "wrong_port": binding["port_name"] = "2" if port == "1" else "1"
    elif mutation == "no_binding": binding = None
    elif mutation == "wrong_store": binding["store_solution_reference"] = "sol2"
    elif mutation == "imag": native["values"][1][0][0]["imag"] = 1e-30
    elif mutation == "missing": native.pop("is_complex")
    elif mutation == "nonbool": native["is_complex"] = "False"
    def decode():
        return protocol.decode_production_complex_point_readback(native, dataset_tag="dset1", solution_tag="sol1",
            expressions=args["spec"]["expressions"], expected_points=[[0,0]], expected_solution_count=1,
            plane_id="bma_scalar", expected_count_witness=count,
            expected_expression_units=dict(zip(args["spec"]["expressions"], args["spec"]["units"])),
            expected_requested_units=args["spec"]["units"], scalar_bma_binding=binding, field_scheme="emw_down")
    if mutation not in (None, "native_default"):
        with pytest.raises(protocol.ScienceProtocolError): decode()
    else:
        point = decode()
        assert point["native_is_complex"] is False and point["real_only_scalar_route"] is True
        assert [row["imag"] for row in point["expressions"]] == [[0], [0], [0]]
        if mutation == "native_default":
            assert native["feature_readback"]["requested_unit_application"]["native_default_unit_expressions"] == [f"emw.neff_{port}"]


def _real_public_points_daemon(tmp_path, monkeypatch, tree):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from comsol_mcp._control_daemon import ControlDaemon
    from comsol_mcp._execution_service import ExecutionService
    from comsol_mcp._execution_contract import SessionLedger
    from comsol_mcp._managed_backend import ManagedBackend
    # Only the OS/server isolation witness is synthetic. Keep the public
    # registry/schema/body conversion, daemon/SQLite/revision and adapter real.
    monkeypatch.setattr(ManagedBackend, "_require_g2_isolation", lambda self:{"status":"SYNTHETIC_OS_BOUNDARY_ONLY"})
    root = tmp_path / "public-project-root";root.mkdir()
    snapshot = lambda tag:{"model_tag":tag,"server_instance_id":"public-test-epoch","fingerprint":"synthetic-stable","external_event_counter":0}
    service = ExecutionService(SessionLedger("public-test-session","public-test-epoch"),SimpleNamespace(model_snapshot=snapshot),project_root=root)
    service.ledger.permissions.update({"inspect","project_write","compute"})
    ref = service.bind_model("Model")["execution"]["model_ref"]
    worker = tree.worker
    worker.operation_context = lambda *args,**kwargs:nullcontext()
    worker.backend_snapshot = snapshot
    daemon = ControlDaemon(tmp_path/"public-control",service=service,registry={},worker=worker,project_root=root)
    daemon.backend.worker_identity = {"connection_epoch":1,"worker_instance_id":"synthetic-point-worker","server_instance_id":"public-test-epoch"}
    created = daemon.dispatch({"operation":"project.create","arguments":{"label":"W23 public points regression","workspace":str(root/"points"),"policy":{"permissions":["inspect","project_write","compute"],"timeouts":{}}},"execution":{"request_id":"create","idempotency_key":"create"}})
    assert created["success"] is True
    project = created["data"]["project"]["project_id"]
    daemon.backend._bind_model_project(ref,project);daemon.backend.persist()
    return daemon,ref,project


def _dispatch_public_result_evaluate(tmp_path, monkeypatch, tree, body, *, request_id="public-evaluate"):
    """Drive result.evaluate through the production ControlDaemon adapter."""
    import time
    from tools import run_native_w23_saved_mph_diagnostic as runner

    daemon, ref, project = _real_public_points_daemon(tmp_path, monkeypatch, tree)
    request = {
        "operation": "operation_call",
        "arguments": {"operation_id": "result.evaluate", "arguments": body},
        "execution": {
            "project_id": project,
            "session_id": ref["session_id"],
            "model_ref": ref,
            "expected_revision": 0,
            "request_id": request_id,
            "idempotency_key": request_id,
            "rpc_timeout_s": 30,
            "queue_timeout_s": 30,
            "execution_timeout_s": None,
        },
    }
    runner._set_dispatch_allowlist(
        daemon,
        tmp_path / f"{request_id}-journal.jsonl",
        allow=lambda candidate: candidate == request,
    )
    try:
        response = daemon.dispatch(request)
        if response.get("execution", {}).get("job_id"):
            response = runner.science._wait_job(
                daemon,
                response,
                deadline_epoch=time.time() + 20,
                cleanup_reserve_s=1,
                label=request_id,
                evidence=tmp_path,
            )
        return response, daemon, ref, project
    except BaseException:
        daemon.close()
        raise


def _raw_eval_stationary_fixture(monkeypatch, *, count=1, point_count=3, values=None):
    tree = _stationary_count_tree(count)
    nodes = []

    class EvalFeature(FInterp):
        def __init__(self, tag, type_id):
            super().__init__(tag, type_id, complex_=False,
                             props={"data": None, "expr": [], "unit": ["K"], "coord": None})
            self.values = values if values is not None else [
                [[float(100 * solution + point) for point in range(point_count)]
                 for solution in range(count)]
            ]
            # COMSOL 6.4 creates every numerical feature (Eval included) as a
            # SelectionEntity, so the adapter's before-run binding snapshot
            # legitimately reads feature.selection().  The fake must expose
            # the same readback the native 6.4 worker returns for the tree's
            # all-entity 2D-domain ROI (geom1, dim 2, one entity).
            self.selection_node = _StationaryAggregateSelection()

        def selection(self, *args: Any) -> Any:
            self._guard("selection", args)
            return self.selection_node

        def getCoordinatesShape(self):
            self._guard("getCoordinatesShape", ())
            return {
                "kind": "coordinates_shape",
                "shape": [2, point_count],
                "dimension": 2,
                "point_count": point_count,
                "source": "native NumericalFeature.getCoordinates()",
                "values_transmitted": False,
                "wire_payload": "shape-only",
            }

    def factory(tag, kind):
        node = EvalFeature(tag, kind)
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    tree.raw_eval_nodes = nodes
    return tree, nodes


@pytest.mark.parametrize("count", [1, 3])
def test_public_result_evaluate_stationary_count_only_uses_real_eval_budget_path(
    tmp_path, monkeypatch, count
):
    from tools import run_native_w23_saved_mph_diagnostic as runner

    tree, nodes = _raw_eval_stationary_fixture(monkeypatch, count=count, point_count=3)
    response, daemon, _ref, _project = _dispatch_public_result_evaluate(
        tmp_path,
        monkeypatch,
        tree,
        {
            "spec": {
                "expressions": ["T"],
                "units": ["K"],
                "solution": {"dataset": "dset1", "solution": "sol1"},
                "aggregate": "none",
                "complex_mode": "real",
                "storage": "inline",
            }
        },
        request_id=f"public-evaluate-count-{count}",
    )
    try:
        assert response["success"] is True, response
        data = runner._response_body(response)
        assert data["status"]["ok"] is True, data["status"]
        assert data["aggregate"] == "none"
        assert data["solution_axes"]["numeric_count_observation"]["numeric_solution_count"] == count
        assert data["solution_axes"]["numeric_count_observation"]["status"] in {
            "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
            "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
        }
        assert data["solution_axes"]["pair_mapping_complete"] is False
        assert data["solution_axes"]["outer"] == data["solution_axes"]["inner"] == []
        assert data["solution_axes"]["axis_metadata_status"] == "UNVERIFIED"
        assert data["field_array"] is None
        record = data["result_budget"]["records"][0]
        assert record["status"] == "PASS" and record["publish_allowed"] is True
        assert record["getdata_called"] is True
        assert record["solution_axes_verification_scope"] == (
            "numeric_singleton_count_only" if count == 1 else "numeric_count_only"
        )
        assert "getData" in nodes[0].methods()
        assert nodes[0].props["unit"] == ["K"]
        assert data["expression_units"] == {"T": "K"}
        assert data["values"] == [[
            [float(100 * solution + point) for point in range(3)]
            for solution in range(count)
        ]]
    finally:
        daemon.close()


class _UnknownSolutionFlError(RuntimeError):
    """Actual T07/R9 worker reply shape for the rejected ``getSolnums([])``.

    The persistent worker marks a structured engine failure with
    ``execution_state_unknown: true``; this fixture preserves exactly that so
    ``_worker_failure_unknown`` sees the same bit the production fence saw on
    the real 6.4 stationary model.
    """

    def __init__(self) -> None:
        super().__init__("FlException: Unknown solution. - Tag")
        self.failure = {
            "code": "ENGINE_CALL_FAILED",
            "message": "FlException: Unknown solution. - Tag",
            "execution_state_unknown": True,
            "cause_chain": [{
                "message": "Unknown_solution",
                "type": "com.comsol.util.exceptions.FlException",
            }],
        }
        self.reply = {"ok": False, "status": "FAILED", "type": "call", "failure": self.failure}


def _time_only_empty_outer_tree(**overrides):
    times = [0.0, 0.125]
    settings = dict(
        sdim=2, study_steps=(("time", "Transient"),), times=times, solver_values=times,
        solver_type="Time", solver_parameter_names=("t",), solver_parameter_units={"t": "s"},
        solver_parameter_rows={1: ((0.0,), (0.0,)), 2: ((0.125,), (0.0,))},
        solver_size=(6171, 2), solver_size_multi=(1, 2),
        solver_level_names=("t",), solver_levels=1, solver_outer_solnums=(),
    )
    tree = build_tree(**{**settings, **overrides})
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1, 2]
    info.getSolnums = lambda names: info._guard("getSolnums", (names,)) or [[7, 1], [7, 2]]
    info.raises["getSolnums"] = _UnknownSolutionFlError()
    return tree


@pytest.mark.parametrize("route", ["sweep", "evaluate", "indices", "mcp_owned", "user_owned"])
def test_time_only_empty_outer_skips_diagnostic_without_certifying_axes(monkeypatch, route):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from comsol_mcp import _w21_execution

    tree = _time_only_empty_outer_tree()
    if route in ("mcp_owned", "user_owned"):
        scope = SimpleNamespace(
            entered=True, invalid=False, binding=SimpleNamespace(intact=lambda: True),
            service=SimpleNamespace(ledger=SimpleNamespace(model_ownership={"Model": route})),
            enter_builtin=lambda *_: None, supplemental_solution_info=lambda _: nullcontext([]),
        )
        monkeypatch.setattr("comsol_mcp._ephemeral_result_ticket.current_scope", lambda: scope)
    if route == "indices":
        data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
        assert data["time_values"] == [0.0, 0.125]
        assert data["outer_indices"] == data["inner_indices"] == data["solnum_pairs"] == []
        assert data["binding_complete"] is data["pair_mapping_complete"] is data["parameters_complete"] is False
        assert data["solution_count"] is None and data["numeric_count_observation"]["status"] == "UNVERIFIED"
        assert any(e["code"] == "SOLUTION_AXIS_METADATA_UNAVAILABLE" for e in data["read_errors"])
    else:
        spec = {"expressions": ["u"], "solution": {"dataset": "dset1", "solution": "sol1"},
                "complex_mode": "real"}
        with pytest.raises(PreWriteRefusal) as raised:
            if route == "evaluate":
                results.result_evaluate(tree.worker, "Model", {"spec": {**spec, "aggregate": "none"}})
            else:
                # W21 calls the point adapter directly, without an ephemeral point ticket.
                _w21_execution.result_at_points(tree.worker, "Model", {
                    "spec": spec, "points": [{"x": 0.225, "y": 0.2}, {"x": 0.45, "y": 0.2}],
                    "coordinate_unit": "m", "frame": "spatial",
                })
        assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
        assert raised.value.details["count_observation_status"] == "UNVERIFIED"
        assert raised.value.details["numeric_solution_count"] is None
        if route == "user_owned":
            assert scope.invalid is True
    assert "getOuterSolnum" in tree.engine_methods()
    assert not {"getSolnums", "getSolnum", "create", "getData"} & tree.engine_methods()


@pytest.mark.parametrize("extra", [
    {"solver_level_names": ("p", "t"), "solver_levels": 2},
    {"solver_parameter_names": ("p", "t"), "solver_parameter_units": {"p": "1", "t": "s"},
     "solver_parameter_rows": {1: ((1.0, 0.0), (0.0, 0.0)), 2: ((1.0, 0.125), (0.0, 0.0))}},
    {"solver_type": "Parametric"}, {"solver_attached": False},
    {"solver_levels": True}, {"solver_parameter_units": {"t": ""}},
])
def test_time_only_empty_outer_keeps_other_tuple_fallbacks(extra):
    tree = _time_only_empty_outer_tree(**extra)
    info = tree.solver.solution_info
    del info.raises["getSolnums"]
    data = results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"})
    assert ("getSolnums", ([],)) in info.calls and ("getSolnum", (7, True)) in info.calls
    assert data["outer_indices"] == [7] and data["inner_indices"] == [1, 2]


def test_time_only_empty_outer_does_not_swallow_unknown_observation():
    tree = _time_only_empty_outer_tree()
    info = tree.solver.solution_info
    info.raises["getUnit"] = _UnknownSolutionFlError()
    with pytest.raises(_UnknownSolutionFlError) as raised:
        results.result_at_points(tree.worker, "Model", {
            "spec": {"expressions": ["u"], "solution": {"dataset": "dset1"}}, "points": [[0.45, 0.2]],
        })
    assert raised.value is info.raises["getUnit"] and info.calls[-1] == ("getUnit", ("t",))
    assert "create" not in tree.numerical.methods()


def test_time_only_empty_outer_ticket_without_prior_observation_keeps_diagnostic(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    tree = _time_only_empty_outer_tree()
    scope = SimpleNamespace(entered=True, binding=SimpleNamespace(intact=lambda: False),
                            enter_builtin=lambda *_: None, supplemental_solution_info=lambda _: nullcontext([]))
    monkeypatch.setattr("comsol_mcp._ephemeral_result_ticket.current_scope", lambda: scope)
    with pytest.raises(_UnknownSolutionFlError) as raised:
        results.result_at_points(tree.worker, "Model", {
            "spec": {"expressions": ["u"], "solution": {"dataset": "dset1"}}, "points": [[0.45, 0.2]],
        })
    assert raised.value is tree.solver.solution_info.raises["getSolnums"]
    assert "getPNames" not in tree.solver.methods() and "create" not in tree.numerical.methods()


@pytest.mark.parametrize("target", ["tlist", "solver_values"])
@pytest.mark.parametrize("mode", ["explicit_unknown", "ambiguous", "timeout"])
def test_dataset_solution_indices_stops_at_first_unresolved_worker_probe(target, mode):
    from comsol_mcp._g2_engine import _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerTimeout, PersistentJavaWorker, RemoteJava
    from comsol_mcp._managed_backend import ManagedBackend

    tree = build_tree(study_steps=(("time", "Transient"),), solver_parameter_units={"t": "s"})
    node = tree.studies.items["std1"].collections["feature"].items["time"] if target == "tlist" else tree.solver
    method = "getDoubleArray" if target == "tlist" else "getPVals"
    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._generation = 1
    worker._known_requests = {}
    worker._emit_request_event = lambda *args, **kwargs: None
    calls = []
    lengths_at_unknown = []

    def request(body, **kwargs):
        calls.append(dict(body))
        lengths_at_unknown.append([len(entity.calls) for entity in tree.entities])
        if mode == "timeout":
            raise JavaWorkerTimeout("optional probe timed out")
        failure = {"code": "ENGINE_CALL_FAILED"}
        if mode == "explicit_unknown":
            failure["execution_state_unknown"] = True
        return {"ok": False, "status": "FAILED", "type": body["type"],
                "request_id": body["request_id"], "failure": failure}

    worker._request = request
    remote = RemoteJava(worker, "probe", 1)

    def probe(*args):
        node._guard(method, args)
        return remote._call(method, *args)

    setattr(node, method, probe)
    with pytest.raises((JavaWorkerError, ExecutionContractError)) as raised:
        ManagedBackend._dispatch_with_witness(
            "dataset.solution_indices",
            lambda: results.dataset_solution_indices(tree.worker, "Model", {"path": "dset1"}),
            effect="inspect",
        )
    assert _worker_failure_unknown(raised.value)
    assert [call["method"] for call in calls] == [method]
    assert [len(entity.calls) for entity in tree.entities] == lengths_at_unknown[0]


def test_study_tlist_known_terminal_refusal_still_reads_the_time_unit():
    from comsol_mcp._java_worker import JavaWorkerError

    tree = build_tree(study_steps=(("time", "Transient"),))
    step = tree.studies.items["std1"].collections["feature"].items["time"]

    def refused(*args):
        step._guard("getDoubleArray", args)
        raise JavaWorkerError("known terminal refusal", reply={"status": "FAILED", "failure": {
            "code": "ENGINE_CALL_FAILED", "execution_state_unknown": False}})

    step.getDoubleArray = refused
    steps, error = results._study_steps(tree.model, "std1", [])
    assert error is None and steps[0]["declared_output_times"] is None
    assert steps[0]["declared_time_unit"] == "s"


def test_sample_path_does_not_clean_up_after_unknown_time_probe():
    tree, profile = transient_tree()
    step = tree.studies.items["std1"].collections["feature"].items["time"]
    lengths_at_unknown = []

    def unknown(*args):
        step._guard("getDoubleArray", args)
        lengths_at_unknown.append([len(entity.calls) for entity in tree.entities])
        raise _UnknownSolutionFlError()

    step.getDoubleArray = unknown
    with install_values(tree_values(tree, profile)), pytest.raises(_UnknownSolutionFlError):
        call_sample(tree, samples=3)
    assert [len(entity.calls) for entity in tree.entities] == lengths_at_unknown[0]
    assert "create" in tree.numerical.methods() and "remove" not in tree.numerical.methods()


class _StationaryAggregateSelection(Entity):
    """GeomSelection view of one all-entity 2D-domain ROI on the fake feature."""

    def __init__(self) -> None:
        super().__init__()
        self._geometry = "geom1"
        self._dimension = 2
        self._entities = [1]

    def geom(self, *args: Any) -> Any:
        self._guard("geom", args)
        if args:
            self._geometry = str(args[0])
            if len(args) > 1:
                self._dimension = int(args[1])
            return None
        return self._geometry

    def dim(self) -> int:
        self._guard("dim", ())
        return self._dimension

    def named(self) -> None:
        self._guard("named", ())
        return None

    def entities(self) -> list[int]:
        self._guard("entities", ())
        return list(self._entities)

    def isInheriting(self) -> bool:
        self._guard("isInheriting", ())
        return False

    def all(self) -> None:
        self._guard("all", ())
        self._entities = [1]
        return None

    def set(self, entities: Any) -> None:
        self._guard("set", (entities,))
        self._entities = [int(item) for item in entities]


class _StationaryAggregateFeature(FInterp):
    """Ephemeral spatial-aggregate feature returning one averaged cell."""

    def __init__(self, tag: str, type_id: str) -> None:
        super().__init__(tag, type_id, complex_=False,
                         props={"data": None, "expr": [], "unit": []})
        self.values = [[[42.0]]]
        self.imag_values = None
        self.selection_node = _StationaryAggregateSelection()

    def _standard_rows(self, values: Any, args: Sequence[Any]) -> list[list[Any]]:
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            return [[values]]
        if not values:
            return []
        if not isinstance(values[0], Sequence) or isinstance(values[0], (str, bytes)):
            expressions = self.props.get("expr", [])
            expression_count = len(expressions) if isinstance(expressions, Sequence) and not isinstance(expressions, (str, bytes)) else 1
            return [[value] for value in values] if len(values) == expression_count else [list(values)]

        # These fixture values are kept in the convenient legacy form
        # [expression][solution][aggregate point].  Standard NumericalFeature
        # getReal/getImag return a Java double[][] with one expression per
        # row and solution columns, so remove the
        # singleton aggregate-point axis.  A fourth level represents outer
        # solutions and is selected by the documented overload.
        expression_rows: list[Any] = list(values)
        if (args and type(args[-1]) is int
                and expression_rows and isinstance(expression_rows[0], Sequence)
                and expression_rows[0]
                and isinstance(expression_rows[0][0], Sequence)
                and expression_rows[0][0]
                and isinstance(expression_rows[0][0][0], Sequence)
                and not isinstance(expression_rows[0][0][0], (str, bytes))):
            outer_index = args[-1] - 1
            expression_rows = [row[outer_index] for row in expression_rows]

        if (expression_rows and isinstance(expression_rows[0], Sequence)
                and expression_rows[0]
                and isinstance(expression_rows[0][0], Sequence)
                and not isinstance(expression_rows[0][0], (str, bytes))):
            native_rows: list[list[Any]] = []
            for expression_row in expression_rows:
                native_row: list[Any] = []
                for value in expression_row:
                    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                        if len(value) != 1:
                            raise AssertionError(
                                "a standard spatial aggregate fixture must return one scalar per solution"
                            )
                        value = value[0]
                    native_row.append(value)
                native_rows.append(native_row)
            return native_rows

        # A two-dimensional input is already the native double[][] layout.
        return [list(row) if isinstance(row, Sequence) and not isinstance(row, (str, bytes)) else [row]
                for row in expression_rows]

    def getData(self) -> Any:
        self._guard("getData", ())
        if self.type_id in {"Eval", "Global", "Interp"}:
            return self.values
        raise FakeEngineError(
            "getData is unavailable on a standard NumericalFeature", code="API_UNSUPPORTED",
        )

    def getReal(self, *args: Any) -> list[list[Any]]:
        self._guard("getReal", args)
        return self._standard_rows(self.values, args)

    def getImag(self, *args: Any) -> list[list[Any]]:
        self._guard("getImag", args)
        if self.imag_values is not None:
            return self._standard_rows(self.imag_values, args)
        return [[0.0 for _value in row] for row in self._standard_rows(self.values, args)]

    def selection(self, *args: Any) -> Any:
        self._guard("selection", args)
        return self.selection_node


def _t07_stationary_aggregate_body() -> dict[str, Any]:
    return {
        "spec": {
            "expressions": ["u"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "average",
            "entity_dim": 2,
            "selection": {"kind": "all", "component": "comp1",
                          "geometry": "geom1", "entity_dimension": 2},
            "complex_mode": "real",
            "storage": "inline",
        }
    }


def test_result_evaluate_stationary_singleton_survives_rejected_empty_outer_diagnostic(
    monkeypatch,
) -> None:
    """T07 regression: a rejected getSolnums([]) diagnostic must not kill a bounded aggregate.

    The actual R9/T07 transcripts show the attached stationary singleton
    publishing ``getOuterSolnum() == []`` while COMSOL 6.4 rejects the
    redundant ``getSolnums([])`` diagnostic with FlException Unknown_solution.
    With the live-model getter witnesses already proving the exact singleton
    count, the adapter must skip that diagnostic and publish the count-only
    aggregate instead of latching the read-only rejection as
    EXECUTION_STATE_UNKNOWN.
    """
    tree = _stationary_count_tree(1)

    def rejected_get_solnums(*args: Any) -> Any:
        tree.solver.solution_info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()

    tree.solver.solution_info.getSolnums = rejected_get_solnums
    # The resolver only runs when the published SolutionInfo exposes the
    # strict per-outer getter, exactly like the live 6.4 proxy does; without
    # it the adapter never reaches the diagnostic that the T07 engine rejected.
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])

    nodes: list[_StationaryAggregateFeature] = []

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        nodes.append(node)
        return node

    tree.numerical.factory = factory

    result = results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())
    assert result["status"]["ok"] is True, result["status"]
    assert "getSolnums" not in tree.engine_methods()
    observation = result["solution_axes"]["numeric_count_observation"]
    assert observation["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert observation["numeric_solution_count"] == 1
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert nodes and nodes[0].type_id == "AvSurface"
    assert nodes[0].props["expr"] == ["real((u))"]
    assert "getReal" in nodes[0].methods()
    assert result["cleanup"]["removed"] is True
    assert tree.numerical.items == {}


def test_result_evaluate_stationary_count_only_preserves_two_aggregate_values() -> None:
    """A verified numeric count preserves each aggregate result without tuple axes."""
    tree = _stationary_count_tree(2)
    info = tree.solver.solution_info
    # Match the live SolutionInfo API surface used by the singleton regression;
    # no outer/inner mapping is supplied or published by this count-only case.
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def rejected_get_solnums(*args: Any) -> Any:
        info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()

    info.getSolnums = rejected_get_solnums
    nodes: list[_StationaryAggregateFeature] = []

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.values = [[[12.5], [87.25]]]
        nodes.append(node)
        return node

    tree.numerical.factory = factory

    result = results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())

    assert result["status"]["ok"] is True, result["status"]
    observation = result["solution_axes"]["numeric_count_observation"]
    assert observation["status"] == "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert observation["numeric_solution_count"] == 2
    assert "getSolnums" not in tree.engine_methods()
    assert result["solution_axes"]["count_scope"] == "numeric_count_only_outer_inner_unverified"
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert result["solution_axes"]["outer"] == result["solution_axes"]["inner"] == []
    assert result["field_array"] is None
    assert result["values"] == [[[12.5], [87.25]]]
    assert nodes and "getReal" in nodes[0].methods()
    assert result["cleanup"]["removed"] is True


def test_result_evaluate_stationary_count_only_rejects_aggregate_row_count_mismatch() -> None:
    """A count-only aggregate cannot publish fewer numeric rows than verified."""
    tree = _stationary_count_tree(2)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def rejected_get_solnums(*args: Any) -> Any:
        info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()

    info.getSolnums = rejected_get_solnums
    nodes: list[_StationaryAggregateFeature] = []

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.values = [[[12.5]]]
        nodes.append(node)
        return node

    tree.numerical.factory = factory

    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())

    assert raised.value.code == "FIELD_ARRAY_SHAPE_MISMATCH"
    assert "getSolnums" not in tree.engine_methods()
    assert nodes and "getReal" in nodes[0].methods()
    assert tree.numerical.items == {}


def _strict_count_only_stationary_tree(count: int = 1):
    """The T07 stationary singleton tree plus the live 6.4 rejected empty-outer read."""
    tree = _stationary_count_tree(count)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]

    def rejected_get_solnums(*args: Any) -> Any:
        info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()

    info.getSolnums = rejected_get_solnums
    nodes: list[_StationaryAggregateFeature] = []

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    tree.stationary_aggregate_nodes = nodes
    return tree


def _t07_stationary_count_only_strict_body() -> dict[str, Any]:
    """T07 aggregate body with an explicit ROI that this fake can resolve."""
    body = _t07_stationary_aggregate_body()
    body["spec"]["selection"] = {"kind": "explicit", "component": "comp1", "geometry": "geom1",
                                 "entity_dimension": 2, "entities": [1]}
    return body


def test_strict_metric_stationary_singleton_publishes_count_scope_without_tuple() -> None:
    """The opt-in strict route binds the singleton by count, never by a tuple."""
    tree = _strict_count_only_stationary_tree(1)
    result = results.result_evaluate(
        tree.worker, "Model", _t07_stationary_count_only_strict_body(),
        strict_metric_evidence=True, strict_count_only_metric_evidence=True,
    )
    assert result["status"]["ok"] is True, result["status"]
    assert "getSolnums" not in tree.engine_methods()
    evidence = result["strict_metric_evidence"]
    assert evidence["status"] == "VERIFIED"
    assert evidence["solution_axes_scope"] == "numeric_count_only_outer_inner_unverified"
    assert "selected_solution_pairs" not in evidence
    assert "solution_pair_source" not in evidence
    assert evidence["explicit_outer_inner"] == "NOT_REQUESTED_AND_NOT_CLAIMED"
    assert [row["stored_solution"] for row in evidence["stored_solution_slots"]] == [1]
    assert evidence["requested_solution"] == {"dataset": "dset1", "solution": "sol1"}
    witness = evidence["count_witness"]
    assert witness["status"] == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert witness["witness_kind"] == "attached_stationary_count_only_singleton"
    assert witness["numeric_solution_count"] == 1
    assert witness["solution_axes_pair_mapping_complete"] is False
    assert witness["attached_study_membership"]["status"] == "VERIFIED"
    assert witness["observation"]["solution_type"] == "Stationary"
    field_array = result["field_array"]
    assert field_array["axes"] == ["expression", "stored_solution", "point"]
    assert field_array["shape"] == [1, 1, 1]
    assert field_array["coords"]["stored_solution"] == [1]
    assert field_array["metadata"]["axes_scope"] == "numeric_count_only_outer_inner_unverified"
    assert result["values"] == [[[42.0]]]
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert result["cleanup"]["removed"] is True
    assert tree.numerical.items == {}


def test_strict_metric_without_count_only_opt_in_still_refuses_stationary_singleton() -> None:
    """The existing exact-tuple strict contract is unchanged without the opt-in."""
    tree = _strict_count_only_stationary_tree(1)
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_count_only_strict_body(),
                                strict_metric_evidence=True)
    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("count", [2, 3])
def test_strict_metric_count_only_opt_in_refuses_non_single_stationary_counts(count: int) -> None:
    """A verified but multi-solution stationary count is not a singleton binding."""
    tree = _strict_count_only_stationary_tree(count)
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_count_only_strict_body(),
                                strict_metric_evidence=True, strict_count_only_metric_evidence=True)
    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.details["count_observation_status"] == "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"
    assert not tree.stationary_aggregate_nodes
    assert "create" not in tree.numerical.methods()


def test_strict_metric_count_only_opt_in_refuses_malformed_stationary_witness() -> None:
    """A getter disagreement cannot unlock the count-only strict route."""
    tree = _strict_count_only_stationary_tree(1)
    tree.solver.props["getSizeMulti"] = [2, 1]
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_count_only_strict_body(),
                                strict_metric_evidence=True, strict_count_only_metric_evidence=True)
    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.details["mutation_issued"] is False
    assert raised.value.details["count_observation_reasons"]
    assert "create" not in tree.numerical.methods()


def test_strict_metric_count_only_opt_in_refuses_explicit_axes_and_weight() -> None:
    """Explicit tuples and weighted definitions keep their existing refusals."""
    explicit = _t07_stationary_count_only_strict_body()
    explicit["spec"]["solution"].update({"outer": 1, "inner": 1})
    tree = _strict_count_only_stationary_tree(1)
    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", explicit,
                                strict_metric_evidence=True, strict_count_only_metric_evidence=True)
    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"

    weighted = _t07_stationary_count_only_strict_body()
    weighted["spec"]["weight_expression"] = "w"
    with pytest.raises(PreWriteRefusal) as weighted_refusal:
        results.result_evaluate(tree.worker, "Model", weighted,
                                strict_metric_evidence=True, strict_count_only_metric_evidence=True)
    assert weighted_refusal.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert not (tree.numerical.methods() & {"create", "remove"})
    assert tree.numerical.items == {}


def test_result_at_points_stationary_singleton_skips_rejected_empty_outer_diagnostic(monkeypatch) -> None:
    tree = _stationary_count_tree(1)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]
    def rejected(*args):
        info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()
    info.getSolnums = rejected
    tree.numerical.factory = lambda tag, kind: FInterp(
        tag, kind, complex_=False, props={"data": None, "expr": [], "unit": [], "coord": None})
    def coordinates(self, values):
        self._guard("setInterpolationCoordinates", (values,))
        self.coords, self.values = values, [[[300.0]]]
    monkeypatch.setattr(FInterp, "setInterpolationCoordinates", coordinates, raising=False)
    monkeypatch.setattr(FInterp, "getCoordinates", lambda self: self.coords, raising=False)
    result = results.result_at_points(tree.worker, "Model", {
        "points": [[0.005, 0.0]], "coordinate_unit": "m",
        "spec": {"expressions": ["T"], "solution": {"dataset": "dset1", "solution": "sol1"}},
    })
    assert result["status"]["ok"] is True, result["status"]
    assert result["solution_axes"]["numeric_count_observation"]["numeric_solution_count"] == 1
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert "getSolnums" not in info.methods()
    assert result["cleanup"]["removed"] is True


@pytest.mark.parametrize("operation", ["points", "evaluate"])
@pytest.mark.parametrize("selector", [1, "first"])
def test_stationary_explicit_axes_refuse_before_mutation_without_empty_diagnostic(operation, selector) -> None:
    tree = _stationary_count_tree(1)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: info._guard("getSolnum", (outer, strict)) or [1]
    def rejected(*args):
        info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()
    info.getSolnums = rejected
    body = _t07_stationary_aggregate_body()
    body["spec"]["solution"].update(outer=selector, inner=selector)
    if operation == "points":
        body = {"points": [[0.005, 0.0]], "spec": {
            "expressions": ["T"], "solution": body["spec"]["solution"]}}
    with pytest.raises(PreWriteRefusal) as raised:
        (results.result_at_points if operation == "points" else results.result_evaluate)(tree.worker, "Model", body)
    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert raised.value.stage == "validation"
    assert "getSolnums" not in info.methods()
    assert "create" not in tree.numerical.methods()


@pytest.mark.parametrize("operation", ["points", "evaluate"])
def test_stationary_axis_unknown_read_is_not_masked_by_refusal(operation) -> None:
    tree = _stationary_count_tree(1)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: [1]
    def unknown_outer():
        info._guard("getOuterSolnum", ())
        raise _UnknownSolutionFlError()
    info.getOuterSolnum = unknown_outer
    body = _t07_stationary_aggregate_body()
    body["spec"]["solution"].update(outer=1, inner=1)
    if operation == "points":
        body = {"points": [[0.005, 0.0]], "spec": {
            "expressions": ["T"], "solution": body["spec"]["solution"]}}
    with pytest.raises(_UnknownSolutionFlError):
        (results.result_at_points if operation == "points" else results.result_evaluate)(tree.worker, "Model", body)
    assert "create" not in tree.numerical.methods()


@pytest.mark.parametrize("operation", ["points", "evaluate"])
@pytest.mark.parametrize("reply_mode", ["nested_unknown", "malformed", "timeout", "transport_error"])
def test_nested_worker_unknown_latches_before_any_further_result_call(operation, reply_mode) -> None:
    from comsol_mcp._g2_engine import _UNKNOWN_DISPATCH_RETAINED, _worker_failure_unknown
    from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerTimeout, PersistentJavaWorker, RemoteJava
    from comsol_mcp._managed_backend import ManagedBackend

    tree = _stationary_count_tree(1)
    worker = PersistentJavaWorker.__new__(PersistentJavaWorker)
    worker._generation = 1
    worker._known_requests = {}
    worker._emit_request_event = lambda *args, **kwargs: None
    calls = []
    lengths_at_unknown = []

    def request(body, **kwargs):
        calls.append(body["method"])
        lengths_at_unknown.append([len(entity.calls) for entity in tree.entities])
        if reply_mode == "timeout":
            raise JavaWorkerTimeout("request timed out")
        if reply_mode == "transport_error":
            raise JavaWorkerError("transport failed without a reply")
        if reply_mode == "malformed":
            return {"request_id": body["request_id"], "type": body["type"],
                    "ok": True, "status": "FAILED", "result": []}
        return {"request_id": body["request_id"], "type": body["type"],
                "ok": False, "status": "FAILED", "failure": {
                    "code": "ENGINE_CALL_FAILED", "details": {"execution_state_unknown": True}}}

    worker._request = request
    remote = RemoteJava(worker, "info", 1)
    info = tree.solver.solution_info
    for method in ("getOuterSolnum", "getSolnum", "getSolnums", "getPNames", "getPvals", "getUnits", "getLevelNames"):
        setattr(info, method, lambda *args, method=method: remote._call(method, *args))
    body = _t07_stationary_aggregate_body()
    if operation == "points":
        body = {"points": [[0.005, 0.0]], "coordinate_unit": "m", "spec": {
            "expressions": ["T"], "solution": {"dataset": "dset1", "solution": "sol1"}}}
    before = len(_UNKNOWN_DISPATCH_RETAINED)
    with pytest.raises(JavaWorkerError) as raised:
        ManagedBackend._dispatch_with_witness(
            "result.at_points" if operation == "points" else "result.evaluate",
            lambda: (results.result_at_points if operation == "points" else results.result_evaluate)(
                tree.worker, "Model", body), effect="evaluate")
    if reply_mode != "timeout":
        assert raised.value.execution_state_unknown is True
    assert _worker_failure_unknown(raised.value)
    assert len(_UNKNOWN_DISPATCH_RETAINED) == before + 1
    assert _UNKNOWN_DISPATCH_RETAINED[-1].first_unknown is raised.value
    assert _UNKNOWN_DISPATCH_RETAINED[-1].first_call["method"] == "getOuterSolnum"
    assert calls == ["getOuterSolnum"]
    assert [len(entity.calls) for entity in tree.entities] == lengths_at_unknown[0]
    assert not {"create", "remove"} & tree.numerical.methods()


def test_strict_result_does_not_turn_failed_axis_diagnostic_into_refusal(monkeypatch) -> None:
    tree = _stationary_count_tree(1)
    info = tree.solver.solution_info
    info.getSolnum = lambda outer, strict: [1]

    def failed_diagnostic(*args):
        info._guard("getSolnums", args)
        raise FakeEngineError("optional axis diagnostic failed")

    info.getSolnums = failed_diagnostic
    monkeypatch.setattr(results, "_single_stored_solution_count_observation",
                        lambda *args, **kwargs: {"status": "UNVERIFIED"})
    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body(),
                                strict_metric_evidence=True)
    assert raised.value.code == "ENGINE_CALL_FAILED"
    assert not isinstance(raised.value, PreWriteRefusal)
    assert not {"create", "remove"} & tree.numerical.methods()


def test_result_evaluate_first_unknown_at_native_read_still_latches_fence() -> None:
    """The diagnostic skip must not weaken the fence at an actual payload read."""
    tree = _stationary_count_tree(1)
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")

        def rejected_get_real(*args: Any) -> Any:
            node._guard("getReal", args)
            raise _UnknownSolutionFlError()

        node.getReal = rejected_get_real
        return node

    tree.numerical.factory = factory

    with pytest.raises(_UnknownSolutionFlError):
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())


def test_result_evaluate_all_selection_accepts_documented_empty_string_named_readback() -> None:
    """T07v2 regression: Selection.named() publishes an empty string for a manual selection.

    The live result.evaluate job 4722d099-56ac-4a22-938d-1d60e163cbc3 read the
    aggregate feature's selection back after geom(smoke_geom, 2)+all(); the
    persisted control-plane events (docs/.../T07-candidate-b0-joblog-page0.json)
    show geom='smoke_geom', dim=2, named='', entities=[1], isInheriting=false.
    Per the 6.4 LocalSelection.named() contract, an empty string means the
    selection is manual and refers to no named selection, so the before_run ROI
    binding check must accept it and publish the verified count-only aggregate.
    """
    tree = _stationary_count_tree(1)
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])

    nodes: list[_StationaryAggregateFeature] = []

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.selection_node.named = lambda: (node.selection_node._guard("named", ()) or "")
        nodes.append(node)
        return node

    tree.numerical.factory = factory

    result = results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())
    assert result["status"]["ok"] is True, result["status"]
    assert nodes and nodes[0].type_id == "AvSurface"
    assert "getReal" in nodes[0].methods()
    assert result["cleanup"]["removed"] is True
    assert tree.numerical.items == {}
    # The published binding evidence must carry the coverage proof used for
    # the verdict: the same geometry/dimension getNEntities counters, not
    # just the selected entity labels.
    coverage = result["native_result_binding_evidence"]["common_roi_identity"]["all_coverage"]
    assert coverage["component"] == "comp1"
    assert coverage["geometry"] == "geom1"
    assert coverage["entity_dimension"] == 2
    assert coverage["geometry_entity_count"] == 1
    assert coverage["entity_counts_per_dimension"] == [3, 3, 1]
    assert coverage["selected_distinct_entity_count"] == 1


def test_result_evaluate_all_selection_still_rejects_nonempty_named_readback() -> None:
    """Negative control: a real named-selection reference still mismatches.

    Accepting the documented empty-string manual marker must not weaken the
    ROI binding.  When the engine reports a non-empty named-selection tag for
    a requested all-entity selection, the before_run check must refuse before
    any numerical payload read and surface the actual readback value.
    """
    tree = _stationary_count_tree(1)
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.selection_node.named = lambda: (node.selection_node._guard("named", ()) or "walls")
        return node

    tree.numerical.factory = factory

    with pytest.raises(ExecutionContractError) as exc_info:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())
    assert exc_info.value.code == "NATIVE_RESULT_BINDING_MISMATCH"
    assert exc_info.value.details.get("named_readback") == "walls"
    assert exc_info.value.details.get("role") == "aggregate"
    assert not {"getData", "getImagData", "getReal", "getImag"} & tree.engine_methods()


def test_result_evaluate_all_selection_rejects_partial_membership_readback() -> None:
    """Counterexample: empty-string named marker plus partial membership is not "all".

    geom()/dim()/named()==""/non-empty entities() only prove the selection is a
    manual ROI on the right geometry level; they do not prove it covers every
    entity of that level.  When the geometry publishes two second-dimension
    entities (the 6.4 documented GeomSequence.getNEntities() counter) while the
    feature selection reads back only [1], the all-entity binding must be
    refused instead of publishing an average over an unproven partial ROI.
    """
    tree = _stationary_count_tree(1)
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])
    geometry = tree.components.items["comp1"].collections["geom"].items["geom1"]
    geometry.getNEntities = lambda *args: geometry._guard("getNEntities", args) or [3, 4, 2]

    def factory(tag: str, *args: Any) -> _StationaryAggregateFeature:
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.selection_node.named = lambda: (node.selection_node._guard("named", ()) or "")
        return node

    tree.numerical.factory = factory

    with pytest.raises(ExecutionContractError) as exc_info:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())
    assert exc_info.value.code == "NATIVE_RESULT_BINDING_MISMATCH"
    assert exc_info.value.details.get("geometry_entity_count") == 2
    assert exc_info.value.details.get("entity_count") == 1
    assert not {"getData", "getImagData", "getReal", "getImag"} & tree.engine_methods()


def test_result_evaluate_explicit_selection_never_runs_singleton_witness() -> None:
    """Explicit outer/inner selection keeps the exact HEAD dispatch set.

    The at_points precedent gates the early singleton witness on requests
    without an explicit selection.  Without that gate the witness getters
    would become new fence-dispatchable RPCs on explicit-selection paths that
    never ran them, even though the diagnostic skip can never apply there.
    """
    tree = _stationary_count_tree(2)
    body = _t07_stationary_aggregate_body()
    body["spec"]["solution"]["outer"] = 1
    body["spec"]["solution"]["inner"] = 1
    with pytest.raises(ExecutionContractError) as exc_info:
        results.result_evaluate(tree.worker, "Model", body)
    assert exc_info.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    called = tree.engine_methods()
    for witness_method in ("getLevels", "getLevelNames", "getNU", "getPNames",
                           "getSizeMulti", "getSequenceType", "isAttached"):
        assert witness_method not in called


def test_result_evaluate_complete_pair_mapping_never_runs_singleton_witness(
    monkeypatch,
) -> None:
    """A complete non-empty pair mapping keeps the exact HEAD RPC set.

    The eager-witness candidate dispatched the singleton witness for every
    request without explicit outer/inner, including requests whose
    SolutionInfo published a complete non-empty (outer,inner) mapping —
    paths that succeeded at HEAD with zero witness getters.  A structured
    unknown rejection from any witness getter would then have latched such
    a successful evaluation into EXECUTION_STATE_UNKNOWN.  The witness may
    only run after getOuterSolnum() actually published an empty outer axis.
    """
    tree, _nodes = _raw_eval_stationary_fixture(monkeypatch, count=1, point_count=2)
    tree.solver.solution_info.getOuterSolnum = lambda: (
        tree.solver.solution_info._guard("getOuterSolnum", ()) or [1])
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])

    def poisoned_sequence_type(*args: Any) -> Any:
        tree.solver._guard("getSequenceType", args)
        raise _UnknownSolutionFlError()

    tree.solver.getSequenceType = poisoned_sequence_type

    result = results.result_evaluate(tree.worker, "Model", {
        "spec": {
            "expressions": ["T"], "units": ["K"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "none", "complex_mode": "real", "storage": "inline",
        },
    })
    assert result["status"]["ok"] is True, result["status"]
    called = tree.engine_methods()
    # getLevelNames is part of the HEAD full-mapping binding set inside
    # resolve_solution_info itself; the listed getters are witness-family
    # reads that HEAD never dispatched on this path.
    for witness_method in ("getSequenceType", "isAttached", "getLevels",
                           "getNU", "getPNames", "getSizeMulti"):
        assert witness_method not in called


def test_result_evaluate_unverified_stationary_count_refuses_without_empty_axis_diagnostic() -> None:
    """An incomplete count remains unavailable without probing getSolnums([])."""
    tree = _stationary_count_tree(2)
    tree.solver.props["getNU"] = 3  # disagrees with getSize()[1] == 2

    def rejected_get_solnums(*args: Any) -> Any:
        tree.solver.solution_info._guard("getSolnums", args)
        raise _UnknownSolutionFlError()

    tree.solver.solution_info.getSolnums = rejected_get_solnums
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])
    tree.numerical.factory = lambda tag, *args: _StationaryAggregateFeature(
        tag, str(args[0]) if args else "AvSurface")

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _t07_stationary_aggregate_body())
    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert "getSolnums" not in tree.engine_methods()
    assert "create" not in tree.numerical.methods()


def test_result_solution_binding_ignores_lazy_witness_under_ticket_scope(monkeypatch) -> None:
    """A sealed ephemeral ticket's supplemental phase never runs witness RPCs.

    The lazy empty-outer witness is a required-phase count/identity probe,
    so it must not be dispatched inside the ticket's supplemental_solution_info
    phase, and its failures must not be relabeled as tolerated supplemental
    failures.  With a scope active the callback is ignored and the resolver
    keeps its existing in-phase diagnostic allowlist; without a scope the
    callback still runs lazily after an actually-empty outer axis.
    """
    tree = _stationary_count_tree(2)
    tree.solver.solution_info.getSolnum = lambda outer, strict: (
        tree.solver.solution_info._guard("getSolnum", (outer, strict)) or [1])
    calls: list[tuple[bool, int]] = []

    class FakePhase:
        def __init__(self) -> None:
            self.entered = 0
            self.open = False
        def __enter__(self) -> list[Any]:
            self.entered += 1
            self.open = True
            return []
        def __exit__(self, *exc: Any) -> bool:
            self.open = False
            return False

    class FakeScope:
        def __init__(self) -> None:
            self.phase = FakePhase()
        def supplemental_solution_info(self, info: Any) -> FakePhase:
            return self.phase

    scope = FakeScope()
    monkeypatch.setattr("comsol_mcp._ephemeral_result_ticket.current_scope", lambda: scope)

    def witness() -> bool:
        calls.append((scope.phase.open, scope.phase.entered))
        return True

    binding = results._result_solution_binding(
        tree.model, "sol1", _empty_outer_singleton_witness=witness)
    assert calls == []
    assert scope.phase.entered == 1 and scope.phase.open is False
    assert isinstance(binding, dict) and binding["pair_mapping_complete"] is False

    monkeypatch.undo()
    calls.clear()
    binding = results._result_solution_binding(
        tree.model, "sol1", _empty_outer_singleton_witness=witness)
    assert len(calls) == 1 and calls[0][0] is False
    assert any(e.get("method") == "getOuterSolnum"
               and "skipped by caller policy" in str(e.get("message", ""))
               for e in binding["read_errors"])


def test_public_result_evaluate_count_only_keeps_native_default_unit_unverified(
    tmp_path, monkeypatch
):
    from tools import run_native_w23_saved_mph_diagnostic as runner

    tree, nodes = _raw_eval_stationary_fixture(monkeypatch, count=1, point_count=2)
    response, daemon, _ref, _project = _dispatch_public_result_evaluate(
        tmp_path,
        monkeypatch,
        tree,
        {"spec": {
            "expressions": ["T"], "units": [""],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "none", "complex_mode": "real", "storage": "inline",
        }},
        request_id="public-evaluate-native-default-unit",
    )
    try:
        assert response["success"] is True, response
        data = runner._response_body(response)
        assert data["status"]["ok"] is True
        assert data["expression_units"] == {"T": None}
        assert nodes[0].props["unit"] == [""]
        assert data["field_array"] is None
    finally:
        daemon.close()


@pytest.mark.parametrize("strict_mode", ["field", "metric"])
def test_result_evaluate_strict_readback_still_requires_complete_solution_axes(
    monkeypatch, strict_mode
):
    tree, nodes = _raw_eval_stationary_fixture(monkeypatch, count=1, point_count=2)
    spec = {
        "expressions": ["T"],
        "solution": {"dataset": "dset1", "solution": "sol1", "outer": 1, "inner": 1},
        "aggregate": "none" if strict_mode == "field" else "average",
        "complex_mode": "preserve" if strict_mode == "field" else "real",
        "selection": {"component": "comp1", "geometry": "geom1", "entity_dimension": 2, "kind": "all"},
    }
    with pytest.raises(ExecutionContractError) as exc_info:
        results.result_evaluate(
            tree.worker,
            "Model",
            {"spec": spec},
            strict_field_readback=(strict_mode == "field"),
            strict_metric_evidence=(strict_mode == "metric"),
        )
    assert exc_info.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert not nodes


@pytest.mark.parametrize("mutation", [
    "wrong_dataset_solution", "wrong_requested_solution", "wrong_study",
    "detached", "malformed_count", "oversized_count", "fresh_pre_read_drift",
    "oversized_payload",
])
def test_public_result_evaluate_rejects_untrusted_count_before_getdata(
    tmp_path, monkeypatch, mutation
):
    from tools import run_native_w23_saved_mph_diagnostic as runner

    count = 2
    point_count = 3
    if mutation == "oversized_payload":
        point_count = 500_001
    tree, nodes = _raw_eval_stationary_fixture(
        monkeypatch, count=count, point_count=point_count,
        values=[] if mutation == "oversized_payload" else None,
    )
    body = {
        "spec": {
            "expressions": ["T"],
            "units": ["K"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "none",
            "complex_mode": "real",
            "storage": "inline",
        }
    }
    if mutation == "wrong_dataset_solution":
        tree.datasets.items["dset1"].props["solution"] = "missing_solution"
    elif mutation == "wrong_requested_solution":
        body["spec"]["solution"]["solution"] = "missing_solution"
    elif mutation == "wrong_study":
        tree.solver.study = lambda *args: "missing_study"
    elif mutation == "detached":
        tree.solver.props["isAttached"] = False
    elif mutation == "malformed_count":
        tree.solver.props["getSizeMulti"] = [2, 2]
    elif mutation == "oversized_count":
        tree.solver.props.update({"getSize": [100, 4097], "getSizeMulti": [1, 4097], "getNU": 4097})
    elif mutation == "fresh_pre_read_drift":
        reads = iter([2] * 2 + [3] * 2)
        tree.solver.getNU = lambda *args: tree.solver._guard("getNU", args) or next(reads, 3)

    response, daemon, _ref, _project = _dispatch_public_result_evaluate(
        tmp_path, monkeypatch, tree, body, request_id=f"public-evaluate-refuse-{mutation}"
    )
    try:
        if mutation in {"wrong_dataset_solution", "wrong_requested_solution"}:
            assert response["success"] is False, response
            assert not any("getData" in node.methods() for node in nodes)
            assert not nodes
            return
        if response["success"] is False:
            error = response.get("error")
            assert isinstance(error, Mapping), response
            if mutation == "fresh_pre_read_drift":
                assert error.get("code") == "SOLUTION_COUNT_DRIFT", error
                assert error.get("details", {}).get("mutation_issued") is False
            assert not any("getData" in node.methods() for node in nodes)
            assert len(nodes) == (1 if mutation == "oversized_payload" else 0)
            return
        data = runner._response_body(response)
        assert data["status"]["ok"] is False, data["status"]
        assert data["field_array"] is None
        assert data["result_budget"]["records"]
        record = data["result_budget"]["records"][0]
        assert record["publish_allowed"] is False
        assert record["getdata_called"] is False
        assert not any("getData" in node.methods() for node in nodes)
        assert mutation == "oversized_payload" and len(nodes) == 1
    finally:
        daemon.close()


def test_public_result_evaluate_count_drift_after_getdata_does_not_publish(
    tmp_path, monkeypatch
):
    from tools import run_native_w23_saved_mph_diagnostic as runner

    tree, nodes = _raw_eval_stationary_fixture(monkeypatch, count=2, point_count=3)
    native_read_completed = False

    def get_nu(*args):
        tree.solver._guard("getNU", args)
        return 3 if native_read_completed else 2

    tree.solver.getNU = get_nu
    original_factory = tree.numerical.factory

    def factory_after_native_read(tag, kind):
        node = original_factory(tag, kind)
        original_get_data = node.getData

        def get_data_then_drift():
            nonlocal native_read_completed
            values = original_get_data()
            native_read_completed = True
            return values

        node.getData = get_data_then_drift
        return node

    tree.numerical.factory = factory_after_native_read
    response, daemon, _ref, _project = _dispatch_public_result_evaluate(
        tmp_path,
        monkeypatch,
        tree,
        {"spec": {
            "expressions": ["T"], "units": ["K"],
            "solution": {"dataset": "dset1", "solution": "sol1"},
            "aggregate": "none", "complex_mode": "real", "storage": "inline",
        }},
        request_id="public-evaluate-post-read-drift",
    )
    try:
        assert response["success"] is False, response
        error = response.get("error")
        assert isinstance(error, Mapping) and error.get("code") == "EXECUTION_STATE_UNKNOWN", error
        assert error.get("details", {}).get("cause_code") == "SOLUTION_COUNT_DRIFT"
        assert error.get("details", {}).get("stage") == "after_native_read"
        assert error.get("details", {}).get("native_read_completed") is True
        assert error.get("details", {}).get("publish_allowed") is False
        assert "getData" in nodes[0].methods()
    finally:
        daemon.close()


@pytest.mark.parametrize("case", ["freq_Hz","freq_GHz","field_8_641","field_minus10_641","port1","port2"])
def test_real_control_daemon_public_object_payload_reaches_actual_interp_adapter(tmp_path, monkeypatch, case):
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,args = _requested_unit_point_tree(monkeypatch)
    import copy
    if case.startswith("freq"):
        dataset,solution,expr,units,points = "dset1","sol1",["freq"],[case.split("_")[1]],[[-10.0,0.0]]
    elif case.startswith("field"):
        _,x,n = case.split("_");port="1" if x=="minus10" else "2";dataset,solution,expr,units = "dset1","sol1",list(runner.plane_field_expressions(port)),list(runner.plane_field_units(port))
        points = runner._field_points(-10.0 if x == "minus10" else 8.0,int(n))
    else:
        port = case[-1];dataset,solution = ("dset2","sol2") if port == "1" else ("dset3","sol3")
        expr,units = list(runner.protocol.bma_point_expressions(port, field_scheme="emw_down")),list(runner.mode_units(port).values())
        points = [[-10.0 if port == "1" else 8.0,0.0]]
        tree.datasets.items[dataset] = FNode(tag=dataset,type_id="Solution",props={"solution":solution})
        solver = copy.deepcopy(tree.solver);solver.tag_ = solution
        tree.model.collections["sol"].items[solution] = solver
    def coordinates(self,matrix):
        self.coords = matrix
        self.values = [[[1.0]*len(matrix[0])] for _ in expr]
    monkeypatch.setattr(FInterp,"setInterpolationCoordinates",coordinates,raising=False)
    monkeypatch.setattr(FInterp,"getImagData",lambda self:[[[0.0]*len(self.coords[0])] for _ in expr],raising=False)
    if case.startswith("field"):
        from tests.test_activity022_boundary_selection_ticket import install_boundary_selection_fixture
        install_boundary_selection_fixture(tree,monkeypatch)
    daemon,ref,project = _real_public_points_daemon(tmp_path,monkeypatch,tree)
    spec = {"expressions":expr,"solution":{"dataset":dataset,"solution":solution},"complex_mode":"preserve"}
    if units is not None:spec["units"] = units
    if case.startswith("field"):spec.update(selection=runner.plane_selection(port),entity_dim=1)
    body = {"spec":spec,"points":runner._public_points(points),"coordinate_unit":"um","frame":"spatial"}
    request = {"operation":"operation_call","arguments":{"operation_id":"result.at_points","arguments":body},"execution":{"project_id":project,"session_id":ref["session_id"],"model_ref":ref,"expected_revision":0,"request_id":"public-points","idempotency_key":"public-points","rpc_timeout_s":30,"queue_timeout_s":30,"execution_timeout_s":None}}
    runner._set_dispatch_allowlist(daemon,tmp_path/"closed-public-journal.jsonl")
    response = daemon.dispatch(request)
    job_id = response.get("execution",{}).get("job_id")
    if job_id:
        import time
        response = runner.science._wait_job(daemon,response,deadline_epoch=time.time()+20,cleanup_reserve_s=1,label="public-points",evidence=tmp_path)
    assert response["success"] is True,response
    data = runner._response_body(response)
    assert nodes and data["status"]["ok"] is True
    if units is not None:
        assert data["feature_readback"]["requested_unit_application"]["before"]["units"] == units
    assert data["coordinate_readback"]["coordinates"] == [[point[axis]*1e-6 for point in points] for axis in (0,1)]
    assert data["coordinate_readback"]["unit"] == "m"
    assert data["coordinate_unit"] == "um"


def test_actual_public_validator_reproduces_activity012_array_refusal_before_interp(tmp_path,monkeypatch):
    import time
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,_ = _requested_unit_point_tree(monkeypatch)
    daemon,ref,project = _real_public_points_daemon(tmp_path,monkeypatch,tree)
    body = {"spec":{"expressions":["freq"],"units":["Hz"],"solution":{"dataset":"dset1","solution":"sol1"},"complex_mode":"preserve"},"points":[[-10.0,0.0]],"coordinate_unit":"um","frame":"spatial"}
    request = {"operation":"operation_call","arguments":{"operation_id":"result.at_points","arguments":body},"execution":{"project_id":project,"session_id":ref["session_id"],"model_ref":ref,"expected_revision":0,"request_id":"old-array","idempotency_key":"old-array","rpc_timeout_s":30,"queue_timeout_s":30,"execution_timeout_s":None}}
    response = daemon.dispatch(request)
    response = runner.science._wait_job(daemon,response,deadline_epoch=time.time()+20,cleanup_reserve_s=1,label="old-array",evidence=tmp_path)
    assert response["success"] is False
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert "points[0] must be an object" in response["error"]["message"]
    assert nodes == []

@pytest.mark.parametrize("mutation",["old_array","missing_x","extra_z","unknown_key","missing_unit","wrong_unit","wrong_frame","nan","infinity","bool","wrong_dimension"])
def test_closed_public_activity_payload_refuses_malformed_coordinates_before_real_daemon_dispatch(tmp_path,monkeypatch,mutation):
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,_ = _requested_unit_point_tree(monkeypatch)
    daemon,ref,project = _real_public_points_daemon(tmp_path,monkeypatch,tree)
    calls=[];original=daemon.dispatch
    def observe(request):calls.append(request);return original(request)
    daemon.dispatch=observe
    runner._set_dispatch_allowlist(daemon,tmp_path/"denied.jsonl")
    body={"spec":{"expressions":["freq"],"units":["Hz"],"solution":{"dataset":"dset1","solution":"sol1"},"complex_mode":"preserve"},"points":[{"x":-10.0,"y":0.0}],"coordinate_unit":"um","frame":"spatial"}
    if mutation=="old_array":body["points"]=[[-10,0]]
    elif mutation=="missing_x":body["points"][0].pop("x")
    elif mutation=="extra_z":body["points"][0]["z"]=0
    elif mutation=="unknown_key":body["points"][0]["bogus"]=0
    elif mutation=="missing_unit":body.pop("coordinate_unit")
    elif mutation=="wrong_unit":body["coordinate_unit"]="m"
    elif mutation=="wrong_frame":body["frame"]="material"
    elif mutation=="nan":body["points"][0]["y"]=float("nan")
    elif mutation=="infinity":body["points"][0]["y"]=float("inf")
    elif mutation=="bool":body["points"][0]["y"]=False
    elif mutation=="wrong_dimension":body["points"][0]={"x":-10.0}
    with pytest.raises(RuntimeError,match="blocked"):
        daemon.dispatch({"operation":"operation_call","arguments":{"operation_id":"result.at_points","arguments":body},"execution":{"project_id":project,"session_id":ref["session_id"],"model_ref":ref,"expected_revision":0,"request_id":"deny","idempotency_key":"deny"}})
    assert calls == [] and nodes == []


def _activity014_native_observation():
    import json
    from pathlib import Path
    p=Path(__file__).parent/'fixtures/w23_activity014/physical_frequency_Hz_terminal_response.json'
    return json.loads(p.read_bytes())['data']['solution_axes']['numeric_count_observation']['observation']


def _activity014_replay_tree(monkeypatch):
    observation=_activity014_native_observation()
    tree,nodes,args=_requested_unit_point_tree(monkeypatch)
    tree.solver.props['getSize']=observation['get_size']
    tree.solver.props['getSizeMulti']=observation['get_size_multi']
    tree.solver.props['getPNames']=observation['pnames']
    tree.solver.props['getSequenceType']=observation['sequence_type']
    tree.solver.props['isAttached']=observation['attached']
    raw=observation['solution_values'][0]
    tree.solver.parameter_rows={1:(tuple(raw['real_getter']['raw']),tuple(raw['imag_getter']['raw']))}
    info=tree.solver.solution_info
    info.units={'freq':observation['parameter_rows'][0]['unit']}
    scope=observation['solution_info_count_scope']
    for key in ('getLevelNames','getLevels','getOuterSolnum'):info.props[key]=scope[key]
    return tree,nodes,args,observation


def test_actual014_raw_reproduces_original_r5_exact_label_rejection(monkeypatch):
    import importlib.util
    from pathlib import Path
    old=Path(__file__).resolve().parents[1] / 'continuation/external-source/cb9949f2055e969d/_g3_results.py'
    spec=importlib.util.spec_from_file_location('comsol_mcp._activity014_frozen_r5_results',old)
    import hashlib
    assert hashlib.sha256(old.read_bytes()).hexdigest()=='cb9949f2055e969d3bedb19cac1df31f6e3bdfa710c78d749e2363f5ff3c1de3'
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    tree,nodes,args,observation=_activity014_replay_tree(monkeypatch)
    binding=results._resolve_dataset_binding(tree.model,'dset1')
    before=module._single_stored_solution_count_observation(tree.model,binding,'sol1')
    assert before['status']=='UNVERIFIED'
    assert before['observation']['parameter_rows']==observation['parameter_rows']
    after=results._single_stored_solution_count_observation(tree.model,binding,'sol1')
    assert after['status']=='VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT'
    assert after['observation']['parameter_rows']==observation['parameter_rows']
    assert not after['solution_axes_pair_mapping_complete'] and not after['observation']['parameters_complete']
    assert not nodes


@pytest.mark.parametrize('native_label',['Hz','GHz'])
def test_real_public_route_native_singleton_label_controls_budget_only(tmp_path,monkeypatch,native_label):
    import time
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,args,observation=_activity014_replay_tree(monkeypatch)
    tree.solver.solution_info.units['freq']=native_label
    daemon,ref,project=_real_public_points_daemon(tmp_path,monkeypatch,tree)
    body={'spec':{'expressions':['freq'],'units':['Hz'],'solution':{'dataset':'dset1','solution':'sol1'},'complex_mode':'preserve'},'points':[{'x':-10.0,'y':0.0}],'coordinate_unit':'um','frame':'spatial'}
    request={'operation':'operation_call','arguments':{'operation_id':'result.at_points','arguments':body},'execution':{'project_id':project,'session_id':ref['session_id'],'model_ref':ref,'expected_revision':0,'request_id':'native-label','idempotency_key':'native-label','rpc_timeout_s':30,'queue_timeout_s':30,'execution_timeout_s':None}}
    runner._set_dispatch_allowlist(daemon,tmp_path/'closed-native-label-journal.jsonl')
    response=daemon.dispatch(request)
    if response.get('execution',{}).get('job_id'):response=runner.science._wait_job(daemon,response,deadline_epoch=time.time()+20,cleanup_reserve_s=1,label='native-label',evidence=tmp_path)
    assert response['success'] is True,response
    data=runner._response_body(response);count=data['solution_axes']['numeric_count_observation']
    assert count['attached_study_membership']['status']=='VERIFIED'
    assert count['attached_study_membership']['study_tags_before']==count['attached_study_membership']['study_tags_after']==['std1']
    assert count['numeric_solution_count']==1 and count['observation']['parameter_rows'][0]['unit']==native_label
    assert count['observation']['parameter_rows'][0]['real']==observation['parameter_rows'][0]['real']
    assert count['observation']['parameters_complete'] is False
    assert count['solution_axes_pair_mapping_complete'] is False
    assert data['solution_axes']['inner']==data['solution_axes']['outer']==[]
    assert data['field_array'] is None and not data['solution_axes']['pair_mapping_complete']
    budget=data['result_budget']['records'][0]
    assert budget['status']=='PASS' and budget['solution_axes_verification_scope']=='numeric_singleton_count_only'
    assert data['feature_readback']['requested_unit_application']['before']['units']==['Hz']
    assert 'getData' in nodes[0].methods()


@pytest.mark.parametrize('mutation',['MHz','1/m','empty_unit','count2','size_multi2','outer1','levels2','wrong_study','unstable_study','wrong_identity','not_attached','wrong_type','nonfinite','tag_getter_error','tags_drift','tags_duplicate','tags_wrong_shape','last_study_drift','nonstring_unit'])
def test_actual014_count_only_negative_controls_zero_getdata(monkeypatch,mutation):
    tree,nodes,args,observation=_activity014_replay_tree(monkeypatch)
    if mutation in ('MHz','1/m','empty_unit'):tree.solver.solution_info.units['freq']='' if mutation=='empty_unit' else mutation
    elif mutation=='count2':tree.solver.props['getSize']=[64057,2]
    elif mutation=='size_multi2':tree.solver.props['getSizeMulti']=[2,1]
    elif mutation=='outer1':tree.solver.solution_info.props['getOuterSolnum']=[1]
    elif mutation=='levels2':tree.solver.solution_info.props['getLevels']=2
    elif mutation=='wrong_study':tree.solver.study=lambda *args:'missing_study'
    elif mutation=='unstable_study':
        values=iter(['std1','missing_study']);tree.solver.study=lambda *args:next(values,'missing_study')
    elif mutation=='wrong_identity':tree.datasets.items['dset1'].props['solution']='missing_solution'
    elif mutation=='not_attached':tree.solver.props['isAttached']=False
    elif mutation=='wrong_type':tree.solver.type_id='Stationary'
    elif mutation=='nonfinite':tree.solver.parameter_rows={1:((float('nan'),),(0.0,))}
    elif mutation=='nonstring_unit':tree.solver.solution_info.units['freq']=['GHz']
    elif mutation=='tag_getter_error':
        def fail(): raise FakeEngineError('native study tags getter unavailable')
        tree.model.collections['study'].tags=fail
    elif mutation=='tags_drift':
        tags=iter([['std1'],['missing_study']]);tree.model.collections['study'].tags=lambda:next(tags,['missing_study'])
    elif mutation=='tags_duplicate':tree.model.collections['study'].tags=lambda:['std1','std1']
    elif mutation=='tags_wrong_shape':tree.model.collections['study'].tags=lambda:'std1'
    elif mutation=='last_study_drift':
        values=iter(['std1','std1','missing_study']);tree.solver.study=lambda *args:next(values,'missing_study')
    with pytest.raises(PreWriteRefusal) as refusal:
        results.result_at_points(tree.worker,'Model',args)
    assert not nodes
    if mutation!='wrong_identity':
        assert refusal.value.code=='SOLUTION_AXES_UNVERIFIED'
        assert refusal.value.details.get('mutation_issued') is False
    assert 'create' not in tree.numerical.methods()
    assert not any(node.methods() & {'run','getData'} for node in nodes)


def test_detached_stored_count_path_does_not_require_new_attached_study_membership():
    tree=build_tree(sdim=2,length_unit='m',solver_parameter_names=['lambda'],
        solver_parameter_rows={1:((193.4e12,),(-2.5e9,))},solver_parameter_units={'lambda':'1/m'},
        solver_size=(100,1),solver_type='Eigenfrequency',solver_sequence_type='Stored',solver_attached=False)
    def forbidden():raise AssertionError('new attached Study tags guard must not run for detached Stored count')
    tree.model.collections['study'].tags=forbidden
    binding=results._resolve_dataset_binding(tree.model,'dset1')
    count=results._single_stored_solution_count_observation(tree.model,binding,'sol1')
    assert count['status']=='VERIFIED_SINGLE_STORED_NUMERIC_COUNT'
    assert count['solution_axes_pair_mapping_complete'] is False
    assert 'attached_study_membership' not in count


def _activity015_partial_tree(monkeypatch):
    import json
    from pathlib import Path
    base=Path(__file__).parent/'fixtures/w23_activity015'
    job=json.loads((base/'ACTUAL_HZ_JOB_ALL_WORKER_EVENTS.json').read_bytes())
    def replies(method):
        return [e['metadata']['reply'] for e in job['events'] if e.get('metadata',{}).get('metadata',{}).get('method')==method and e['metadata'].get('phase')=='observed']
    tree,nodes,args,observation=_activity014_replay_tree(monkeypatch)
    geometry=tree.components.items['comp1'].collections['geom'].items['geom1']
    geometry.lengthUnit=lambda *args:geometry._guard('lengthUnit',args) or replies('lengthUnit')[0]['result']
    # SDK method availability is itself significant: actual remote SolutionInfo
    # exposes getSolnum even when no outer/inner tuples are established.
    info=tree.solver.solution_info
    def getsolnum(outer,strict):
        info._guard('getSolnum',(outer,strict))
        raise FakeEngineError('no actual015 outer tuple; cannot manufacture mapping')
    def getsolnums(names):
        info._guard('getSolnums',(names,))
        raise FakeEngineError(replies('getSolnums')[0]['failure']['message'])
    info.getSolnum=getsolnum
    info.getSolnums=getsolnums
    getdata=replies('getData')[0]['result']
    def factory(tag,kind):
        node=FInterp(tag,kind,complex_=False,props={'data':None,'expr':[],'unit':['GHz'],'coord':None})
        nodes.append(node);return node
    tree.numerical.factory=factory
    def coordinates(self,matrix):
        self._guard('setInterpolationCoordinates',(matrix,));self.coords=matrix;self.values=getdata
    monkeypatch.setattr(FInterp,'setInterpolationCoordinates',coordinates,raising=False)
    args['points']=[[-10.0,0.0]];args['coordinate_unit']='um';args['spec']['solution']['solution']='sol1'
    partial=results._result_solution_binding(tree.model,'sol1')
    assert isinstance(partial,dict) and partial and partial['pair_mapping_complete'] is False
    return tree,nodes,args,partial


def test_actual015_partial_resolver_reproduces_original_r6_publication_failure(monkeypatch):
    import importlib.util,hashlib
    from pathlib import Path
    from tests._published_history import published_source
    source=published_source('w23-saved-mph-science-readback-20261012-candidate20-r6/comsol_mcp/_g3_results.py')
    import json
    spec=importlib.util.spec_from_file_location('comsol_mcp._actual015_frozen_r6',source)
    old=importlib.util.module_from_spec(spec);spec.loader.exec_module(old)
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    with pytest.raises(ExecutionContractError,match='outer/inner metadata is incomplete'):
        old.result_at_points(tree.worker,'Model',args)
    assert 'getData' in nodes[0].methods()
    assert partial['pair_mapping_complete'] is False


def test_real_public_route_non_none_partial_binding_publishes_only_unmapped_native_samples(tmp_path,monkeypatch):
    import time
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    daemon,ref,project=_real_public_points_daemon(tmp_path,monkeypatch,tree)
    body={'spec':args['spec'],'points':[{'x':-10.0,'y':0.0}],'coordinate_unit':'um','frame':'spatial'}
    request={'operation':'operation_call','arguments':{'operation_id':'result.at_points','arguments':body},'execution':{'project_id':project,'session_id':ref['session_id'],'model_ref':ref,'expected_revision':0,'request_id':'partial-publication','idempotency_key':'partial-publication','rpc_timeout_s':30,'queue_timeout_s':30,'execution_timeout_s':None}}
    runner._set_dispatch_allowlist(daemon,tmp_path/'closed-partial-publication.jsonl')
    response=daemon.dispatch(request)
    if response.get('execution',{}).get('job_id'):response=runner.science._wait_job(daemon,response,deadline_epoch=time.time()+20,cleanup_reserve_s=1,label='partial-publication',evidence=tmp_path)
    assert response['success'] is True,response
    data=runner._response_body(response)
    assert data['values']==[[[{'real':193414489032258.03,'imag':0.0}]]]
    assert data['field_array'] is None
    for key in ('pair_mapping_complete','parameters_complete','axis_metadata_complete'):assert data['solution_axes'][key] is False
    assert data['solution_axes']['outer']==data['solution_axes']['inner']==[]
    assert data['is_complex'] is False
    assert data['coordinate_readback']=={'status':'VERIFIED','coordinates':[[-10.0],[0.0]],'unit':'µm'}
    assert data['feature_readback']['requested_unit_application']['before']['units']==['Hz']
    assert data['feature_readback']['requested_unit_application']['after']['units']==['Hz']
    assert data['result_budget']['records'][0]['solution_axes_verification_scope']=='numeric_singleton_count_only'


@pytest.mark.parametrize('selector',['outer','inner'])
def test_partial_binding_explicit_selector_refused_before_create_run_getdata(monkeypatch,selector):
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch);args['spec']['solution'][selector]=1
    with pytest.raises(ExecutionContractError,match='complete SolutionInfo mapping'):
        results.result_at_points(tree.worker,'Model',args)
    assert not nodes


@pytest.mark.parametrize('mutation',['extra_point','extra_sample','extra_expression','nonfinite','cross_solution','oversize_budget'])
def test_partial_binding_count_samples_strict_shape_binding_and_budget(monkeypatch,mutation):
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    if mutation=='cross_solution':args['spec']['solution']['solution']='sol2'
    elif mutation=='oversize_budget':args['points']=[[-10.0,0.0]]*(results.RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS+1)
    else:
        values={'extra_point':[[[1.0,2.0]]],'extra_sample':[[[1.0],[2.0]]],'extra_expression':[[[1.0]],[[2.0]]],'nonfinite':[[[float('nan')]]]}[mutation]
        def coords(self,matrix):self.coords=matrix;self.values=values
        monkeypatch.setattr(FInterp,'setInterpolationCoordinates',coords,raising=False)
    try:result=results.result_at_points(tree.worker,'Model',args)
    except ExecutionContractError:
        if mutation in ('cross_solution','oversize_budget'):assert not nodes or not any('getData' in n.methods() for n in nodes)
        return
    assert result['status']['ok'] is False
    if mutation=='oversize_budget':assert result['result_budget']['records'][0]['getdata_called'] is False


def test_canonical_complete_binding_still_uses_actual_fieldarray(monkeypatch):
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    info=tree.solver.solution_info
    info.props['getOuterSolnum']=[1]
    info.getSolnum=lambda outer,strict:[1]
    complete=results._result_solution_binding(tree.model,'sol1')
    assert complete['pair_mapping_complete'] is True
    data=results.result_at_points(tree.worker,'Model',args)
    assert data['status']['ok'] is True,data
    assert data['field_array'] is not None and data['solution_axes']['pair_mapping_complete'] is True


@pytest.mark.parametrize('property_name',['expr','unit'])
def test_partial_publication_still_rejects_native_pre_post_requested_property_drift(monkeypatch,property_name):
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    original=FInterp.getStringArray;counts={'expr':0,'unit':0}
    def getter(self,key):
        counts[key]=counts.get(key,0)+1
        if key==property_name and counts[key]==2:return ['wrong-expression' if key=='expr' else 'MHz']
        return original(self,key)
    monkeypatch.setattr(FInterp,'getStringArray',getter)
    with pytest.raises(ExecutionContractError):results.result_at_points(tree.worker,'Model',args)
    assert 'getData' in nodes[0].methods()


@pytest.mark.parametrize('selector',['outer','inner'])
def test_real_public_selector_on_partial_binding_has_zero_create_run_getdata(tmp_path,monkeypatch,selector):
    import time
    from tools import run_native_w23_saved_mph_diagnostic as runner
    tree,nodes,args,partial=_activity015_partial_tree(monkeypatch)
    daemon,ref,project=_real_public_points_daemon(tmp_path,monkeypatch,tree)
    spec=dict(args['spec']);spec['solution']=dict(spec['solution'],**{selector:[1]})
    body={'spec':spec,'points':[{'x':-10.0,'y':0.0}],'coordinate_unit':'um','frame':'spatial'}
    response=daemon.dispatch({'operation':'operation_call','arguments':{'operation_id':'result.at_points','arguments':body},'execution':{'project_id':project,'session_id':ref['session_id'],'model_ref':ref,'expected_revision':0,'request_id':'partial-selector','idempotency_key':'partial-selector','rpc_timeout_s':30,'queue_timeout_s':30,'execution_timeout_s':None}})
    if response.get('execution',{}).get('job_id'):response=runner.science._wait_job(daemon,response,deadline_epoch=time.time()+20,cleanup_reserve_s=1,label='partial-selector',evidence=tmp_path)
    assert response['success'] is False and not nodes
    assert 'complete SolutionInfo mapping' in str(response)


# ---------------------------------------------------------------------------
# result.evaluate bounded singleton aggregate witnesses
# ---------------------------------------------------------------------------

def _stored_eigenfrequency_singleton_tree(*, lambda_unit="1/m"):
    return build_tree(
        sdim=2, length_unit="m",
        dataset_props={"solution": "sol1", "comp": "comp1", "geom": "geom1"},
        solver_parameter_names=("lambda",),
        solver_parameter_rows={1: ((193.4e12,), (-2.5e9,))},
        solver_parameter_units={"lambda": lambda_unit},
        solver_size=(100, 1), solver_size_multi=(1, 1),
        solver_level_names=("lambda",), solver_levels=1, solver_outer_solnums=(),
        solver_type="Eigenfrequency", solver_sequence_type="Stored",
        solver_attached=False, complex_=True, geom_entity_counts=(3, 3, 1),
    )


def _singleton_aggregate_body():
    body = _t07_stationary_aggregate_body()
    body["spec"]["units"] = ["K"]
    return body


@pytest.mark.parametrize(("kind", "expected_status", "solution_unit"), [
    ("stored", "VERIFIED_SINGLE_STORED_NUMERIC_COUNT", "1/m"),
    ("parametric", "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT", "Hz"),
])
def test_result_evaluate_accepts_supported_singleton_count_aggregate_without_axes(
    kind, expected_status, solution_unit,
):
    tree = (_stored_eigenfrequency_singleton_tree() if kind == "stored"
            else _attached_frequency_tree(geom_entity_counts=(3, 3, 1)))
    nodes = []

    def factory(tag, *args):
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        node.props["unit"] = ["K"]
        node.values = [[[12.5]]]
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    result = results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    observation = result["solution_axes"]["numeric_count_observation"]
    assert result["status"]["ok"] is True, result["status"]
    assert observation["status"] == expected_status
    assert observation["numeric_solution_count"] == 1
    assert observation["solution_axes_pair_mapping_complete"] is False
    assert observation["observation"]["parameter_rows"][0]["unit"] == solution_unit
    assert observation["observation"]["count_recheck"]["get_size"] == [100, 1]
    if kind == "parametric":
        assert observation["attached_study_membership"]["status"] == "VERIFIED"
        assert observation["attached_study_membership"]["tags_stable"] is True
    assert result["solution_axes"]["pair_mapping_complete"] is False
    assert result["solution_axes"]["outer"] == result["solution_axes"]["inner"] == []
    assert result["solution_axes"]["count_scope"] == "numeric_count_only_outer_inner_unverified"
    assert result["field_array"] is None
    assert result["expression_units"] == {"u": "K"}
    assert result["values"] == [[[12.5]]]
    assert nodes and "getReal" in nodes[0].methods()
    assert result["cleanup"]["removed"] is True
    assert tree.numerical.items == {}


@pytest.mark.parametrize("kind", ["stored", "parametric"])
def test_result_evaluate_incomplete_singleton_unit_witness_creates_no_feature(kind):
    tree = (_stored_eigenfrequency_singleton_tree(lambda_unit="") if kind == "stored"
            else _attached_frequency_tree())
    if kind == "parametric":
        tree.solver.solution_info.units["freq"] = "MHz"
    info = tree.solver.solution_info
    info.getSolnums = lambda names: info._guard("getSolnums", (names,)) or []

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    assert raised.value.code == "SOLUTION_AXES_UNVERIFIED"
    assert raised.value.details.get("mutation_issued") is False
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


@pytest.mark.parametrize("drift", ["count", "dataset_solution"])
def test_result_evaluate_singleton_count_or_dataset_drift_refuses_before_create(
    monkeypatch, drift,
):
    tree = _stored_eigenfrequency_singleton_tree()
    tree.solver.solution_info.getSolnums = lambda names: []

    if drift == "count":
        original = results._single_stored_solution_count_observation
        calls = 0

        def drift_count(model, binding, solution_tag):
            nonlocal calls
            calls += 1
            if calls == 2:
                tree.solver.props["getSize"] = [100, 2]
            return original(model, binding, solution_tag)

        monkeypatch.setattr(results, "_single_stored_solution_count_observation", drift_count)
    else:
        original = results._resolve_dataset_binding
        calls = 0

        def drift_dataset(model, dataset_tag, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                tree.datasets.items["dset1"].props["solution"] = "missing_solution"
            return original(model, dataset_tag, **kwargs)

        monkeypatch.setattr(results, "_resolve_dataset_binding", drift_dataset)

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details.get("mutation_issued") is False
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


def test_result_evaluate_parametric_study_membership_drift_refuses_before_create(
    monkeypatch,
):
    tree = _attached_frequency_tree()
    original = results._single_stored_solution_count_observation
    calls = 0

    def drift_study(model, binding, solution_tag):
        nonlocal calls
        calls += 1
        if calls == 2:
            tree.studies.tags = lambda: ["other_study"]
        return original(model, binding, solution_tag)

    monkeypatch.setattr(results, "_single_stored_solution_count_observation", drift_study)

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details.get("mutation_issued") is False
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


def test_result_evaluate_singleton_identity_drift_before_native_read_skips_getdata(
    monkeypatch,
):
    tree = _stored_eigenfrequency_singleton_tree()
    nodes = []
    original = results._single_stored_solution_count_observation
    calls = 0

    def drift_identity(model, binding, solution_tag):
        nonlocal calls
        calls += 1
        if calls == 3:
            tree.solver.props["getSequenceType"] = "UnknownSequence"
        return original(model, binding, solution_tag)

    monkeypatch.setattr(results, "_single_stored_solution_count_observation", drift_identity)

    def factory(tag, *args):
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert nodes and not ({"getData", "getImagData", "getReal", "getImag"} & nodes[0].methods())
    assert tree.numerical.items == {}


def test_result_evaluate_singleton_count_drift_after_native_read_refuses_publish():
    tree = _stored_eigenfrequency_singleton_tree()
    nodes = []

    def factory(tag, *args):
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")
        original_get_real = node.getReal

        def drift_after_read(*args: Any):
            values = original_get_real(*args)
            tree.solver.props["getSize"] = [100, 2]
            return values

        node.getReal = drift_after_read
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    with pytest.raises(ExecutionContractError) as raised:
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert raised.value.details.get("native_read_completed") is True
    assert nodes and "getReal" in nodes[0].methods()
    assert tree.numerical.items == {}


def test_result_evaluate_singleton_witness_does_not_enable_outer_selector():
    tree = _stored_eigenfrequency_singleton_tree()
    body = _singleton_aggregate_body()
    body["spec"]["solution"]["outer"] = 1

    with pytest.raises(PreWriteRefusal) as raised:
        results.result_evaluate(tree.worker, "Model", body)

    assert raised.value.code == "SOLUTION_AXIS_METADATA_UNAVAILABLE"
    assert "create" not in tree.numerical.methods()
    assert tree.numerical.items == {}


def test_result_evaluate_singleton_native_unknown_remains_unknown():
    tree = _stored_eigenfrequency_singleton_tree()

    def factory(tag, *args):
        node = _StationaryAggregateFeature(tag, str(args[0]) if args else "AvSurface")

        def unknown_get_real(*args: Any):
            node._guard("getReal", args)
            raise _UnknownSolutionFlError()

        node.getReal = unknown_get_real
        return node

    tree.numerical.factory = factory
    with pytest.raises(_UnknownSolutionFlError):
        results.result_evaluate(tree.worker, "Model", _singleton_aggregate_body())


# ---------------------------------------------------------------------------
# Fix 14.10C R42-5: successful parameter-fallback diagnostics must not
# quarantine the result handle lease
# ---------------------------------------------------------------------------


class _FallbackParamEntity(Entity):
    """model.param() fake for the correlated-Worker transport tests.

    An unresolvable candidate answers with a non-numeric value instead of
    raising: a genuine engine refusal becomes a terminal FAILED Worker reply,
    and _java_worker._decode_reply fail-closes the active lease
    (terminal_worker_failure) before the output predicate ever runs. The
    message-bearing failure shape is asserted separately on the m1 scripted
    model payloads.
    """

    def __init__(self, *, resolvable: Sequence[str] = ("comp1.q1",),
                 value: float = 3.0) -> None:
        super().__init__()
        self.resolvable = set(resolvable)
        self.value = value

    def varnames(self) -> list[str]:
        self._guard("varnames", ())
        return ["T0"]

    def evaluate(self, expression: str) -> Any:
        self._guard("evaluate", (expression,))
        return self.value if expression in self.resolvable else None

    def evaluateComplex(self, expression: str) -> Any:
        self._guard("evaluateComplex", (expression,))
        return None


def _fix1410c_fallback_worker_case(tmp_path, monkeypatch, *,
                                   resolvable: Sequence[str] = ("comp1.q1",)):
    """Real PersistentJavaWorker over the correlated in-process object table.

    The temporary EvalGlobal node reads an empty matrix, so production falls
    through to the parameter evaluator: q1 is refused and comp1.q1 answers
    3.0 - the same shape the r42x fallback probe used to quarantine the lease
    and retain handles (1,2,3,4,5) with zero release frames.
    """
    from comsol_mcp import _model, _server, _state
    from tests import test_fix14_6f_handle_lease as lease6f
    from tests import test_fix14_evalpoint as evalpoint

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    tree.numerical.factory = lambda tag, *args: evalpoint._Fix145CRemoteStandardFeature(
        tag, complex_mode=False, real=[[]], imag=None,
    )
    tree.model.collections["param"] = _FallbackParamEntity(resolvable=resolvable)
    tree.solver.isInitialized = lambda *args: True
    worker, transport = lease6f._worker(tmp_path, monkeypatch, tree)
    borrowed_root = worker.client().model("Model")
    # Unscoped session_server writes go to module globals. Patch their owner
    # so pytest can restore the original values from its __dict__ on teardown.
    assert _server.active_runtime_context() is None
    monkeypatch.setattr(_server, "_client", worker.client())
    monkeypatch.setattr(_server, "_client_connected", True)
    monkeypatch.setattr(_server, "_current_model", borrowed_root)
    monkeypatch.setattr(_server, "_current_model_origin", "bound-request")
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model, "_read_workflow_state", lambda: {})
    return tree, worker, transport, borrowed_root


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_fix1410c_parameter_fallback_five_calls_retain_only_the_model_root(
    tmp_path, monkeypatch, record_property, operation,
):
    """R42-5: five successful fallback calls each release their handles.

    The retained totals come from the Worker-side object table
    (transport.counts()), not from Python owner-bookkeeping inference: they
    must stay retained_total=1 (the protected Model root only) after every
    call, and each call must complete exactly one successful release frame.
    """
    from comsol_mcp import _tools_params
    from tests import test_fix14_6f_handle_lease as lease6f

    _tree, _worker, transport, borrowed_root = _fix1410c_fallback_worker_case(
        tmp_path, monkeypatch)
    if operation == "evaluate_expressions":
        def call() -> str:
            return _tools_params.evaluate_expressions(json.dumps(
                [{"name": "q1_probe", "expression": "q1"}]))
    else:
        def call() -> str:
            return _tools_params.get_core_metrics(json.dumps(
                [{"name": "q1_probe", "expression": "q1", "aggregate": "none"}]))

    observations = []
    for index in range(1, 6):
        release_start = len(transport.release_frames)
        decoded = json.loads(call())
        assert decoded["success"] is True, json.dumps(decoded, sort_keys=True)[:2000]
        payload = decoded["data"]
        row = payload["results"][0]
        assert row["ok"] is True and row["last_value"] == pytest.approx(3.0), row
        assert row["route"] == "engine:model.param().evaluate"
        attempts = row["diagnosis"]["expression_evaluator_attempts"]
        assert attempts[0]["expression"] == "q1" and attempts[0]["ok"] is False
        assert attempts[1]["expression"] == "comp1.q1" and attempts[1]["ok"] is True
        if operation == "get_core_metrics":
            assert isinstance(row["diagnosis"]["attempted_evalglobal"], Mapping)
        assert results._result_lease_output_requires_quarantine(payload) is False, (
            "a successful fallback reply may not quarantine the result lease")
        assert not lease6f._contains_remote_java(payload)
        assert payload["cleanup"]["cleanup_failed"] is False
        assert len(transport.release_frames) == release_start + 1, (
            "each fallback call must complete exactly one handle release")
        frame = transport.release_frames[-1]
        assert frame["body"]["handles"], "the lease must release the call's handles"
        assert all(handle not in transport.live for handle in frame["body"]["handles"])
        assert frame["root_ids_at_release"] == {borrowed_root._handle}
        lease6f._assert_successful_release(transport, frame)
        assert borrowed_root.tag() == "Model", "the borrowed Model root was released"
        observations.append({"operation": index, **transport.counts()})

    expected = [
        {"operation": index, "retained_total": 1,
         "retained_roots": 1, "retained_nonroot": 0}
        for index in range(1, 6)
    ]
    report = json.dumps(observations, sort_keys=True)
    record_property(f"fix1410c_{operation}_retained_handles_after_each_operation", report)
    assert observations == expected, f"Fix14.10C fallback handle retention drifted: {report}"
    assert transport.model_requests == ["Model"]
    assert transport.model_return_handles == [borrowed_root._handle]
    lease6f._assert_correlated(transport)


def test_fix1410c_failed_fallback_row_quarantines_the_lease_and_releases_nothing(
    tmp_path, monkeypatch,
):
    """The masking must not extend to a row that never resolved: fail closed."""
    from comsol_mcp import _tools_params

    _tree, _worker, transport, _root = _fix1410c_fallback_worker_case(
        tmp_path, monkeypatch, resolvable=())
    decoded = json.loads(_tools_params.get_core_metrics(json.dumps(
        [{"name": "q1_probe", "expression": "q1", "aggregate": "none"}])))
    assert decoded["success"] is False
    payload = decoded["data"]
    assert payload["solve_status"] == "partial"
    assert payload["results"][0]["ok"] is False
    assert results._result_lease_output_requires_quarantine(decoded) is True
    assert results._result_lease_output_requires_quarantine(payload) is True
    assert transport.release_frames == [], (
        "a failed call leaves the lease quarantined and must not release handles")
    counts = transport.counts()
    assert counts["retained_roots"] == 1
    assert counts["retained_nonroot"] > 0, "quarantined handles must stay retained"


def test_fix1410c_scripted_fallback_payloads_do_not_require_quarantine(monkeypatch):
    """The real message-bearing fallback payloads pass the predicate.

    Driven through the m1 scripted model: evaluate_expressions records the
    component-qualified retry as expression_evaluator_attempts
    [failure, success] with the engine's own refusal message, and
    get_core_metrics keeps the refused EvalGlobal binding as an
    attempted_evalglobal attempt record on a successful row.
    """
    from comsol_mcp import _tools_params
    from tests import test_m1_product_repairs as m1

    model_holder: dict[str, Any] = {}
    monkeypatch.setattr(_tools_params, "_run_tool", m1._run_tool_directly)
    monkeypatch.setattr(_tools_params, "_require_visible_main",
                        lambda _name: model_holder["model"])
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "tiny")

    script = m1._script(read=[], components=("comp1",), param_names=("T0",),
                        param_errors={"q1": RuntimeError("Unknown variable q1.")},
                        param_values={"comp1.q1": 3.0})
    model_holder["model"] = m1._ScriptedModel(script)
    payload = _tools_params.evaluate_expressions(
        '[{"name": "q1_probe", "expression": "q1"}]')
    row = payload["results"][0]
    assert row["ok"] is True and row["last_value"] == 3.0
    assert row["route"] == "engine:model.param().evaluate"
    attempts = row["diagnosis"]["expression_evaluator_attempts"]
    assert attempts[0]["ok"] is False
    assert "Unknown variable q1." in attempts[0]["evaluate_error"]
    assert attempts[1]["ok"] is True and attempts[1]["call"] == "evaluate"
    assert results._result_lease_output_requires_quarantine(payload) is False

    monkeypatch.setattr(_tools_params, "_find_initialized_solution_tag",
                        lambda _model: "sol1")
    metrics_script = m1._script(
        datasets={"dset1": {"type": "Solution", "solution": "sol1"}},
        solutions=("sol1",),
        read_by_data={"dset1": {"q1": []}},
        param_values={"q1": 4.0},
        param_names=("q1",),
    )
    model_holder["model"] = m1._ScriptedModel(metrics_script)
    metrics_payload = _tools_params.get_core_metrics(
        '[{"name": "q1_metric", "expression": "q1", "aggregate": "none"}]')
    metrics_row = metrics_payload["results"][0]
    assert metrics_row["ok"] is True and metrics_row["last_value"] == 4.0
    assert metrics_row["route"] == "engine:model.param().evaluate"
    attempted = metrics_row["diagnosis"]["attempted_evalglobal"]
    assert attempted["binding"]["bound"] == "dset1"
    assert metrics_payload["solve_status"] == "success"
    assert results._result_lease_output_requires_quarantine(metrics_payload) is False


def test_fix1410c_scripted_empty_read_failure_payload_stays_quarantined(monkeypatch):
    """A failure row carrying the same diagnostic keys is never masked."""
    from comsol_mcp import _tools_params
    from comsol_mcp._state import ToolExecutionError
    from tests import test_m1_product_repairs as m1

    model_holder: dict[str, Any] = {}
    monkeypatch.setattr(_tools_params, "_run_tool", m1._run_tool_directly)
    monkeypatch.setattr(_tools_params, "_require_visible_main",
                        lambda _name: model_holder["model"])
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "tiny")
    model_holder["model"] = m1._ScriptedModel(
        m1._script(read=[], read_by_data={"none": []}, allowed_values=("none",),
                   param_names=("T0",)))

    with pytest.raises(ToolExecutionError) as info:
        _tools_params.evaluate_expressions(
            '[{"name": "q1_probe", "expression": "q1"}]')
    data = info.value.data
    assert data["status"] == "partial"
    assert data["results"][0]["ok"] is False
    assert results._result_lease_output_requires_quarantine(data) is True
    envelope = {"success": False, "tool": "evaluate_expressions",
                "error": str(info.value), "data": data}
    assert results._result_lease_output_requires_quarantine(envelope) is True


#: Resolved successful rows keep their parameter/EvalGlobal attempt records as
#: historical evidence; ok:false/error entries inside those keys must not
#: quarantine (shapes taken from the current actual tool output).
_FIX1410C_MASKED_DIAGNOSTIC_CASES: dict[str, dict[str, Any]] = {
    "attempts_failure_then_success_under_resolved_row": {
        "label": "synthetic",
        "results": [{
            "name": "q1_probe", "expression": "q1", "ok": True,
            "value": 3.0, "last_value": 3.0, "shape": [],
            "route": "engine:model.param().evaluate",
            "dataset": None, "solution": None,
            "diagnosis": {
                "route": "engine:model.param().evaluate",
                "evaluated_expression": "comp1.q1",
                "attempts": [
                    {"route": "results:EvalGlobal", "data": "none", "ok": True,
                     "value_shape": [0]},
                    {"route": "engine:model.param().evaluate", "ok": True,
                     "error": "Unknown variable q1."},
                ],
                "expression_evaluator_attempts": [
                    {"expression": "q1", "ok": False,
                     "evaluate_error": "RuntimeError: Unknown variable q1.",
                     "evaluateComplex_error": "evaluateComplex() is not exposed by this engine handle"},
                    {"call": "evaluate", "expression": "comp1.q1", "ok": True,
                     "value": 3.0},
                ],
            },
        }],
        "count": 1, "evaluation_policy": "ephemeral_mutation",
        "ephemeral_mutation": True,
        "cleanup": {"cleanup_failed": False}, "cleanup_failed": False,
    },
    "attempted_evalglobal_refusal_under_resolved_row": {
        "label": "synthetic", "solve_status": "success",
        "results": [{
            "name": "q1_metric", "expression": "q1", "ok": True,
            "last_value": 4.0, "route": "engine:model.param().evaluate",
            "diagnosis": {
                "attempted_evalglobal": {"ok": False,
                                         "error": "Unknown variable q1."},
                "expression_evaluator_attempts": [
                    {"expression": "q1", "ok": False,
                     "evaluate_error": "RuntimeError: Unknown variable q1."},
                    {"call": "evaluate", "expression": "q1", "ok": True,
                     "value": 4.0},
                ],
            },
        }],
        "cleanup": {"cleanup_failed": False}, "cleanup_failed": False,
    },
}

#: Every case below must keep quarantining: ordinary failure envelopes,
#: non-diagnostic errors, cleanup/UNKNOWN signals (also inside diagnostic
#: history), solve_status partial/failed (also inside diagnostic history),
#: whitespace-normalized UNKNOWN on a successful row, and diagnostic keys
#: that do not sit under a positively successful row.
_FIX1410C_QUARANTINE_CASES: dict[str, dict[str, Any]] = {
    "envelope_failure": {
        "success": False, "tool": "evaluate_expressions",
        "error": "One or more expressions could not be evaluated.",
        "data": {"results": [{"name": "q", "ok": False,
                              "error": "NO_VALUES_RETURNED"}]},
    },
    "row_failure_with_diagnostic_history": {
        "results": [{"name": "q1_probe", "expression": "q1", "ok": False,
                     "error_code": "NO_VALUES_RETURNED", "last_value": None,
                     "diagnosis": {"attempts": [
                         {"route": "results:EvalGlobal", "ok": True,
                          "value_shape": [0]}]}}],
        "status": "partial", "cleanup_failed": False,
    },
    "payload_cleanup_failed": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0}],
        "cleanup": {"cleanup_failed": True}, "cleanup_failed": True,
        "engine_state_unknown": True,
    },
    "non_diagnostic_error_under_success": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "diagnosis": {"engine_error": "engine refused"}}],
        "cleanup_failed": False,
    },
    "solve_status_partial_envelope": {
        "solve_status": "partial",
        "results": [{"name": "q", "ok": False, "error": "EMPTY_METRIC_VALUE"}],
        "cleanup_failed": False,
    },
    "solve_status_failed_inside_diagnostic_history": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "diagnosis": {"expression_evaluator_attempts": [
                         {"expression": "q1", "ok": False,
                          "solve_status": "FAILED"}]}}],
        "cleanup_failed": False,
    },
    "solve_status_whitespace_unknown_on_successful_row": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "solve_status": " unknown ",
                     "diagnosis": {"attempts": [
                         {"expression": "q1", "ok": False,
                          "error": "Unknown variable q1."}]}}],
        "cleanup_failed": False,
    },
    "unknown_status_inside_diagnostic_history": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "diagnosis": {"attempts": [
                         {"expression": "q1", "ok": False,
                          "status": "UNKNOWN"}]}}],
        "cleanup_failed": False,
    },
    "engine_state_unknown_inside_diagnostic_history": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "diagnosis": {"attempted_evalglobal": {
                         "ok": False, "engine_state_unknown": True}}}],
        "cleanup_failed": False,
    },
    "cleanup_failed_inside_diagnostic_history": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0,
                     "diagnosis": {"expression_evaluator_attempts": [
                         {"expression": "q1", "ok": False,
                          "cleanup_failed": True}]}}],
        "cleanup_failed": False,
    },
    "structured_worker_unknown_envelope": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0}],
        "execution_state_unknown": True,
    },
    "success_envelope_without_row_success": {
        "success": True,
        "results": [{"name": "q1_probe", "expression": "q1",
                     "diagnosis": {"attempts": [
                         {"expression": "q1", "ok": False}]}}],
        "cleanup_failed": False,
    },
    "diagnostic_key_outside_successful_row": {
        "results": [{"name": "q", "ok": True, "last_value": 1.0}],
        "diagnosis": {"attempts": [{"expression": "q1", "ok": False}]},
        "cleanup_failed": False,
    },
}


@pytest.mark.parametrize("case", sorted(_FIX1410C_MASKED_DIAGNOSTIC_CASES))
def test_fix1410c_resolved_row_attempt_history_does_not_quarantine(case):
    assert results._result_lease_output_requires_quarantine(
        _FIX1410C_MASKED_DIAGNOSTIC_CASES[case]) is False, case


@pytest.mark.parametrize("case", sorted(_FIX1410C_QUARANTINE_CASES))
def test_fix1410c_quarantine_predicate_stays_fail_closed(case):
    assert results._result_lease_output_requires_quarantine(
        _FIX1410C_QUARANTINE_CASES[case]) is True, case


@pytest.mark.parametrize("case", sorted(_FIX1410C_MASKED_DIAGNOSTIC_CASES))
def test_fix1410c_message_bearing_diagnostics_release_each_wrapped_call(
    tmp_path, monkeypatch, case,
):
    """The R42-5 diagnostic shape itself must not strand Worker handles."""
    from copy import deepcopy
    from tests import test_fix14_6f_handle_lease as lease6f

    payload = deepcopy(_FIX1410C_MASKED_DIAGNOSTIC_CASES[case])
    diagnosis = payload["results"][0]["diagnosis"]
    diagnosis["attempted_evalglobal"] = {"ok": False, "error": "earlier refusal"}
    diagnosis["attempts"] = [
        {"ok": False, "error": "earlier refusal"},
        {"ok": True, "value": 3.0},
    ]
    assert results._result_lease_output_requires_quarantine(payload) is False
    _tree, worker, transport, root = _fix1410c_fallback_worker_case(tmp_path, monkeypatch)
    retained = []
    for index in range(5):
        def callback():
            root.result()  # A non-root Worker handle owned by this lease.
            return payload

        assert results._with_result_handle_lease(worker, callback) is payload
        assert len(transport.release_frames) == index + 1
        lease6f._assert_successful_release(transport, transport.release_frames[-1])
        retained.append(transport.counts()["retained_total"])
        assert transport.counts()["retained_nonroot"] == 0
        assert root._handle in transport.live
    assert retained == [1, 1, 1, 1, 1]
    lease6f._assert_correlated(transport)


@pytest.mark.parametrize("sdim,width,state", [
    (1, 2, "clean"), (3, 2, "clean"), (2, 3, "clean"), (3, 2, "mutated"), (3, 2, "pending"), (3, 2, "unknown"),
])
def test_managed_sample_path_dimension_witness(tmp_path, sdim, width, state):
    """Only a settled, read-only dimension check can produce a validation refusal."""
    from comsol_mcp._managed_backend import ManagedBackend
    from tests.test_stage_definition import _persistent_worker_with_stub, _worker_reply

    tree = build_tree(sdim=sdim)
    handles = {}
    calls = []

    def transport(body, **_kwargs):
        if body["type"] == "model":
            value = tree.model
        else:
            assert body["type"] == "call"
            method = body["method"]
            calls.append(method)
            if method == "isAxisymmetric" and state == "unknown":
                return {"request_id": body["request_id"], "type": "call", "ok": False,
                        "status": "FAILED", "execution_state_unknown": True,
                        "failure": {"code": "ENGINE_CALL_FAILED", "execution_state_unknown": True,
                                    "message": "unresolved geometry read"}}
            value = getattr(handles[body["handle"]], method)(*body.get("args", []))
            if method == "isAxisymmetric" and state == "pending":
                worker._track_active_request("outstanding", active=True)
        if isinstance(value, Entity):
            key = str(len(handles))
            handles[key] = value
            value = {"$worker_handle": key, "generation": 71, "java_type": "Feature"}
        return _worker_reply(body, result=value)

    worker = _persistent_worker_with_stub(tmp_path, transport)
    body = arguments(start=(0.1, 0.2, 0.3)[:width], end=(0.4, 0.5, 0.6)[:width], samples=3)

    def sample():
        if state == "mutated":
            worker.client().model("Model").result().dataset().get("dset1").set("descr", "changed")
        return results.sample_path(worker, "Model", body)

    def run():
        return ManagedBackend._dispatch_with_witness("result.sample_path", sample, effect="evaluate")

    if state == "clean":
        envelope = run()
        error, data = envelope["error"], envelope["data"]
        assert envelope["success"] is False and envelope["domain_state"] == "failed"
        assert envelope["execution_state_unknown"] is False and envelope["partial_change"] is False
        assert error["code"] == "INVALID_REQUEST" and error["stage"] == "validation"
        assert f"has {width} coordinates" in error["message"] and f"is {sdim}D" in error["message"]
        assert data["status"] == "REFUSED" and data["refusal"] == error and "samples" not in data
        witness = data["witness"]
        assert witness["mutation_issued"] is False and "getSDim" in witness["methods"]
        assert not witness.get("active_worker_requests") and not witness.get("unknown_worker_replies")
    else:
        with pytest.raises(ExecutionContractError) as raised:
            run()
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN" and raised.value.safe_retry is False
        witness = raised.value.details["witness"]
        if state == "mutated":
            assert tree.datasets.items["dset1"].props["descr"] == "changed"
            assert witness["mutation_issued"] is True and witness["mutation_method"] == "set"
        elif state == "pending":
            assert witness["active_worker_requests"] == ["outstanding"]
        else:
            assert witness["unknown_worker_replies"] == 1
    assert calls[-1] == "isAxisymmetric" and "numerical" not in calls
    assert not tree.numerical.calls and tree.interp() is None
