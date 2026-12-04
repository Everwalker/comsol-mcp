"""R38-7 regressions for leases through the real PersistentJavaWorker proxy path.

The transport is deterministic and in-process; it never starts a Worker or
contacts COMSOL. It allocates canonical UUIDs for returned objects and interns
the protected Model root by object identity, matching the Worker behavior.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from comsol_mcp import _g3_ops, _g3_results as results
from comsol_mcp._ephemeral_result_ticket import current_scope
from comsol_mcp._execution_contract import (
    ExecutionContractError,
    SessionLedger,
    model_ref_from_mapping,
)
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._java_worker import (
    JavaWorkerError,
    JavaWorkerPaths,
    PersistentJavaWorker,
    RemoteJava,
    handle_lease,
)
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._model_ops import (
    EvaluationStateUnknownError,
    NumericalCleanupError,
    _temporary_numerical_feature,
    temporary_node_inventory,
)
from comsol_mcp._operation_store import OperationStore
from tests import test_fix14_evalpoint as evalpoint
from tests import test_g3_results as result_fixtures


_GENERATION = 71
_ROOT_TYPE = "com.comsol.model.Model"
_OWNED_WORKER_PID = 23998
_OWNED_COMSOL_PID = 23997
_OWNED_SERVER_ENDPOINT = "127.0.0.1:56388"
_HANDLE_ID = re.compile(r"h-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_REQUEST_ID = re.compile(r"wrk-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")


class _CorrelatedTransport:
    """A Worker-side object table behind the production submit/proxy code."""

    def __init__(self, worker: PersistentJavaWorker, tree: Any, *,
                 release_mode: str = "valid", unknown_method: str | None = None,
                 remove_admission_mode: str | None = None) -> None:
        self.worker = worker
        self.tree = tree
        self.release_mode = release_mode
        self.unknown_method = unknown_method
        self.unknown_sent = False
        # Mirrors the real PersistentComsolWorker.java conditional-removal
        # admission refusals, which place post_dispatch and
        # execution_state_unknown only inside the nested failure mapping.
        self.remove_admission_mode = remove_admission_mode
        self.allowed_methods = evalpoint._fix145c_worker_methods()
        self.dispatcher = evalpoint._Fix145CStrictRemoteJavaWorker(tree.model, self.allowed_methods)
        self.model_objects = {"Model": tree.model}
        self._root_handles_by_identity: dict[int, tuple[Any, str]] = {}
        self.live: dict[str, tuple[str, Any]] = {}
        self.allocations: list[dict[str, Any]] = []
        self.model_requests: list[str] = []
        self.model_return_handles: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.release_frames: list[dict[str, Any]] = []

    def _new_handle(self, value: Any, request_id: str, *, java_type: str | None = None) -> dict[str, Any]:
        resolved_type = java_type or self.dispatcher._handle_type(value)
        if resolved_type == _ROOT_TYPE:
            cached = self._root_handles_by_identity.get(id(value))
            if cached is not None and cached[0] is value and cached[1] in self.live:
                return {"$worker_handle": cached[1], "generation": _GENERATION,
                        "java_type": _ROOT_TYPE}
        handle = f"h-{uuid.uuid4()}"
        assert _HANDLE_ID.fullmatch(handle)
        self.live[handle] = (resolved_type, value)
        self.allocations.append({"handle": handle, "java_type": resolved_type,
                                 "request_id": request_id})
        if resolved_type == _ROOT_TYPE:
            self._root_handles_by_identity[id(value)] = (value, handle)
        return {"$worker_handle": handle, "generation": _GENERATION,
                "java_type": resolved_type}

    def replace_model(self, tag: str) -> Any:
        prior = self.model_objects[tag]
        replacement = evalpoint.fixtures.FModel(
            tag=tag, type_id="Model", props=dict(prior.props),
            collections=prior.collections,
        )
        self.model_objects[tag] = replacement
        self.tree.model = replacement
        self.dispatcher.model_object = replacement
        return replacement

    def _encode(self, value: Any, request_id: str) -> Any:
        if value is None or type(value) in (str, bytes, bytearray, bool, int, float):
            return value
        if isinstance(value, Mapping):
            return {str(key): self._encode(child, request_id)
                    for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._encode(child, request_id) for child in value]
        return self._new_handle(value, request_id)

    def counts(self) -> dict[str, int]:
        roots = sum(java_type == _ROOT_TYPE for java_type, _ in self.live.values())
        return {"retained_total": len(self.live), "retained_roots": roots,
                "retained_nonroot": len(self.live) - roots}

    def request(self, body: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        kind = body.get("type")
        request_id = body.get("request_id")
        assert isinstance(kind, str) and isinstance(request_id, str) and request_id
        self.worker.__dict__.setdefault("_submitted_request_types", {})[request_id] = kind
        context = getattr(self.worker._operation_context, "value", None)
        operation_id = context[0] if isinstance(context, tuple) and context else None
        audit = {"body": dict(body), "operation_id": operation_id,
                 "reply": None}
        self.requests.append(audit)

        if kind == "model":
            tag = body.get("tag")
            assert isinstance(tag, str) and tag
            self.model_requests.append(tag)
            root = self.model_objects[tag]
            result = self._new_handle(root, request_id, java_type=_ROOT_TYPE)
            self.model_return_handles.append(result["$worker_handle"])
            reply = self._reply(body, result=result)
        elif kind == "call":
            handle = body.get("handle")
            entry = self.live.get(handle) if isinstance(handle, str) else None
            if entry is None or body.get("generation") != _GENERATION:
                reply = self._failure(body, "STALE_WORKER_HANDLE", "unknown synthetic receiver")
            elif (self.unknown_method == body.get("method") and not self.unknown_sent):
                self.unknown_sent = True
                reply = self._failure(body, "EXECUTION_STATE_UNKNOWN",
                                      "synthetic correlated UNKNOWN after dispatch",
                                      unknown=True)
            else:
                try:
                    value = self.dispatcher._dispatch(
                        str(body.get("method")), entry[1], body.get("args", []),
                    )
                    reply = self._reply(body, result=self._encode(value, request_id))
                except BaseException as exc:
                    reply = self._failure(
                        body, getattr(exc, "code", "ENGINE_CALL_FAILED"), str(exc),
                        unknown=(getattr(exc, "execution_state_unknown", False) is True),
                    )
        elif kind == "modelutil":
            method = body.get("method")
            if method == "tags":
                result = list(body.get("tags", []))
            elif method == "getComsolVersion":
                result = "synthetic"
            else:
                reply = self._failure(body, "API_UNSUPPORTED", f"unsupported modelutil method {method!r}")
                return self._finish(body, audit, reply)
            reply = self._reply(body, result=result)
        elif kind == "g2_entity_identity":
            left_handle = body.get("left_handle")
            right_handle = body.get("right_handle")
            left = self.live.get(left_handle) if type(left_handle) is str else None
            right = self.live.get(right_handle) if type(right_handle) is str else None
            if type(body.get("generation")) is not int or body.get("generation") != _GENERATION:
                reply = self._failure(body, "STALE_WORKER_HANDLE", "synthetic identity generation is stale")
            elif left is None or right is None:
                reply = self._failure(body, "UNKNOWN_WORKER_HANDLE", "synthetic identity handle is unavailable")
            else:
                reply = self._reply(body, result={
                    "same_reference": left[1] is right[1],
                    "generation": _GENERATION,
                    "identity_scope": "java_reference_identity",
                })
        elif kind == "g2_remove_if_same_entity":
            if self.remove_admission_mode == "busy":
                return self._finish(body, audit, self._admission_refusal(
                    body, "ENGINE_BUSY",
                    "other Worker requests are queued or running; "
                    "no entity removal was attempted",
                    {"unsettled_request_count": 1, "post_dispatch": False,
                     "execution_state_unknown": False, "safe_retry": True},
                ))
            if self.remove_admission_mode == "unknown":
                return self._finish(body, audit, self._admission_refusal(
                    body, "EXECUTION_STATE_UNKNOWN",
                    "another Worker request has an unresolved outcome; "
                    "conditional entity removal is blocked",
                    {"unresolved_request_count": 1, "post_dispatch": False,
                     "execution_state_unknown": True, "safe_retry": False},
                ))
            if self.remove_admission_mode in {"contradiction", "nonbool"}:
                refusal = self._admission_refusal(
                    body, "ENGINE_BUSY",
                    "other Worker requests are queued or running; "
                    "no entity removal was attempted",
                    {"unsettled_request_count": 1, "post_dispatch": False,
                     "execution_state_unknown": False, "safe_retry": True},
                )
                if self.remove_admission_mode == "contradiction":
                    refusal["post_dispatch"] = True
                else:
                    refusal["failure"]["post_dispatch"] = 0
                return self._finish(body, audit, refusal)
            if self.remove_admission_mode == "unknown_code":
                return self._finish(body, audit, self._admission_refusal(
                    body, "WORKER_REPLY_UNKNOWN",
                    "unknown-family outcome code with contradictory false markers",
                    {"unsettled_request_count": 1, "post_dispatch": False,
                     "execution_state_unknown": False, "safe_retry": True},
                ))
            collection_handle = body.get("collection_handle")
            expected_handle = body.get("expected_handle")
            collection_entry = (self.live.get(collection_handle)
                                if type(collection_handle) is str else None)
            expected_entry = (self.live.get(expected_handle)
                              if type(expected_handle) is str else None)
            tag = body.get("tag")
            if type(body.get("generation")) is not int or body.get("generation") != _GENERATION:
                reply = self._failure(body, "STALE_WORKER_HANDLE",
                                      "synthetic conditional-remove generation is stale")
            elif collection_entry is None or expected_entry is None:
                reply = self._failure(body, "UNKNOWN_WORKER_HANDLE",
                                      "synthetic conditional-remove handle is unavailable")
            elif type(tag) is not str or not tag:
                reply = self._failure(body, "INVALID_REQUEST",
                                      "synthetic conditional removal requires an exact tag")
            else:
                collection = collection_entry[1]
                expected = expected_entry[1]
                items = getattr(collection, "items", None)
                if not isinstance(items, dict):
                    reply = self._failure(body, "API_UNSUPPORTED",
                                          "synthetic collection does not expose its fixture item table")
                elif tag not in items:
                    reply = self._reply(body, result={
                        "removed": False,
                        "tag_absent_after_remove": False,
                        "generation": _GENERATION,
                        "replaced": False,
                        "exclusion_scope": "worker_request_admission_lock",
                        "cross_client_cas": False,
                    })
                elif items[tag] is not expected:
                    reply = self._reply(body, result={
                        "removed": False,
                        "tag_absent_after_remove": False,
                        "generation": _GENERATION,
                        "replaced": True,
                        "exclusion_scope": "worker_request_admission_lock",
                        "cross_client_cas": False,
                    })
                else:
                    try:
                        collection.remove(tag)
                    except BaseException as exc:
                        reply = self._failure(
                            body, getattr(exc, "code", "ENGINE_CALL_FAILED"), str(exc),
                            unknown=(getattr(exc, "execution_state_unknown", False) is True),
                        )
                    else:
                        removed = tag not in items
                        reply = self._reply(body, result={
                            "removed": removed,
                            "tag_absent_after_remove": removed,
                            "generation": _GENERATION,
                            "replaced": tag in items and items[tag] is not expected,
                            "exclusion_scope": "worker_request_admission_lock",
                            "cross_client_cas": False,
                        })
        elif kind == "g2_release_handles":
            handles = body.get("handles")
            assert isinstance(handles, list)
            root_ids = {handle for handle, (java_type, _) in self.live.items()
                        if java_type == _ROOT_TYPE}
            ticket_scope = current_scope()
            self.release_frames.append({
                "body": dict(body), "root_ids_at_release": set(root_ids),
                "ticket_scope": ticket_scope,
                "reply": None,
                "ticket_rows_before_reply": (list(ticket_scope.rows)
                                             if ticket_scope is not None else []),
            })
            assert all(_HANDLE_ID.fullmatch(handle) for handle in handles)
            assert root_ids.isdisjoint(handles), "lease attempted to release a Model root"
            # Preflight releases are outside the result ticket.  Inject the
            # configured release fault only into the ticket's own receipt.
            ticket_release_mode = (self.release_mode
                                   if ticket_scope is not None or self.release_mode in {"busy", "unknown_direct"}
                                   else "valid")
            self.release_frames[-1]["requested_release_mode"] = self.release_mode
            self.release_frames[-1]["applied_release_mode"] = ticket_release_mode
            if ticket_release_mode == "busy":
                reply = {
                    "ok": False, "status": "FAILED", "type": body["type"],
                    "request_id": body["request_id"], "queued_at_ms": "1",
                    "started_at_ms": "", "completed_at_ms": "2",
                    "failure": {"code": "ENGINE_BUSY", "message": "release refused before dispatch",
                                "released_count": 0, "unsettled_request_count": 1,
                                "post_dispatch": False, "execution_state_unknown": False},
                }
            elif ticket_release_mode in {"unknown", "unknown_direct"}:
                reply = self._failure(body, "OUTCOME_UNKNOWN", "release receipt is UNKNOWN", unknown=True)
                reply["status"] = "UNKNOWN"
            elif ticket_release_mode == "mismatch":
                reply = self._reply(body, result={
                    "generation": _GENERATION,
                    "released_count": max(0, len(handles) - 1),
                })
            elif ticket_release_mode == "malformed":
                reply = self._reply(body, result={
                    "generation": _GENERATION,
                    "released_count": len(handles),
                    "unexpected": True,
                })
            else:
                for handle in handles:
                    entry = self.live.get(handle)
                    assert entry is not None and entry[0] != _ROOT_TYPE, (
                        "synthetic release handle was unavailable or a protected root",
                        handle, self.counts(),
                    )
                for handle in handles:
                    self.live.pop(handle)
                reply = self._reply(body, result={
                    "generation": _GENERATION, "released_count": len(handles),
                })
        else:
            reply = self._failure(body, "API_UNSUPPORTED", f"unsupported command {kind!r}")
        return self._finish(body, audit, reply)

    def _reply(self, body: Mapping[str, Any], *, result: Any) -> dict[str, Any]:
        return {"ok": True, "status": "SUCCEEDED", "type": body["type"],
                "request_id": body["request_id"], "result": result,
                "queued_at_ms": "1", "started_at_ms": "2", "completed_at_ms": "3"}

    def _admission_refusal(self, body: Mapping[str, Any], code: str, message: str,
                           extra: Mapping[str, Any]) -> dict[str, Any]:
        """One conditional-removal admission refusal in the exact Java shape."""
        failure = {"code": code, "message": message, "generation": _GENERATION,
                   "removed": False, "tag_absent_after_remove": False,
                   "replaced": False}
        failure.update(extra)
        return {"ok": False, "status": "FAILED", "type": body["type"],
                "request_id": body["request_id"], "queued_at_ms": "1",
                "started_at_ms": "", "completed_at_ms": "2", "failure": failure}

    def _failure(self, body: Mapping[str, Any], code: str, message: str, *,
                 unknown: bool = False) -> dict[str, Any]:
        failure = {"code": code, "message": message,
                   "execution_state_unknown": unknown}
        reply = {"ok": False, "status": "FAILED", "type": body["type"],
                 "request_id": body["request_id"], "failure": failure,
                 "execution_state_unknown": unknown}
        return reply

    def _finish(self, body: Mapping[str, Any], audit: dict[str, Any],
                reply: dict[str, Any]) -> dict[str, Any]:
        assert self.worker._validate_request_reply(body, reply), "fake response lost request attribution"
        self.worker._known_requests[str(body["request_id"])] = dict(reply)
        audit["reply"] = dict(reply)
        audit["counts_after_reply"] = self.counts()
        if body.get("type") == "g2_release_handles":
            frame = next(row for row in self.release_frames
                         if row["body"]["request_id"] == body["request_id"])
            frame["reply"] = dict(reply)
            frame["counts_after_reply"] = self.counts()
        return reply


def _worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: Any, *,
            release_mode: str = "valid", unknown_method: str | None = None,
            remove_admission_mode: str | None = None
            ) -> tuple[PersistentJavaWorker, _CorrelatedTransport]:
    worker = PersistentJavaWorker(
        JavaWorkerPaths(tmp_path / "no-comsol-runtime", tmp_path / "no-jdk",
                        project_root=tmp_path),
        state_dir=tmp_path / "worker-state",
    )
    worker._generation = _GENERATION
    worker._port = 32781
    transport = _CorrelatedTransport(
        worker, tree, release_mode=release_mode, unknown_method=unknown_method,
        remove_admission_mode=remove_admission_mode,
    )
    monkeypatch.setattr(worker, "_request", transport.request)
    runtime_metadata = {
        "pid": _OWNED_WORKER_PID,
        "generation": _GENERATION,
        "connected": True,
        "server": _OWNED_SERVER_ENDPOINT,
    }
    monkeypatch.setattr(worker, "runtime_metadata", lambda **_kwargs: dict(runtime_metadata))
    from comsol_mcp import _g2_isolation

    receipt = tmp_path / "synthetic-g2-owned-server-receipt.json"
    proof_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(_g2_isolation, "configured_receipt", lambda: receipt)

    def verify_owned_server(receipt_path: Any, *, endpoint: str, worker_pid: int,
                            **_kwargs: Any) -> dict[str, Any]:
        proof_calls.append({
            "receipt_path": receipt_path,
            "endpoint": endpoint,
            "worker_pid": worker_pid,
        })
        return {
            "verified": True,
            "receipt": str(receipt_path),
            "pid": _OWNED_COMSOL_PID,
            "endpoint": endpoint,
            "worker_pid": worker_pid,
            "established_client_pids": [worker_pid],
            "proof_scope": (
                "owned process identity + in-place RemoteAddrValve config + "
                "authenticated loopback API PASS + exact IPv4 loopback Worker peer"
            ),
        }

    monkeypatch.setattr(_g2_isolation, "verify_owned_server", verify_owned_server)
    worker._synthetic_owned_server_proof_calls = proof_calls
    return worker, transport


def _numerical_manage_case() -> tuple[Any, dict[str, Any]]:
    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    tree.numerical.items["check"] = evalpoint._Fix145CRemoteStandardFeature(
        "check", complex_mode=True, real=[[1.25]], imag=[[-0.5]],
    )
    body = {"action": "evaluate", "path": results._result_path("numerical", "check")}
    return tree, body


def _result_evaluate_case() -> tuple[Any, dict[str, Any]]:
    tree = evalpoint._cutpoint_tree()
    evalpoint._install_evalpoint(tree, real=[[291.41504074650055]], units=("K",))
    return tree, evalpoint._evalpoint_body(["T"], ["K"])


def _legacy_evaluation_case(operation: str) -> tuple[Any, dict[str, Any]]:
    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    if operation == "get_core_metrics":
        tree.solver.isInitialized = lambda *args: (
            tree.solver._guard("isInitialized", args) or True
        )
    tree.numerical.factory = lambda tag, *_args: evalpoint._Fix145CRemoteStandardFeature(
        tag, complex_mode=False, real=[[2.0]], imag=None,
    )
    if operation == "evaluate_expressions":
        body = {"expressions_json": json.dumps([
            {"name": "twice", "expression": "2"},
        ])}
    else:
        body = {"metrics_json": json.dumps([
            {"name": "twice", "expression": "2", "aggregate": "none"},
        ])}
    return tree, body


class _StableSnapshot:
    def model_snapshot(self, tag: str) -> dict[str, Any]:
        return {"model_tag": tag, "server_instance_id": "server",
                "external_event_counter": 0, "fingerprint": "stable"}


def _managed_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: Any,
                   *, registry: Mapping[str, Any] | None = None,
                   release_mode: str = "valid", unknown_method: str | None = None,
                   ticket_identity: bool = False):
    from comsol_mcp import _g3_ops as g3_ops

    monkeypatch.setattr(g3_ops, "REQUIRES_ISOLATION", frozenset())
    worker, transport = _worker(
        tmp_path, monkeypatch, tree, release_mode=release_mode,
        unknown_method=unknown_method,
    )
    service = ExecutionService(
        SessionLedger("session", "server"), _StableSnapshot(), project_root=tmp_path,
    )
    bound = service.bind_model("Model")
    ref = model_ref_from_mapping(bound["execution"]["model_ref"])
    backend = ManagedBackend(
        tmp_path / "managed-home", OperationStore(tmp_path / "operations.sqlite3"),
        service=service, worker=worker, registry=dict(registry or {}),
        project_root=tmp_path,
    )
    if ticket_identity:
        backend.worker_identity = {
            "connection_epoch": _GENERATION,
            "worker_instance_id": "r38-deterministic-worker",
            "server_instance_id": "server",
        }
    return service, ref, backend, worker, transport


def _managed_invoke(backend: ManagedBackend, service: ExecutionService, ref: Any,
                    operation: str, body: Mapping[str, Any], request_id: str,
                    operation_id: str, expected_revision: int | None = None) -> dict[str, Any]:
    state = service.ledger._state_for(ref)
    if expected_revision is None:
        expected_revision = state.revision
    assert expected_revision == state.revision
    return backend.invoke(
        operation, dict(body), {
            "project_id": "r38-project", "session_id": ref.session_id,
            "model_ref": ref.as_dict(), "expected_revision": expected_revision,
            "request_id": request_id,
        }, operation_id, lambda _event: None,
    )


def _assert_correlated(transport: _CorrelatedTransport) -> None:
    ids = [row["body"]["request_id"] for row in transport.requests]
    assert ids and len(ids) == len(set(ids))
    assert all(_REQUEST_ID.fullmatch(request_id) for request_id in ids)
    for row in transport.requests:
        body, reply = row["body"], row["reply"]
        assert reply["request_id"] == body["request_id"]
        assert reply["type"] == body["type"]
        assert transport.worker._known_requests[body["request_id"]] == reply
    handles = [row["handle"] for row in transport.allocations]
    assert all(_HANDLE_ID.fullmatch(handle) for handle in handles)
    assert len(handles) == len(set(handles)), "Worker handle UUIDs were reused"
    assert all(row["request_id"] in set(ids) for row in transport.allocations)
    assert all(handle in transport.live and transport.live[handle][0] == _ROOT_TYPE
               for handle in transport.model_return_handles), "a protected Model root was lost or mistyped"


def _assert_successful_release(transport: _CorrelatedTransport,
                               frame: Mapping[str, Any]) -> dict[str, Any]:
    audit = next(row for row in transport.requests
                 if row["body"]["request_id"] == frame["body"]["request_id"])
    reply = audit["reply"]
    assert reply["ok"] is True and reply["status"] == "SUCCEEDED"
    assert reply["result"] == {
        "generation": _GENERATION,
        "released_count": len(frame["body"]["handles"]),
    }
    return reply


def _contains_remote_java(value: Any) -> bool:
    if isinstance(value, RemoteJava):
        return True
    if isinstance(value, Mapping):
        return any(_contains_remote_java(child) for child in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_contains_remote_java(child) for child in value)
    return False


def _numeric_values(value: Any):
    if type(value) in (int, float):
        yield value
    elif isinstance(value, Mapping):
        for child in value.values():
            yield from _numeric_values(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _numeric_values(child)


def _assert_internal_request_ids_independent(
    transport: _CorrelatedTransport,
    caller_request_ids: set[str],
    caller_operation_ids: set[str] | None = None,
) -> None:
    internal_ids = {row["body"]["request_id"] for row in transport.requests}
    assert internal_ids.isdisjoint(caller_request_ids)
    assert internal_ids.isdisjoint(caller_operation_ids or set())
    assert all(_REQUEST_ID.fullmatch(request_id) for request_id in internal_ids)


@pytest.mark.parametrize(
    ("removed", "tag_absent", "replaced", "expected"),
    [
        (True, True, False, "removed"),
        (False, False, False, "missing"),
        (False, False, True, "replacement"),
    ],
)
def test_worker_cleanup_receipt_accepts_only_reviewed_outcomes(
    removed, tag_absent, replaced, expected,
):
    from comsol_mcp._model_ops import _worker_conditional_remove_outcome

    receipt = {
        "removed": removed,
        "tag_absent_after_remove": tag_absent,
        "replaced": replaced,
        "generation": _GENERATION,
        "exclusion_scope": "worker_request_admission_lock",
        "cross_client_cas": False,
    }
    assert _worker_conditional_remove_outcome(receipt, _GENERATION) == expected
    assert _worker_conditional_remove_outcome(
        {**receipt, "cross_client_cas": True}, _GENERATION
    ) is None
    assert _worker_conditional_remove_outcome(
        {**receipt, "exclusion_scope": "all_clients"}, _GENERATION
    ) is None


def test_worker_cleanup_absent_tuple_is_not_treated_as_unknown_or_removed():
    from comsol_mcp._model_ops import _worker_conditional_remove_outcome

    absent = {
        "removed": False,
        "tag_absent_after_remove": False,
        "replaced": False,
        "generation": _GENERATION,
        "exclusion_scope": "worker_request_admission_lock",
        "cross_client_cas": False,
    }
    assert _worker_conditional_remove_outcome(absent, _GENERATION) == "missing"
    assert _worker_conditional_remove_outcome(
        {**absent, "tag_absent_after_remove": True}, _GENERATION
    ) is None


def test_remote_temporary_cleanup_uses_worker_bound_owned_server_proof(tmp_path, monkeypatch):
    from comsol_mcp._model_ops import _temporary_numerical_feature, temporary_node_inventory

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    model = worker.client().model("Model")

    with temporary_node_inventory() as inventory:
        with _temporary_numerical_feature(model, "EvalGlobal"):
            pass

    # R42-4 preflight proves exclusion before the temporary node is created,
    # and the snapshot proof is rechecked at cleanup time: the same proof
    # entry is therefore recorded exactly twice.
    proof_call = {
        "receipt_path": tmp_path / "synthetic-g2-owned-server-receipt.json",
        "endpoint": _OWNED_SERVER_ENDPOINT,
        "worker_pid": _OWNED_WORKER_PID,
    }
    assert worker._synthetic_owned_server_proof_calls == [proof_call, proof_call]
    row = inventory[0]
    assert row["cleanup_status"] == "WORKER_LOCKED_CONDITIONAL_REMOVE"
    assert row["exclusion_scope"] == "owned_server_isolated_worker"
    assert row["competing_clients_excluded"] is True
    assert row["competing_clients_excluded_at_verification"] is True
    assert row["competing_clients_exclusion_is_snapshot"] is True
    assert "could connect after verification" in row["competing_clients_exclusion_residual_risk"]
    assert row["exclusion_proof_scope"].startswith("owned process identity")
    assert row["worker_exclusion_scope"] == "worker_request_admission_lock"
    assert row["cross_client_atomic_verified"] is False
    remove_rows = [request for request in transport.requests
                   if request["body"].get("type") == "g2_remove_if_same_entity"]
    assert len(remove_rows) == 1
    assert remove_rows[0]["reply"]["result"]["cross_client_cas"] is False


@pytest.mark.parametrize("identity_failure", [
    "missing_receipt", "generation_mismatch", "proof_worker_mismatch",
])
def test_remote_temporary_cleanup_refuses_unproven_worker_identity(
    tmp_path, monkeypatch, identity_failure,
):
    from comsol_mcp import _g2_isolation
    from comsol_mcp._model_ops import (
        NumericalCleanupError,
        _temporary_numerical_feature,
        temporary_node_inventory,
    )

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    model = worker.client().model("Model")
    verify_calls = worker._synthetic_owned_server_proof_calls

    if identity_failure == "missing_receipt":
        monkeypatch.setattr(_g2_isolation, "configured_receipt", lambda: None)
        runtime_calls: list[bool] = []
        monkeypatch.setattr(
            worker, "runtime_metadata",
            lambda **_kwargs: runtime_calls.append(True),
        )
    elif identity_failure == "generation_mismatch":
        monkeypatch.setattr(
            worker, "runtime_metadata",
            lambda **_kwargs: {
                "pid": _OWNED_WORKER_PID,
                "generation": _GENERATION + 1,
                "connected": True,
                "server": _OWNED_SERVER_ENDPOINT,
            },
        )
    else:
        def mismatched_proof(receipt_path: Any, *, endpoint: str, worker_pid: int,
                             **_kwargs: Any) -> dict[str, Any]:
            return {
                "verified": True,
                "receipt": str(receipt_path),
                "pid": _OWNED_COMSOL_PID,
                "endpoint": endpoint,
                "worker_pid": worker_pid + 1,
                "established_client_pids": [worker_pid + 1],
                "proof_scope": "remote_addr_valve_connected_worker_peer",
            }

        monkeypatch.setattr(_g2_isolation, "verify_owned_server", mismatched_proof)

    with temporary_node_inventory() as inventory:
        with pytest.raises(NumericalCleanupError) as exc_info:
            with _temporary_numerical_feature(model, "EvalGlobal"):
                pass

    assert getattr(exc_info.value, "code", None) == "REMOTE_EXCLUSION_UNPROVEN"
    row = inventory[0]
    assert row["cleanup_status"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert row["cleanup_failed"] is True
    assert row["dispatched"] is False
    assert row["removed"] is False
    assert row["verified_removed"] is False
    assert row["worker_locked_removed"] is False
    assert row["cross_client_atomic_verified"] is False
    assert row["cleanup_error"]["code"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert row["cleanup_error"]["safe_retry"] is False
    assert not [request for request in transport.requests
                if request["body"].get("type") == "g2_remove_if_same_entity"]
    if identity_failure == "missing_receipt":
        assert runtime_calls == []
        assert verify_calls == []


@pytest.mark.parametrize("refusal_kind", [
    "pre_dispatch", "pre_dispatch_top_level_only", "unknown",
    "unknown_with_prior_pre_dispatch_cause",
])
def test_remote_temporary_cleanup_preserves_pre_dispatch_refusal_and_unknown(
    tmp_path, monkeypatch, refusal_kind,
):
    from comsol_mcp._model_ops import (
        EvaluationStateUnknownError,
        NumericalCleanupError,
        _temporary_numerical_feature,
        temporary_node_inventory,
    )

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    model = worker.client().model("Model")

    class Refusal(RuntimeError):
        pass

    expected_refusal_code = "REMOVE_DENIED"
    if refusal_kind == "pre_dispatch_top_level_only":
        refusal = JavaWorkerError("busy", reply={
            "ok": False,
            "status": "FAILED",
            "code": "ENGINE_BUSY",
            "post_dispatch": False,
            "execution_state_unknown": False,
        })
        expected_refusal_code = "ENGINE_BUSY"
        assert refusal.execution_state_unknown is False
    else:
        refusal = Refusal("synthetic conditional removal refusal")
        refusal.execution_state_unknown = refusal_kind != "pre_dispatch"
        refusal.reply = {
            "code": "REMOVE_DENIED" if refusal_kind == "pre_dispatch" else "EXECUTION_STATE_UNKNOWN",
            "post_dispatch": refusal_kind != "pre_dispatch",
            "execution_state_unknown": refusal_kind != "pre_dispatch",
            "failure": {
                "code": "REMOVE_DENIED" if refusal_kind == "pre_dispatch" else "EXECUTION_STATE_UNKNOWN",
            },
        }
    prior_pre_dispatch = None
    if refusal_kind == "unknown_with_prior_pre_dispatch_cause":
        prior_pre_dispatch = Refusal("older pre-dispatch refusal")
        prior_pre_dispatch.execution_state_unknown = False
        prior_pre_dispatch.reply = {
            "code": "OLDER_BUSY_REFUSAL",
            "post_dispatch": False,
            "execution_state_unknown": False,
        }
        refusal.__cause__ = prior_pre_dispatch

    def refuse_remove(_collection: Any, _tag: str, _expected: Any) -> None:
        raise refusal

    monkeypatch.setattr(worker, "remove_if_same_entity", refuse_remove)
    with temporary_node_inventory() as inventory:
        with pytest.raises((NumericalCleanupError, EvaluationStateUnknownError)) as exc_info:
            with _temporary_numerical_feature(model, "EvalGlobal"):
                pass

    row = inventory[0]
    if refusal_kind in {"pre_dispatch", "pre_dispatch_top_level_only"}:
        assert isinstance(exc_info.value, NumericalCleanupError)
        assert not isinstance(exc_info.value, EvaluationStateUnknownError)
        assert exc_info.value.__cause__ is refusal
        assert getattr(exc_info.value, "code", None) == "PRE_DISPATCH_REFUSED"
        assert row["cleanup_status"] == "PRE_DISPATCH_REFUSED"
        assert row["dispatched"] is False
        assert row["cleanup_error"] == {
            "code": expected_refusal_code,
            "message": str(refusal),
            "post_dispatch": False,
            "execution_state_unknown": False,
            "safe_retry": False,
        }
        assert row["removed"] is False
        assert row["verified_removed"] is False
        assert row["cleanup_failed"] is True
    else:
        assert isinstance(exc_info.value, EvaluationStateUnknownError)
        assert row["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
        assert row["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert row["cleanup_error"]["safe_retry"] is False
        if prior_pre_dispatch is not None:
            cause = exc_info.value.__cause__
            assert isinstance(cause, Refusal)
            assert cause.__cause__ is prior_pre_dispatch
    assert not [request for request in transport.requests
                if request["body"].get("type") == "g2_remove_if_same_entity"]


def test_cleanup_pre_dispatch_refusal_does_not_override_explicit_primary_unknown():
    from comsol_mcp._model_ops import (
        EvaluationStateUnknownError,
        _raise_with_cleanup_error,
    )

    primary = EvaluationStateUnknownError("primary evaluation outcome is unknown")
    cleanup = JavaWorkerError("busy", reply={
        "ok": False,
        "status": "FAILED",
        "code": "ENGINE_BUSY",
        "post_dispatch": False,
        "execution_state_unknown": False,
    })
    with pytest.raises(EvaluationStateUnknownError) as exc_info:
        _raise_with_cleanup_error(primary, cleanup)
    assert exc_info.value.execution_state_unknown is True
    assert exc_info.value.safe_retry is False
    assert exc_info.value.details["prior_evaluation_failure"]["type"] == "EvaluationStateUnknownError"


def test_aggregate_none_forwards_provenance_sink(monkeypatch):
    from comsol_mcp import _model_ops

    model = object()
    provenance: dict[str, Any] = {}
    observed: dict[str, Any] = {}

    def evaluate(_model: Any, expression: str, time_point: str,
                 sink: dict[str, Any] | None = None) -> str:
        observed.update(expression=expression, time_point=time_point, sink=sink)
        if sink is not None:
            sink["route"] = "synthetic"
        return "raw-value"

    monkeypatch.setattr(_model_ops, "_evaluate_expression_safely", evaluate)
    assert _model_ops._evaluate_aggregate(
        model, "T", "none", time_point="first", provenance=provenance,
    ) == "raw-value"
    assert observed == {"expression": "T", "time_point": "first", "sink": provenance}
    assert provenance["route"] == "synthetic"


def test_aggregate_populates_provenance_sink(monkeypatch):
    from contextlib import contextmanager

    from comsol_mcp import _model_ops

    model = object()
    binding = {
        "dataset": "dset1",
        "solution": "sol1",
        "inventory": {"readback": {"solution_tags": ["sol1"]}},
    }

    @contextmanager
    def temporary_feature(_model: Any, _feature_type: str, *, feature_tag_out=None):
        if feature_tag_out is not None:
            feature_tag_out[:] = ["synthetic-owned-tag"]
        yield object()

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    monkeypatch.setattr(_model_ops, "_evaluation_binding", lambda _model: binding)
    monkeypatch.setattr(_model_ops, "_evaluation_binding_identity", lambda _binding: ("dset1", "sol1"))
    monkeypatch.setattr(_model_ops, "_capture_evaluation_source_refs", lambda _model, _binding: {})
    monkeypatch.setattr(
        _model_ops, "_capture_evaluation_entity_refs",
        lambda _model, _sources, _feature, _tag: {},
    )
    monkeypatch.setattr(_model_ops, "_temporary_numerical_feature", temporary_feature)
    monkeypatch.setattr(_model_ops, "_engine_call", lambda *_args: None)
    monkeypatch.setattr(
        _model_ops, "_bind_evaluation_dataset",
        lambda _feature, _binding: {
            "bound": "dset1", "bound_verified": True,
            "data_mode": "explicit_dataset",
        },
    )
    monkeypatch.setattr(_model_ops, "_guarded_feature_run", lambda *_args: None)
    monkeypatch.setattr(_model_ops, "_feature_value", lambda *_args, **_kwargs: [[4.0]])
    monkeypatch.setattr(_model_ops, "_select_inner", lambda value, _time: value)
    monkeypatch.setattr(_model_ops, "_guard_evaluation_binding", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model_ops, "_record_aggregate_binding_receipt", lambda *_args: None)

    provenance: dict[str, Any] = {}
    assert _model_ops._evaluate_aggregate(
        model, "T", "max", time_point="last", provenance=provenance,
    ) == pytest.approx(4.0)
    assert provenance["route"] == "results:aggregate:max"
    assert provenance["result_source"] == "getReal"
    assert provenance["dataset"] == "dset1"
    assert provenance["solution"] == "sol1"
    assert provenance["binding"]["bound"] == "dset1"
    assert provenance["dataset_inventory"] is binding["inventory"]
    assert provenance["aggregate"] == "max"
    assert provenance["attempts"][0]["value_shape"] == [1, 1]


def _find_at_points_payload(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping) and {
        "values", "coordinate_readback", "result_budget", "cleanup",
    } <= set(value):
        return value
    if isinstance(value, Mapping):
        for child in value.values():
            try:
                return _find_at_points_payload(child)
            except AssertionError:
                pass
    elif isinstance(value, (list, tuple)):
        for child in value:
            try:
                return _find_at_points_payload(child)
            except AssertionError:
                pass
    raise AssertionError("result.at_points payload with cleanup/readback evidence is absent")


def _assert_successful_at_points_output(value: Any) -> Mapping[str, Any]:
    assert not _contains_remote_java(value), "RemoteJava escaped result.at_points output"
    assert any(number == pytest.approx(193414489032258.03)
               for number in _numeric_values(value)), value
    payload = _find_at_points_payload(value)
    assert payload["status"]["ok"] is True, payload["status"]
    assert payload["coordinate_readback"]["status"] == "VERIFIED"
    assert payload["result_budget"]["publish_allowed"] is True
    cleanup = payload["cleanup"]
    assert cleanup["created"] is True and cleanup["removed"] is True
    assert cleanup["cleanup_failed"] is False
    assert payload["feature_readback"]["requested_unit_application"]["status"] == (
        "VERIFIED_REQUESTED_UNITS_BEFORE_AND_AFTER_NUMERIC_READ"
    )
    return payload


class _AllSuccessSolutionInfo(result_fixtures.FSolutionInfo):
    """Attached-frequency SDK fixture with explicit successful optional APIs."""

    def getSolnums(self, parameter_names: Any) -> list[list[int]]:
        self._guard("getSolnums", (parameter_names,))
        if parameter_names != []:
            raise result_fixtures.FakeEngineError("fixture expects an empty parameter filter")
        return []

    def getSolnum(self, outer: int, strict: bool) -> list[int]:
        self._guard("getSolnum", (outer, strict))
        if type(outer) is not int or outer != 1 or strict is not True:
            raise result_fixtures.FakeEngineError("fixture expects the documented strict singleton probe")
        return [1]

    def getPNames(self, pairs: list[list[int]]) -> list[list[str]]:
        self._guard("getPNames", (pairs,))
        return [["freq"] for _ in pairs]

    def getPvals(self, pairs: list[list[int]]) -> list[list[float]]:
        self._guard("getPvals", (pairs,))
        return [[193414489032258.03] for _ in pairs]

    def getUnits(self, pairs: list[list[int]]) -> list[list[str]]:
        self._guard("getUnits", (pairs,))
        return [["Hz"] for _ in pairs]


_ALL_SUCCESS_SOLUTION_INFO_METHODS = frozenset({
    "getSolnums", "getSolnum", "getPNames", "getPvals", "getUnits",
})


def _all_success_at_points_case(monkeypatch: pytest.MonkeyPatch):
    tree, _nodes, body = result_fixtures._requested_unit_point_tree(monkeypatch)
    original_info = tree.solver.solution_info
    assert isinstance(original_info, result_fixtures.FSolutionInfo)
    allowed_methods = evalpoint._fix145c_worker_methods()
    assert _ALL_SUCCESS_SOLUTION_INFO_METHODS <= allowed_methods, (
        "the all-success fixture may expose only methods supported by the real Worker allowlist"
    )
    tree.solver.solution_info = _AllSuccessSolutionInfo(
        original_info.units, props=dict(original_info.props),
    )
    return tree, body, tree.solver.solution_info


@pytest.mark.parametrize("operation", ["result.numerical_manage", "result.evaluate"])
def test_direct_g3_route_repeats_five_times_with_constant_nonroot_retention(
    tmp_path, monkeypatch, record_property, operation,
):
    tree, body = (_numerical_manage_case() if operation == "result.numerical_manage"
                  else _result_evaluate_case())
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    borrowed_root = worker.client().model("Model")
    assert borrowed_root._handle in transport.live
    assert transport.live[borrowed_root._handle][0] == _ROOT_TYPE
    # No test-side handle_lease: exercise the public direct-call lease itself.
    observations = []

    for index in range(1, 6):
        if operation == "result.numerical_manage":
            result = results.result_numerical_manage(worker, "Model", body)
        else:
            result = results.result_evaluate(worker, "Model", body)
        if operation == "result.numerical_manage":
            assert result["status"]["ok"] is True, result
        else:
            assert result["status"]["ok"] is True, result["status"]
        expected_values = ((1.25, -0.5) if operation == "result.numerical_manage"
                           else (291.41504074650055,))
        observed_values = tuple(_numeric_values(result))
        for expected_value in expected_values:
            assert any(value == pytest.approx(expected_value) for value in observed_values), (
                f"successful {operation} output omitted numeric value {expected_value}: {result}"
            )
        assert not _contains_remote_java(result), "a RemoteJava proxy escaped the domain result"
        assert borrowed_root.tag() == "Model", "the borrowed Model root was released"
        observations.append({"operation": index, **transport.counts()})

    expected = [
        {"operation": index, "retained_total": 1,
         "retained_roots": 1, "retained_nonroot": 0}
        for index in range(1, 6)
    ]
    report = json.dumps(observations, sort_keys=True)
    record_property(f"{operation}_retained_handles_after_each_operation", report)
    assert observations == expected, f"direct lease handle counts drifted: {report}"
    assert len(transport.model_requests) == 6  # borrowed lookup plus one lookup per operation
    assert transport.model_return_handles == [borrowed_root._handle] * 6
    assert len(transport.release_frames) == 5
    assert all(
        set(frame["body"]["handles"]).isdisjoint(frame["root_ids_at_release"])
        for frame in transport.release_frames
    )
    for frame in transport.release_frames:
        _assert_successful_release(transport, frame)
        assert frame["body"]["handles"]
        assert all(handle not in transport.live for handle in frame["body"]["handles"])
    _assert_correlated(transport)


def test_same_tag_model_replacement_gets_a_distinct_protected_root(tmp_path, monkeypatch):
    tree, _body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    original = worker.client().model("Model")
    replacement_object = transport.replace_model("Model")
    replacement = worker.client().model("Model")

    assert replacement_object is not transport.live[original._handle][1]
    assert replacement._handle != original._handle
    assert original.tag() == replacement.tag() == "Model"
    assert transport.model_return_handles == [original._handle, replacement._handle]
    assert transport.counts() == {
        "retained_total": 2, "retained_roots": 2, "retained_nonroot": 0,
    }
    _assert_correlated(transport)


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_direct_legacy_result_tool_repeats_five_times_with_borrowed_worker_model(
    tmp_path, monkeypatch, record_property, operation,
):
    from comsol_mcp import _model, _server, _state, _tools_params

    tree, body = _legacy_evaluation_case(operation)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    borrowed_root = worker.client().model("Model")
    server = _server.session_server
    monkeypatch.setattr(server, "_client", worker.client(), raising=False)
    monkeypatch.setattr(server, "_client_connected", True, raising=False)
    monkeypatch.setattr(server, "_current_model", borrowed_root, raising=False)
    monkeypatch.setattr(server, "_current_model_origin", "bound-request", raising=False)
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model, "_read_workflow_state", lambda: {})

    observations = []
    for index in range(1, 6):
        release_count_before = len(transport.release_frames)
        if operation == "evaluate_expressions":
            encoded = _tools_params.evaluate_expressions(**body)
        else:
            encoded = _tools_params.get_core_metrics(**body)
        decoded = json.loads(encoded)
        assert isinstance(decoded, dict)
        assert decoded.get("success") is True, json.dumps(decoded, sort_keys=True)
        assert "$worker_handle" not in encoded and "RemoteJava" not in encoded
        assert not _contains_remote_java(decoded)
        payload = decoded["data"]
        cleanup = payload.get("cleanup")
        assert cleanup["removed"] is True and cleanup["tag_absent"] is True
        assert cleanup["verified_removed"] is False
        assert cleanup["cross_client_atomic_verified"] is False
        assert cleanup["verified_removed_count"] == 0
        assert cleanup["worker_locked_removed"] is True
        assert cleanup["worker_locked_removed_count"] == 1
        assert cleanup["cleanup_failed"] is False
        cleanup_rows = [row for row in payload["temporary_nodes"] if row.get("created")]
        assert len(cleanup_rows) == 1
        worker_cleanup = cleanup_rows[0]
        assert worker_cleanup["cleanup_status"] == "WORKER_LOCKED_CONDITIONAL_REMOVE"
        assert worker_cleanup["removed"] is True and worker_cleanup["tag_absent"] is True
        assert worker_cleanup["verified_removed"] is False
        assert worker_cleanup["cross_client_atomic_verified"] is False
        assert worker_cleanup["exclusion_scope"] == "owned_server_isolated_worker"
        assert worker_cleanup["worker_exclusion_scope"] == "worker_request_admission_lock"
        assert worker_cleanup["competing_clients_excluded"] is True
        assert worker_cleanup["competing_clients_excluded_at_verification"] is True
        assert worker_cleanup["competing_clients_exclusion_is_snapshot"] is True
        assert worker_cleanup["cross_client_atomic_verified"] is False
        assert worker_cleanup["exclusion_proof_scope"]
        assert any(
            row["body"].get("type") == "g2_remove_if_same_entity"
            and row["reply"].get("result", {}).get("cross_client_cas") is False
            for row in transport.requests
        )
        rows = payload.get("results") if isinstance(payload, Mapping) else None
        assert isinstance(rows, list) and rows, decoded
        numeric = [row for row in rows if row.get("name") == "twice" and row.get("ok") is True]
        assert numeric, decoded
        assert numeric[0].get("last_value") == pytest.approx(2.0), decoded
        assert len(transport.release_frames) == release_count_before + 1, (
            "each direct legacy evaluation must complete exactly one handle release"
        )
        release = transport.release_frames[-1]
        _assert_successful_release(transport, release)
        assert release["body"]["handles"]
        assert all(handle not in transport.live for handle in release["body"]["handles"])
        assert release["root_ids_at_release"] == {borrowed_root._handle}
        assert borrowed_root.tag() == "Model"
        observations.append({"operation": index, **transport.counts()})

    expected = [
        {"operation": index, "retained_total": 1,
         "retained_roots": 1, "retained_nonroot": 0}
        for index in range(1, 6)
    ]
    report = json.dumps(observations, sort_keys=True)
    record_property(f"direct_{operation}_retained_handles_after_each_operation", report)
    assert observations == expected, f"direct legacy Worker handle counts drifted: {report}"
    assert transport.model_requests == ["Model"]
    assert transport.model_return_handles == [borrowed_root._handle]
    _assert_correlated(transport)


@pytest.mark.parametrize("operation", [
    "result.numerical_manage", "result.evaluate",
    "evaluate_expressions", "get_core_metrics",
])
def test_managed_invoke_repeats_five_times_tracks_revision_and_preflight_roots(
    tmp_path, monkeypatch, record_property, operation,
):
    from comsol_mcp import _model, _server, _state, _tools_params

    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model, "_read_workflow_state", lambda: {})
    server = _server.session_server
    for name in ("_current_model", "_current_model_origin", "_current_model_path"):
        monkeypatch.setattr(server, name, getattr(server, name, None), raising=False)

    if operation == "result.numerical_manage":
        tree, body = _numerical_manage_case()
        registry = {}
        model_requests_per_operation = 2  # authority inventory preflight plus domain callback
    elif operation == "result.evaluate":
        tree, body = _result_evaluate_case()
        registry = {}
        model_requests_per_operation = 2
    else:
        tree, body = _legacy_evaluation_case(operation)
        registry = {
            "evaluate_expressions": lambda args: _tools_params.evaluate_expressions(**args),
            "get_core_metrics": lambda args: _tools_params.get_core_metrics(**args),
        }
        model_requests_per_operation = 1  # the pre-bound legacy Model root

    service, ref, backend, worker_obj, transport = _managed_parts(
        tmp_path, monkeypatch, tree, registry=registry,
    )
    if operation in {"evaluate_expressions", "get_core_metrics"}:
        monkeypatch.setattr(server, "_client", worker_obj.client(), raising=False)
        monkeypatch.setattr(server, "_client_connected", True, raising=False)
    assert "trusted_code" not in service.ledger.permissions
    assert "project_write" in service.ledger.permissions
    revision = service.ledger._state_for(ref).revision
    observations = []

    for index in range(1, 6):
        operation_id = f"r38-operation-{operation}-{index}"
        request_start = len(transport.requests)
        response = _managed_invoke(
            backend, service, ref, operation, body,
            request_id=f"r38-{operation}-{index}",
            operation_id=operation_id,
            expected_revision=revision,
        )
        assert response["success"] is True, response
        output = response["data"]
        if operation == "result.numerical_manage":
            assert output["status"]["ok"] is True, output
            assert output["data"] == [[1.25]], output
            assert output["imaginary"] == [[-0.5]], output
        elif operation == "result.evaluate":
            assert output["expression_units"] == {"T": "K"}, output
            observed_values = tuple(_numeric_values(output["values"]))
            assert observed_values == pytest.approx((291.41504074650055,)), output
        else:
            rows = output["results"]
            twice = [row for row in rows if row.get("name") == "twice"]
            assert len(twice) == 1, output
            assert twice[0].get("ok") is True, output
            assert twice[0].get("last_value") == pytest.approx(2.0), output
            assert tuple(_numeric_values(twice[0].get("value"))) == pytest.approx((2.0,)), output
        dispatched = transport.requests[request_start:]
        assert dispatched and all(row["operation_id"] == operation_id for row in dispatched), (
            "Worker request audit lost the caller operation context", dispatched,
        )
        expected_revision = revision + 1
        assert response["execution"]["revision"] == expected_revision
        assert service.ledger._state_for(ref).revision == response["execution"]["revision"]
        revision = response["execution"]["revision"]
        assert not _contains_remote_java(response), "a RemoteJava proxy escaped ManagedBackend.invoke"
        observations.append({"operation": index, **transport.counts()})

    expected = [
        {"operation": index, "retained_total": 1,
         "retained_roots": 1, "retained_nonroot": 0}
        for index in range(1, 6)
    ]
    report = json.dumps(observations, sort_keys=True)
    record_property(f"managed_{operation}_retained_handles_after_each_operation", report)
    assert observations == expected, (
        "ManagedBackend.invoke must include the external-function preflight, callback, "
        f"and pre-bound legacy root in lease accounting: {report}"
    )
    assert len(transport.model_requests) == model_requests_per_operation * 5
    assert len(set(transport.model_return_handles)) == 1, (
        "repeated lookups of the same actual Model object must return its interned root ID"
    )
    methods = [row["body"].get("method") for row in transport.requests
               if row["body"].get("type") in {"call", "modelutil"}]
    assert "func" in methods and "component" in methods and "tags" in methods, (
        "external-function preflight and actual callback must both traverse the Worker route"
    )
    assert all(frame["ticket_scope"] is None for frame in transport.release_frames)
    for frame in transport.release_frames:
        _assert_successful_release(transport, frame)
    _assert_correlated(transport)


def _capture_ticket_scopes(monkeypatch):
    from contextlib import contextmanager
    from comsol_mcp import _ephemeral_result_ticket as ticket_module

    scopes = []
    original = ticket_module.ticket_scope

    @contextmanager
    def observe(binding, ticket, service, callback, args):
        with original(binding, ticket, service, callback, args) as scope:
            if scope is not None:
                scopes.append(scope)
            yield scope

    monkeypatch.setattr(ticket_module, "ticket_scope", observe)
    return scopes


def _managed_ticket_setup(tmp_path, monkeypatch, *, unknown_method=None):
    tree, _nodes, body = result_fixtures._requested_unit_point_tree(monkeypatch)
    service, ref, backend, worker, transport = _managed_parts(
        tmp_path, monkeypatch, tree, unknown_method=unknown_method, ticket_identity=True,
    )
    scopes = _capture_ticket_scopes(monkeypatch)
    return service, ref, backend, worker, transport, scopes, body


def _managed_all_success_at_points_setup(tmp_path, monkeypatch, *, release_mode="valid"):
    tree, body, solution_info = _all_success_at_points_case(monkeypatch)
    service, ref, backend, worker, transport = _managed_parts(
        tmp_path, monkeypatch, tree, release_mode=release_mode, ticket_identity=True,
    )
    scopes = _capture_ticket_scopes(monkeypatch)
    return service, ref, backend, worker, transport, scopes, body, solution_info


def _assert_all_success_ticket_rows(scope: Any) -> None:
    assert scope.rows
    failures = [row for row in scope.rows
                if row.get("ok") is not True or row.get("status") != "SUCCEEDED"]
    assert failures == [], f"all-success COMSOL SDK fixture emitted failed Worker replies: {failures}"


def _frames_for_current_managed_call(transport: _CorrelatedTransport,
                                     request_start: int,
                                     release_start: int,
                                     operation_id: str):
    requests = transport.requests[request_start:]
    assert requests
    unscoped_identity_reads = [
        row for row in requests
        if row["operation_id"] is None
        and row["body"].get("type") == "call"
        and row["body"].get("method") == "tag"
    ]
    assert len(unscoped_identity_reads) <= 1
    if unscoped_identity_reads:
        assert unscoped_identity_reads[0]["reply"].get("result") == "Model"
    mismatches = [
        (row["body"].get("type"), row["body"].get("method"), row["operation_id"])
        for row in requests
        if row["operation_id"] != operation_id and row not in unscoped_identity_reads
    ]
    assert not mismatches, ("managed Worker audit operation IDs differ", mismatches, operation_id)
    request_ids = {row["body"]["request_id"] for row in requests}
    frames = [frame for frame in transport.release_frames[release_start:]
              if frame["body"]["request_id"] in request_ids]
    return requests, frames


def _assert_preflight_and_ticket_release_frames(
    transport: _CorrelatedTransport,
    frames: list[dict[str, Any]],
    scope: Any,
    expected_counts: Mapping[str, int],
    *,
    applied_ticket_mode: str,
) -> dict[str, Any]:
    preflight = [frame for frame in frames if frame["ticket_scope"] is None]
    ticket = [frame for frame in frames if frame["ticket_scope"] is scope]
    assert preflight, "managed external-function preflight did not release its Worker handles"
    assert len(ticket) == 1, "the result ticket must contain exactly one actual lease release"
    assert frames[-1] is ticket[0], "ticket release must follow all successful preflight releases"
    for frame in preflight:
        assert frame["applied_release_mode"] == "valid", (
            "release fault leaked into managed preflight"
        )
        _assert_successful_release(transport, frame)
        assert frame["counts_after_reply"] == dict(expected_counts)
    frame = ticket[0]
    assert frame["applied_release_mode"] == applied_ticket_mode
    assert frame["requested_release_mode"] == applied_ticket_mode
    return frame


def test_direct_result_at_points_repeats_five_times_with_constant_total_retention(
    tmp_path, monkeypatch, record_property,
):
    tree, body, solution_info = _all_success_at_points_case(monkeypatch)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    assert type(worker) is PersistentJavaWorker
    borrowed_root = worker.client().model("Model")
    expected_counts = {
        "retained_total": 1, "retained_roots": 1, "retained_nonroot": 0,
    }
    assert transport.counts() == expected_counts
    observations = []

    for index in range(1, 6):
        release_start = len(transport.release_frames)
        result = results.result_at_points(worker, "Model", body)
        _assert_successful_at_points_output(result)
        assert borrowed_root.tag() == "Model", "the borrowed Model root was released"
        assert transport.counts() == expected_counts
        frames = transport.release_frames[release_start:]
        assert len(frames) == 1
        assert frames[0]["ticket_scope"] is None
        _assert_successful_release(transport, frames[0])
        assert frames[0]["counts_after_reply"] == expected_counts
        assert frames[0]["body"]["handles"]
        assert all(handle not in transport.live for handle in frames[0]["body"]["handles"])
        assert frames[0]["root_ids_at_release"] == {borrowed_root._handle}
        observations.append({"operation": index, **transport.counts()})

    assert not [row for row in transport.requests
                if row["reply"].get("ok") is not True
                or row["reply"].get("status") != "SUCCEEDED"]
    assert solution_info.methods() >= {"getOuterSolnum", "getLevelNames", "getLevels"}
    assert len(transport.model_requests) == 6
    assert transport.model_return_handles == [borrowed_root._handle] * 6
    assert len(transport.release_frames) == 5
    assert observations == [
        {"operation": index, **expected_counts} for index in range(1, 6)
    ]
    record_property(
        "direct_result_at_points_retained_handles_after_each_operation",
        json.dumps(observations, sort_keys=True),
    )
    _assert_internal_request_ids_independent(transport, set())
    _assert_correlated(transport)


def test_managed_result_at_points_repeats_five_times_with_clean_ticket_releases(
    tmp_path, monkeypatch, record_property,
):
    service, ref, backend, worker, transport, scopes, body, solution_info = (
        _managed_all_success_at_points_setup(tmp_path, monkeypatch)
    )
    assert type(worker) is PersistentJavaWorker
    borrowed_root = worker.client().model("Model")
    expected_counts = {
        "retained_total": 1, "retained_roots": 1, "retained_nonroot": 0,
    }
    assert transport.counts() == expected_counts
    revision = service.ledger._state_for(ref).revision
    observations = []
    caller_request_ids: set[str] = set()
    caller_operation_ids: set[str] = set()

    for index in range(1, 6):
        request_id = f"r38-managed-at-points-repeat-{index}"
        operation_id = f"r38-managed-at-points-repeat-op-{index}"
        caller_request_ids.add(request_id)
        caller_operation_ids.add(operation_id)
        request_start = len(transport.requests)
        release_start = len(transport.release_frames)
        response = _managed_invoke(
            backend, service, ref, "result.at_points", body,
            request_id=request_id, operation_id=operation_id,
            expected_revision=revision,
        )
        assert response["success"] is True, response
        _assert_successful_at_points_output(response)
        assert borrowed_root.tag() == "Model", "the borrowed Model root was released"
        assert transport.counts() == expected_counts
        assert response["execution"]["revision"] == revision
        assert service.ledger._state_for(ref).revision == revision
        assert len(scopes) == index
        scope = scopes[-1]
        assert scope.binding.worker is worker
        _assert_all_success_ticket_rows(scope)
        assert scope._release_rows_valid() is True
        requests, frames = _frames_for_current_managed_call(
            transport, request_start, release_start, operation_id,
        )
        release_frame = _assert_preflight_and_ticket_release_frames(
            transport, frames, scope, expected_counts, applied_ticket_mode="valid",
        )
        _assert_successful_release(transport, release_frame)
        assert release_frame["counts_after_reply"] == expected_counts
        assert release_frame["body"]["handles"]
        assert release_frame["root_ids_at_release"] == {borrowed_root._handle}
        assert all(row["reply"].get("ok") is True
                   and row["reply"].get("status") == "SUCCEEDED" for row in requests)
        observations.append({"operation": index, **transport.counts()})

    assert len(scopes) == 5
    assert solution_info.methods() >= {"getOuterSolnum", "getLevelNames", "getLevels"}
    assert observations == [
        {"operation": index, **expected_counts} for index in range(1, 6)
    ]
    record_property(
        "managed_result_at_points_retained_handles_after_each_operation",
        json.dumps(observations, sort_keys=True),
    )
    _assert_internal_request_ids_independent(
        transport, caller_request_ids, caller_operation_ids,
    )
    _assert_correlated(transport)


@pytest.mark.parametrize("release_mode", ["valid", "malformed", "mismatch", "unknown"])
def test_managed_at_points_ticket_actual_release_receipts_gate_revision(
    tmp_path, monkeypatch, release_mode,
):
    service, ref, backend, worker, transport, scopes, body, _solution_info = (
        _managed_all_success_at_points_setup(
            tmp_path, monkeypatch, release_mode=release_mode,
        )
    )
    assert type(worker) is PersistentJavaWorker
    borrowed_root = worker.client().model("Model")
    initial_revision = service.ledger._state_for(ref).revision
    request_id = f"r38-managed-at-points-release-{release_mode}"
    operation_id = f"r38-managed-at-points-release-op-{release_mode}"
    request_start = len(transport.requests)
    release_start = len(transport.release_frames)
    response = None
    raised = None
    try:
        response = _managed_invoke(
            backend, service, ref, "result.at_points", body,
            request_id=request_id, operation_id=operation_id,
            expected_revision=initial_revision,
        )
    except (JavaWorkerError, ExecutionContractError) as exc:
        raised = exc

    assert len(scopes) == 1
    scope = scopes[0]
    assert scope.binding.worker is worker
    requests, frames = _frames_for_current_managed_call(
        transport, request_start, release_start, operation_id,
    )
    preflight_counts = {
        "retained_total": 1, "retained_roots": 1, "retained_nonroot": 0,
    }
    release_frame = _assert_preflight_and_ticket_release_frames(
        transport, frames, scope, preflight_counts,
        applied_ticket_mode=release_mode,
    )
    assert release_frame["root_ids_at_release"] == {borrowed_root._handle}
    assert len([frame for frame in frames if frame["ticket_scope"] is scope]) == 1, (
        "a failed release receipt must not be retried"
    )
    assert all(row["reply"].get("request_id") == row["body"]["request_id"]
               for row in requests)

    if release_mode == "valid":
        assert raised is None
        assert isinstance(response, Mapping) and response["success"] is True, response
        _assert_successful_at_points_output(response)
        _assert_all_success_ticket_rows(scope)
        assert scope._release_rows_valid() is True
        _assert_successful_release(transport, release_frame)
        assert transport.counts() == {
            "retained_total": 1, "retained_roots": 1, "retained_nonroot": 0,
        }
        assert service.ledger._state_for(ref).revision == initial_revision
    else:
        assert raised is not None or (isinstance(response, Mapping)
                                      and response.get("success") is False), response
        assert scope._release_rows_valid() is False
        assert scope._quarantine_disposition is None
        release_request_id = release_frame["body"]["request_id"]
        pre_release_rows = [
            row for row in release_frame["ticket_rows_before_reply"]
            if row.get("request_id") != release_request_id
        ]
        pending_release_rows = [
            row for row in release_frame["ticket_rows_before_reply"]
            if row.get("request_id") == release_request_id
            and row.get("kind") == "g2_release_handles"
        ]
        assert pre_release_rows and len(pending_release_rows) == 1
        failed_pre_release_rows = [
            {key: row.get(key) for key in (
                "kind", "method", "status", "ok", "handled_failure", "dangerous_reply",
            )}
            for row in pre_release_rows
            if row.get("ok") is not True or row.get("status") != "SUCCEEDED"
        ]
        assert not failed_pre_release_rows, (
            "only the intended ticket release receipt may fail in this fixture",
            failed_pre_release_rows,
        )
        assert release_frame["reply"]["request_id"] == release_frame["body"]["request_id"]
        if release_mode == "malformed":
            assert release_frame["reply"]["result"] == {
                "generation": _GENERATION,
                "released_count": len(release_frame["body"]["handles"]),
                "unexpected": True,
            }
        elif release_mode == "mismatch":
            assert release_frame["reply"]["result"]["released_count"] == max(
                0, len(release_frame["body"]["handles"]) - 1,
            )
        else:
            assert release_frame["reply"]["status"] == "UNKNOWN"
            assert release_frame["reply"]["execution_state_unknown"] is True
        for handle in release_frame["body"]["handles"]:
            assert handle in transport.live
            owner = worker._leased_handle_owners.get(handle)
            assert owner is not None and owner.quarantined is True
        assert transport.counts()["retained_roots"] == 1
        assert transport.counts()["retained_total"] == (
            transport.counts()["retained_roots"] + transport.counts()["retained_nonroot"]
        )
        assert service.ledger._state_for(ref).revision == initial_revision + 1

    assert borrowed_root.tag() == "Model"
    _assert_internal_request_ids_independent(transport, {request_id}, {operation_id})
    _assert_correlated(transport)


def test_managed_at_points_ticket_accepts_only_handled_failures_with_quarantine_proof(
    tmp_path, monkeypatch,
):
    from comsol_mcp import _ephemeral_result_ticket as ticket_module

    service, ref, backend, worker, transport, scopes, body = _managed_ticket_setup(
        tmp_path, monkeypatch,
    )
    proof_results = []
    original_consume = ticket_module._Scope.consume

    def observe_consume(scope, *args):
        proof_results.append((scope._release_rows_valid(), scope._quarantine_disposition_valid()))
        return original_consume(scope, *args)

    monkeypatch.setattr(ticket_module._Scope, "consume", observe_consume)
    response = _managed_invoke(
        backend, service, ref, "result.at_points", body,
        request_id="r38-managed-at-points-handled-failure",
        operation_id="r38-managed-at-points-handled-failure-op",
    )
    assert len(scopes) == 1 and scopes[0].binding.worker is worker
    scope = scopes[0]
    failed = [row for row in scope.rows if row.get("status") == "FAILED"]
    allowed = {"getOuterSolnum", "getLevelNames", "getSolnums", "getSolnum",
               "getPNames", "getPvals", "getUnits"}
    assert failed and all(
        row.get("ok") is False and row.get("handled_failure") is True
        and row.get("supplemental") is True and row.get("method") in allowed
        for row in failed
    )
    assert scope.rows[0]["kind"] == "model"
    assert not any(row["kind"] == "g2_release_handles" for row in scope.rows)
    assert not any(frame["ticket_scope"] is scope for frame in transport.release_frames)
    assert proof_results == [(False, True)]
    assert scope._quarantine_disposition_used is True
    assert isinstance(response, Mapping) and response["success"] is True, response
    assert response["execution"]["revision"] == 0
    assert service.ledger._state_for(ref).revision == 0
    assert all(owner.quarantined and not owner.release_attempted
               for owner in worker._leased_handle_owners.values())
    assert transport.counts()["retained_nonroot"] > 0
    assert not _contains_remote_java(response)
    _assert_correlated(transport)


@pytest.mark.parametrize("fault", [
    "mismatched-release", "stale-generation", "unexpected-reason", "forged", "missing-proof",
])
def test_managed_ticket_untrusted_quarantine_proof_never_suppresses_revision(
    tmp_path, monkeypatch, fault,
):
    from types import SimpleNamespace
    from comsol_mcp import _ephemeral_result_ticket as ticket_module

    service, ref, backend, _worker_value, _transport, scopes, body = _managed_ticket_setup(
        tmp_path, monkeypatch,
    )
    proofs = []
    original_consume = ticket_module._Scope.consume

    def tamper_then_consume(scope, *args):
        proof = scope._quarantine_disposition
        if fault == "mismatched-release":
            handle = next(row["return_handle"] for row in scope.rows
                          if row.get("return_handle") and row.get("kind") != "model")
            scope.rows.append({
                "ordinal": len(scope.rows), "kind": "g2_release_handles",
                "request_id": "forged-mismatched-release", "generation": _GENERATION,
                "release_generation": _GENERATION, "release_handles_are_list": True,
                "release_handles": [handle], "release_receipt": {
                    "generation": _GENERATION, "released_count": 0,
                }, "done": True, "ok": True, "status": "SUCCEEDED",
            })
        elif fault == "stale-generation":
            object.__setattr__(proof, "generation", _GENERATION + 1)
        elif fault == "unexpected-reason":
            proof.lease.quarantine_reasons.add("unexpected_quarantine")
        elif fault == "forged":
            scope._quarantine_disposition = SimpleNamespace(**{
                name: getattr(proof, name) for name in (
                    "_seal", "scope", "ticket", "worker", "generation", "lease",
                    "handles", "request_ids",
                )
            })
        elif fault == "missing-proof":
            scope._quarantine_disposition = None
        proofs.append((scope._release_rows_valid(), scope._quarantine_disposition_valid()))
        return original_consume(scope, *args)

    monkeypatch.setattr(ticket_module._Scope, "consume", tamper_then_consume)
    response = _managed_invoke(
        backend, service, ref, "result.at_points", body,
        request_id=f"r38-managed-at-points-{fault}",
        operation_id=f"r38-managed-at-points-{fault}-op",
    )
    assert len(scopes) == 1
    assert proofs == [(False, False)]
    assert isinstance(response, Mapping) and response["success"] is True, response
    assert service.ledger._state_for(ref).revision == 1


def test_managed_ticket_unknown_solution_info_reply_never_gets_quarantine_proof(
    tmp_path, monkeypatch,
):
    service, ref, backend, _worker_value, transport, scopes, body = _managed_ticket_setup(
        tmp_path, monkeypatch, unknown_method="getOuterSolnum",
    )
    try:
        response = _managed_invoke(
            backend, service, ref, "result.at_points", body,
            request_id="r38-managed-at-points-unknown",
            operation_id="r38-managed-at-points-unknown-op",
        )
    except Exception as exc:
        response = {"raised": type(exc).__name__}
    assert len(scopes) == 1
    scope = scopes[0]
    assert scope._quarantine_disposition is None
    assert any(row.get("status") in {"UNKNOWN", "RUNNING", "QUEUED"}
               or row.get("dangerous_reply") is True for row in scope.rows)
    assert service.ledger._state_for(ref).revision == 1 or response.get("success") is False
    assert not any(frame["ticket_scope"] is scope for frame in transport.release_frames)
    _assert_correlated(transport)


def test_managed_ticket_nested_in_outer_lease_cannot_defer_quarantine_proof(
    tmp_path, monkeypatch,
):
    service, ref, backend, worker, transport, scopes, body = _managed_ticket_setup(
        tmp_path, monkeypatch,
    )
    response = None
    with handle_lease(worker):
        response = _managed_invoke(
            backend, service, ref, "result.at_points", body,
            request_id="r38-managed-at-points-deferred",
            operation_id="r38-managed-at-points-deferred-op",
        )
    assert len(scopes) == 1 and scopes[0]._quarantine_disposition is None
    assert isinstance(response, Mapping) and response["success"] is True, response
    assert service.ledger._state_for(ref).revision == 1
    assert transport.release_frames == []
    _assert_correlated(transport)


def test_unknown_worker_reply_quarantines_direct_lease_without_release(tmp_path, monkeypatch):
    tree, body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree, unknown_method="getReal")
    borrowed_root = worker.client().model("Model")
    try:
        result = results.result_numerical_manage(worker, "Model", body)
    except JavaWorkerError as exc:
        assert exc.execution_state_unknown is True or exc.reply.get("execution_state_unknown") is True
    else:
        assert result["status"]["execution_state_unknown"] is True, result
    assert transport.unknown_sent is True
    unknown_calls = [row for row in transport.requests
                     if row["body"].get("method") == "getReal"]
    assert len(unknown_calls) == 1
    unknown_reply = unknown_calls[0]["reply"]
    assert unknown_reply["ok"] is False and unknown_reply["status"] == "FAILED"
    assert unknown_reply["failure"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert unknown_reply["failure"]["execution_state_unknown"] is True
    assert transport.release_frames == []
    assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
    assert transport.counts()["retained_roots"] == 1
    assert borrowed_root._handle in transport.live
    assert transport.live[borrowed_root._handle][0] == _ROOT_TYPE
    _assert_correlated(transport)


def test_direct_result_nested_proxy_is_rejected_and_quarantines_lease(tmp_path, monkeypatch):
    from comsol_mcp._execution_contract import ExecutionContractError

    tree, _body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    returned: dict[str, Any] = {}

    def callback(selected_worker, model_tag, arguments, **_kwargs):
        root = selected_worker.client().model(model_tag)
        child = root.result()
        returned["root"] = root
        returned["child"] = child
        return {"success": True, "data": {"nested": [child]}}

    monkeypatch.setattr(results, "_result_evaluate_body", callback)
    with pytest.raises(ExecutionContractError, match="RemoteJava proxy"):
        results.result_evaluate(worker, "Model", {})

    root, child = returned["root"], returned["child"]
    assert isinstance(child, RemoteJava)
    assert root._handle in transport.live and child._handle in transport.live
    assert transport.live[root._handle][0] == _ROOT_TYPE
    assert transport.release_frames == []
    assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
    _assert_correlated(transport)


def test_direct_structured_unknown_result_is_returned_without_releasing_handles(tmp_path, monkeypatch):
    tree, _body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    returned: dict[str, Any] = {}
    envelope = {
        "status": "UNKNOWN",
        "execution_state_unknown": True,
        "error": {"code": "EXECUTION_STATE_UNKNOWN"},
    }

    def callback(selected_worker, model_tag, arguments, **_kwargs):
        root = selected_worker.client().model(model_tag)
        returned["root"] = root
        returned["child"] = root.result()
        return envelope

    monkeypatch.setattr(results, "_result_evaluate_body", callback)
    result = results.result_evaluate(worker, "Model", {})

    assert result is envelope
    assert results._result_lease_output_requires_quarantine(result) is True
    assert transport.release_frames == []
    assert returned["root"]._handle in transport.live
    assert returned["child"]._handle in transport.live
    assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
    _assert_correlated(transport)


def test_successful_scientifically_unverified_output_is_not_engine_unknown(tmp_path, monkeypatch):
    tree, _body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    returned: dict[str, Any] = {}

    def callback(selected_worker, model_tag, arguments, **_kwargs):
        root = selected_worker.client().model(model_tag)
        child = root.result()
        returned["root"] = root
        returned["child"] = child
        return {
            "status": {"ok": True, "execution_state_unknown": False},
            "verification_status": "UNVERIFIED",
            "values": [2.0],
        }

    monkeypatch.setattr(results, "_result_evaluate_body", callback)
    result = results.result_evaluate(worker, "Model", {})

    assert result["status"]["ok"] is True
    assert result["status"]["execution_state_unknown"] is False
    assert result["verification_status"] == "UNVERIFIED"
    assert results._result_lease_output_requires_quarantine(result) is False
    assert len(transport.release_frames) == 1
    assert returned["root"]._handle in transport.live
    assert returned["child"]._handle not in transport.live
    _assert_correlated(transport)


def test_python_release_guard_rejects_model_root_id_and_keeps_borrowed_root_live(
    tmp_path, monkeypatch,
):
    tree, _body = _numerical_manage_case()
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    root = worker.client().model("Model")
    with handle_lease(worker):
        child = root.result()
        assert isinstance(child, RemoteJava)
        with pytest.raises(JavaWorkerError, match="not wholly owned"):
            worker.release_handles([root._handle], generation=worker.generation)
    assert root._handle in transport.live
    assert transport.live[root._handle][0] == _ROOT_TYPE
    assert child._handle in transport.live
    assert transport.live[child._handle][0] != _ROOT_TYPE
    assert transport.release_frames == [], "a rejected root release quarantines the whole lease"
    assert worker._leased_handle_owners[child._handle].quarantined is True
    _assert_correlated(transport)


def _fix1410a_busy_tree_worker(tmp_path, monkeypatch, *, remove_admission_mode,
                              release_mode="valid"):
    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    return _worker(tmp_path, monkeypatch, tree, release_mode=release_mode,
                   remove_admission_mode=remove_admission_mode)


def _fix1410a_removal_reply(transport):
    refusals = [row for row in transport.requests
                if row["body"].get("type") == "g2_remove_if_same_entity"]
    assert len(refusals) == 1
    return refusals[0]["reply"]


def test_nested_busy_admission_refusal_escapes_lease_and_releases_handles(
    tmp_path, monkeypatch,
):
    """R42-1: a real nested pre-dispatch ENGINE_BUSY refusal escapes the
    operation lease with PRE_DISPATCH_REFUSED provenance and must not
    quarantine the lease."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="busy")

    with pytest.raises(NumericalCleanupError) as caught:
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    reply = _fix1410a_removal_reply(transport)
    assert reply["ok"] is False and reply["status"] == "FAILED"
    assert "post_dispatch" not in reply and "execution_state_unknown" not in reply
    assert reply["failure"]["code"] == "ENGINE_BUSY"
    assert reply["failure"]["post_dispatch"] is False
    assert reply["failure"]["execution_state_unknown"] is False
    assert reply["failure"]["safe_retry"] is True

    error = caught.value
    assert error.code == "PRE_DISPATCH_REFUSED"
    assert error.safe_retry is False
    cause = error.__cause__
    assert isinstance(cause, JavaWorkerError)
    assert cause.execution_state_unknown is False
    assert cause.reply["post_dispatch"] is False
    assert cause.reply["execution_state_unknown"] is False
    assert cause.reply["failure"]["code"] == "ENGINE_BUSY"
    known = transport.worker._known_requests[reply["request_id"]]
    assert known["failure"]["post_dispatch"] is False

    record = inventory[0]
    assert record["created"] is True
    assert record["creation_identity_verified"] is True
    assert record["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert record["cleanup_failed"] is True
    assert record["dispatched"] is False
    assert record["removed"] is False
    assert record["verified_removed"] is False
    assert record["tag_absent_after_readback"] is False
    assert record["cleanup_error"]["code"] == "ENGINE_BUSY"
    assert record["cleanup_error"]["post_dispatch"] is False
    assert record["cleanup_error"]["execution_state_unknown"] is False
    assert record["cleanup_error"]["safe_retry"] is False

    assert len(transport.release_frames) == 1
    frame = transport.release_frames[0]
    assert frame["reply"]["result"]["released_count"] == len(frame["body"]["handles"])
    counts = transport.counts()
    expected = {"retained_total": 1, "retained_roots": 1, "retained_nonroot": 0}
    assert counts == expected, "a proven refusal must not leave stale handles"
    assert getattr(worker, "_leased_handle_owners", {}) == {}
    assert worker.__dict__.get("_conditional_remove_unknown") is None
    assert all(value is None
               for value in getattr(worker, "_unknown_operations", {}).values())
    _assert_correlated(transport)


def test_busy_handle_release_preserves_the_pre_dispatch_cleanup_error(tmp_path, monkeypatch):
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="busy", release_mode="busy")

    with pytest.raises(NumericalCleanupError) as caught:
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    error = caught.value
    assert error.code == "PRE_DISPATCH_REFUSED" and error.safe_retry is False
    assert error.__cause__.reply["failure"]["code"] == "ENGINE_BUSY"
    assert error.details["handle_release_failure"]["code"] == "ENGINE_BUSY"
    assert error.details["handle_release_failure"]["release_status"] == "UNRESOLVED"
    assert error.details["handle_release_failure"]["safe_retry"] is False
    assert inventory[0]["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert inventory[0]["dispatched"] is False
    assert inventory[0]["cleanup_error"]["execution_state_unknown"] is False
    assert len(transport.release_frames) == 1
    assert transport.release_frames[0]["reply"]["failure"]["code"] == "ENGINE_BUSY"
    assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
    assert transport.counts()["retained_nonroot"] > 0
    _assert_correlated(transport)


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
@pytest.mark.parametrize("release_mode", ["valid", "busy", "unknown_direct"])
def test_public_legacy_tool_preserves_correlated_busy_cleanup(
    tmp_path, monkeypatch, operation, release_mode,
):
    from comsol_mcp import _model, _server, _state, _tools_params

    tree, body = _legacy_evaluation_case(operation)
    worker, transport = _worker(
        tmp_path, monkeypatch, tree, remove_admission_mode="busy", release_mode=release_mode,
    )
    root = worker.client().model("Model")
    server = _server.session_server
    monkeypatch.setattr(server, "_client", worker.client(), raising=False)
    monkeypatch.setattr(server, "_client_connected", True, raising=False)
    monkeypatch.setattr(server, "_current_model", root, raising=False)
    monkeypatch.setattr(server, "_current_model_origin", "bound-request", raising=False)
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model, "_read_workflow_state", lambda: {})

    payload = json.loads(getattr(_tools_params, operation)(**body))
    assert payload["success"] is False
    data = payload["data"]
    assert data["error_code"] == "PRE_DISPATCH_REFUSED"
    assert data["engine_state_unknown"] is False
    assert data["execution_state_unknown"] is (release_mode == "unknown_direct")
    assert data["safe_retry"] is False
    assert data["failure"]["code"] == "ENGINE_BUSY"
    assert data["failure"]["post_dispatch"] is False
    assert data["temporary_nodes"][0]["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert data["temporary_nodes"][0]["dispatched"] is False
    assert len(transport.release_frames) == 1
    if release_mode == "valid":
        assert transport.counts()["retained_nonroot"] == 0
        assert not any(owner.quarantined for owner in worker._leased_handle_owners.values())
    elif release_mode == "busy":
        assert data["handle_release_failure"]["code"] == "ENGINE_BUSY"
        assert data["handle_release_failure"]["release_status"] == "UNRESOLVED"
        assert data["handle_release_failure"]["execution_state_unknown"] is False
        assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
        assert transport.counts()["retained_nonroot"] > 0
    else:
        assert data["handle_release_failure"]["code"] == "OUTCOME_UNKNOWN"
        assert data["handle_release_failure"]["execution_state_unknown"] is True
        assert any(owner.quarantined for owner in worker._leased_handle_owners.values())
        assert transport.counts()["retained_nonroot"] > 0
    _assert_correlated(transport)


def test_public_legacy_tool_keeps_prior_failure_unknown(tmp_path, monkeypatch):
    from comsol_mcp import _model, _server, _state, _tools_params

    tree, body = _legacy_evaluation_case("evaluate_expressions")
    worker, transport = _worker(tmp_path, monkeypatch, tree, remove_admission_mode="busy")
    root = worker.client().model("Model")
    server = _server.session_server
    monkeypatch.setattr(server, "_client", worker.client(), raising=False)
    monkeypatch.setattr(server, "_client_connected", True, raising=False)
    monkeypatch.setattr(server, "_current_model", root, raising=False)
    monkeypatch.setattr(server, "_current_model_origin", "bound-request", raising=False)
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_model, "_read_workflow_state", lambda: {})

    def fail_during_evaluation(model, *_args, **_kwargs):
        with _temporary_numerical_feature(model, "EvalGlobal"):
            raise RuntimeError("prior evaluation failure")

    monkeypatch.setattr(_tools_params, "_evaluate_expression_safely", fail_during_evaluation)
    payload = json.loads(_tools_params.evaluate_expressions(**body))
    assert payload["success"] is False
    assert payload["data"]["engine_state_unknown"] is True
    assert payload["data"]["safe_retry"] is False
    assert transport.release_frames == []
    assert any(owner.quarantined for owner in worker._leased_handle_owners.values())


