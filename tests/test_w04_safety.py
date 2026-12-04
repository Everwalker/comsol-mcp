import json
import threading
import time

import pytest

from comsol_mcp._model_ops import _coerce_eval_value, _evaluate_aggregate, _evaluate_expression_safely, _temporary_numerical_feature
from comsol_mcp._physics_ops import _create_variable, _list_variables, _set_physics_selection


class Selection:
    def __init__(self, inherited=False):
        self.inherited, self.mode, self.values = inherited, "", []

    def isInheriting(self): return self.inherited
    def inherit(self, value): self.inherited = value
    def set(self, values): self.mode, self.values = "explicit", list(values)
    def all(self): self.mode = "all"
    def named(self, value=None):
        if value is not None: self.mode, self.values = "named", value
        return self.values
    def entities(self): return self.values
    def geom(self, *_): pass


class Feature:
    def __init__(self, values=((3.0,),)):
        self.values, self.selection_obj = values, Selection()
    def set(self, *_): pass
    def setIndex(self, *_): pass
    def run(self): pass
    def getReal(self): return self.values
    def getData(self): return self.values
    def isComplex(self): return False
    def selection(self): return self.selection_obj


class Numerical:
    def __init__(self, remove_error=False):
        self.features = {"agg1": Feature(), "gev1": Feature(), "user_table_bound": Feature()}
        self.remove_error = remove_error
    def create(self, tag, _):
        feature = Feature()
        self.features[tag] = feature
        return feature
    def remove(self, tag):
        if self.remove_error: raise RuntimeError("remove denied")
        del self.features[tag]
    def remove_if_same_entity(self, tag, expected):
        current = self.features.get(tag)
        if current is not expected:
            return {
                "tag": tag,
                "status": "identity_mismatch" if tag in self.features else "missing",
                "matched_expected": False,
                "verified_removed": False,
                "authoritative": True,
                "atomic": True,
                "actor_scope": "all_competing_server_actors",
            }
        if self.remove_error: raise RuntimeError("remove denied")
        del self.features[tag]
        return {
            "tag": tag,
            "status": "removed",
            "matched_expected": True,
            "verified_removed": tag not in self.features,
            "authoritative": True,
            "atomic": True,
            "actor_scope": "all_competing_server_actors",
        }
    def __call__(self, tag): return self.features[tag]
    def tags(self): return list(self.features)


class Result:
    def __init__(self, numerical): self.numerical_obj = numerical
    def numerical(self, tag=None): return self.numerical_obj if tag is None else self.numerical_obj(tag)


class Model:
    def __init__(self, numerical):
        self.java = type("Java", (), {"result": lambda _self: Result(numerical)})()


def test_t005_owned_temp_nodes_preserve_user_nodes_and_cleanup_on_failure():
    numerical = Numerical()
    model = Model(numerical)
    assert _evaluate_expression_safely(model, "T") == [[3.0]]
    assert set(numerical.tags()) == {"agg1", "gev1", "user_table_bound"}
    with pytest.raises(RuntimeError, match="bad expression"):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Feature, "run", lambda self: (_ for _ in ()).throw(RuntimeError("bad expression")))
            _evaluate_expression_safely(model, "invalid")
    assert set(numerical.tags()) == {"agg1", "gev1", "user_table_bound"}


def test_t033_preserves_primary_and_cleanup_errors():
    numerical = Numerical(remove_error=True)
    with pytest.raises(RuntimeError, match="Temporary numerical cleanup failed"):
        _evaluate_expression_safely(Model(numerical), "T")


def test_temp_numerical_cleanup_fails_closed_for_raw_remove_only_collection():
    numerical = Numerical()
    original_tags = set(numerical.tags())
    raw_remove_calls = []
    original_remove = numerical.remove

    def observed_raw_remove(tag):
        raw_remove_calls.append(tag)
        return original_remove(tag)

    numerical.remove = observed_raw_remove
    numerical.remove_if_same_entity = None

    with pytest.raises(
        RuntimeError,
        match="left in place because conditional removal is unavailable",
    ):
        _evaluate_expression_safely(Model(numerical), "T")

    remaining_tags = set(numerical.tags())
    assert raw_remove_calls == []
    assert original_tags <= remaining_tags
    assert len(remaining_tags - original_tags) == 1


class JavaArray:
    def __init__(self, values): self.values = values
    def __iter__(self): return iter(self.values)


def test_java_arrays_become_nested_lists_instead_of_strings():
    assert _coerce_eval_value(JavaArray([JavaArray([1.0, 2.0])])) == [[1.0, 2.0]]


def test_temp_tag_collision_never_removes_existing_user_node(monkeypatch):
    numerical = Numerical()
    collision = "mcp_eval_collision"
    numerical.features[collision] = Feature()
    monkeypatch.setattr("comsol_mcp._model_ops.uuid.uuid4", lambda: type("Id", (), {"hex": "collision"})())
    with pytest.raises(RuntimeError, match="allocate"):
        with _temporary_numerical_feature(Model(numerical), "EvalGlobal"):
            pass
    assert collision in numerical.features


