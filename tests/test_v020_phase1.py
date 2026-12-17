"""Phase 1 software regression with a real temporary daemon store and fake engine."""
import asyncio
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP

from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g3_w20_validation import validate_boundary_conditions, validate_expressions
from comsol_mcp._java_worker import JavaWorkerError
from comsol_mcp._mcp_gateway import GatewayRegistry
from comsol_mcp._tools_w20 import register
from tests.test_t20_create_daemon_route_parent_20261109 import public_stack

CONFLICT = "conflicting_temperature_boundaries"
RULES = [CONFLICT, "bc.temperature", "bc.temperature_inflow", "bc.thermal_insulation"]


def unknown(*args):
    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "fake worker lost reply")


@pytest.mark.parametrize("case,expected", [
    ("caller", "UNVERIFIED"), ("lookup", "UNKNOWN"), ("units", "UNVERIFIED"),
    ("empty", "UNVERIFIED"), ("undefined", "FAIL"), ("healthy", "PASS"),
])
def test_managed_validation(public_stack, case, expected):
    daemon, worker, _, execution, _ = public_stack
    server = FastMCP("phase1")

    def dispatch(operation, arguments, execution):
        return daemon.dispatch(dict(operation=operation, arguments=arguments, execution=execution))

    register(GatewayRegistry(server, dispatcher=dispatch))
    evaluations = []

    def evaluate(expr):
        evaluations.append(expr)
        if expr == "undefined_variable":
            raise ValueError(expr)
        return 2.0

    worker.model_node.param = lambda: SimpleNamespace(evaluate=evaluate)
    worker.model_node.physics = lambda: SimpleNamespace(tags=lambda: [])
    worker.model_node.func = worker.model_node.component = lambda: SimpleNamespace(tags=lambda: [])
    lookups = []

    def lookup(tag):
        lookups.append(tag)
        # First lookup belongs to external function inventory.
        if len(lookups) > 1:
            if case == "lookup":
                unknown()
            if case == "units":
                return None
        return worker.model_node

    worker.model = lookup
    expr = {"caller": {"name": "external", "value": 7.5}, "units": "1[m]+1[s]",
            "undefined": "undefined_variable"}.get(case, "1+1")
    operation = "validate.boundary_conditions" if case == "empty" else "validate.expressions"
    body = {"rules": RULES} if case == "empty" else {"expressions": [expr]}
    result = asyncio.run(server.call_tool(operation, dict(body, execution=execution))).structuredContent
    if expected == "UNKNOWN":
        assert lookups == ["m", "m"]
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN", result
        assert daemon.store.list_jobs(status="UNKNOWN").total == 1
        return
    assert result["success"] is (expected in {"PASS", "UNVERIFIED"}), result
    data = result["data"]
    assert data["status"] == expected, data
    assert data["execution_state_unknown"] is False
    if expected == "UNVERIFIED":
        assert data["domain_outcome"]["status_token"] == expected
        assert "unrecognised_status_token" not in data["domain_outcome"]["details"]
    assert data["physical_validation_status"] == "UNVERIFIED"
    if case == "empty":
        assert len(data["findings"]) == 4
        assert all(f["status"] == expected for f in data["findings"])
    else:
        assert data["numerical_verification_status"] == expected
        assert evaluations == ([expr] if case in {"healthy", "undefined"} else [])
        if case == "caller":
            assert data["findings"][0]["source"] == "caller_only"


@pytest.mark.parametrize("field", ["project_id", "session_id", "idempotency_key"])
def test_code_identity_before_admission(public_stack, field):
    daemon, _, _, execution, _ = public_stack
    before = daemon.store.list_jobs().total
    for route in ("code.inspect_run", "code_compile_java", "code.execute_java", "registry_call", "operation_call"):
        body = {field: "different"}
        if route in {"registry_call", "operation_call"}:
            body = {"operation_id": "code.describe_java", "arguments": body}
        reply = daemon.dispatch(dict(operation=route, arguments=body, execution=execution))
        assert reply["error"]["code"] == "INVALID_REQUEST", reply
        with pytest.raises(ExecutionContractError) as error:
            daemon.backend.invoke(route, body, execution, "test", lambda event: None)
        assert error.value.code == "INVALID_REQUEST"
    assert daemon.store.list_jobs().total == before


def offline(rows, rule=CONFLICT, scope=None):
    result = validate_boundary_conditions(None, "m", {
        "rules": [rule], "scope": scope, "boundary_data": {"boundaries": rows},
    })
    assert result["physical_validation_status"] == "UNVERIFIED"
    return result["findings"][0]


