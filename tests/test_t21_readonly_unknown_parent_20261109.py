"""T21 read-only Pair reports must not hide or dispatch behind Worker UNKNOWN.

The adapter is real, the endpoints are disposable fakes. JavaWorkerTimeout is
constructed locally; no sockets, Worker, or COMSOL process are started. This
fault model does not prove that an actual COMSOL getter times out.
"""
from __future__ import annotations

import pytest

from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._java_worker import JavaWorkerError, JavaWorkerTimeout
from tests.test_t21_pair_selection_20261108 import (
    FLocalSel,
    FPairNode,
    create_pair,
    inspect_pair,
    pair_path,
    pair_world,
)


def _timeout() -> JavaWorkerTimeout:
    return JavaWorkerTimeout(
        "synthetic RPC timeout; worker request may still be executing",
        reply={"status": "UNKNOWN", "execution_state_unknown": True,
               "request_id": "synthetic-pair-read-timeout"},
    )


def _is_unknown(outcome: object) -> bool:
    if isinstance(outcome, ExecutionContractError):
        return outcome.code == "EXECUTION_STATE_UNKNOWN"
    if isinstance(outcome, JavaWorkerError):
        return outcome.execution_state_unknown
    if isinstance(outcome, dict):
        return outcome.get("execution_state_unknown") is True or outcome.get("status") == "EXECUTION_STATE_UNKNOWN"
    return False


@pytest.mark.parametrize("action", ["inspect", "list"])
@pytest.mark.parametrize("fault", ["getType", "label", "named"])
def test_pair_read_worker_unknown_stops_later_dispatch_and_surfaces(action, fault, monkeypatch):
    worker, _, comp, _, _ = pair_world()
    trace: list[str] = []

    class Selection(FLocalSel):
        def named(self, *args):
            trace.append("named")
            if fault == "named" and not args:
                trace.append("UNKNOWN")
                raise _timeout()
            return super().named(*args)

    class Pair(FPairNode):
        def getType(self):
            trace.append("getType")
            if fault == "getType":
                trace.append("UNKNOWN")
                raise _timeout()
            return super().getType()

        def label(self, *args):
            trace.append("label")
            if fault == "label" and not args:
                trace.append("UNKNOWN")
                raise _timeout()
            return super().label(*args)

        def source(self):
            trace.append("source")
            return super().source()

        def destination(self):
            trace.append("destination")
            return super().destination()

    pairs = comp.collections["pair"]
    pairs.items["pairA"] = Pair(tag="pairA", type_id="Contact", source_selection=Selection(None))
    pairs.items["pairB"] = Pair(tag="pairB", type_id="Contact")
    original_get = pairs.get

    def traced_get(tag):
        if tag == "pairB":
            trace.append("get_pairB")
        return original_get(tag)

    monkeypatch.setattr(pairs, "get", traced_get)
    try:
        outcome = (inspect_pair(worker, pair_path("pairA")) if action == "inspect" else
                   create_pair(worker, {"action": "list", "component": "comp1"}))
    except (ExecutionContractError, JavaWorkerError) as exc:
        outcome = exc

    assert "UNKNOWN" in trace, (action, fault, trace)
    assert trace[trace.index("UNKNOWN") + 1:] == [], (action, fault, trace)
    assert _is_unknown(outcome), (action, fault, outcome)


@pytest.mark.parametrize("action", ["inspect", "list"])
def test_pair_read_optional_method_rejected_remains_lenient(action):
    worker, _, comp, _, _ = pair_world()

    class RejectedLabel(FPairNode):
        def label(self, *args):
            raise ExecutionContractError("METHOD_REJECTED", "synthetic optional getter rejection")

    comp.collections["pair"].items["pairA"] = RejectedLabel(tag="pairA", type_id="Contact")
    result = (inspect_pair(worker, pair_path("pairA")) if action == "inspect" else
              create_pair(worker, {"action": "list", "component": "comp1"}))
    row = result if action == "inspect" else result["pairs"][0]
    assert row["label"] is None
    assert row["source"]["available"] is True
    assert row["destination"]["available"] is True


@pytest.mark.parametrize("action", ["inspect", "list"])
@pytest.mark.parametrize("unknown", [False, True])
def test_pair_dynamic_type_is_single_dispatch(action, unknown):
    worker, _, comp, _, _ = pair_world()
    trace = []
    target = FPairNode(tag="pairA", type_id="Contact")

    class PairProxy:
        def __getattr__(self, name):
            def invoke(*args):
                trace.append(name)
                if name == "type":
                    assert not args
                    if unknown:
                        raise _timeout()
                    return "Identity"
                return getattr(target, name)(*args)
            return invoke

    pairs = comp.collections["pair"]
    pairs.items["pairA"] = PairProxy()
    pairs.items["pairB"] = PairProxy()
    result = (inspect_pair(worker, pair_path("pairA")) if action == "inspect" else
              create_pair(worker, {"action": "list", "component": "comp1"}))
    if unknown:
        assert trace == ["type"]
        assert result["execution_state_unknown"] is True
        assert result["failed"][0]["probe"] == "type"
        assert result["partial_change"] is False
        if action == "list":
            assert result["readback"]["tags"] == ["pairA"]
        return
    rows = result["pairs"] if action == "list" else [result]
    assert trace == ["type", "label", "isActive", "source", "destination"] * len(rows)
    assert len(rows) == (2 if action == "list" else 1)
    for row in rows:
        assert row["type_id"] == "Identity"
        assert "pair_type" not in row["unavailable"]
        assert row["source"]["available"] and row["destination"]["available"]