class BadGlobalFeature(Feature):
    def run(self): raise RuntimeError("global cannot evaluate field")


class FallbackNumerical(Numerical):
    def create(self, tag, feature_type):
        feature = BadGlobalFeature() if feature_type == "EvalGlobal" else Feature()
        self.features[tag] = feature
        return feature


def test_spatial_eval_uses_owned_eval_getdata_after_evalglobal_failure():
    numerical = FallbackNumerical()
    assert _evaluate_expression_safely(Model(numerical), "u") == [[3.0]]
    assert set(numerical.tags()) == {"agg1", "gev1", "user_table_bound"}


def test_eval_diagnostics_retain_global_and_fallback_failures():
    class BothBad(FallbackNumerical):
        def create(self, tag, _):
            feature = BadGlobalFeature()
            self.features[tag] = feature
            return feature
    with pytest.raises(RuntimeError, match="EvalGlobal failed: global cannot evaluate field; Eval/getData fallback failed: global cannot evaluate field"):
        _evaluate_expression_safely(Model(BothBad()), "u")


def test_complex_value_has_real_and_imaginary_parts():
    class ComplexFeature(Feature):
        def isComplex(self): return True
        def getImag(self): return ((-2.0,),)
    class ComplexNumerical(Numerical):
        def create(self, tag, _):
            feature = ComplexFeature()
            self.features[tag] = feature
            return feature
    assert _evaluate_expression_safely(Model(ComplexNumerical()), "emw.Ex") == {"real": [[3.0]], "imag": [[-2.0]]}


def test_t005_aggregate_uses_unique_temp_tag_not_agg1(monkeypatch):
    numerical = Numerical()
    model = Model(numerical)
    monkeypatch.setattr("comsol_mcp._model_ops._get_model_dimension", lambda _: 2)
    assert _evaluate_aggregate(model, "T", "max") == 3.0
    assert set(numerical.tags()) == {"agg1", "gev1", "user_table_bound"}


def test_cleanup_summary_separates_local_cas_from_worker_locked_removal():
    from comsol_mcp._model_ops import (
        _temporary_numerical_feature,
        temporary_node_inventory,
        temporary_node_summary,
    )

    numerical = Numerical()
    with temporary_node_inventory() as records:
        with _temporary_numerical_feature(Model(numerical), "EvalGlobal"):
            pass

    summary = temporary_node_summary(records)
    row = next(record for record in records if record.get("created"))
    assert row["cleanup_status"] == "LOCAL_COLLECTION_CAS_VERIFIED"
    assert row["verified_removed"] is True
    assert row["cross_client_atomic_verified"] is True
    assert row["tag_absent"] is True
    assert summary["verified_removed"] is True
    assert summary["verified_removed_count"] == 1
    assert summary["cross_client_atomic_verified"] is True
    assert summary["worker_locked_removed"] is False
    assert summary["worker_locked_removed_count"] == 0


def _cleanup_summary_local_row(tag="local"):
    return {
        "tag": tag,
        "created": True,
        "removed": True,
        "tag_absent": True,
        "verified_removed": True,
        "cleanup_status": "LOCAL_COLLECTION_CAS_VERIFIED",
        "cross_client_atomic_verified": True,
    }


def _cleanup_summary_worker_row(tag="worker"):
    return {
        "tag": tag,
        "created": True,
        "removed": True,
        "tag_absent": True,
        "verified_removed": False,
        "worker_locked_removed": True,
        "cleanup_status": "WORKER_LOCKED_CONDITIONAL_REMOVE",
        "cross_client_atomic_verified": False,
    }


@pytest.mark.parametrize(
    ("records", "expected_atomic", "expected_verified", "expected_worker"),
    [
        ([_cleanup_summary_local_row()], True, True, False),
        ([_cleanup_summary_worker_row()], False, False, True),
        ([{
            **_cleanup_summary_worker_row(),
            "cross_client_atomic_verified": True,
        }], False, False, True),
        ([_cleanup_summary_local_row(), _cleanup_summary_worker_row()], False, False, False),
        ([], False, True, False),
        ([{
            **_cleanup_summary_local_row(),
            "cross_client_atomic_verified": False,
        }], False, False, False),
    ],
    ids=[
        "local-cas", "worker-local", "worker-with-invalid-claim", "mixed", "empty",
        "local-without-proof",
    ],
)
def test_cleanup_summary_cross_client_atomic_claim_requires_every_created_local_cas(
    records, expected_atomic, expected_verified, expected_worker,
):
    from comsol_mcp._model_ops import temporary_node_summary

    summary = temporary_node_summary(records)
    assert summary["cross_client_atomic_verified"] is expected_atomic
    assert summary["verified_removed"] is expected_verified
    assert summary["worker_locked_removed"] is expected_worker