@pytest.mark.parametrize("rule,kind", [
    ("bc.temperature", "TemperatureBoundary"), ("bc.thermal_insulation", "ThermalInsulation"),
    ("bc.temperature_inflow", "TemperatureInflow"),
])
def test_required_boundary(rule, kind):
    row = {"tag": "bc1", "type": kind, "entities": [1]}
    assert offline([row], rule)["status"] == "PASS"
    assert offline([dict(row, entities=[])], rule)["status"] == "FAIL"
    assert offline([dict(row, entities=None)], rule)["status"] == "UNVERIFIED"
    other = "Temperature" if rule != "bc.temperature" else "TemperatureInflow"
    assert offline([dict(row, type=other)], rule)["status"] == "FAIL"
    assert offline([], rule)["status"] == "UNVERIFIED"


@pytest.mark.parametrize("tag", ["temp1", "ins1", "inflow1"])
def test_explicit_heat_flux_overrides_boundary_tag(tag):
    row = {"type": "HeatFluxBoundary", "tag": tag, "physics_tag": "ht", "entities": [1]}
    for rule in RULES[1:]:
        assert offline([row], rule, {"physics": "ht"})["status"] == "FAIL"
    assert offline([row], CONFLICT, {"physics": "ht"})["status"] == "UNVERIFIED"


def test_boundary_namespaces_and_scope():
    first = dict(component_tag="c1", geom_tag="g1", physics_tag="ht", entity_dim=2,
                 tag="temp1", entities=[1, 1])
    assert offline([])["reason"] == "no_matching_features_in_scope"
    assert offline([])["features_checked"] == []
    assert offline([first, dict(first, tag="temp2")])["status"] == "FAIL"
    for field, value in (("component_tag", "c2"), ("geom_tag", "g2"), ("entity_dim", 1)):
        other = dict(first, tag="temp2", **{field: value})
        assert offline([first, other])["status"] == "PASS"
        assert offline([first, other], scope={field: value})["features_checked"] == ["temp2"]
    assert offline([first], scope={"physics": "absent"})["status"] == "UNVERIFIED"
    assert offline([first], scope="ht")["status"] == "PASS"


@pytest.mark.parametrize("metadata", [
    {"type": "", "feature_type": "HeatFluxBoundary"},
    {"type": ""}, {"type": "   "}, {"type": None}, {"feature_type": 42},
    {"type": "HeatFluxBoundary", "feature_type": "TemperatureBoundary"},
])
def test_offline_explicit_metadata_prevents_tag_fallback(metadata):
    finding = offline([dict(metadata, tag="temp1", entities=[1])], "bc.temperature")
    assert finding["status"] == "FAIL"
    assert finding["features_checked"] == []


def live_model():
    selection = SimpleNamespace(inputDimension=lambda: 2, entities=lambda: [1])
    feature = SimpleNamespace(selection=lambda: selection, getType=lambda: "Temperature")
    physics = SimpleNamespace(geom=lambda: "geom1",
                              feature=lambda *args: feature if args else SimpleNamespace(tags=lambda: ["temp1"]))
    parent = SimpleNamespace(physics=lambda *args: physics if args else SimpleNamespace(tags=lambda: ["ht"]))
    model = SimpleNamespace(component=lambda *args: parent if args else SimpleNamespace(tags=lambda: ["c1", "c2"]))
    return SimpleNamespace(model=lambda tag: model), parent, physics, selection


@pytest.mark.parametrize("raw_type", [None, "   ", 42])
@pytest.mark.parametrize("with_valid", [False, True])
def test_live_unavailable_type_blocks_pass(raw_type, with_valid):
    worker, _, physics, selection = live_model()
    features = {"temp_unknown" if with_valid else "temp1": physics.feature("temp1")}
    next(iter(features.values())).getType = lambda: raw_type
    if with_valid:
        features["temp_ok"] = SimpleNamespace(selection=lambda: selection, getType=lambda: "TemperatureBoundary")
    physics.feature = lambda *args: features[args[0]] if args else SimpleNamespace(tags=lambda: list(features))
    result = validate_boundary_conditions(worker, "m", {
        "scope": {"component": "c2"}, "rules": [CONFLICT, "bc.temperature"],
    })
    assert result["status"] == "UNVERIFIED"
    assert len(result["findings"]) == 2
    for finding in result["findings"]:
        assert finding["status"] == "UNVERIFIED"
        assert finding["reason"] == "unavailable_feature_type"
        assert finding["features_checked"] == (["temp_ok"] if with_valid else [])


