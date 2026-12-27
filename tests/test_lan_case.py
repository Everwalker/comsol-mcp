"""Offline call contracts only. No COMSOL runtime."""
import json
from pathlib import Path

import pytest

from tools import lan_case


@pytest.fixture
def call():
    catalog = Path(__file__).parents[1] / "comsol_mcp/data/g2/02_ACTION_CATALOG.json"
    schemas = {op["operation_id"]: op["input_schema"]
               for op in json.loads(catalog.read_text(encoding="utf8"))["operations"]}
    common = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key"}

    def invoke(op, args):
        schema = schemas[op]
        assert not (args.keys() - schema["properties"].keys())
        assert not (set(schema["required"]) - common - args.keys())
        invoke.calls.append((op, args))
        if op == "parameter.set":
            invoke.hot = int(args["parameters"][0]["expression"].split("[")[0])
        if op == "parameter.get":
            return {"parameters": [{"name": "Thot", "expression": f"{invoke.hot}[K]",
                                    "evaluated": {"kind": "float64", "shape": [], "data": invoke.hot}}]}
        if op == "study.run":
            return {"computation_timestamp_changed": True}
        if op == "dataset.list":
            return {"datasets": [{"tag": invoke.tag, "solution": "sol1", "type_id": "Solution",
                                  "path": {"segments": [{"collection": "dataset", "tag": invoke.tag}]}}]}
        if op == "result.at_points":
            assert args["spec"]["solution"]["dataset"] == invoke.tag
            return {"points": args["points"], "status": {"ok": True}, "is_complex": False,
                    "dataset": invoke.tag, "solution": "sol1", "dataset_binding": {"binding_complete": True},
                    "coordinate_readback": {"status": "VERIFIED", "unit": "m"},
                    "feature_readback": {"data_status": "VERIFIED", "data": invoke.tag},
                    "expressions": ["T"], "expression_units": {"T": "K"},
                    "field_array": {} if invoke.outer else None,
                    "values": [[[invoke.values]]] if invoke.outer else [[invoke.values]]}
        if op == "plot.render":
            return {"dataset": invoke.tag, "solution": "sol1", "binding_complete": True,
                    "format": "png", "sha256": "a" * 64, "byte_size": 100}
        return {}

    invoke.calls = []
    invoke.tag = "dset1"
    invoke.hot = 400
    invoke.outer = False
    invoke.values = [320, 350, 380] * 2
    return invoke


def test_contracts(call):
    result = lan_case.build(call)
    assert [p["expression"] for p in result["parameters"]] == ["350[K]", "400[K]"]
    assert [a["selection"]["entities"] for op, a in call.calls if op == "physics.selection_set"] == [[1], [4]]
    lan_case.solve(call)
    assert lan_case.check(call)["max_error_K"] == 0
    call.tag, call.outer = "reopened", True
    assert lan_case.check(call)["dataset"] == "reopened"
    assert sum(op == "study.run" for op, _ in call.calls) == 1
    paths = {lan_case.render(call)["destination"] for _ in range(2)}
    assert len(paths) == 2
    assert all(Path(p).name == p and p.endswith(".png") for p in paths)


@pytest.mark.parametrize("bad", [float("nan"), 320.11, 380])
def test_reject_wrong_result(call, bad):
    call.values[0] = bad
    with pytest.raises(ValueError):
        lan_case.check(call)


def test_reject_stale_parameter(call):
    call.hot = 350
    with pytest.raises(ValueError, match="Thot"):
        lan_case.check(call)


def test_never_retry_uncertain_solve():
    calls = []

    def timeout(op, args):
        calls.append(op)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        lan_case.solve(timeout)
    assert calls == ["study.run"]