def test_local_collection_cas_accepts_minimal_scoped_receipt_without_external_fence():
    from comsol_mcp._model_ops import _collection_conditional_remove_outcome

    receipt = {
        "tag": "temporary",
        "status": "removed",
        "matched_expected": True,
        "verified_removed": True,
        "atomic": True,
        "authoritative": True,
        "actor_scope": "all_competing_server_actors",
    }
    assert _collection_conditional_remove_outcome(receipt, "temporary") == "removed"
    assert _collection_conditional_remove_outcome(
        {key: value for key, value in receipt.items() if key != "actor_scope"},
        "temporary",
    ) is None
    assert _collection_conditional_remove_outcome(
        {**receipt, "status": "identity_mismatch", "matched_expected": False,
         "verified_removed": False},
        "temporary",
    ) == "replacement"


def test_public_evaluate_expressions_treats_mutating_contradictory_cas_as_unknown(monkeypatch):
    from comsol_mcp import _tools_params
    from comsol_mcp._state import ToolExecutionError

    secret_value = 761981.235

    class MutateThenContradictNumerical(Numerical):
        def __init__(self):
            super().__init__()
            self.mutated_tags = []

        def create(self, tag, _):
            feature = Feature(values=((secret_value,),))
            self.features[tag] = feature
            return feature

        def remove_if_same_entity(self, tag, expected):
            assert self.features.get(tag) is expected
            del self.features[tag]
            self.mutated_tags.append(tag)
            return {
                "tag": tag,
                "status": "removed",
                "matched_expected": True,
                "verified_removed": False,
                "authoritative": True,
                "atomic": True,
                "actor_scope": "all_competing_server_actors",
            }

    numerical = MutateThenContradictNumerical()
    model = Model(numerical)
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(model),
    )

    with pytest.raises(ToolExecutionError) as info:
        _tools_params.evaluate_expressions(
            json.dumps([{"name": "private", "expression": "T"}])
        )

    data = info.value.data
    assert numerical.mutated_tags and len(numerical.mutated_tags) == 1
    tag = numerical.mutated_tags[0]
    assert tag not in numerical.features
    assert set(numerical.tags()) == {"agg1", "gev1", "user_table_bound"}
    assert data["results"] == []
    assert data["engine_state_unknown"] is True
    assert data["safe_retry"] is False
    node = next(row for row in data["temporary_nodes"] if row["tag"] == tag)
    assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert node["cleanup_error"]["safe_retry"] is False
    assert node["removed"] is False
    assert node["verified_removed"] is None
    assert data["cleanup"]["execution_state_unknown"] is True
    assert data["cleanup"]["safe_retry"] is False
    assert str(secret_value) not in json.dumps(data, sort_keys=True)


def _source_binding_unbound():
    return {
        "dataset": None,
        "solution": None,
        "inventory": {
            "readback": {"dataset_tags": [], "solution_tags": []},
        },
    }


def _source_binding_opaque():
    # Legacy mocks expose no dataset inventory; this is unknown, not proof of unbound.
    return {"dataset": None, "solution": None}


def _source_binding_bound(dataset="dset1", solution="sol1"):
    return {
        "dataset": dataset,
        "solution": solution,
        "inventory": {
            "readback": {
                "dataset_tags": [dataset],
                "solution_tags": [solution],
            },
        },
    }


def _install_source_entity_stubs(monkeypatch):
    from comsol_mcp import _model_ops

    class Entity:
        def __init__(self, kind, tag):
            self.kind, self.tag = kind, tag
            self.solution = tag if kind == "dataset" else None

    entities = {}

    def resolve(_model, kind, tag):
        key = (kind, tag)
        if key not in entities:
            link = {"dset1": "sol1", "dset2": "sol1"}.get(tag, tag)
            entities[key] = Entity(kind, link if kind == "dataset" else tag)
        return entities[key]

    monkeypatch.setattr(_model_ops, "_resolve_model_result_entity", resolve)
    monkeypatch.setattr(
        _model_ops, "_engine_call",
        lambda entity, method, *args: entity.solution
        if method == "getString" and args == ("solution",)
        else None,
    )
    monkeypatch.setattr(_model_ops, "_same_engine_entity", lambda left, right, *_: left is right)
    monkeypatch.setattr(_model_ops, "_guard_evaluation_entity_refs", lambda *_args, **_kwargs: None)
    return entities


def test_batch_anchor_includes_first_unbound_item_and_rejects_later_bound_item(monkeypatch):
    from comsol_mcp import _model_ops
    from comsol_mcp._model_ops import EvaluationSourceDriftError, temporary_node_inventory

    _install_source_entity_stubs(monkeypatch)
    model = object()
    with temporary_node_inventory():
        anchor = _model_ops._EVALUATION_SOURCE_ANCHOR.get()
        assert _model_ops._capture_evaluation_source_refs(
            model, _source_binding_unbound()
        ) == {"dataset": None, "dataset_tag": None, "solution": None, "solution_tag": None}
        assert anchor["identity"] == ("none",)
        with pytest.raises(EvaluationSourceDriftError):
            _model_ops._capture_evaluation_source_refs(
                model, _source_binding_bound()
            )