def test_nested_busy_admission_refusal_handled_inside_lease_releases_handles(
    tmp_path, monkeypatch,
):
    """The same nested refusal caught inside the active lease is still
    classified PRE_DISPATCH_REFUSED and releases the lease."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="busy")

    caught: list[BaseException] = []
    with handle_lease(worker):
        model = worker.client().model("Model")
        with temporary_node_inventory() as inventory:
            try:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass
            except NumericalCleanupError as exc:
                caught.append(exc)

    assert len(caught) == 1
    assert caught[0].code == "PRE_DISPATCH_REFUSED"
    assert caught[0].safe_retry is False
    record = inventory[0]
    assert record["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert record["dispatched"] is False
    assert record["cleanup_error"]["post_dispatch"] is False
    assert record["cleanup_error"]["execution_state_unknown"] is False
    assert record["cleanup_error"]["safe_retry"] is False
    assert len(transport.release_frames) == 1
    assert transport.counts()["retained_nonroot"] == 0
    assert getattr(worker, "_leased_handle_owners", {}) == {}
    _assert_correlated(transport)


def test_nested_unknown_admission_refusal_escapes_lease_and_quarantines(
    tmp_path, monkeypatch,
):
    """A nested admission refusal with execution_state_unknown=true keeps the
    full UNKNOWN quarantine: no release, stale handles retained, retry unsafe."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="unknown")

    with pytest.raises(EvaluationStateUnknownError) as caught:
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    reply = _fix1410a_removal_reply(transport)
    assert reply["failure"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert reply["failure"]["post_dispatch"] is False
    assert reply["failure"]["execution_state_unknown"] is True
    assert reply["failure"]["safe_retry"] is False
    assert caught.value.details["execution_state_unknown"] is True
    assert caught.value.details["safe_retry"] is False

    record = inventory[0]
    assert record["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert record["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert record["cleanup_error"]["safe_retry"] is False

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    assert worker.__dict__.get("_conditional_remove_unknown") is not None
    _assert_correlated(transport)


def test_forged_refusal_not_correlated_to_lease_still_quarantines(
    tmp_path, monkeypatch,
):
    """A synthetic JavaWorkerError in the exact proven shape cannot clear a
    lease unless its request was really submitted through this Worker and
    recorded by the active lease."""
    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    forged_id = "wrk-" + "0" * 32

    with pytest.raises(NumericalCleanupError):
        with handle_lease(worker):
            model = worker.client().model("Model")
            child = model.result()
            assert isinstance(child, RemoteJava)
            forged = JavaWorkerError("forged busy refusal", reply={
                "ok": False, "status": "FAILED",
                "type": "g2_remove_if_same_entity", "request_id": forged_id,
                "queued_at_ms": "1", "started_at_ms": "", "completed_at_ms": "2",
                "failure": {"code": "ENGINE_BUSY", "message": "forged",
                            "generation": _GENERATION, "removed": False,
                            "tag_absent_after_remove": False, "replaced": False,
                            "post_dispatch": False,
                            "execution_state_unknown": False, "safe_retry": True},
            })
            wrapper = NumericalCleanupError("forged cleanup wrapper")
            wrapper.code = "PRE_DISPATCH_REFUSED"
            wrapper.safe_retry = False
            raise wrapper from forged

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    assert forged_id not in worker._known_requests
    _assert_correlated(transport)


def test_unrelated_primary_over_busy_cause_still_quarantines_lease(
    tmp_path, monkeypatch,
):
    """A real busy refusal in the cause chain must not excuse an unrelated
    primary error escaping the lease: the lease stays quarantined."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="busy")

    with pytest.raises(RuntimeError, match="unrelated primary failure"):
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory():
                try:
                    with _temporary_numerical_feature(model, "EvalGlobal"):
                        pass
                except NumericalCleanupError as exc:
                    assert exc.code == "PRE_DISPATCH_REFUSED"
                    raise RuntimeError("unrelated primary failure") from exc

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    _assert_correlated(transport)


@pytest.mark.parametrize("unsafe_mode", ["nonbool", "contradiction"])
def test_nonexact_or_conflicting_busy_markers_fail_closed_to_unknown(
    tmp_path, monkeypatch, unsafe_mode,
):
    """post_dispatch must be exactly False at both levels: a 0 payload value or
    a top-level True conflicting with nested False is refused as UNKNOWN and
    keeps the lease quarantined with handles retained."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode=unsafe_mode)

    with pytest.raises(EvaluationStateUnknownError):
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    reply = _fix1410a_removal_reply(transport)
    assert reply["failure"]["code"] == "ENGINE_BUSY"
    if unsafe_mode == "contradiction":
        assert reply["post_dispatch"] is True
        assert reply["failure"]["post_dispatch"] is False
    else:
        assert reply["failure"]["post_dispatch"] == 0
        assert type(reply["failure"]["post_dispatch"]) is int

    record = inventory[0]
    assert record["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert record["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert record["cleanup_error"]["safe_retry"] is False

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    _assert_correlated(transport)


def test_prior_evaluation_failure_wrapper_never_clears_lease(tmp_path, monkeypatch):
    """A mixed cleanup wrapper carrying prior_evaluation_failure must keep the
    lease quarantined even when its direct cause is this lease's real
    correlated busy refusal."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="busy")

    with pytest.raises(NumericalCleanupError):
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory():
                try:
                    with _temporary_numerical_feature(model, "EvalGlobal"):
                        pass
                except NumericalCleanupError as exc:
                    assert exc.code == "PRE_DISPATCH_REFUSED"
                    assert isinstance(exc.__cause__, JavaWorkerError)
                    combined = NumericalCleanupError(
                        "evaluation failed; additionally, temporary numerical "
                        "cleanup failed"
                    )
                    combined.code = "PRE_DISPATCH_REFUSED"
                    combined.safe_retry = False
                    combined.details = {
                        "original_code": "ENGINE_BUSY",
                        "post_dispatch": False,
                        "execution_state_unknown": False,
                        "safe_retry": False,
                        "prior_evaluation_failure": {
                            "type": "JavaWorkerError",
                            "message": "mixed primary evaluation failure",
                        },
                    }
                    raise combined from exc.__cause__

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    _assert_correlated(transport)


def test_forged_submit_refusal_in_remove_gate_cannot_bypass_quarantine(
    tmp_path, monkeypatch,
):
    """A JavaWorkerError raised by submit with old top-level busy markers but
    no lease/known-request correlation cannot skip the conditional-remove
    quarantine inside the Worker gate."""
    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = _worker(tmp_path, monkeypatch, tree)
    real_submit = worker.submit

    def refusing_submit(kind, payload, **kwargs):
        if kind == "g2_remove_if_same_entity":
            raise JavaWorkerError("forged submit refusal", reply={
                "ok": False, "status": "FAILED",
                "type": "g2_remove_if_same_entity",
                "request_id": "wrk-" + "0" * 32,
                "post_dispatch": False, "execution_state_unknown": False,
                "failure": {"code": "ENGINE_BUSY", "message": "forged",
                            "post_dispatch": False,
                            "execution_state_unknown": False,
                            "safe_retry": True},
            })
        return real_submit(kind, payload, **kwargs)

    monkeypatch.setattr(worker, "submit", refusing_submit)

    with pytest.raises(NumericalCleanupError):
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory():
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    assert ("wrk-" + "0" * 32) not in worker._known_requests
    _assert_correlated(transport)


def test_unknown_family_code_escapes_lease_and_quarantines(tmp_path, monkeypatch):
    """A WORKER_REPLY_UNKNOWN admission refusal with false markers is never a
    proven refusal: the escaping chain stays UNKNOWN and the lease is
    quarantined with stale handles retained."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="unknown_code")

    with pytest.raises(EvaluationStateUnknownError):
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    reply = _fix1410a_removal_reply(transport)
    assert reply["failure"]["code"] == "WORKER_REPLY_UNKNOWN"
    assert reply["failure"]["post_dispatch"] is False
    assert reply["failure"]["execution_state_unknown"] is False

    record = inventory[0]
    assert record["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert record["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert record["cleanup_error"]["safe_retry"] is False

    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    _assert_correlated(transport)


def test_unknown_family_code_caught_inside_lease_still_quarantines(
    tmp_path, monkeypatch,
):
    """Even with the error caught inside the active lease, the recorded
    unknown-family conditional-removal reply blocks a clean release: the lease
    is quarantined as unresolved rather than releasing handles."""
    worker, transport = _fix1410a_busy_tree_worker(
        tmp_path, monkeypatch, remove_admission_mode="unknown_code")

    caught: list[BaseException] = []
    with handle_lease(worker):
        model = worker.client().model("Model")
        with temporary_node_inventory() as inventory:
            try:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass
            except EvaluationStateUnknownError as exc:
                caught.append(exc)

    assert len(caught) == 1
    assert caught[0].code == "EXECUTION_STATE_UNKNOWN"
    assert caught[0].details["execution_state_unknown"] is True
    record = inventory[0]
    assert record["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert transport.release_frames == []
    owners = getattr(worker, "_leased_handle_owners", {})
    assert owners and all(owner.quarantined for owner in owners.values())
    assert "unresolved_worker_state" in owners[next(iter(owners))].quarantine_reasons \
        or any("exception" in owner.quarantine_reasons for owner in owners.values())
    assert transport.counts()["retained_nonroot"] >= 1
    _assert_correlated(transport)