def test_live_component_scope_and_missing_rule():
    worker, _, _, _ = live_model()
    result = validate_boundary_conditions(worker, "m", {"rules": [CONFLICT]})
    assert result["status"] == "PASS"
    assert len(result["findings"][0]["features_checked"]) == 2
    scope = dict(component="c2", geometry="geom1", dimension=2, physics="ht")
    result = validate_boundary_conditions(worker, "m", {"scope": scope, "rules": RULES})
    assert [f["status"] for f in result["findings"]] == ["PASS", "PASS", "FAIL", "FAIL"]
    assert result["findings"][0]["features_checked"] == ["temp1"]
    scope["dimension"] = 1
    result = validate_boundary_conditions(worker, "m", {"scope": scope, "rules": RULES})
    assert result["status"] == "UNVERIFIED"


@pytest.mark.parametrize("index,method", list(enumerate(["model", "physics", "feature", "entities"])))
def test_boundary_unknown(index, method):
    nodes = live_model()
    setattr(nodes[index], method, unknown)
    with pytest.raises(ExecutionContractError) as error:
        validate_boundary_conditions(nodes[0], "m", {"rules": RULES})
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert error.value.stage == "post_dispatch"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), "7.5", True])
def test_nonfinite_or_invalid_number(bad):
    worker = SimpleNamespace(model=lambda tag: SimpleNamespace(param=lambda: SimpleNamespace(evaluate=lambda expr: bad)))
    for expr in ({"value": bad}, "x"):
        assert validate_expressions(worker, "m", {"expressions": [expr]})["status"] == "FAIL"


@pytest.mark.parametrize("state_unknown", [False, True])
def test_expression_worker_failure_state(state_unknown):
    def evaluate(expr):
        raise JavaWorkerError("Unknown_model_parameter", reply={"failure": {
            "code": "ENGINE_CALL_FAILED", "execution_state_unknown": state_unknown,
        }})

    worker = SimpleNamespace(model=lambda tag: SimpleNamespace(param=lambda: SimpleNamespace(evaluate=evaluate)))
    arguments = {"expressions": [{"name": "missing", "expr": "missing_var_xyz"}], "context": {}}
    if state_unknown:
        with pytest.raises(ExecutionContractError) as caught:
            validate_expressions(worker, "m", arguments)
        assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    else:
        result = validate_expressions(worker, "m", arguments)
        assert result["status"] == result["findings"][0]["status"] == "FAIL"
        assert result["findings"][0]["reason"].startswith("Engine evaluate failed")


def test_u09_expression_evidence():
    param = SimpleNamespace(evaluate=lambda expr: {"w0*2": 0.004}[expr])
    worker = SimpleNamespace(model=lambda tag: SimpleNamespace(param=lambda: param))
    for item, status in [({"name": "double", "expr": "w0*2"}, "PASS"),
                         ({"name": "ext", "value": 7.5}, "UNVERIFIED")]:
        result = validate_expressions(worker, "m", {"expressions": [item], "context": {}})
        assert result["status"] == result["findings"][0]["status"] == status


def test_expression_units_and_mixed_evidence():
    param = SimpleNamespace(evaluate=lambda expr: 1.0)
    worker = SimpleNamespace(model=lambda tag: SimpleNamespace(param=lambda: param))
    for key in ("expected_unit", "unit", "units", "check_units"):
        result = validate_expressions(worker, "m", {"expressions": ["x"], "context": {key: "m"}})
        assert result["status"] == result["findings"][0]["unit_check"] == "UNVERIFIED"
    assert validate_expressions(worker, "m", {"expressions": ["1[m]+1[s]"]})["status"] == "UNVERIFIED"
    param.evaluateUnit = lambda expr: "m"
    result = validate_expressions(worker, "m", {"expressions": [{"expr": "x", "unit": "m"}, {"value": 1}]})
    assert result["findings"][0]["unit_check"] == "PASS"
    assert result["numerical_verification_status"] == "UNVERIFIED"
    result = validate_expressions(None, "m", {"expressions": ["x", "1+"]})
    assert result["status"] == "FAIL"
    assert result["findings"][0]["reason"] == "syntax_only_no_model"


@pytest.mark.parametrize("site", ["client", "model"])
def test_lookup_unknown_and_unavailable(site):
    worker = SimpleNamespace()
    setattr(worker, site, unknown)
    with pytest.raises(ExecutionContractError) as error:
        validate_expressions(worker, "m", {"expressions": ["x"]})
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert error.value.stage == "post_dispatch"
    assert error.value.details == {"model_tag": "m", "cause_type": "ExecutionContractError"}

    def unavailable(*args):
        raise RuntimeError("offline")

    setattr(worker, site, unavailable)
    result = validate_expressions(worker, "m", {"expressions": ["x"]})
    assert result["status"] == "UNVERIFIED"
    assert result["findings"][0]["unavailable_reason"].startswith("model_lookup_failed")