def test_batch_anchor_rejects_bound_to_unbound_and_dataset_or_solution_changes(monkeypatch):
    from comsol_mcp import _model_ops
    from comsol_mcp._model_ops import EvaluationSourceDriftError, temporary_node_inventory

    entities = _install_source_entity_stubs(monkeypatch)
    model = object()
    with temporary_node_inventory():
        _model_ops._capture_evaluation_source_refs(model, _source_binding_bound())
        with pytest.raises(EvaluationSourceDriftError):
            _model_ops._capture_evaluation_source_refs(model, _source_binding_unbound())

    changes = [
        _source_binding_bound("dset2", "sol1"),
        _source_binding_bound("dset1", "sol2"),
    ]
    for changed in changes:
        with temporary_node_inventory():
            _model_ops._capture_evaluation_source_refs(model, _source_binding_bound())
            if changed["solution"] == "sol2":
                entities[("dataset", "dset1")].solution = "sol2"
            with pytest.raises(EvaluationSourceDriftError):
                _model_ops._capture_evaluation_source_refs(model, changed)


def test_batch_anchor_allows_a_stable_pure_unbound_source(monkeypatch):
    from comsol_mcp import _model_ops
    from comsol_mcp._model_ops import temporary_node_inventory

    binding = _source_binding_unbound()
    monkeypatch.setattr(_model_ops, "_evaluation_binding", lambda _model: binding)
    model = object()
    with temporary_node_inventory():
        first = _model_ops._capture_evaluation_source_refs(model, binding)
        second = _model_ops._capture_evaluation_source_refs(model, binding)
        guarded = _model_ops._guard_evaluation_operation_source(model, stage="test")
    assert first == second
    assert guarded is binding
    assert _model_ops._EVALUATION_SOURCE_ANCHOR.get() is None


def test_batch_anchor_allows_stable_opaque_legacy_mock_without_claiming_unbound(monkeypatch):
    from comsol_mcp import _model_ops
    from comsol_mcp._model_ops import temporary_node_inventory

    binding = _source_binding_opaque()
    monkeypatch.setattr(_model_ops, "_evaluation_binding", lambda _model: binding)
    model = object()
    with temporary_node_inventory():
        anchor = _model_ops._EVALUATION_SOURCE_ANCHOR.get()
        assert _model_ops._evaluation_binding_identity(binding) is None
        first = _model_ops._capture_evaluation_source_refs(model, binding)
        assert anchor["identity"] == ("opaque",)
        assert anchor["entity_refs"] is None
        second = _model_ops._capture_evaluation_source_refs(model, binding)
        guarded = _model_ops._guard_evaluation_operation_source(model, binding, "opaque-stable")
        _model_ops._guard_evaluation_binding(
            model, None, binding, None, None, "opaque-stable"
        )

    assert first == second == {
        "dataset": None, "dataset_tag": None, "solution": None, "solution_tag": None,
    }
    assert guarded is binding


