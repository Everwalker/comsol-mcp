"""Focused regressions for Reviewer 25 Fix 13C residuals."""

import pytest

from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g2_contract import resolve_node_path


class _TaggedCollection:
    def __init__(self, items):
        self.items = dict(items)

    def tags(self):
        return list(self.items)

    def get(self, tag):
        return self.items[tag]


class _Material:
    def __init__(self, groups, listed_groups=None):
        self.groups = dict(groups)
        listed = list(self.groups) if listed_groups is None else list(listed_groups)
        self.group_collection = _TaggedCollection({tag: self.groups[tag] for tag in listed})
        self.group_calls = []

    def propertyGroup(self, *args):
        self.group_calls.append(args)
        if not args:
            return self.group_collection
        return self.groups[args[0]]


class _Model:
    def __init__(self, materials, views=None):
        self.materials = _TaggedCollection(materials)
        self.views = _TaggedCollection(views or {})

    def material(self, *args):
        return self.materials if not args else self.materials.get(args[0])

    def view(self, *args):
        return self.views if not args else self.views.get(args[0])


def _material_group_path(group):
    return {"segments": [
        {"collection": "material", "tag": "mat1"},
        {"collection": "propertyGroup", "tag": group},
    ]}


def test_node_path_resolves_implicit_default_material_group():
    from types import SimpleNamespace

    default_group = object()
    material = _Material({"def": default_group}, listed_groups=[])
    model = _Model({"mat1": material})
    worker = SimpleNamespace(client=lambda: SimpleNamespace(
        model=lambda tag: model if tag == "Model" else None))

    from comsol_mcp._g2_engine import inspect_node

    result = inspect_node(worker, "Model", _material_group_path("def"), include_properties=False)

    assert material.group_collection.tags() == []
    assert material.group_calls == [(), ("def",)]
    assert result["path"] == _material_group_path("def")
    assert result["properties_status"] == "NOT_REQUESTED"


def test_node_path_still_refuses_missing_non_default_material_group_before_lookup():
    material = _Material({})
    model = _Model({"mat1": material})

    with pytest.raises(ExecutionContractError) as raised:
        resolve_node_path(model, _material_group_path("missing"))

    assert raised.value.code == "NODE_NOT_FOUND"
    assert "propertyGroup=[]" in str(raised.value)
    assert material.group_calls == [()]


def test_node_path_does_not_extend_implicit_default_to_non_material_nodes():
    view = _Material({})
    model = _Model({}, views={"view1": view})
    path = {"segments": [
        {"collection": "view", "tag": "view1"},
        {"collection": "propertyGroup", "tag": "def"},
    ]}

    with pytest.raises(ExecutionContractError) as raised:
        resolve_node_path(model, path)

    assert raised.value.code == "NODE_NOT_FOUND"
    assert view.group_calls == [()]


def test_view_collection_accessor_is_classified_as_read():
    from comsol_mcp._domain_outcome import is_mutation_call

    assert is_mutation_call("view", (), command="call", receiver="model") is False


@pytest.mark.parametrize(("method", "args", "command"), [
    ("view", ("view1",), "call"),
    ("view", (), "trusted_code"),
    ("create", (), "call"),
    ("set", (), "call"),
    ("unclassified_accessor", (), "call"),
])
def test_view_classifier_keeps_mutations_and_unknown_signatures_fail_closed(method, args, command):
    from comsol_mcp._domain_outcome import is_mutation_call

    assert is_mutation_call(method, args, command=command, receiver="model") is True


def test_managed_plot_view_missing_child_is_failed_node_not_found(tmp_path):
    from comsol_mcp import _g3_w18
    from comsol_mcp._managed_backend import ManagedBackend
    from tests.test_stage_definition import _persistent_worker_with_stub

    calls = []

    def handle(name, java_type):
        return {"$worker_handle": name, "generation": 71, "java_type": java_type}

    def transport(body, **_kwargs):
        kind = body.get("type")
        receiver = body.get("handle")
        method = body.get("method")
        args = body.get("args", [])
        calls.append((kind, receiver, method, args))
        reply = {"request_id": body["request_id"], "type": kind}
        if kind == "model":
            value = handle("model", "Model")
        elif (receiver, method, args) == ("model", "view", []):
            value = handle("views", "ViewList")
        elif (receiver, method, args) == ("views", "tags", []):
            value = []
        else:
            raise AssertionError(f"unexpected or blind view lookup: {calls[-1]}")
        return {**reply, "ok": True, "status": "SUCCEEDED", "result": value}

    worker = _persistent_worker_with_stub(tmp_path, transport)
    result = ManagedBackend._dispatch_with_witness(
        "plot.view_manage",
        lambda: _g3_w18.plot_view_manage(
            worker, "Model", {"action": "inspect", "path": "missing_view"}),
        effect="inspect",
    )

    assert result["success"] is False
    assert result["error"]["code"] == "NODE_NOT_FOUND"
    assert result["error"]["stage"] == "validation"
    witness = result["data"]["witness"]
    assert witness["mutation_issued"] is False
    assert witness.get("unknown_worker_replies", 0) == 0
    assert [method for _, _, method, _ in calls] == [None, "view", "tags"]
    assert not any(method == "get" and args == ["missing_view"] for _, _, method, args in calls)