def _dynamic_pair_world(kind):
    worker, _, comp, _, _ = pair_world()
    pairs = comp.collections["pair"]
    trace = []
    target = FPairNode(tag="pair1", type_id="Identity")

    class PairProxy:
        def __getattr__(self, name):
            def invoke(*args):
                trace.append(name)
                if name != "type":
                    return getattr(target, name)(*args)
                assert not args
                if isinstance(kind, Exception):
                    raise kind
                return kind
            return invoke

    pairs.factory = lambda *_: PairProxy()
    return worker, pairs, trace


@pytest.mark.parametrize("kind", ["Identity", "Contact"])
def test_pair_dynamic_create_conflict_and_remove(kind):
    worker, pairs, trace = _dynamic_pair_world(kind)
    body = {"action": "create", "component": "comp1", "tag": "pair1",
            "definition": {"type": kind, "geometry": "geom1"}}
    result = create_pair(worker, body)
    assert result["created"] and result["type_readback"] == kind
    assert "pair_type" not in result["unavailable"]
    assert result["ok"] and all(result["selection"][side]["available"] for side in ("source", "destination"))
    assert trace == ["type", "source", "destination"]
    trace.clear()
    for requested, code in ((kind, "TAG_CONFLICT"), ("GeneralContact", "TYPE_CONFLICT")):
        with pytest.raises(ExecutionContractError) as caught:
            create_pair(worker, {**body, "definition": {"type": requested}})
        assert caught.value.code == code
    assert trace == ["type"] * 2
    assert pairs.mutation_calls() == [("create", ("pair1", kind, "geom1"))]
    removed = create_pair(worker, {"action": "remove", "path": pair_path()})
    assert removed["removed"] and removed["type_id"] == kind
    assert trace == ["type"] * 3 and "pair1" not in pairs.items


@pytest.mark.parametrize("fault", ["timeout", "rejected", "null", "mismatch"])
def test_created_pair_type_failure_fences_both_sides(fault):
    from comsol_mcp._g3_ops import dispatch

    kind = {"timeout": _timeout(), "rejected": ExecutionContractError("METHOD_REJECTED", "fixture"),
            "null": None, "mismatch": "Contact"}[fault]
    worker, pairs, trace = _dynamic_pair_world(kind)
    result = dispatch("definition.pair_manage", worker, "Model", {
        "action": "create", "component": "comp1", "tag": "pair1",
        "definition": {"type": "Identity",
                       "source": {"kind": "named", "component": "comp1", "tag": "sel1"},
                       "destination": {"kind": "named", "component": "comp1", "tag": "sel2"}}})
    assert result["created"] and result["partial_change"] and not result["ok"]
    assert result["execution_state_unknown"] and result["status"] == "EXECUTION_STATE_UNKNOWN"
    assert result["applied"] == [{"stage": "create", "tag": "pair1", "path": pair_path()}]
    assert result["failed"][0]["mutation_issued"] and result["failed"][0]["probe"] == "type"
    assert [x["side"] for x in result["not_executed"]] == ["source", "destination"]
    assert trace == ["type"] and list(pairs.items) == ["pair1"]
    assert pairs.calls[-1] == ("get", ("pair1",))


@pytest.mark.parametrize("action", ["create", "remove"])
def test_existing_pair_unknown_never_mutates(action):
    worker, pairs, trace = _dynamic_pair_world(_timeout())
    pairs.items["pair1"] = pairs.factory()
    body = ({"action": "remove", "path": pair_path()} if action == "remove" else
            {"action": "create", "component": "comp1", "tag": "pair1",
             "definition": {"type": "Identity"}})
    with pytest.raises(ExecutionContractError) as caught:
        create_pair(worker, body)
    assert caught.value.code == "EXECUTION_STATE_UNKNOWN"
    assert trace == ["type"] and not pairs.mutation_calls()


def test_managed_pair_type_timeout_after_create_is_unknown():
    from comsol_mcp._managed_backend import ManagedBackend

    worker, pairs, trace = _dynamic_pair_world(_timeout())
    outcome = ManagedBackend._dispatch_with_witness(
        "definition.pair_manage",
        lambda: create_pair(worker, {"action": "create", "component": "comp1", "tag": "pair1",
                                     "definition": {"type": "Identity"}}),
        effect="write",
    )
    assert trace == ["type"] and "pair1" in pairs.items
    assert not outcome["success"] and outcome["execution_state_unknown"]
    assert outcome["domain_state"] == "unknown" and outcome["partial_change"]
    assert outcome["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