@pytest.mark.parametrize(
    ("initial_kind", "later_kind"),
    [
        ("opaque", "bound"),
        ("opaque", "unbound"),
        ("opaque", "incomplete"),
        ("bound", "opaque"),
        ("unbound", "opaque"),
    ],
)
def test_batch_anchor_rejects_opaque_bound_and_other_source_identity_changes(
    monkeypatch, initial_kind, later_kind,
):
    from comsol_mcp import _model_ops
    from comsol_mcp._model_ops import EvaluationSourceDriftError, temporary_node_inventory

    _install_source_entity_stubs(monkeypatch)
    bindings = {
        "opaque": _source_binding_opaque(),
        "bound": _source_binding_bound(),
        "unbound": _source_binding_unbound(),
        "incomplete": {"dataset": "dset1", "solution": None},
    }
    current = [bindings[initial_kind]]
    monkeypatch.setattr(_model_ops, "_evaluation_binding", lambda _model: current[0])
    model = object()
    with temporary_node_inventory():
        initial = bindings[initial_kind]
        initial_identity = _model_ops._evaluation_binding_identity(initial)
        _model_ops._capture_evaluation_source_refs(model, initial)
        current[0] = bindings[later_kind]
        with pytest.raises(EvaluationSourceDriftError):
            _model_ops._capture_evaluation_source_refs(model, current[0])
        with pytest.raises(EvaluationSourceDriftError):
            _model_ops._guard_evaluation_operation_source(model, current[0], "identity-change")
        with pytest.raises(EvaluationSourceDriftError):
            _model_ops._guard_evaluation_binding(
                model, None, initial, None, initial_identity, "identity-change"
            )


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
@pytest.mark.parametrize("aggregate", ["none", "max", "min", "avg", "integral"])
def test_both_result_tools_publish_pure_unbound_provenance_for_every_aggregate(
    monkeypatch, operation, aggregate,
):
    from comsol_mcp import _model_ops, _tools_params

    binding = _source_binding_unbound()
    model = object()
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(model),
    )
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "fixture")
    monkeypatch.setattr(_tools_params, "_find_initialized_solution_tag", lambda _model: None)
    monkeypatch.setattr(_model_ops, "_evaluation_binding", lambda _model: binding)

    def capture_source(_model):
        _model_ops._capture_evaluation_source_refs(_model, binding)

    def aggregate_value(_model, *args, **kwargs):
        capture_source(_model)
        provenance = args[-1] if args and isinstance(args[-1], dict) else kwargs.get("provenance")
        if isinstance(provenance, dict):
            aggregate = str(args[1]).strip().lower()
            provenance.update({
                "route": "results:EvalGlobal" if aggregate == "none" else f"results:aggregate:{aggregate}",
                "result_source": "getReal",
                "dataset": None,
                "solution": None,
                "binding": {"bound": "none", "bound_verified": True, "data_mode": "none"},
                "dataset_inventory": binding["inventory"],
                "data_mode": "none",
            })
        return 4.0

    def expression_value(_model, _expression, _time_point, provenance):
        capture_source(_model)
        provenance.update({
            "route": "results:EvalGlobal",
            "dataset": None,
            "solution": None,
            "binding": {"bound": "none", "bound_verified": True},
            "dataset_inventory": binding["inventory"],
            "data_mode": "none",
        })
        return [[4.0]]

    monkeypatch.setattr(_tools_params, "_evaluate_aggregate", aggregate_value)
    monkeypatch.setattr(_tools_params, "_evaluate_expression_safely", expression_value)
    definition = {"name": "value", "expression": "u", "aggregate": aggregate}
    if operation == "evaluate_expressions":
        payload = _tools_params.evaluate_expressions(json.dumps([definition]))
    else:
        payload = _tools_params.get_core_metrics(json.dumps([definition]))

    if operation == "get_core_metrics":
        metric_row = payload["results"][0]
        expected_route = "results:EvalGlobal" if aggregate == "none" else f"results:aggregate:{aggregate}"
        assert metric_row["route"] == expected_route
        assert metric_row["result_source"] == "getReal"
        assert metric_row["diagnosis"]["route"] == expected_route

    assert payload["dataset"] is None and payload["solution"] is None
    assert payload["binding"]["dataset"] is None
    assert payload["binding"]["solution"] is None
    assert payload["binding"]["inventory"]["readback"]["dataset_tags"] == []


def test_core_metrics_preserves_parameter_route_without_anchoring_candidate_dataset(monkeypatch):
    from comsol_mcp import _tools_params

    binding = _source_binding_bound("candidate_dataset", "candidate_solution")
    model = object()
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(model),
    )
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "fixture")
    monkeypatch.setattr(_tools_params, "_find_initialized_solution_tag", lambda _model: None)
    monkeypatch.setattr(_tools_params, "_guard_post_cleanup_source", lambda *_args: binding)

    def aggregate_value(_model, *args):
        provenance = args[-1]
        assert isinstance(provenance, dict)
        provenance.update({
            "route": "engine:model.param().evaluate",
            "result_source": "model.param().evaluate()",
            "dataset": None,
            "solution": None,
            "binding": {"bound": "candidate_dataset", "bound_verified": True},
            "dataset_inventory": binding["inventory"],
            "data_mode": "dataset",
        })
        return 4.0

    monkeypatch.setattr(_tools_params, "_evaluate_aggregate", aggregate_value)
    payload = _tools_params.get_core_metrics(
        '[{"name": "length", "expression": "L", "aggregate": "none"}]'
    )

    row = payload["results"][0]
    assert row["route"] == "engine:model.param().evaluate"
    assert row["result_source"] == "model.param().evaluate()"
    assert row["dataset"] is None and row["solution"] is None
    assert row["diagnosis"]["route"] == row["route"]
    assert "binding" not in row
    assert row["diagnosis"]["attempted_evalglobal"]["binding"]["bound"] == "candidate_dataset"
    assert "dataset_inventory" not in row
    assert row["diagnosis"]["attempted_evalglobal"]["dataset_inventory"] == binding["inventory"]
    assert payload["value_source"] == {
        "kind": "parameter_evaluator",
        "route": "engine:model.param().evaluate",
        "dataset": None,
        "solution": None,
    }
    assert payload["dataset"] is None and payload["solution"] is None
    assert "binding" not in payload


def _load_m1_product_fixture():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).with_name("test_m1_product_repairs.py")
    spec = importlib.util.spec_from_file_location("_r40_3_m1_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_scripted_expression_batch(monkeypatch, fixture, script, expressions):
    from comsol_mcp import _tools_params

    model = fixture._ScriptedModel(script)
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(model),
    )
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "scripted")
    return _tools_params.evaluate_expressions(json.dumps(expressions))