@pytest.mark.parametrize("api", ["evaluate", "at_points"], ids=["evaluate", "at-points"])
@pytest.mark.parametrize(
    "binding_drift", ["geometry", "upstream_chain"],
    ids=["direct-geometry", "derived-upstream-chain"],
)
@pytest.mark.parametrize(
    "timing", ["before_getdata", "after_getdata"],
    ids=["before-getdata", "after-getdata"],
)
def test_count_only_result_identity_drift_is_refused_around_numeric_read(
    monkeypatch, api, binding_drift, timing,
):
    """Both public result paths fence geometry and complete-chain identity drift."""
    from comsol_mcp import _g3_results as results
    from comsol_mcp._execution_contract import ExecutionContractError
    from tests import test_fix13a_stationary as fix13a
    from tests import test_g3_results as fixtures

    tree, _info, _rejected_calls = fix13a._stationary_cutpoint_tree()
    if binding_drift == "geometry":
        dataset_tag = "dset1"
        geom2 = fixtures.FNode(
            tag="geom2", type_id="GeomSequence",
            props={"lengthUnit": "m", "getSDim": 2},
        )
        geom2.getSDim = lambda *args: geom2._guard("getSDim", args) or 2
        geom2.lengthUnit = lambda *args: geom2._guard("lengthUnit", args) or "m"
        tree.model.collections["component"].items["comp1"].collections["geom"].items[
            "geom2"
        ] = geom2

        def inject_drift():
            tree.datasets.items["dset1"].props["geom"] = "geom2"

    else:
        dataset_tag = "cut1"
        tree.datasets.items["dset2"] = fixtures.FNode(
            tag="dset2", type_id="Solution",
            props={"solution": "sol1", "comp": "comp1", "geom": "geom1"},
        )
        tree.datasets.items["mid1"] = fixtures.FNode(
            tag="mid1", type_id="CutPoint2D", props={"data": "dset1"},
        )
        tree.datasets.items["cut1"] = fixtures.FNode(
            tag="cut1", type_id="CutLine2D", props={"data": "mid1"},
        )

        def inject_drift():
            tree.datasets.items["mid1"].props["data"] = "dset2"

    initial_binding = results._resolve_dataset_binding(
        tree.model, dataset_tag, requested_solution="sol1",
    )
    assert initial_binding["binding_complete"] is True
    assert initial_binding["geometry"] == "geom1"
    if binding_drift == "upstream_chain":
        assert initial_binding["dataset_chain"] == ["dset1", "mid1", "cut1"]

    nodes = []
    numeric_getter = "getReal" if api == "evaluate" else "getData"

    def factory(tag, *args):
        if api == "evaluate":
            node = fixtures._StationaryAggregateFeature(
                tag, str(args[0]) if args else "AvSurface",
            )
            node.props["unit"] = ["K"]
        else:
            node = fixtures.FInterp(
                tag, "Interp", complex_=False,
                props={"data": None, "expr": [], "unit": ["K"], "coord": None},
            )
            node.values = [[[300.0]]]

        if timing == "before_getdata":
            original_run = node.run

            def run_then_drift():
                original_run()
                inject_drift()

            node.run = run_then_drift

        original_numeric_getter = getattr(node, numeric_getter)

        def numeric_read_then_maybe_drift(*args):
            values = original_numeric_getter(*args)
            if timing == "after_getdata":
                inject_drift()
            return values

        setattr(node, numeric_getter, numeric_read_then_maybe_drift)
        nodes.append(node)
        return node

    tree.numerical.factory = factory
    if api == "at_points":
        def set_coordinates(feature, values):
            feature._guard("setInterpolationCoordinates", (values,))
            feature.coords = values

        monkeypatch.setattr(
            fixtures.FInterp, "setInterpolationCoordinates", set_coordinates, raising=False,
        )
        monkeypatch.setattr(
            fixtures.FInterp, "getCoordinates", lambda feature: feature.coords, raising=False,
        )

    if api == "evaluate":
        body = fixtures._t07_stationary_aggregate_body()
        body["spec"]["solution"]["dataset"] = dataset_tag
        invoke = lambda: results.result_evaluate(tree.worker, "Model", body)
    else:
        body = {
            "points": [[0.005, 0.0]],
            "coordinate_unit": "m",
            "spec": {
                "expressions": ["T"],
                "complex_mode": "real",
                "solution": {"dataset": dataset_tag, "solution": "sol1"},
            },
        }
        invoke = lambda: results.result_at_points(tree.worker, "Model", body)

    with pytest.raises(ExecutionContractError) as raised:
        invoke()

    assert raised.value.code == "SOLUTION_COUNT_DRIFT"
    assert nodes
    numeric_getter_calls = sum(
        sum(method == numeric_getter for method, _args in node.calls)
        for node in nodes
    )
    assert raised.value.details["publish_allowed"] is False
    if timing == "before_getdata":
        assert numeric_getter_calls == 0
        assert raised.value.details.get("native_read_completed") is False
    else:
        assert numeric_getter_calls > 0
        assert raised.value.details["stage"] == "after_native_read"
        assert raised.value.details["native_read_completed"] is True

    after_binding = results._resolve_dataset_binding(
        tree.model, dataset_tag, requested_solution="sol1",
    )
    assert after_binding["binding_complete"] is True
    if binding_drift == "geometry":
        assert after_binding["geometry"] == "geom2"
    else:
        assert after_binding["dataset_chain"] == ["dset2", "mid1", "cut1"]