@pytest.mark.parametrize(
    "expressions",
    [
        [{"name": "a", "expression": "L"}, {"name": "b", "expression": "T"}],
        [{"name": "b", "expression": "T"}, {"name": "a", "expression": "L"}],
    ],
    ids=["parameter-then-dataset", "dataset-then-parameter"],
)
def test_actual_parameter_and_dataset_sources_cannot_mix_in_a_successful_batch(
    monkeypatch, expressions,
):
    from comsol_mcp._state import ToolExecutionError

    fixture = _load_m1_product_fixture()
    script = fixture._script(
        datasets={"dset1": {"type": "Solution", "solution": "sol1"}},
        solutions=("sol1",),
        read=[],
        read_by_data={"dset1": {"L": [], "T": ((5.0,),)}},
        param_values={"L": 3.0},
        param_names=("L",),
    )

    with pytest.raises(ToolExecutionError) as info:
        _run_scripted_expression_batch(monkeypatch, fixture, script, expressions)

    data = info.value.data
    rows = {row["name"]: row for row in data["results"]}
    assert data["status"] == "partial"
    assert rows["a"]["route"] == "engine:model.param().evaluate"
    assert rows["a"]["dataset"] is None and rows["a"]["solution"] is None
    assert rows["b"]["route"] == "results:EvalGlobal"
    assert rows["b"]["dataset"] == "dset1" and rows["b"]["solution"] == "sol1"
    assert not all(row["ok"] for row in data["results"])
    assert data.get("source_consistent") is False
    failed = next(row for row in data["results"] if not row["ok"])
    assert failed["error_code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "value" not in failed and "last_value" not in failed
    first = rows[expressions[0]["name"]]
    assert data.get("dataset") == first.get("dataset")
    assert data.get("solution") == first.get("solution")
    assert data["value_source"]["route"] == first["route"]
    assert data["value_source"]["dataset"] == first.get("dataset")
    assert data["value_source"]["solution"] == first.get("solution")


def test_pure_parameter_batch_uses_data_independent_top_level_provenance(monkeypatch):
    fixture = _load_m1_product_fixture()
    script = fixture._script(
        datasets={"dset1": {"type": "Solution", "solution": "sol1"}},
        solutions=("sol1",),
        read=[],
        read_by_data={"dset1": {"L": []}},
        param_values={"L": 3.0},
        param_names=("L",),
    )

    payload = _run_scripted_expression_batch(
        monkeypatch,
        fixture,
        script,
        [{"name": "a", "expression": "L"}, {"name": "b", "expression": "L"}],
    )

    assert all(row["ok"] and row["route"] == "engine:model.param().evaluate"
               for row in payload["results"])
    assert payload["dataset"] is None and payload["solution"] is None
    assert payload["value_source"] == {
        "kind": "parameter_evaluator",
        "route": "engine:model.param().evaluate",
        "dataset": None,
        "solution": None,
    }
    assert "binding" not in payload


class VariableNode:
    def __init__(self): self.values = {}
    def set(self, name, expression): self.values[name] = expression
    def varnames(self): return list(self.values)
    def get(self, name): return self.values[name]


class Variables:
    def __init__(self): self.nodes = {}
    def tags(self): return list(self.nodes)
    def create(self, tag): self.nodes[tag] = VariableNode()
    def __call__(self, tag): return self.nodes[tag]


class Component:
    def __init__(self): self.variables = Variables()
    def variable(self, tag=None): return self.variables if tag is None else self.variables(tag)


class VariableModel:
    def __init__(self):
        self.global_variables, self.component = Variables(), Component()
        self.java = type("Java", (), {"variable": lambda s, tag=None: self.global_variables if tag is None else self.global_variables(tag), "component": lambda s, _: self.component})()


def test_t006_global_and_component_groups_append_update_and_readback():
    model = VariableModel()
    _create_variable(model, "", "var1", "q_abs", "2")
    result = _create_variable(model, "", "var1", "q_heat", "q_abs*3")
    _create_variable(model, "", "var1", "q_abs", "4")
    _create_variable(model, "comp1", "varc", "qc", "5")
    assert result["created"] is False
    assert model.global_variables("var1").values == {"q_abs": "4", "q_heat": "q_abs*3"}
    assert "name" not in model.global_variables("var1").values
    assert _list_variables(model)[0]["variables"][0]["name"] == "q_abs"
    assert _list_variables(model, "comp1")[0]["variables"] == [{"name": "qc", "expression": "5"}]


def test_t007_parent_feature_and_inherited_selection():
    parent, child = Feature(), Feature()
    child.selection_obj = Selection()
    physics = type("Physics", (), {"selection": lambda s: parent.selection(), "feature": lambda s, tag=None: child if tag == "bc1" else None})()
    component = type("Component", (), {"physics": lambda s, _: physics})()
    model = type("Model", (), {"java": type("Java", (), {"component": lambda s, _: component})()})()
    parent_result = _set_physics_selection(model, "comp1", "ht", "ht", [1, 2])
    assert parent_result["target"] == "physics" and parent.selection_obj.values == [1, 2]
    _set_physics_selection(model, "comp1", "ht", "bc1", [], "named", "sel_hot")
    child.selection_obj.inherited = True
    with pytest.raises(ValueError, match="inherited"):
        _set_physics_selection(model, "comp1", "ht", "bc1", [3])


def test_t007_all_and_named_are_read_back_not_echoed():
    parent, child = Feature(), Feature()
    physics = type("Physics", (), {"selection": lambda s: parent.selection(), "feature": lambda s, tag=None: child})()
    component = type("Component", (), {"physics": lambda s, _: physics})()
    model = type("Model", (), {"java": type("Java", (), {"component": lambda s, _: component})()})()
    all_result = _set_physics_selection(model, "comp1", "ht", "bc1", [], "all")
    named_result = _set_physics_selection(model, "comp1", "ht", "bc1", [], "named", "actual_sel")
    assert all_result["selection"]["entities"] == []
    assert named_result["selection"]["named"] == "actual_sel"


def test_pure_read_rejects_before_model_evaluation(monkeypatch):
    from comsol_mcp import _tools_params
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _: (_ for _ in ()).throw(AssertionError("model access")))
    # Policy is checked after visible-model guard, but before creating a result node.
    class EmptyModel: pass
    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _: EmptyModel())
    with pytest.raises(ValueError, match="pure_read"):
        _tools_params.evaluate_expressions('[{"name":"x","expression":"T"}]', evaluation_policy="pure_read")


def test_metrics_without_definitions_never_calls_evaluator(monkeypatch):
    from comsol_mcp import _tools_params
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _: object())
    monkeypatch.setattr(_tools_params, "_evaluate_aggregate", lambda *_: (_ for _ in ()).throw(AssertionError("evaluated")))
    with pytest.raises(ValueError, match="Explicit non-empty metric definitions"):
        _tools_params.get_core_metrics()


def test_t003_explicit_prune_preserves_unknown_server_models(monkeypatch):
    import comsol_mcp._model as model_ops
    import comsol_mcp._server as server

    class Loaded:
        def __init__(self, tag): self.tag = tag
        def name(self): return self.tag
    class Client:
        def __init__(self): self.models_list, self.removed = [Loaded("keep"), Loaded("user")], []
        def models(self): return self.models_list
        def remove(self, model): self.removed.append(model.tag); self.models_list.remove(model)
    client = Client()
    monkeypatch.setattr(model_ops, "_require_client", lambda: client)
    monkeypatch.setattr(model_ops, "_safe_model_tag", lambda model: model.tag)
    monkeypatch.setattr(model_ops, "_safe_model_label", lambda model: model.tag)
    monkeypatch.setattr(model_ops, "_resolved_model_file_path", lambda model: "")
    server._mcp_owned_model_tags.clear()
    removed, _ = model_ops._prune_loaded_models_locked(client.models_list[0])
    assert removed == [] and client.removed == [] and [m.tag for m in client.models_list] == ["keep", "user"]


def test_disconnect_clears_model_ownership():
    import comsol_mcp._server as server
    from comsol_mcp._connection import _disconnect_locked
    server._client = None
    server._mcp_owned_model_tags.update({"model1", "model2"})
    _disconnect_locked()
    assert server._mcp_owned_model_tags == set()


def test_ephemeral_runner_serializes_concurrent_callbacks(monkeypatch):
    from comsol_mcp import _state, _server
    _server._runtime_lock = threading.RLock()
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_tool_result", lambda *_args, **_kwargs: "ok")
    active, maximum, guard = [0], [0], threading.Lock()
    def callback():
        with guard:
            active[0] += 1
            maximum[0] = max(maximum[0], active[0])
        time.sleep(0.02)
        with guard: active[0] -= 1
        return {}
    workers = [threading.Thread(target=lambda: _state._run_tool("ephemeral", callback)) for _ in range(2)]
    for worker in workers: worker.start()
    for worker in workers: worker.join()
    assert maximum == [1]


def test_iteration_rejects_missing_metrics_before_model_mutation(monkeypatch):
    from comsol_mcp import _tools_snapshot
    monkeypatch.setattr(_tools_snapshot, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(_tools_snapshot, "_require_visible_main", lambda _: (_ for _ in ()).throw(AssertionError("model touched")))
    with pytest.raises(ValueError, match="Explicit non-empty metric definitions"):
        _tools_snapshot.run_visible_main_iteration("case")


def test_cleanup_failure_does_not_try_field_fallback():
    numerical = Numerical(remove_error=True)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        _evaluate_expression_safely(Model(numerical), "u")
    assert len([t for t in numerical.tags() if t.startswith('mcp_eval_')]) == 1


def test_complex_structure_survives_coercion():
    assert _coerce_eval_value({'real': JavaArray([1.0]), 'imag': JavaArray([2.0])}) == {'real':[1.0], 'imag':[2.0]}


@pytest.mark.parametrize('definitions', ['[]','[{}]','[{"name":"x","expression":"u","aggregate":"wrong"}]','[{"name":"x","expression":"u","domains":[true]}]','[{"name":"x","expression":"u","aggregate":"none","domains":[1]}]','[{"name":"x","expression":"u","aggregate":"none","boundaries":[2]}]'])
def test_metric_preflight_rejects_invalid_definitions(definitions):
    from comsol_mcp._tools_params import _validate_metric_definitions
    with pytest.raises(ValueError):_validate_metric_definitions(definitions)


@pytest.mark.parametrize("definition", [
    '{"name": "m", "expression": "u", "aggregate": "none", "domains": [1]}',
    '{"name": "m", "expression": "u", "aggregate": "none", "boundaries": [2]}',
])
def test_core_metrics_rejects_none_aggregate_with_nonempty_selections_before_evaluation(
    monkeypatch, definition,
):
    from comsol_mcp import _tools_params

    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _: object())
    monkeypatch.setattr(
        _tools_params, "_find_initialized_solution_tag",
        lambda _model: pytest.fail("solution lookup reached"),
    )
    monkeypatch.setattr(
        _tools_params, "_evaluate_aggregate",
        lambda *_args, **_kwargs: pytest.fail("evaluation reached"),
    )
    with pytest.raises(ValueError, match="selections require an aggregate"):
        _tools_params.get_core_metrics(f"[{definition}]")


@pytest.mark.parametrize("item", [
    {"name": "x", "expression": "u", "aggregate": "none", "domains": [1]},
    {"name": "x", "expression": "u", "aggregate": "none", "boundaries": [2]},
    {"name": "x", "expression": "u", "domains": [1]},
    {"name": "x", "expression": "u", "aggregate": "", "boundaries": [2]},
])
def test_evaluate_expressions_rejects_none_aggregate_with_nonempty_selections_before_evaluation(
    monkeypatch, item,
):
    from comsol_mcp import _tools_params

    model = object()
    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(model),
    )
    monkeypatch.setattr(
        _tools_params, "_evaluate_expression_safely",
        lambda *_args, **_kwargs: pytest.fail("raw evaluation reached"),
    )
    monkeypatch.setattr(
        _tools_params, "_evaluate_aggregate",
        lambda *_args, **_kwargs: pytest.fail("aggregate evaluation reached"),
    )
    with pytest.raises(ValueError, match="selections require an aggregate"):
        _tools_params.evaluate_expressions(json.dumps([item]))


def test_evaluate_expressions_preflights_selections_for_the_whole_batch(monkeypatch):
    from comsol_mcp import _tools_params

    monkeypatch.setattr(_tools_params, "_run_tool", lambda _name, callback: callback())
    monkeypatch.setattr(
        _tools_params, "_with_visible_model_handle_lease",
        lambda _name, callback: callback(object()),
    )
    monkeypatch.setattr(
        _tools_params, "_evaluate_expression_safely",
        lambda *_args, **_kwargs: pytest.fail("earlier item was evaluated"),
    )
    items = [
        {"name": "valid", "expression": "u"},
        {"name": "invalid", "expression": "u", "aggregate": "none", "domains": [1]},
    ]
    with pytest.raises(ValueError, match="selections require an aggregate"):
        _tools_params.evaluate_expressions(json.dumps(items))


def test_empty_selection_lists_remain_accepted_with_aggregate_none(monkeypatch):
    fixture = _load_m1_product_fixture()
    script = fixture._script(
        datasets={"dset1": {"type": "Solution", "solution": "sol1"}},
        solutions=("sol1",),
        read=[],
        read_by_data={"dset1": {"L": []}},
        param_values={"L": 3.0},
        param_names=("L",),
    )

    payload = _run_scripted_expression_batch(
        monkeypatch,
        fixture,
        script,
        [{"name": "a", "expression": "L", "aggregate": "none", "domains": [], "boundaries": []}],
    )

    assert payload["results"][0]["ok"] is True and payload["results"][0]["last_value"] == 3.0


def test_solution_selection_preserves_field_axis_and_complex_parts():
    from comsol_mcp._model_ops import _select_inner
    values={'real':[[[1,2],[3,4]]], 'imag':[[[5,6],[7,8]]]}
    assert _select_inner(values,'last')=={'real':[[[3,4]]], 'imag':[[[7,8]]]}
    assert _select_inner(values,'all')==values
    assert _select_inner(values,'1')=={'real':[[[1,2]]], 'imag':[[[5,6]]]}
    with pytest.raises(ValueError):_select_inner(values,'0')


def test_metric_preflight_rejects_invalid_time_before_iteration():
    from comsol_mcp import _tools_snapshot
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_tools_snapshot,'_run_tool',lambda _,fn:fn())
        mp.setattr(_tools_snapshot,'_require_visible_main',lambda _:pytest.fail('model accessed'))
        with pytest.raises(ValueError,match='time_point'):
            _tools_snapshot.run_visible_main_iteration('bad',metrics_json='[{"name":"u","expression":"u","time_point":"banana"}]')
