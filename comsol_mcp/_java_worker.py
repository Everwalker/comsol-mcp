"""Private persistent-Java Worker client used by the W06 execution backend.

This module deliberately contains no MPh or JPype import.  It starts a Java 11
child that owns its COMSOL connection and speaks a token-authenticated,
loopback-only NDJSON protocol.  It is not an MCP tool and must be called only
through the execution service's per-server queue.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Callable, Iterator, Mapping, Sequence

from ._platform_process import process_identity
from ._platform_win_fs import private_mkdir
from ._lock_coordination import check_legacy_lock, lock_root, prepare_lock_root
from ._execution_contract import ExecutionContractError
from ._worker_ipc import (WORKER_TRANSPORT_LOOPBACK_TCP,
                          WORKER_TRANSPORT_NAMED_PIPE, WindowsNamedPipeServer,
                          WorkerIpcPlan, build_host_auth_proof_line, derive_worker_ipc_plan,
                          validate_requested_worker_transport, verify_worker_auth_challenge)


_UNCORRELATED_PROTOCOL_REJECTIONS = frozenset({
    "REQUEST_NOT_FOUND",
    "IDEMPOTENCY_KEY_CONFLICT",
    "UNKNOWN_COMMAND",
})

_D2_COMSOL_VERSION = "6.4.0.293"
_SOURCE_BINDING_PROTOCOL = 2
_SOURCE_BINDING_WORKER_BUILD_ID = "persistent-comsol-worker/source-snapshot-v2"
_SOURCE_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SOURCE_NAME_RE = re.compile(r"[^/\\\x00]+\.java\Z", re.IGNORECASE)
_MAX_SOURCE_BYTES = 2 * 1024 * 1024
_MAX_SOURCE_BASE64_CHARS = ((_MAX_SOURCE_BYTES + 2) // 3) * 4
_MAX_RELEASE_HANDLES = 512
_HANDLE_RELEASE_RPC_TIMEOUT_S = 30.0
_WORKER_HANDLE_ID_RE = re.compile(r"h-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_ROOT_REMOTE_JAVA_TYPES = frozenset({"com.comsol.model.Model"})
_D2_READ_RECEIVERS = {
    "nodeGroup": ("com.comsol.model.Model", {(): "com.comsol.model.NodeGroupList",
                                               ("java.lang.String",): "com.comsol.model.NodeGroup"}),
    "tags": ("com.comsol.model.NodeGroupList", {(): "[Ljava.lang.String;"}),
    "size": ("com.comsol.model.NodeGroup", {(): "int"}),
    "get": ("com.comsol.model.NodeGroup", {("int",): "com.comsol.model.ModelEntity"}),
    "feature": ("com.comsol.model.NodeGroup", {(): "com.comsol.model.NodeGroupList"}),
    "getAfter": ("com.comsol.model.NodeGroup", {(): "com.comsol.model.ModelEntity"}),
    "getContainer": ("com.comsol.model.PrimitiveModelEntity", {(): "com.comsol.model.PrimitiveModelEntity"}),
    "resolveModelPath": ("com.comsol.model.PrimitiveModelEntity", {(): "java.lang.String"}),
}
_D2_SUCCESS_ENVELOPE_FIELDS = frozenset({
    "ok", "request_id", "type", "status", "queued_at_ms", "started_at_ms", "completed_at_ms", "result",
})


@dataclass(eq=False)
class _HandleLeaseState:
    worker: Any
    generation: int
    owner_thread: int
    owner_task: Any
    parent: "_HandleLeaseState | None" = None
    handles: set[str] = field(default_factory=set)
    request_ids: set[str] = field(default_factory=set)
    fresh_request_ids: set[str] = field(default_factory=set)
    quarantine_reasons: set[str] = field(default_factory=set)
    quarantined: bool = False
    releasing: bool = False
    release_attempted: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)


_HANDLE_LEASE_CONTEXT: ContextVar[tuple[_HandleLeaseState, ...]] = ContextVar(
    "comsol_java_worker_handle_lease", default=(),
)
_WORKER_LOCK_CREATION_GUARD = threading.Lock()


def _worker_lock(worker: Any) -> Any:
    """Return the Worker's shared lock, installing it safely for partial instances."""
    lock = worker.__dict__.get("_lock")
    if lock is not None:
        return lock
    with _WORKER_LOCK_CREATION_GUARD:
        lock = worker.__dict__.get("_lock")
        if lock is None:
            lock = threading.RLock()
            worker.__dict__["_lock"] = lock
    return lock


def _handle_lease_owner() -> tuple[int, Any]:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


def _same_handle_lease_owner(state: _HandleLeaseState, owner: tuple[int, Any]) -> bool:
    return state.owner_thread == owner[0] and state.owner_task is owner[1]


def _active_handle_lease(worker: Any) -> _HandleLeaseState | None:
    owner = _handle_lease_owner()
    stack = _HANDLE_LEASE_CONTEXT.get()
    for state in reversed(stack):
        if state.worker is not worker:
            continue
        if _same_handle_lease_owner(state, owner):
            return state
    # ContextVars are copied into child tasks. A child must not mutate an
    # inherited lease which its parent could finish concurrently.
    for state in stack:
        if state.worker is worker and not _same_handle_lease_owner(state, owner):
            with state.lock:
                state.quarantined = True
                state.quarantine_reasons.add("cross_task_context")
    return None


def _quarantine_handle_lease(worker: Any, *, reason: str = "unexpected") -> None:
    for state in _HANDLE_LEASE_CONTEXT.get():
        if state.worker is worker:
            with state.lock:
                state.quarantined = True
                state.quarantine_reasons.add(reason)


def _record_handle_lease_request(worker: Any, request_id: str) -> None:
    state = _active_handle_lease(worker)
    if state is not None:
        with state.lock:
            state.request_ids.add(request_id)


def _enter_worker_submission(worker: Any, kind: str, release_token: Any = None) -> None:
    gate = worker.__dict__.setdefault(
        "_handle_submission_gate", threading.Condition(threading.RLock()),
    )
    with gate:
        current_thread = threading.get_ident()
        release_owner = worker.__dict__.get("_handle_release_owner_thread")
        while release_owner is not None and release_owner != current_thread:
            gate.wait()
            release_owner = worker.__dict__.get("_handle_release_owner_thread")
        if release_owner is not None and not (
                kind == "g2_release_handles"
                and release_token is worker.__dict__.get("_handle_release_token")):
            raise JavaWorkerError("Worker submission overlapped handle release", reply={
                "status": "FAILED", "code": "HANDLE_RELEASE_IN_PROGRESS",
                "source_operation_dispatched": False, "safe_retry": True,
            })
        if kind == "g2_release_handles" and release_owner is None:
            raise JavaWorkerError("Handle release requests must use release_handles()", reply={
                "status": "FAILED", "code": "HANDLE_RELEASE_REQUIRES_LEASE",
                "source_operation_dispatched": False, "safe_retry": False,
            })
        worker.__dict__["_active_handle_submitters"] = (
            worker.__dict__.get("_active_handle_submitters", 0) + 1
        )


def _leave_worker_submission(worker: Any) -> None:
    gate = worker.__dict__.setdefault(
        "_handle_submission_gate", threading.Condition(threading.RLock()),
    )
    with gate:
        active = worker.__dict__.get("_active_handle_submitters", 0)
        worker.__dict__["_active_handle_submitters"] = max(0, active - 1)
        gate.notify_all()


def _lease_contains(owner: _HandleLeaseState, current: _HandleLeaseState | None) -> bool:
    while current is not None:
        if current is owner:
            return True
        current = current.parent
    return False


def _request_worker_handles(value: Any) -> set[str]:
    if not isinstance(value, Mapping):
        return set()
    found = set()
    for key in ("handle", "left_handle", "right_handle", "collection_handle", "expected_handle"):
        child = value.get(key)
        if type(child) is str and _WORKER_HANDLE_ID_RE.fullmatch(child):
            found.add(child)
    return found


def _begin_handle_lease_request(worker: Any, request_id: str,
                                body: Mapping[str, Any]) -> None:
    current = _active_handle_lease(worker)
    handles = _request_worker_handles(body)
    lock = _worker_lock(worker)
    owners_to_quarantine: set[_HandleLeaseState] = set()
    with lock:
        active = worker.__dict__.setdefault("_active_handle_requests", {})
        active[request_id] = {"handles": handles, "lease": current}
        owners = worker.__dict__.setdefault("_leased_handle_owners", {})
        for handle in handles:
            owner = owners.get(handle)
            if owner is not None and not _lease_contains(owner, current):
                owners_to_quarantine.add(owner)
    for owner in owners_to_quarantine:
        with owner.lock:
            owner.quarantined = True
            owner.quarantine_reasons.add("handle_owned_by_other_lease")


def _complete_handle_lease_request(worker: Any, request_id: str) -> None:
    lock = _worker_lock(worker)
    with lock:
        getattr(worker, "_active_handle_requests", {}).pop(request_id, None)


def _reply_has_decoded_handle(kind: str, value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if "$worker_handle" in value:
        return True
    return (kind == "g2_nodegroup_read" and isinstance(value.get("value"), Mapping)
            and "$worker_handle" in value["value"])


def _mark_fresh_handle_reply(worker: Any, request_id: str) -> None:
    state = _active_handle_lease(worker)
    if state is not None:
        with state.lock:
            if request_id in state.request_ids:
                state.fresh_request_ids.add(request_id)


def _consume_fresh_handle_reply(worker: Any, reply: Mapping[str, Any]) -> bool:
    request_id = reply.get("request_id")
    if type(request_id) is not str:
        return False
    state = _active_handle_lease(worker)
    if state is None:
        return False
    with state.lock:
        if request_id not in state.fresh_request_ids:
            return False
        state.fresh_request_ids.remove(request_id)
        return True


def _revoke_fresh_handle_reply(worker: Any, request_id: str) -> None:
    owner = _handle_lease_owner()
    for state in _HANDLE_LEASE_CONTEXT.get():
        if state.worker is worker and _same_handle_lease_owner(state, owner):
            with state.lock:
                state.fresh_request_ids.discard(request_id)


def _track_fresh_remote_handle(worker: Any, handle: Any, generation: Any,
                               java_type: Any, *, fresh_response: bool) -> None:
    state = _active_handle_lease(worker)
    if state is None or not fresh_response:
        return
    if (type(handle) is not str or not _WORKER_HANDLE_ID_RE.fullmatch(handle)
            or type(generation) is not int or type(java_type) is not str or not java_type):
        _quarantine_handle_lease(worker)
        return
    if generation != state.generation or generation != worker.generation:
        _quarantine_handle_lease(worker)
        return
    # Model handles are operation roots. Their lifetime is owned by the
    # caller, so a lease must never release them with its temporary children.
    if java_type in _ROOT_REMOTE_JAVA_TYPES:
        return
    lock = _worker_lock(worker)
    prior_owner = None
    with lock:
        owners = worker.__dict__.setdefault("_leased_handle_owners", {})
        prior_owner = owners.get(handle)
        if prior_owner is None:
            with state.lock:
                state.handles.add(handle)
            owners[handle] = state
    if prior_owner is not None:
        _quarantine_handle_lease(worker)
        with prior_owner.lock:
            prior_owner.quarantined = True
            prior_owner.quarantine_reasons.add("overlapping_handle_owner")


def _promote_remote_root(value: "RemoteJava") -> None:
    worker, handle = value._worker, value._handle
    active = _active_handle_lease(worker)
    lock = _worker_lock(worker)
    with lock:
        owner = getattr(worker, "_leased_handle_owners", {}).get(handle)
        if owner is not None and _lease_contains(owner, active):
            with owner.lock:
                owner.handles.discard(handle)
            worker._leased_handle_owners.pop(handle, None)
        elif owner is not None:
            with owner.lock:
                owner.quarantined = True
                owner.quarantine_reasons.add("cross_lease_root_promotion")


def _handle_lease_uncertain(state: _HandleLeaseState, *, allow_quarantined: bool = False) -> bool:
    with state.lock:
        if state.quarantined and not allow_quarantined:
            return True
        request_ids = tuple(state.request_ids)
        if state.fresh_request_ids:
            return True
    worker = state.worker
    try:
        if worker.generation != state.generation:
            return True
        if (getattr(worker, "_startup_unknown", None) is not None
                or getattr(worker, "_retirement_unknown", None) is not None
                or any(value is not None for value in getattr(worker, "_unknown_operations", {}).values())):
            return True
        operation_context = getattr(getattr(worker, "_operation_context", None), "value", None)
        if operation_context and operation_context[2].get("first_unknown") is not None:
            return True
        with _worker_lock(worker):
            if worker.__dict__.get("_conditional_remove_unknown") is not None:
                return True
            known = getattr(worker, "_known_requests", {})
            for reply in known.values():
                if (not isinstance(reply, Mapping)
                        or reply.get("status") not in {"SUCCEEDED", "FAILED"}
                        or _structured_worker_unknown(reply)):
                    return True
                if reply.get("type") == "g2_remove_if_same_entity":
                    failure = reply.get("failure")
                    failure_code = (failure.get("code")
                                    if isinstance(failure, Mapping) else None)
                    if (_worker_unknown_outcome_code(reply.get("code"))
                            or _worker_unknown_outcome_code(failure_code)):
                        # An unknown-family code contradicts any false
                        # execution-state markers: the removal outcome is not
                        # known, so no lease may release on this record.
                        return True
            active_requests = getattr(worker, "_active_handle_requests", {})
            if active_requests:
                return True
            for request_id in request_ids:
                if request_id not in known:
                    return True
        from ._domain_outcome import current_witness
        witness = current_witness()
        while witness is not None:
            if (getattr(witness, "unknown_worker_replies", 0)
                    or getattr(witness, "active_worker_requests", set())):
                return True
            witness = getattr(witness, "_parent_witness", None)
    except BaseException:
        # An uninspectable operation/request witness cannot authorize release.
        return True
    return False


def _merge_handle_lease(child: _HandleLeaseState, parent: _HandleLeaseState) -> None:
    with child.lock:
        handles = set(child.handles)
        request_ids = set(child.request_ids)
        fresh_request_ids = set(child.fresh_request_ids)
        quarantine_reasons = set(child.quarantine_reasons)
        quarantined = child.quarantined
        release_attempted = child.release_attempted
    with parent.lock:
        parent.handles.update(handles)
        parent.request_ids.update(request_ids)
        parent.fresh_request_ids.update(fresh_request_ids)
        parent.quarantine_reasons.update(quarantine_reasons)
        parent.release_attempted |= release_attempted
        parent.quarantined |= quarantined or child.generation != parent.generation
        if child.generation != parent.generation:
            parent.quarantine_reasons.add("nested_generation_mismatch")
    lock = _worker_lock(child.worker)
    with lock:
        owners = getattr(child.worker, "_leased_handle_owners", {})
        for handle in handles:
            if owners.get(handle) is child:
                owners[handle] = parent


@contextmanager
def handle_lease(worker: "PersistentJavaWorker") -> Iterator[None]:
    """Release only fresh, generation-matched non-root handles on clean exit.

    Nesting for the same worker folds into the outer lease. An exception,
    unresolved request, unknown operation witness, or inherited cross-task
    context quarantines the handles instead of risking an invalid release.
    The only exception to the exception rule is a Worker refusal that is
    proven pre-dispatch: its correlated FAILED reply marks every leased
    request resolved with a known execution state, so the lease still
    releases normally when that refusal propagates out of the operation.
    Callers must scope the complete operation that uses the proxies; this must
    not be wrapped around an individual Worker request. A handle-bearing reply
    with a caller-supplied request ID quarantines the lease: the current Worker
    protocol exposes no replay/freshness receipt, so local ID absence cannot
    prove that the remote reply created these handles. It is not implicitly
    entered by ``operation_context``; callers must scope the full callback,
    including any result readback and cleanup, before service finalization.
    """
    if type(worker) is not PersistentJavaWorker:
        raise TypeError("handle_lease requires a PersistentJavaWorker")
    generation = worker.generation
    owner = _handle_lease_owner()
    stack = _HANDLE_LEASE_CONTEXT.get()
    for inherited in stack:
        if inherited.worker is worker and not _same_handle_lease_owner(inherited, owner):
            with inherited.lock:
                inherited.quarantined = True
    parent = next((state for state in reversed(stack)
                   if state.worker is worker and _same_handle_lease_owner(state, owner)), None)
    state = _HandleLeaseState(worker, generation, owner[0], owner[1], parent=parent)
    token = _HANDLE_LEASE_CONTEXT.set((*stack, state))
    active_error: BaseException | None = None
    proven_pre_dispatch_refusal = False
    try:
        yield
    except BaseException as exc:
        active_error = exc
        proven_pre_dispatch_refusal = _exception_proven_pre_dispatch_refusal(
            exc, worker=worker, state=state)
        with state.lock:
            if not proven_pre_dispatch_refusal:
                state.quarantined = True
                state.quarantine_reasons.add("exception")
        raise
    finally:
        if parent is not None:
            _HANDLE_LEASE_CONTEXT.reset(token)
            _merge_handle_lease(state, parent)
        else:
            try:
                releasable = active_error is None or proven_pre_dispatch_refusal
                if releasable and _handle_lease_uncertain(state, allow_quarantined=True):
                    _quarantine_handle_lease(worker, reason="unresolved_worker_state")
                with state.lock:
                    handles = sorted(state.handles)
                    quarantined = state.quarantined
                if releasable and handles and not quarantined:
                    try:
                        with state.lock:
                            state.releasing = True
                            state.release_attempted = True
                        worker.release_handles(handles, generation=generation)
                    except BaseException as release_error:
                        with state.lock:
                            state.quarantined = True
                            state.quarantine_reasons.add("release_failed")
                        # A second refusal while releasing handles must not
                        # replace the already-proven numerical cleanup error.
                        # The lease remains quarantined because the release
                        # itself was not confirmed.
                        if not (isinstance(release_error, Exception)
                                and active_error is not None
                                and getattr(active_error, "code", None) == "PRE_DISPATCH_REFUSED"):
                            raise
                        from ._model_ops import NumericalCleanupError
                        from ._state import ToolExecutionError
                        if not isinstance(active_error, (NumericalCleanupError, ToolExecutionError)):
                            raise
                        details = getattr(active_error, "details", None)
                        details = dict(details) if isinstance(details, Mapping) else {}
                        reply = getattr(release_error, "reply", None)
                        failure = reply.get("failure") if isinstance(reply, Mapping) else None
                        code = failure.get("code") if isinstance(failure, Mapping) else None
                        details["handle_release_failure"] = {
                            "type": type(release_error).__name__,
                            "code": code,
                            "message": str(release_error)[:300],
                            "release_status": "UNRESOLVED",
                            "execution_state_unknown": not _pre_dispatch_refusal_markers(reply),
                            "safe_retry": False,
                        }
                        active_error.details = details
                        active_error.safe_retry = False
                        if details["handle_release_failure"]["execution_state_unknown"]:
                            active_error.execution_state_unknown = True
                        if isinstance(active_error, ToolExecutionError):
                            active_error.data["handle_release_failure"] = details["handle_release_failure"]
                elif active_error is None and handles and quarantined:
                    try:
                        with state.lock:
                            reasons = frozenset(state.quarantine_reasons)
                            release_attempted = state.release_attempted
                            request_ids = tuple(state.request_ids)
                        if (parent is None and generation == worker.generation
                                and reasons == frozenset({"terminal_worker_failure"})
                                and not release_attempted
                                and not _handle_lease_uncertain(state, allow_quarantined=True)):
                            from ._ephemeral_result_ticket import _record_quarantined_handle_lease
                            _record_quarantined_handle_lease(
                                worker, generation, state, tuple(handles), request_ids,
                            )
                    except BaseException:
                        # A missing or malformed ticket attestation keeps the
                        # normal quarantine behavior and cannot authorize a release.
                        pass
            finally:
                _HANDLE_LEASE_CONTEXT.reset(token)


def _structured_worker_unknown(value: Any) -> bool:
    """Find the Worker's structured uncertainty signals, including nested details."""
    if isinstance(value, Mapping):
        return (any(value.get(key) is True for key in (
            "execution_state_unknown", "engine_state_unknown", "outcome_unknown",
            "timeout", "unobserved", "serialization_failed"))
            or value.get("code") in ("EXECUTION_STATE_UNKNOWN", "UNKNOWN", "WORKER_UNRESPONSIVE",
                                     "RPC_TIMEOUT", "OUTCOME_UNKNOWN", "SERIALIZATION_FAILED")
            or value.get("status") == "UNKNOWN"
            or any(_structured_worker_unknown(child) for child in value.values()))
    return isinstance(value, (list, tuple)) and any(_structured_worker_unknown(child) for child in value)


def _protocol_worker_unknown(reply: Any, *, connect_result: bool = False) -> bool:
    """Inspect protocol evidence without interpreting ordinary operation results."""
    if not isinstance(reply, Mapping):
        return False
    fields = ("failure", "details", "health", "execution_state_unknown",
              "engine_state_unknown", "outcome_unknown", "timeout", "unobserved",
              "serialization_failed", "code", "status")
    evidence = {key: reply.get(key) for key in fields}
    if connect_result:
        evidence["result"] = reply.get("result")
    return _structured_worker_unknown(evidence)


def _worker_unknown_outcome_code(code: Any) -> bool:
    """Unknown-outcome Worker code family, matching _model_ops._unknown_worker_code.

    Any code containing UNKNOWN, plus the unresponsive/timeout/serialization
    family, denotes an unknown or unobserved outcome and is never a known
    pre-dispatch refusal, even alongside false execution-state markers.
    """
    return (isinstance(code, str)
            and ("UNKNOWN" in code
                 or code in ("WORKER_UNRESPONSIVE", "ENGINE_UNRESPONSIVE",
                             "RPC_TIMEOUT", "SERIALIZATION_FAILED")))


def _pre_dispatch_refusal_markers(reply: Any) -> bool:
    """Exact-boolean proof that a FAILED Worker reply was refused pre-dispatch.

    The Java Worker publishes post_dispatch and execution_state_unknown inside
    its nested failure mapping for admission refusals. Every marker present at
    either level must be exactly False (identity-checked, so an explicit None,
    0, or any other value fails closed), at least one level must assert each
    marker, and any contradictory or structured UNKNOWN signal fails closed,
    including a generic unknown-family outcome code at either level.
    """
    if (not isinstance(reply, Mapping) or reply.get("ok") is not False
            or reply.get("status") != "FAILED"):
        return False
    failure = reply.get("failure")
    if not isinstance(failure, Mapping):
        return False
    code = failure.get("code")
    if not isinstance(code, str) or not code:
        return False
    for observed in (reply.get("code"), code):
        if _worker_unknown_outcome_code(observed):
            return False
    for key in ("post_dispatch", "execution_state_unknown"):
        if key in reply and reply[key] is not False:
            return False
        if key in failure and failure[key] is not False:
            return False
        if reply.get(key) is not False and failure.get(key) is not False:
            return False
    return not _structured_worker_unknown(reply)


def _task_reply_unresolved(reply: Any, request_id: Any, kind: Any, *, allow_active: bool = False) -> bool:
    if not isinstance(reply, Mapping):
        return True
    failure = reply.get("failure")
    result = reply.get("result")
    return (
        reply.get("request_id") != request_id or reply.get("type") != kind
        or reply.get("status") not in (("SUCCEEDED", "FAILED", "QUEUED", "RUNNING") if allow_active
                                       else ("SUCCEEDED", "FAILED"))
        or (reply.get("status") in ("QUEUED", "RUNNING")
            and (reply.get("ok") is not True or failure is not None))
        or (reply.get("status") == "SUCCEEDED"
            and (reply.get("ok") is not True or "result" not in reply))
        or (kind == "connect" and reply.get("status") == "SUCCEEDED" and (
            not isinstance(result, Mapping) or result.get("connected") is not True
            or not isinstance(result.get("server"), str) or not result.get("server")
            or type(result.get("generation")) is not int or result["generation"] < 1
            or not isinstance(result.get("instance_id"), str) or not result.get("instance_id")
            or not isinstance(result.get("engine_version"), str) or not result.get("engine_version")))
        or (reply.get("status") == "FAILED" and (
            reply.get("ok") is not False or not isinstance(failure, Mapping)
            or not isinstance(failure.get("code"), str) or not failure.get("code")
            or (reply.get("execution_state_unknown") is not False
                and failure.get("execution_state_unknown") is not False)))
        or _protocol_worker_unknown(reply, connect_result=kind == "connect")
        or _incomplete_allowlist_refusal(reply))


def _control_reply_unresolved(reply: Any, kind: str, request_id: Any, known_type: Any) -> bool:
    if not isinstance(reply, Mapping):
        return True
    status = reply.get("status")
    if kind == "health":
        return (status != "HEALTHY" or reply.get("ok") is not True
                or type(reply.get("generation")) is not int or reply["generation"] < 1
                or not isinstance(reply.get("instance_id"), str) or not reply.get("instance_id")
                or type(reply.get("connected")) is not bool
                or not isinstance(reply.get("server"), str)
                or _structured_worker_unknown(reply))
    failure = reply.get("failure")
    return (
        status not in ("SUCCEEDED", "FAILED", "QUEUED", "RUNNING")
        or reply.get("request_id") != request_id
        or not isinstance(reply.get("type"), str) or not reply["type"]
        or not isinstance(known_type, str) or not known_type or reply["type"] != known_type
        or (status in ("QUEUED", "RUNNING") and (reply.get("ok") is not True or failure is not None))
        or (status == "SUCCEEDED" and (reply.get("ok") is not True or "result" not in reply))
        or (status == "FAILED" and (
            reply.get("ok") is not False or not isinstance(failure, Mapping)
            or not isinstance(failure.get("code"), str) or not failure.get("code")
            or (reply.get("execution_state_unknown") is not False
                and failure.get("execution_state_unknown") is not False)))
        or (status == "SUCCEEDED" and reply.get("type") == "connect"
            and _task_reply_unresolved(reply, request_id, "connect"))
        or _protocol_worker_unknown(reply, connect_result=reply.get("type") == "connect")
        or _incomplete_allowlist_refusal(reply))


class JavaWorkerError(RuntimeError):
    """Structured failure returned by the private worker protocol."""

    def __init__(self, message: str, *, reply: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        # Keep the decoded protocol object on the exception so a legacy
        # callback can preserve explicit execution-state signals while its
        # human-readable ``str(exc)`` remains backward compatible.
        self.reply: dict[str, Any] = dict(reply) if isinstance(reply, Mapping) else {}
        failure = self.reply.get("failure")
        self.failure: dict[str, Any] = dict(failure) if isinstance(failure, Mapping) else {}
        self.execution_state_unknown = _structured_worker_unknown(self.reply)


def _correlated_pre_dispatch_refusal(
    error: BaseException, *, worker: "PersistentJavaWorker",
    state: _HandleLeaseState,
) -> bool:
    """True only when the error carries this lease's recorded removal refusal.

    The refusal must name the conditional-remove command, its request ID must
    be one this lease recorded, and the Worker's verbatim per-request record
    must contain the same proven FAILED refusal. A synthesized, stale, or
    foreign JavaWorkerError therefore never clears a lease.
    """
    if (not isinstance(error, JavaWorkerError)
            or error.execution_state_unknown is not False
            or not _pre_dispatch_refusal_markers(error.reply)):
        return False
    reply = error.reply
    if reply.get("type") != "g2_remove_if_same_entity":
        return False
    request_id = reply.get("request_id")
    if type(request_id) is not str or not request_id:
        return False
    with state.lock:
        leased_request = request_id in state.request_ids
    if not leased_request or worker.generation != state.generation:
        return False
    with _worker_lock(worker):
        recorded = getattr(worker, "_known_requests", {}).get(request_id)
    if (not isinstance(recorded, Mapping)
            or recorded.get("request_id") != request_id
            or recorded.get("type") != "g2_remove_if_same_entity"
            or recorded.get("status") != "FAILED"
            or not _pre_dispatch_refusal_markers(recorded)
            or reply.get("failure") != recorded.get("failure")):
        return False
    failure = recorded["failure"]
    generation = failure.get("generation")
    return generation is None or (
        type(generation) is int and generation == state.generation
    )


def _classified_pre_dispatch_wrapper(error: BaseException) -> bool:
    """True only for the explicit PRE_DISPATCH_REFUSED cleanup wrapper marks.

    This is the _model_ops convention for a refusal its classifier already
    handled with no prior evaluation failure. A mixed wrapper carrying
    prior_evaluation_failure never clears the lease even if its cause is
    itself a correlated refusal; any other exception between the lease and
    the Worker error keeps the lease quarantined.
    """
    if getattr(error, "code", None) != "PRE_DISPATCH_REFUSED":
        return False
    safe_retry = getattr(error, "safe_retry", None)
    if safe_retry is not None and safe_retry is not False:
        return False
    details = getattr(error, "details", None)
    if details is None:
        return True
    if not isinstance(details, Mapping):
        return False
    if "prior_evaluation_failure" in details:
        return False
    for key in ("post_dispatch", "execution_state_unknown", "safe_retry"):
        if key in details and details[key] is not False:
            return False
    return True


def _exception_proven_pre_dispatch_refusal(
    exc: BaseException | None, *, worker: "PersistentJavaWorker",
    state: _HandleLeaseState,
) -> bool:
    """True only for this lease's real conditional-remove refusal.

    The proven, lease-correlated Worker refusal must be the propagated error
    itself or sit at the end of a chain made only of _model_ops
    PRE_DISPATCH_REFUSED cleanup wrappers. Ambient context and unrelated
    primary errors never clear the lease.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _correlated_pre_dispatch_refusal(current, worker=worker, state=state):
            return True
        if not _classified_pre_dispatch_wrapper(current):
            return False
        current = current.__cause__
    return False


def _raise_without_exception_context(error: BaseException) -> None:
    """Raise a public error without retaining the active private exception."""
    try:
        raise error from None
    except BaseException as public_error:
        public_error.__context__ = None
        raise


def _source_binding_refusal(request: Mapping[str, Any], code: str, message: str) -> JavaWorkerError:
    """A code request refused before its operation frame reaches the Worker."""
    request_id = request.get("request_id")
    failure = {"code": code, "message": message, "source_operation_dispatched": False,
               "execution_state_unknown": False, "safe_retry": False}
    reply = {"ok": False, "status": "FAILED", "request_id": request_id,
             "type": request.get("type"), "code": code, "message": message,
             "source_operation_dispatched": False, "execution_state_unknown": False,
             "safe_retry": False, "failure": failure}
    return JavaWorkerError(message, reply=reply)


_LOCAL_PREDISPATCH_CAPABILITY = object()
_LOCAL_PREDISPATCH_MESSAGE = "Worker connection failed before code_execute dispatch"
_LOCAL_SERIALIZATION_MESSAGE = "Worker code request could not be serialized before dispatch"
_LOCAL_PREDISPATCH_VARIANTS = {
    "connect": (
        "WORKER_SOURCE_BINDING_UNAVAILABLE",
        _LOCAL_PREDISPATCH_MESSAGE,
        "connection_failed",
    ),
    "request_serialization": (
        "WORKER_REQUEST_SERIALIZATION_FAILED",
        _LOCAL_SERIALIZATION_MESSAGE,
        "request_serialization_failed",
    ),
}
_LOCAL_PREDISPATCH_STAGES = frozenset(_LOCAL_PREDISPATCH_VARIANTS)


class _JavaWorkerLocalPreDispatchToken:
    """One invocation-bound witness, consumed across all its error objects."""

    def __init__(self, *, worker: Any, request_id: str, source_snapshot: Any,
                 model_tag: str, source_sha256: str, entrypoint: str) -> None:
        self.worker = worker
        self.request_id = request_id
        self.operation_type = "code_execute"
        self.source_snapshot = source_snapshot
        self.model_tag = model_tag
        self.source_sha256 = source_sha256
        self.entrypoint = entrypoint
        self._consumed = False
        self._consume_lock = threading.Lock()


def _new_local_predispatch_context(*, worker: Any, request_id: str,
                                   source_snapshot: Any, model_tag: str,
                                   source_sha256: str, entrypoint: str
                                   ) -> _JavaWorkerLocalPreDispatchToken:
    """Bind the token to the exact Worker invocation before dispatch."""
    return _JavaWorkerLocalPreDispatchToken(
        worker=worker, request_id=request_id, source_snapshot=source_snapshot,
        model_tag=model_tag, source_sha256=source_sha256, entrypoint=entrypoint,
    )


def _local_predispatch_context_matches(request: Mapping[str, Any], context: Any,
                                       worker: Any) -> bool:
    if type(context) is not _JavaWorkerLocalPreDispatchToken:
        return False
    snapshot = context.source_snapshot
    model_tag = context.model_tag
    source_sha256 = context.source_sha256
    entrypoint = context.entrypoint
    if (context.worker is not worker
            or context.operation_type != "code_execute"
            or type(context.request_id) is not str or not context.request_id
            or request.get("type") != context.operation_type
            or request.get("request_id") != context.request_id
            or type(model_tag) is not str or not model_tag or request.get("tag") != model_tag
            or type(source_sha256) is not str
            or request.get("expected_source_sha256") != source_sha256
            or type(entrypoint) is not str or not entrypoint
            or request.get("entrypoint") != entrypoint):
        return False
    try:
        raw_bytes = _validate_source_snapshot_fields(request)
        snapshot_bytes = snapshot.raw_bytes
        snapshot_sha256 = snapshot.sha256
        snapshot_name = snapshot.path.name
    except (AttributeError, JavaWorkerError, TypeError):
        return False
    return (type(snapshot_bytes) is bytes and raw_bytes == snapshot_bytes
            and hashlib.sha256(raw_bytes).hexdigest() == source_sha256
            and snapshot_sha256 == source_sha256
            and snapshot_name == request.get("source_name"))


class _JavaWorkerLocalPreDispatchRefusal(JavaWorkerError):
    """Private proof for one local failure before code_execute dispatch."""

    def __init__(self, request: Mapping[str, Any], *, worker: Any,
                 context: _JavaWorkerLocalPreDispatchToken,
                 capability: object, stage: str = "connect",
                 cause_type: str | None = None) -> None:
        if (capability is not _LOCAL_PREDISPATCH_CAPABILITY
                or stage not in _LOCAL_PREDISPATCH_VARIANTS
                or not _local_predispatch_context_matches(request, context, worker)):
            raise TypeError("local pre-dispatch refusal requires a matching JavaWorker call context")
        code, message, reason = _LOCAL_PREDISPATCH_VARIANTS[stage]
        if stage == "request_serialization" and (
                type(cause_type) is not str
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type)):
            raise TypeError("local serialization refusal requires a safe exception type")
        if stage == "connect":
            cause_type = None
        base = _source_binding_refusal(request, code, message)
        reply = dict(base.reply)
        failure = dict(reply["failure"])
        identity = {
            "model_tag": context.model_tag,
            "source_sha256": context.source_sha256,
            "entrypoint": context.entrypoint,
        }
        reply.update(identity)
        failure.update(identity)
        for record in (reply, failure):
            record["reason"] = reason
            record["transport_stage"] = stage
            if cause_type is not None:
                record["cause_type"] = cause_type
        reply["failure"] = failure
        super().__init__(message, reply=reply)
        self._local_capability = capability
        self._worker_origin = worker
        self._call_context = context
        self._call_token = context
        self.request_id = context.request_id
        self.operation_type = context.operation_type
        self.model_tag = context.model_tag
        self.source_sha256 = context.source_sha256
        self.entrypoint = context.entrypoint
        self.source_snapshot_origin = context.source_snapshot
        self.transport_stage = stage
        self.reason = reason
        self.cause_type = cause_type
        self.source_operation_dispatched = False
        self.execution_state_unknown = False
        self.safe_retry = False


def _local_source_binding_refusal(worker: Any, request: Mapping[str, Any], *,
                                  context: Any) -> _JavaWorkerLocalPreDispatchRefusal | None:
    if not _local_predispatch_context_matches(request, context, worker):
        return None
    return _JavaWorkerLocalPreDispatchRefusal(
        request, worker=worker, context=context, capability=_LOCAL_PREDISPATCH_CAPABILITY,
    )


def _local_request_serialization_refusal(
    worker: Any, request: Mapping[str, Any], *, context: Any, cause_type: str,
) -> _JavaWorkerLocalPreDispatchRefusal | None:
    if not _local_predispatch_context_matches(request, context, worker):
        return None
    return _JavaWorkerLocalPreDispatchRefusal(
        request, worker=worker, context=context,
        capability=_LOCAL_PREDISPATCH_CAPABILITY,
        stage="request_serialization", cause_type=cause_type,
    )


def _local_predispatch_error_variant(
    error: BaseException, *, worker: Any, context: Any,
) -> tuple[str, str, str] | None:
    if (type(error) is not _JavaWorkerLocalPreDispatchRefusal
            or error._local_capability is not _LOCAL_PREDISPATCH_CAPABILITY
            or error._worker_origin is not worker
            or type(context) is not _JavaWorkerLocalPreDispatchToken
            or error._call_context is not context or error._call_token is not context
            or context.worker is not worker
            or error.source_snapshot_origin is not context.source_snapshot
            or error.request_id != context.request_id
            or error.operation_type != "code_execute"
            or error.model_tag != context.model_tag
            or error.source_sha256 != context.source_sha256
            or error.entrypoint != context.entrypoint
            or error.source_operation_dispatched is not False
            or error.execution_state_unknown is not False or error.safe_retry is not False
            or error.__cause__ is not None or error.__context__ is not None):
        return None
    stage = error.transport_stage
    variant = _LOCAL_PREDISPATCH_VARIANTS.get(stage)
    if variant is None:
        return None
    code, message, reason = variant
    if str(error) != message or error.reason != reason:
        return None
    raw = error.reply
    failure = raw.get("failure") if isinstance(raw, Mapping) else None
    nested = error.failure
    if not isinstance(failure, Mapping) or not isinstance(nested, Mapping) or dict(failure) != dict(nested):
        return None
    identity = {
        "model_tag": context.model_tag,
        "source_sha256": context.source_sha256,
        "entrypoint": context.entrypoint,
    }
    for record in (raw, failure, nested):
        if (record.get("code") != code or record.get("message") != message
                or record.get("reason") != reason
                or record.get("transport_stage") != stage
                or record.get("source_operation_dispatched") is not False
                or record.get("execution_state_unknown") is not False
                or record.get("safe_retry") is not False
                or any(record.get(name) != value for name, value in identity.items())):
            return None
    if (raw.get("ok") is not False or raw.get("status") != "FAILED"
            or raw.get("request_id") != context.request_id
            or raw.get("type") != "code_execute"
            or "success" in raw or "result" in raw
            or "_source_binding_verified" in raw):
        return None
    if stage == "request_serialization":
        cause_type = error.cause_type
        if (type(cause_type) is not str
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type)
                or any(record.get("cause_type") != cause_type for record in (raw, failure, nested))):
            return None
    elif error.cause_type is not None or any("cause_type" in record for record in (raw, failure, nested)):
        return None
    return variant


def _local_predispatch_error_matches_call(
    error: BaseException, *, worker: Any, request: Mapping[str, Any], context: Any,
) -> bool:
    if not _local_predispatch_context_matches(request, context, worker):
        return False
    variant = _local_predispatch_error_variant(error, worker=worker, context=context)
    if variant is None:
        return False
    token = context
    with token._consume_lock:
        return not token._consumed


def _validated_local_predispatch_refusal_reply(
    error: BaseException, *, worker: Any, request_id: str, operation_type: str,
    context: Any, model_tag: str, source_sha256: str, entrypoint: str,
    source_snapshot: Any,
) -> dict[str, Any] | None:
    """Consume one private local proof only for its exact invocation and snapshot."""
    if (type(error) is not _JavaWorkerLocalPreDispatchRefusal
            or error._local_capability is not _LOCAL_PREDISPATCH_CAPABILITY
            or error._worker_origin is not worker):
        return None
    token = error._call_token
    if type(token) is not _JavaWorkerLocalPreDispatchToken:
        return None
    with token._consume_lock:
        if token._consumed:
            return None
        token._consumed = True
        variant = _local_predispatch_error_variant(error, worker=worker, context=context)
        if variant is None:
            return None
        code, message, reason = variant
        stage = error.transport_stage
        raw = error.reply
        failure = raw.get("failure") if isinstance(raw, Mapping) else None
        nested = error.failure
        if (type(context) is not _JavaWorkerLocalPreDispatchToken
                or error._call_context is not context or error._call_token is not context
                or context is not token or context.worker is not worker
                or context.request_id != request_id
                or context.operation_type != operation_type
                or context.source_snapshot is not source_snapshot
                or context.model_tag != model_tag or context.source_sha256 != source_sha256
                or context.entrypoint != entrypoint
                or error.source_snapshot_origin is not source_snapshot
                or type(request_id) is not str or not request_id
                or request_id != error.request_id
                or operation_type != "code_execute" or error.operation_type != operation_type
                or error.transport_stage not in _LOCAL_PREDISPATCH_STAGES
                or error.model_tag != model_tag or error.source_sha256 != source_sha256
                or error.entrypoint != entrypoint
                or error.source_operation_dispatched is not False
                or error.execution_state_unknown is not False or error.safe_retry is not False
                or not isinstance(failure, Mapping) or not isinstance(nested, Mapping)):
            return None
        if (raw.get("ok") is not False or raw.get("status") != "FAILED"
                or raw.get("request_id") != request_id or raw.get("type") != operation_type
                or raw.get("code") != code or raw.get("message") != message
                or raw.get("reason") != reason or raw.get("transport_stage") != stage
                or "success" in raw or "result" in raw or "_source_binding_verified" in raw):
            return None
        identity = {"model_tag": model_tag, "source_sha256": source_sha256,
                    "entrypoint": entrypoint}
        for record in (raw, failure, nested):
            if (record.get("code") != code
                    or record.get("message") != message
                    or record.get("reason") != reason
                    or record.get("transport_stage") != stage
                    or record.get("source_operation_dispatched") is not False
                    or record.get("execution_state_unknown") is not False
                    or record.get("safe_retry") is not False
                    or any(record.get(name) != value for name, value in identity.items())):
                return None
        if stage == "request_serialization":
            cause_type = error.cause_type
            if (type(cause_type) is not str
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type)
                    or any(record.get("cause_type") != cause_type for record in (raw, failure, nested))):
                return None
        elif error.cause_type is not None or any("cause_type" in record for record in (raw, failure, nested)):
            return None
        result = {
            "ok": False, "status": "FAILED", "request_id": request_id,
            "type": operation_type, "code": code,
            "message": message, "reason": reason,
            "model_tag": model_tag, "source_sha256": source_sha256,
            "entrypoint": entrypoint,
            "source_operation_dispatched": False,
            "execution_state_unknown": False, "safe_retry": False,
            "transport_stage": stage,
            "failure": {
                "code": code, "message": message, "reason": reason,
                "model_tag": model_tag, "source_sha256": source_sha256,
                "entrypoint": entrypoint,
                "source_operation_dispatched": False,
                "execution_state_unknown": False, "safe_retry": False,
                "transport_stage": stage,
            },
        }
        if stage == "request_serialization":
            result["cause_type"] = cause_type
            result["failure"]["cause_type"] = cause_type
        return result


def _unknown_worker_transport_error(request: Mapping[str, Any], *, stage: str,
                                    reason: str, cause_type: str | None = None) -> JavaWorkerError:
    diagnostic: dict[str, Any] = {
        "status": "UNKNOWN", "request_id": request.get("request_id"),
        "type": request.get("type"), "transport_stage": stage,
        "reason": reason, "execution_state_unknown": True, "safe_retry": False,
    }
    if type(cause_type) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type):
        diagnostic["cause_type"] = cause_type
    diagnostic["failure"] = {
        "code": "WORKER_SOURCE_BINDING_UNAVAILABLE",
        "execution_state_unknown": True, "safe_retry": False,
    }
    return JavaWorkerError("Worker request outcome is unknown", reply=diagnostic)


def _unknown_worker_serialization_error(
    request: Mapping[str, Any], *, cause_type: str, after_callback: bool,
) -> JavaWorkerError:
    if (type(cause_type) is not str
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type)):
        cause_type = "Exception"
    reason = ("request_serialization_after_callback_failed" if after_callback
              else "request_serialization_failed")
    code = "WORKER_REQUEST_SERIALIZATION_FAILED"
    message = "Worker request serialization failed; execution state is unknown"
    diagnostic: dict[str, Any] = {
        "status": "UNKNOWN", "request_id": request.get("request_id"),
        "type": request.get("type"), "code": code, "message": message,
        "reason": reason, "transport_stage": "request_serialization",
        "execution_state_unknown": True, "safe_retry": False,
        "cause_type": cause_type,
        "failure": {
            "code": code, "message": message, "reason": reason,
            "transport_stage": "request_serialization",
            "execution_state_unknown": True, "safe_retry": False,
            "cause_type": cause_type,
        },
    }
    return JavaWorkerError(message, reply=diagnostic)


def _validate_source_snapshot_fields(request: Mapping[str, Any]) -> bytes:
    expected = request.get("expected_source_sha256")
    if not isinstance(expected, str) or not _SOURCE_SHA256_RE.fullmatch(expected):
        raise _source_binding_refusal(request, "SOURCE_HASH_REQUIRED",
            "code compilation/execution requires a lowercase SHA-256 of the source snapshot")
    if "source_artifact" in request:
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_REQUIRED",
            "Worker code requests cannot reopen project paths; send the bounded source snapshot")
    name = request.get("source_name")
    if not isinstance(name, str) or not _SOURCE_NAME_RE.fullmatch(name):
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_REQUIRED",
            "Worker code requests require a Java basename for diagnostics")
    encoded = request.get("source_snapshot_b64")
    if (not isinstance(encoded, str) or not encoded
            or len(encoded) > _MAX_SOURCE_BASE64_CHARS):
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_REQUIRED",
            "Worker code request source snapshot is missing or exceeds the encoded size limit")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_INVALID",
            "Worker code request source snapshot is not canonical base64") from exc
    if not raw or len(raw) > _MAX_SOURCE_BYTES:
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_INVALID",
            "Worker code request source snapshot is empty or exceeds 2 MiB")
    if base64.b64encode(raw).decode("ascii") != encoded:
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_INVALID",
            "Worker code request source snapshot is not canonical base64")
    if hashlib.sha256(raw).hexdigest() != expected:
        raise _source_binding_refusal(request, "SOURCE_HASH_MISMATCH",
            "Worker code request source bytes do not match the independently observed SHA-256")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _source_binding_refusal(request, "SOURCE_SNAPSHOT_INVALID",
            "Worker code request source snapshot must be valid UTF-8") from exc
    return raw


def _encode_source_snapshot(source_name: str, source_bytes: bytes) -> dict[str, str]:
    if not isinstance(source_name, str) or not _SOURCE_NAME_RE.fullmatch(source_name):
        raise JavaWorkerError("source snapshot requires a Java basename")
    if not isinstance(source_bytes, bytes) or not 0 < len(source_bytes) <= _MAX_SOURCE_BYTES:
        raise JavaWorkerError("source snapshot must contain 1 byte to 2 MiB")
    encoded = base64.b64encode(source_bytes).decode("ascii")
    if len(encoded) > _MAX_SOURCE_BASE64_CHARS:
        raise JavaWorkerError("encoded source snapshot exceeds the protocol limit")
    return {"source_name": source_name, "source_snapshot_b64": encoded}


def _source_failure_proves_no_model_dispatch(reply: Mapping[str, Any]) -> bool:
    """Recognize only source/compiler failures that Worker guarantees precede Model use."""
    failure = reply.get("failure") if isinstance(reply.get("failure"), Mapping) else {}
    code = failure.get("code") or reply.get("code")
    if (reply.get("ok") is not False or reply.get("status") != "FAILED"
            or reply.get("execution_state_unknown") is True
            or failure.get("execution_state_unknown") is True):
        return False
    if (reply.get("source_operation_dispatched") is False
            or failure.get("source_operation_dispatched") is False):
        return True
    if code not in {"SOURCE_HASH_REQUIRED", "SOURCE_HASH_MISMATCH", "SOURCE_SNAPSHOT_REQUIRED",
                    "SOURCE_SNAPSHOT_INVALID", "COMPILE_ERROR", "COMPILE_UNAVAILABLE",
                    "TRUSTED_CODE_REJECTED"}:
        return False
    if code == "SOURCE_HASH_MISMATCH":
        return (reply.get("execution_state_unknown") is False
                or failure.get("execution_state_unknown") is False)
    diagnostics = failure.get("diagnostics", reply.get("diagnostics"))
    return ((reply.get("execution_state_unknown") is False
             or failure.get("execution_state_unknown") is False)
            or code in {"COMPILE_ERROR", "COMPILE_UNAVAILABLE", "TRUSTED_CODE_REJECTED"}
            and isinstance(diagnostics, list))


def _validate_code_execute_receipt(request: Mapping[str, Any], reply: Mapping[str, Any]) -> dict[str, Any]:
    """Mark an incomplete claimed success UNKNOWN before callbacks or later reads."""
    received = dict(reply)
    claims_success = reply.get("ok") is True or reply.get("status") == "SUCCEEDED"
    if not claims_success:
        return received
    result = reply.get("result")
    valid = (
        reply.get("ok") is True and reply.get("status") == "SUCCEEDED"
        and reply.get("type") == "code_execute"
        and reply.get("request_id") == request.get("request_id")
        and isinstance(result, Mapping)
        and result.get("executed") is True
        and result.get("source_sha256") == request.get("expected_source_sha256")
        and result.get("entrypoint") == request.get("entrypoint")
        and result.get("model_tag") == request.get("tag")
        and result.get("worker_build_id") == request.get("expected_worker_build_id")
        and result.get("worker_instance_id") == request.get("expected_worker_instance_id")
    )
    if valid:
        received["_source_binding_verified"] = True
        return received
    reason = "Worker success receipt omitted or mismatched its request/source/entrypoint/model identity"
    received.update({
        "ok": False,
        "status": "UNKNOWN",
        "code": "WORKER_SOURCE_BINDING_MISMATCH",
        "message": reason,
        "execution_state_unknown": True,
        "partial_change": True,
        "safe_retry": False,
        "unverified_worker_reply": _code_reply_identity_summary(reply),
        "failure": {
            "code": "WORKER_SOURCE_BINDING_MISMATCH",
            "message": reason,
            "execution_state_unknown": True,
            "partial_change": True,
            "safe_retry": False,
        },
    })
    return received


def _code_reply_identity_summary(reply: Mapping[str, Any]) -> dict[str, Any]:
    """Retain only identity fields from an untrusted success receipt."""
    result = reply.get("result") if isinstance(reply.get("result"), Mapping) else {}
    keys = ("request_id", "type", "status", "code")
    summary = {key: reply[key] for key in keys
               if isinstance(reply.get(key), (str, int, bool)) and len(str(reply[key])) <= 160}
    identity_keys = ("compiled", "executed", "source_sha256", "entrypoint", "model_tag",
                     "worker_build_id", "worker_instance_id")
    if result:
        summary["result_identity"] = {key: result[key] for key in identity_keys
                                      if isinstance(result.get(key), (str, int, bool))}
    return summary


def _validate_code_compile_receipt(request: Mapping[str, Any], reply: Mapping[str, Any]) -> dict[str, Any]:
    received = dict(reply)
    claims_success = reply.get("ok") is True or reply.get("status") == "SUCCEEDED"
    if not claims_success:
        return received
    result = reply.get("result")
    valid = (
        reply.get("ok") is True and reply.get("status") == "SUCCEEDED"
        and reply.get("type") == "code_compile"
        and reply.get("request_id") == request.get("request_id")
        and isinstance(result, Mapping) and result.get("compiled") is True
        and result.get("source_sha256") == request.get("expected_source_sha256")
        and result.get("entrypoint") == request.get("entrypoint")
        and result.get("worker_build_id") == request.get("expected_worker_build_id")
        and result.get("worker_instance_id") == request.get("expected_worker_instance_id")
    )
    if valid:
        received["_source_binding_verified"] = True
        return received
    reason = "Worker compile receipt omitted or mismatched its request/source/entrypoint/build identity"
    received.update({"ok": False, "status": "FAILED", "code": "WORKER_SOURCE_BINDING_MISMATCH",
                     "message": reason, "source_operation_dispatched": False,
                     "execution_state_unknown": False, "safe_retry": False,
                     "unverified_worker_reply": _code_reply_identity_summary(reply),
                     "failure": {"code": "WORKER_SOURCE_BINDING_MISMATCH", "message": reason,
                                 "source_operation_dispatched": False, "execution_state_unknown": False,
                                 "safe_retry": False}})
    return received


class JavaWorkerTimeout(JavaWorkerError):
    """The controller stopped waiting; the worker request may still run."""


def _atomic_export_file(destination: str | Path, save_callback: Callable[[Path], Any],
                        project_root: str | Path, *, overwrite: bool) -> dict[str, Any]:
    """Atomically publish a Java/M source export without treating it as MPH."""
    from ._execution_contract import canonical_project_path
    from ._atomic_save import _fsync_file, _fsync_parent, _observed_presence

    target = canonical_project_path(project_root, destination)
    parent = target.parent
    canonical_project_path(project_root, parent)
    existed = target.exists()
    if existed and not overwrite:
        raise JavaWorkerError("Source export destination exists and overwrite is disabled")
    if _observed_presence(parent) is False:
        raise JavaWorkerError("Source export parent directory does not exist")
    if not parent.is_dir():
        # A refused observation lands here too: say only that the parent
        # could not be used as a directory, never that it is absent.
        raise JavaWorkerError("Source export parent directory could not be used as a directory")
    # COMSOL's Java/M save overload may generate a public Java class or an
    # M-file function from the export filename. Keep the final basename while
    # isolating the candidate in a unique child directory on the same volume.
    temporary_directory = parent / f".comsol-export-{uuid.uuid4().hex}.tmp"
    temporary = temporary_directory / target.name
    publication_status = "not_attempted"
    try:
        canonical_project_path(project_root, temporary_directory)
        private_mkdir(temporary_directory, exist_ok=False)
        if temporary_directory.is_symlink() or not temporary_directory.is_dir():
            raise ValueError("source export temporary directory is not a regular staging directory")
        if canonical_project_path(project_root, temporary_directory) != temporary_directory.resolve(strict=True):
            raise ValueError("source export temporary directory changed during creation")
        save_callback(temporary)
        if (temporary_directory.is_symlink() or not temporary_directory.is_dir()
                or temporary.is_symlink() or not temporary.is_file()):
            raise ValueError("COMSOL did not create a regular source export")
        if canonical_project_path(project_root, temporary) != temporary.resolve(strict=False):
            raise ValueError("source export temporary path changed during save")
        if temporary.name != target.name or temporary.parent != temporary_directory:
            raise ValueError("source export candidate basename differs from its destination")
        size = temporary.stat().st_size
        if size <= 0:
            raise ValueError("COMSOL created an empty source export")
        if {entry.name for entry in temporary_directory.iterdir()} != {target.name}:
            raise ValueError("COMSOL created unsupported companion files for the source export")
        # Reuse the MPH publisher's writable-handle fsync helper. Windows
        # FlushFileBuffers requires a writable handle; opening in r+b does not
        # truncate the exported source.
        _fsync_file(temporary)
        temporary_directory_fsync = _fsync_parent(temporary)
        digest = hashlib.sha256()
        with temporary.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        file_sha256 = digest.hexdigest()
        canonical_project_path(project_root, parent)
        if temporary_directory.is_symlink() or not temporary_directory.is_dir():
            raise ValueError("source export temporary directory changed before publication")
        if canonical_project_path(project_root, temporary) != temporary.resolve(strict=False):
            raise ValueError("source export candidate changed before publication")
        publication_status = "attempted"
        if overwrite:
            os.replace(temporary, target)
            publish_mode = "atomic_replace"
        else:
            os.link(temporary, target)
            publish_mode = "atomic_no_clobber"
        publication_status = "published"
        parent_fsync = _fsync_parent(target)
        temporary_presence = _observed_presence(temporary)
        if temporary_presence is True:
            try:
                temporary.unlink()
                temporary_file_removed = True
            except OSError:
                temporary_file_removed = False
        else:
            # Absent after a consumed replace is proven removal; a refused
            # observation must never be reported as removed.
            temporary_file_removed = temporary_presence is False
        temporary_directory_removed = False
        if temporary_file_removed:
            try:
                temporary_directory.rmdir()
            except OSError:
                temporary_directory_removed = False
            else:
                temporary_directory_removed = True
                # Persist both the destination publication and removal of its
                # temporary directory entry where directory fsync is supported.
                parent_fsync = _fsync_parent(target)
        artifact = {"path": str(target), "size": size, "sha256": file_sha256, "verified": True}
        return {**artifact, "artifact": artifact,
                "checkpoint": {**artifact, "publish_mode": publish_mode,
                               "source_basename": target.name,
                               "temporary_basename_matches": temporary.name == target.name,
                               "temporary_directory_fsync": temporary_directory_fsync,
                               "temporary_directory_removed": temporary_directory_removed,
                               "parent_fsync": parent_fsync}}
    except Exception as exc:
        # Keep a partial candidate for inspection, just as the MPH publisher
        # does; a callback/verification failure before the publish syscall
        # provably leaves any previous destination untouched by this
        # publisher.  A publish syscall that raised has an unknown effect,
        # and once the syscall returned the export is published even if
        # durability/cleanup failed.  Temporary-evidence visibility is a
        # three-state observation: observed retained, observed absent, or
        # observation refused; a refused observation is never reported as
        # absence.
        status = "unknown" if publication_status == "attempted" else publication_status
        temporary_observation = _observed_presence(temporary)
        directory_observation = _observed_presence(temporary_directory)
        if temporary_observation is True or directory_observation is True:
            temporary_retained = True
            evidence_path = temporary if temporary_observation is True else temporary_directory
            evidence_note = f"temporary evidence retained at {evidence_path}"
        elif temporary_observation is False and directory_observation is False:
            temporary_retained = False
            evidence_note = "no temporary evidence remained"
        else:
            temporary_retained = None
            evidence_note = ("temporary evidence visibility is unobserved: the observation was refused, "
                             "so neither retention nor absence may be claimed")
        if status == "published":
            prefix = ("COMSOL source export was published; a post-publication durability/cleanup "
                      "step failed")
        elif status == "unknown":
            prefix = ("COMSOL source export publication outcome is unknown; the publish call raised "
                      "after a possible effect on the destination")
        else:
            prefix = "COMSOL source export was not published"
        message = f"{prefix}: {exc}; {evidence_note}"
        if isinstance(exc, JavaWorkerError):
            error = type(exc)(message, reply=exc.reply)
        else:
            error = JavaWorkerError(message)
        error.publication_status = status
        error.temporary_retained = temporary_retained
        error.details = {
            "cause_type": type(exc).__name__,
            "cause_stage": "publication" if status in ("published", "unknown") else "pre_publish",
            "cause_message": message[:500],
            "publication_status": status,
            "temporary_retention_observed": ("observed_retained" if temporary_retained is True
                                             else "observed_absent" if temporary_retained is False
                                             else "observation_denied"),
        }
        raise error from exc


@dataclass(frozen=True)
class JavaWorkerPaths:
    comsol_root: Path
    jdk_home: Path
    private_prefs: Path | None = None
    project_root: Path | None = None
    global_lock_root: Path | None = None
    platform_name: str | None = None
    # ``platform_name`` says which platform the Worker process is launched on;
    # ``host_platform`` says which OS runs this host process and would therefore
    # own a host-side pipe endpoint.  They agree in production and differ only in
    # a software-only check that names a foreign launch target.
    host_platform: str | None = None

    @property
    def is_windows(self) -> bool:
        return (self.platform_name or os.name) == "nt"

    @property
    def native_host(self) -> str:
        """Platform of the process that owns this Worker's IPC endpoint."""
        return self.host_platform or os.name

    def executable(self, name: str) -> Path:
        """Resolve an external JDK executable for the current host platform."""
        suffix = ".exe" if self.is_windows else ""
        return self.jdk_home / "bin" / f"{name}{suffix}"

    @property
    def classpath_separator(self) -> str:
        return ";" if self.is_windows else os.pathsep

    def validate(self) -> None:
        manifest = self.comsol_root / "bin" / "comsolclientpath.txt"
        if not manifest.is_file():
            raise JavaWorkerError(f"COMSOL client classpath manifest is missing: {manifest}")
        if not self.executable("java").is_file() or not self.executable("javac").is_file():
            raise JavaWorkerError("external JDK with java and javac is required")
        if self.private_prefs is not None:
            resolved = self.private_prefs.resolve()
            if not resolved.is_dir() or resolved.name == "":
                raise JavaWorkerError("private COMSOL preferences directory is required when configured")
        if not self.resolved_project_root.is_dir():
            raise JavaWorkerError("configured project root must be an existing directory")

    @property
    def resolved_project_root(self) -> Path:
        if self.project_root is not None:
            return Path(self.project_root).resolve()
        env_root = os.environ.get("COMSOL_PROJECT_ROOT")
        if env_root:
            return Path(env_root).resolve()
        fallback = Path(__file__).resolve().parents[1]
        if any(p in fallback.parts for p in ("site-packages", "dist-packages")):
            raise JavaWorkerError(
                "COMSOL_PROJECT_ROOT or explicit project_root is required when running from site-packages; site-packages is not an authorized project root"
            )
        return fallback.resolve()

    @property
    def resolved_global_lock_root(self) -> Path:
        return (Path(self.global_lock_root) if self.global_lock_root is not None
                else lock_root() / "worker-endpoints").absolute()

    def classpath(self) -> tuple[str, str, int]:
        manifest = self.comsol_root / "bin" / "comsolclientpath.txt"
        names = [line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
        entries = [self._manifest_entry(name) for name in names]
        explicit = [entry for entry in entries if entry[0] is not None]
        if explicit:
            if len(explicit) != len(entries):
                raise JavaWorkerError("official COMSOL classpath manifest mixes explicit and implicit roots")
            jars = [self.comsol_root / root / relative for root, relative in entries]
            missing = [name for name, jar in zip(names, jars) if not jar.is_file()]
            if missing:
                raise JavaWorkerError(f"official COMSOL explicit classpath entries are unavailable; missing: {', '.join(missing[:3])}")
        else:
            jars = []
            # A classpath is a coherent manifest set, never an opportunistic
            # per-JAR merge. Windows evidence confirms apiplugins contains all
            # 25 manifest entries while plugins is partial; keep this ordering
            # on every platform and use plugins only when it is complete.
            for root in self._classpath_roots():
                candidate = [root / relative for _, relative in entries]
                if all(jar.is_file() for jar in candidate):
                    jars = candidate
                    break
            if not jars:
                roots = ", ".join(str(root) for root in self._classpath_roots())
                missing = [name for name, (_, relative) in zip(names, entries)
                           if not any((root / relative).is_file() for root in self._classpath_roots())]
                detail = f"; missing from every candidate root: {', '.join(missing[:3])}" if missing else ""
                raise JavaWorkerError(f"no complete official COMSOL classpath root contains every manifest entry: {roots}{detail}")
        # F06: Hash actual JAR file contents for cache binding, not just the
        # static manifest text.  Reading full JARs would be expensive (hundreds
        # of MB), so we hash (path, size, first-8K, last-8K) per JAR — enough
        # to detect any replacement including same-size overwrites.
        jar_hasher = hashlib.sha256()
        for jar in jars:
            st = jar.stat()
            jar_hasher.update(jar.name.encode("utf-8"))
            jar_hasher.update(str(st.st_size).encode("utf-8"))
            with jar.open("rb") as f:
                head = f.read(8192)
                jar_hasher.update(head)
                if st.st_size > 16384:
                    f.seek(-8192, 2)
                    jar_hasher.update(f.read(8192))
        jar_content_hash = jar_hasher.hexdigest()
        return self.classpath_separator.join(map(str, jars)), hashlib.sha256(manifest.read_bytes()).hexdigest(), len(jars), jar_content_hash

    def _classpath_roots(self) -> tuple[Path, ...]:
        return (self.comsol_root / "apiplugins", self.comsol_root / "plugins")

    def _manifest_entry(self, entry: str) -> tuple[str | None, PurePosixPath]:
        normalized = entry.replace("\\", "/")
        relative = PurePosixPath(normalized)
        if relative.is_absolute() or ".." in relative.parts or any(":" in part for part in relative.parts):
            raise JavaWorkerError("official COMSOL classpath manifest contains an unsupported path entry")
        parts = relative.parts
        if parts and parts[0] in {"plugins", "apiplugins"}:
            return parts[0], PurePosixPath(*parts[1:])
        return None, relative


    def jdk_version_info(self) -> dict[str, str]:
        release_file = self.jdk_home / "release"
        if release_file.is_file():
            meta = {}
            for line in release_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    meta[k.strip()] = v.strip().strip('"')
            return {
                "version": meta.get("JAVA_VERSION", "unknown"),
                "vendor": meta.get("IMPLEMENTOR", "unknown"),
                "arch": meta.get("OS_ARCH", "unknown"),
            }
        try:
            res = subprocess.run([str(self.executable("javac")), "-version"],
                                 capture_output=True, text=True, check=False)
            out = (res.stdout + " " + res.stderr).strip()
            return {"version": out, "vendor": "unknown", "arch": "unknown"}
        except Exception:
            return {"version": "unknown", "vendor": "unknown", "arch": "unknown"}

    def comsol_version_info(self) -> dict[str, str]:
        for cand in [
            self.comsol_root / "doc" / "version.txt",
            self.comsol_root / "version.txt",
            self.comsol_root / "build.txt",
        ]:
            if cand.is_file():
                return {"version_text": cand.read_text(encoding="utf-8", errors="replace").strip()[:100]}
        from ._runtime_installation import _readme_release

        release = _readme_release(self.comsol_root)
        if release.get("build") is not None:
            return {"version_text": release["full_release"]}
        name = self.comsol_root.as_posix()
        detected = "6.4" if "64" in name or "6.4" in name else ("6.3" if "63" in name or "6.3" in name else "unknown")
        return {"version_text": detected, "root_name": self.comsol_root.name}

    def compilation_cache_fingerprint(self, source_bytes: bytes, classpath_hash: str, jar_content_hash: str = "") -> tuple[str, dict[str, Any]]:
        source_hash = hashlib.sha256(source_bytes).hexdigest()
        jdk_info = self.jdk_version_info()
        comsol_info = self.comsol_version_info()
        javac_flags = ["-encoding", "UTF-8"]
        import sys
        platform_id = f"{sys.platform}-{self.is_windows}"

        fingerprint_data = {
            "source_sha256": source_hash,
            "classpath_manifest_sha256": classpath_hash,
            "jar_content_sha256": jar_content_hash,
            "comsol_root": str(self.comsol_root.resolve()),
            "jdk_home": str(self.jdk_home.resolve()),
            "comsol_info": comsol_info,
            "jdk_info": jdk_info,
            "javac_flags": javac_flags,
            "platform": platform_id,
        }
        serialized = json.dumps(fingerprint_data, sort_keys=True)
        cache_key = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:24]
        return cache_key, fingerprint_data


class PersistentJavaWorker:
    """One persistent worker process.  A timeout never terminates the child."""

    def __init__(self, paths: JavaWorkerPaths, *, state_dir: Path | None = None,
                 on_request_event: Callable[[dict[str, Any]], None] | None = None,
                 process_factory: Callable[..., Any] | None = None,
                 worker_transport: str | None = None) -> None:
        from ._windows_t037 import T037SessionProcessFactory
        # Reversing the Worker<->Host dial changes who learns the Worker secret,
        # so an explicit request is only ever honoured as an exact literal.  The
        # automatic choice is derived from the profile in start(), never here.
        self._worker_transport_requested = validate_requested_worker_transport(worker_transport)
        if process_factory is not None and not callable(process_factory):
            raise JavaWorkerError("Worker process factory must be callable")
        is_t037 = isinstance(process_factory, T037SessionProcessFactory)
        if is_t037 and type(process_factory) is not T037SessionProcessFactory:
            raise JavaWorkerError("T037 Worker requires the exact original factory type")
        self.paths = paths
        self._process_factory = process_factory
        self._original_process_factory = process_factory
        # T037 validates/preflights before creating even a temporary directory.
        self.state_dir = state_dir if state_dir is not None else (
            Path(tempfile.gettempdir()) / f"comsol-mcp-worker-state-{uuid.uuid4().hex}"
            if is_t037 else Path(tempfile.mkdtemp(prefix="comsol-mcp-worker-state-")))
        self._token = secrets.token_urlsafe(32)
        self._process: subprocess.Popen[str] | None = None
        self._port: int | None = None
        self._generation: int | None = None
        self._classes_dir: Path | None = None
        self._lock = threading.RLock()
        self._known_requests: dict[str, dict[str, Any]] = {}
        self._active_handle_requests: dict[str, dict[str, Any]] = {}
        self._leased_handle_owners: dict[str, _HandleLeaseState] = {}
        self._handle_submission_gate = threading.Condition(threading.RLock())
        self._conditional_remove_gate = threading.RLock()
        self._handle_release_serial = threading.Lock()
        self._active_handle_submitters = 0
        self._handle_release_owner_thread: int | None = None
        self._handle_release_token: object | None = None
        self._next_generation = 1
        self._on_request_event = on_request_event
        self._operation_context = threading.local()
        self._network_intent = None
        self._expected_endpoint = None
        self._launch_argv: tuple[str, ...] = ()
        self._listener_identity = None
        self._startup_unknown: JavaWorkerError | None = None
        self._retirement_unknown: tuple[Any, JavaWorkerError] | None = None
        self._fixed_process = None
        self._fixed_launch_owner = None
        self._ipc_plan = None
        self._birth_ipc_plan = None
        self._pipe_transport: Any = None
        self._worker_instance_id: str | None = None

    @property
    def generation(self) -> int:
        if self._generation is None:
            raise JavaWorkerError("worker is not started")
        return self._generation

    @property
    def endpoint(self) -> tuple[str, int]:
        if getattr(self, "_startup_unknown", None) is not None:
            raise self._startup_unknown
        if getattr(self, "_pipe_transport", None) is not None:
            # A reverse-dial Worker never bound a loopback listener, so no TCP
            # endpoint may be reported or dialled for it.
            raise JavaWorkerError("named-pipe Worker has no loopback TCP endpoint")
        if self._port is None:
            raise JavaWorkerError("worker is not started")
        try:
            expected = self._fixed_worker_endpoint()
            if expected is not None and (type(self._port) is not int or ("127.0.0.1", self._port) != expected):
                raise JavaWorkerError("Worker port differs from its original factory/profile")
        except Exception as exc:
            raise self._retain_startup_unknown() from exc
        return "127.0.0.1", self._port

    def _fixed_worker_endpoint(self) -> tuple[str, int] | None:
        from ._windows_t037 import T037SessionProcessFactory
        factory = getattr(self, "_original_process_factory", None)
        if type(factory) is not T037SessionProcessFactory:
            return None
        if self._process_factory is not factory:
            raise JavaWorkerError("original T037 Worker factory binding changed")
        endpoint = T037SessionProcessFactory.network_endpoint(factory, "worker")
        return endpoint.address, endpoint.port

    def start(self, *, startup_timeout_s: float = 20.0, admission_owner: Any = None) -> dict[str, Any]:
        with self._lock:
            if self._startup_unknown is not None:
                raise self._startup_unknown
            from ._windows_t037 import T037SessionProcessFactory
            from ._session_server import _t037_network_intent
            if (self._process_factory is not self._original_process_factory and
                    (isinstance(self._process_factory, T037SessionProcessFactory)
                     or isinstance(self._original_process_factory, T037SessionProcessFactory))):
                raise JavaWorkerError("original T037 Worker factory binding changed")
            if admission_owner is not None:
                from tools.w24_coupled_admission import require_admission_owner
                require_admission_owner(admission_owner)
                self._coupled_admission_owner = admission_owner
                if self._process is not None:
                    raise JavaWorkerError('coupled startup cannot attach or replay an existing Worker handle')
            preflight = getattr(self._process_factory, "preflight", None)
            if callable(preflight):
                # Do not run javac or touch the endpoint cache until the
                # injected execution boundary admits this exact session.
                preflight()
            prepared_manifest = None
            if type(self._process_factory) is T037SessionProcessFactory:
                prepared_manifest = getattr(self._process_factory.profile, "prepared_launch", None)
                if prepared_manifest is None:
                    raise JavaWorkerError("T037 Worker requires the original installer prepared-launch manifest")
                self._process_factory.read_launch_os_roots()
            intent = _t037_network_intent(self._process_factory)
            if (intent is None and getattr(self, "_worker_transport_requested", None)
                    == WORKER_TRANSPORT_NAMED_PIPE):
                # An explicit named_pipe request without a T037 session profile
                # can never be honoured: there is no AppContainer SID and no
                # host-owned pipe name to bind, so the request fails closed here
                # -- before any javac run, pipe instance, or Worker child exists
                # -- instead of silently falling back to the legacy TCP
                # direction.  A default with no explicit transport request keeps
                # the legacy behavior untouched.
                raise JavaWorkerError("an explicit named_pipe Worker transport"
                                      " requires the T037 session profile;"
                                      " this request cannot be honoured")
            if self._process is not None and self._process.poll() is None:
                if intent is not None:
                    # A repeat start may only re-observe the transport this child was
                    # born with.  Re-deriving the plan here would mint a fresh random
                    # pipe name above the one the host still owns, and a healthy
                    # reverse-dial Worker keeps _port None by design, so _port alone
                    # cannot prove the binding.
                    self._verify_retained_ipc_plan()
                return self.health(timeout_s=1.0)
            self._ipc_plan = None
            if getattr(self, "_pipe_transport", None) is not None:
                # This birth child is gone, but its host-side transport still
                # owns the pipe name.  A new birth may only claim that name
                # after the previous ownership is confirmed released; an
                # unconfirmed release propagates instead of stacking a second
                # claim whose only "conflict" would be our own instance.
                self._pipe_transport.close()
                self._pipe_transport = None
            if intent is not None:
                expected = T037SessionProcessFactory.network_endpoint(self._process_factory, "worker")
                self._network_intent = intent
                self._expected_endpoint = (expected.address, expected.port)
                # A profile that confines the Worker in an AppContainer cannot be
                # dialled by the host on loopback, so the plan reverses the dial
                # direction onto a host-owned named pipe.  The session network
                # policy and its Worker-listen-port deny stay unchanged.  The
                # selection is derived here instead of requested per caller, so no
                # producer can silently keep the unreachable TCP direction.
                self._ipc_plan = derive_worker_ipc_plan(
                    self._process_factory.profile, self._process_factory.session_id,
                    platform_name=self.paths.platform_name or sys.platform,
                    requested_transport=getattr(self, "_worker_transport_requested", None),
                    native_host=self.paths.native_host)
                self._birth_ipc_plan = self._ipc_plan
            endpoint = self.state_dir / "worker_endpoint.json"
            if intent is not None and (endpoint.exists() or endpoint.is_symlink()):
                raise JavaWorkerError("T037 startup cannot adopt or overwrite an existing Worker endpoint")
            self.paths.validate()
            if getattr(self.paths, "global_lock_root", None) is None:
                prepare_lock_root(lock_root())
            if prepared_manifest is not None:
                from ._windows_t037_launch_inputs import verify_manifest_classes, verify_source_classpath
                classpath_entries = verify_source_classpath(self.paths, prepared_manifest)
                classpath_rows = [row for row in prepared_manifest.vendor_files if row["role"] == "classpath"]
                classpath_hash = hashlib.sha256(json.dumps(
                    [{"path": path, "size": row["source_size"], "sha256": row["source_sha256"]}
                     for path, row in zip(classpath_entries, classpath_rows)],
                    sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                jar_content_hash = hashlib.sha256(json.dumps(
                    [row["source_sha256"] for row in classpath_rows], separators=(",", ":")).encode()).hexdigest()
                jar_count = len(classpath_entries)
                classpath = self.paths.classpath_separator.join(classpath_entries)
                classes = Path(verify_manifest_classes(prepared_manifest))
                self._classes_dir = classes
            else:
                classpath, classpath_hash, jar_count, jar_content_hash = self.paths.classpath()
                self.state_dir.mkdir(parents=True, exist_ok=True)
                try: os.chmod(self.state_dir, 0o700)
                except OSError: pass
                source = Path(__file__).with_name("worker_java") / "PersistentComsolWorker.java"
                source_bytes = source.read_bytes()
                cache_key, cache_receipt = self.paths.compilation_cache_fingerprint(source_bytes, classpath_hash, jar_content_hash)
                classes = self.state_dir / "classes" / cache_key
                marker = classes / ".compiled"
                receipt_file = classes / "cache_receipt.json"
                if not marker.is_file() or not receipt_file.is_file():
                    classes.mkdir(parents=True, exist_ok=True)
                    command = [str(self.paths.executable("javac")), "-cp", classpath, "-encoding", "UTF-8", "-d", str(classes), str(source)]
                    if admission_owner is None:
                        compile_result = subprocess.run(command,
                            text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
                    else:
                        admission_owner.before_effect("Worker_javac_birth", 60.0)
                        compile_process = subprocess.Popen(command, text=True, encoding="utf-8", errors="replace",
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                        stdout, stderr = admission_owner.wait_child(compile_process, "worker_javac", 60.0)
                        compile_result = subprocess.CompletedProcess(command, compile_process.returncode, stdout, stderr)
                    if compile_result.returncode:
                        raise JavaWorkerError(f"worker compilation failed: {compile_result.stderr[-2000:]}")
                    receipt_file.write_text(json.dumps(cache_receipt, indent=2, sort_keys=True), encoding="utf-8")
                    marker.write_text(cache_key + "\n", encoding="ascii")
                self._classes_dir = classes
            endpoint = self.state_dir / "worker_endpoint.json"
            if admission_owner is not None and (endpoint.exists() or endpoint.is_symlink()):
                raise JavaWorkerError("coupled startup cannot adopt an existing Worker endpoint")
            source_sha256 = hashlib.sha256(source_bytes).hexdigest() if prepared_manifest is None else None
            existing = self._attach_existing(endpoint, expected_source_sha256=source_sha256) if intent is None else None
            if existing is not None:
                return existing
            if self._ipc_plan is not None and self._ipc_plan.transport == WORKER_TRANSPORT_NAMED_PIPE:
                # The Worker writes its secret to whoever owns the pipe name, so
                # the host must claim that name exclusively, before the child is
                # born.  A failed claim refuses the birth rather than dial one.
                transport = WindowsNamedPipeServer(self._ipc_plan)
                try:
                    transport.arm()
                except BaseException:
                    try:
                        transport.close()
                    except BaseException:
                        pass
                    raise
                self._pipe_transport = transport
            else:
                self._pipe_transport = None
            launch_inputs = None
            if prepared_manifest is not None:
                from ._windows_t037_launch_inputs import build_worker_inputs, verify_role_cwd
                self.state_dir.mkdir(parents=True, exist_ok=True)
                try: os.chmod(self.state_dir, 0o700)
                except OSError: pass
                temp_dir = self.state_dir / "tmp"
                if temp_dir.is_symlink() or (temp_dir.exists() and not temp_dir.is_dir()):
                    raise JavaWorkerError("T037 Worker temporary leaf is not an ordinary directory")
                private_mkdir(temp_dir, parents=True, exist_ok=True)
                try: os.chmod(temp_dir, 0o700)
                except OSError: pass
                log = (self.state_dir / "worker.stderr.log").open("a", encoding="utf-8")
                expected = ("127.0.0.1", intent.worker_listen_port)
                launch_inputs = build_worker_inputs(self._process_factory, self.paths,
                    state_dir=self.state_dir, temp_dir=temp_dir, preferences=self.paths.private_prefs,
                    endpoint=expected, server_lock_root=self.paths.resolved_global_lock_root,
                    generation=self._next_generation, token=self._token, classpath=classpath_entries,
                    stdio=(subprocess.DEVNULL, subprocess.DEVNULL, log), ipc_plan=self._ipc_plan)
                if os.path.normcase(os.path.normpath(verify_role_cwd(prepared_manifest, "worker"))) != os.path.normcase(
                        os.path.normpath(launch_inputs.cwd)):
                    log.close()
                    raise JavaWorkerError("prepared Worker role cwd differs from the submitted launch input")
                command = list(launch_inputs.argv)
                environment = dict(launch_inputs.environment)
                options = {"text": launch_inputs.text, "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL, "stderr": log, "env": environment,
                    "cwd": launch_inputs.cwd, "executable": launch_inputs.executable,
                    "start_new_session": launch_inputs.start_new_session,
                    "creationflags": launch_inputs.creationflags}
            else:
                command = [str(self.paths.executable("java"))]
                if self.paths.private_prefs is not None:
                    command.append(f"-Dcs.prefsdir={self.paths.private_prefs}")
                command += ["-cp", str(classes) + self.paths.classpath_separator + classpath,
                            "comsol_mcp.worker_java.PersistentComsolWorker", "--port",
                            str(intent.worker_listen_port if intent is not None else 0), "--endpoint-file", str(endpoint),
                            "--server-lock-root", str(self.paths.resolved_global_lock_root)]
                command += ["--generation", str(self._next_generation)]
                environment = dict(os.environ); environment["COMSOL_MCP_WORKER_TOKEN"] = self._token
                log = (self.state_dir / "worker.stderr.log").open("a", encoding="utf-8")
                options = {"text": True, "stdout": subprocess.DEVNULL, "stderr": log,
                           "env": environment, "start_new_session": True}
            if _t037_network_intent(self._process_factory) != intent:
                log.close()
                raise JavaWorkerError("T037 fixed listener profile changed before Worker creation")
            self._launch_argv = tuple(command)
            factory = self._process_factory if self._process_factory is not None else subprocess.Popen
            try:
                if admission_owner is not None:
                    admission_owner.before_effect("Worker_Popen_birth", startup_timeout_s)
                if launch_inputs is None:
                    self._process = factory(command, **options)
                else:
                    from ._windows_t037_launch_inputs import activate_launch_inputs
                    with activate_launch_inputs(factory, launch_inputs):
                        self._process = factory(command, **options)
                if intent is not None:
                    # Retain the factory's exact return and private successful
                    # HANDLE owner before ready files or PID observations.
                    self._fixed_process = self._process
                    from ._windows_t037 import _native_g2_session_launch_owner
                    self._fixed_launch_owner = _native_g2_session_launch_owner(self._fixed_process)
                from ._windows_t037 import _RetainedSuspendedChild
                if type(self._process) is _RetainedSuspendedChild:
                    self._process.transfer_owner(self._process._api, self)
                if admission_owner is not None:
                    # Retain the actual factory/Popen object before any diagnostic.
                    admission_owner.bind_child(self._process, "worker")
            except Exception as exc:
                from ._windows_t037 import NativeSuspendedChildLaunchError
                if type(exc) is NativeSuspendedChildLaunchError:
                    self._process = exc.transfer_to(self)
                    self._port = self._generation = None
                    unknown = JavaWorkerError("native Worker child cleanup is uncertain; actual owner retained")
                    unknown.execution_state_unknown = True
                    self._startup_unknown = unknown
                    raise unknown from exc
                if intent is not None and self._fixed_process is not None:
                    raise self._retain_startup_unknown() from exc
                if self._process is None and self._pipe_transport is not None:
                    # No Worker was born, so the armed instance is released rather
                    # than left holding the pipe name; a failed release keeps the
                    # transport object inspectable through its registry.
                    try:
                        self._pipe_transport.close()
                    except Exception:
                        pass
                    else:
                        self._pipe_transport = None
                raise
            finally:
                pending_failure = sys.exc_info()[1]
                try:
                    log.close()
                except BaseException as exc:
                    if admission_owner is not None:
                        if pending_failure is not None:
                            admission_owner.diagnostic_failure("worker_log_close_after_birth_binding_failure", exc)
                        else:
                            admission_owner.fail("worker_log_close_failed_original_handle_retained", exc)
                    if admission_owner is None or pending_failure is None:
                        raise
            try:
                deadline = time.monotonic() + startup_timeout_s
                ready: dict[str, Any] | None = None
                while time.monotonic() < deadline:
                    if admission_owner is not None:
                        admission_owner.before_effect("Worker_ready_probe", 0.02)
                    if endpoint.is_file():
                        try:
                            candidate = json.loads(endpoint.read_text(encoding="utf-8"))
                            if candidate.get("type") == "ready": ready = candidate; break
                        except (OSError, json.JSONDecodeError): pass
                    if self._process.poll() is not None:
                        detail = (self.state_dir / "worker.stderr.log").read_text(errors="replace")[-2000:]
                        raise JavaWorkerError(f"worker exited during startup: {detail}")
                    time.sleep(0.02 if admission_owner is None else admission_owner.before_effect("Worker_ready_wait", 0.02))
                if ready is None:
                    raise JavaWorkerTimeout("worker did not publish a ready endpoint; do not assume it stopped")
                pipe_mode = self._ipc_plan is not None and self._ipc_plan.transport == WORKER_TRANSPORT_NAMED_PIPE
                if pipe_mode:
                    self._validate_fixed_pipe_ready(ready)
                    self._generation = int(ready["generation"])
                    self._port = None
                else:
                    if intent is not None:
                        self._validate_fixed_ready(ready)
                    self._port, self._generation, self._token = int(ready["port"]), int(ready["generation"]), str(ready["token"])
                self._write_endpoint({**ready, "classpath_sha256": classpath_hash, "jar_count": jar_count,
                                      "server_lock_root": str(self.paths.resolved_global_lock_root),
                                      "worker_source_sha256": source_sha256, "state": "STARTED"})
                if pipe_mode:
                    # Readiness requires the retained Worker to prove token
                    # possession on the pipe, without exposing the token.
                    self._admit_worker_channel(timeout_s=max(0.05, deadline - time.monotonic()))
                return self.health(timeout_s=(1.0 if admission_owner is None else admission_owner.before_effect("Worker_ready_health", 1.0)))
            except Exception as exc:
                if intent is not None:
                    raise self._retain_startup_unknown() from exc
                raise

    def _verify_retained_ipc_plan(self) -> None:
        """Re-prove the live child's birth-time transport before replaying health().

        A repeat start must not overwrite the plan claimed at birth.  The
        reverse-dial Worker intentionally keeps _port None, so the binding is
        proven by the retained plan object, the pipe transport owning exactly that
        object, and the plan still matching the current profile and session.  A
        missing or ownership-inconsistent binding stays UNKNOWN with the original
        child retained; a plan that contradicts the profile or session is refused
        closed without any re-birth, re-arm, or state rewrite.
        """
        plan = self._ipc_plan
        transport = self._pipe_transport
        if type(plan) is not WorkerIpcPlan:
            raise self._retain_startup_unknown()
        # The birth witness pins the exact plan object this instance claimed at
        # Worker creation; a self-consistent replacement pair still mismatches it.
        if self._birth_ipc_plan is None or plan is not self._birth_ipc_plan:
            raise self._retain_startup_unknown()
        pipe_mode = plan.transport == WORKER_TRANSPORT_NAMED_PIPE
        if pipe_mode:
            if transport is None or transport.plan is not plan:
                raise self._retain_startup_unknown()
        elif transport is not None:
            raise self._retain_startup_unknown()
        if self._generation is None or (not pipe_mode and self._port is None):
            raise self._retain_startup_unknown()
        current = derive_worker_ipc_plan(
            self._process_factory.profile, self._process_factory.session_id,
            platform_name=self.paths.platform_name or sys.platform,
            pipe_label=plan.pipe_label,
            requested_transport=getattr(self, "_worker_transport_requested", None),
            native_host=self.paths.native_host)
        if current != plan:
            raise JavaWorkerError("Worker transport plan differs from its original launch binding")

    def _retain_startup_unknown(self) -> JavaWorkerError:
        """Keep the original child; no port adoption, retry or automatic kill."""
        if self._startup_unknown is None:
            self._startup_unknown = JavaWorkerError(
                "T037 Worker endpoint/identity is UNKNOWN; original child retained",
                reply={"status": "UNKNOWN", "execution_state_unknown": True,
                       "reason": "fixed_listener_startup_unverified"})
        self._port = self._generation = None
        return self._startup_unknown

    def _fixed_owner_birth(self) -> int:
        """Reobserve the original HANDLE; PID metadata cannot supply ownership."""
        from ._windows_t037 import _native_g2_session_launch_owner
        process, owner = self._fixed_process, self._fixed_launch_owner
        factory = self._original_process_factory
        if (process is None or self._process is not process or owner is None
                or _native_g2_session_launch_owner(process) is not owner
                or owner.session_factory is not factory or self._process_factory is not factory
                or owner.profile is not factory.profile or owner.api is not factory._api
                or owner.job_handle is None or owner.job_handle is not factory._job
                or owner.role != "worker" or owner.argv != self._launch_argv
                or tuple(process.args) != owner.argv):
            raise JavaWorkerError("Worker lacks its original T037 HANDLE/factory/profile/Job launch owner")
        times = owner.api.process_times(owner.process_handle)
        if (type(times) is not tuple or len(times) != 2
                or type(times[0]) is not int or times[0] <= 0
                or times[0] != owner.birth_filetime_100ns or times[1] is not None
                or _native_g2_session_launch_owner(process) is not owner
                or self._process is not process):
            raise JavaWorkerError("Worker original HANDLE birth changed or is unavailable/terminal")
        started = times[0] // 10000 - 11644473600000
        if started <= 0:
            raise JavaWorkerError("Worker original HANDLE has no valid epoch birth")
        return started

    def _validate_fixed_ready(self, ready: Mapping[str, Any]) -> None:
        from ._session_server import _birth_identity, _verified_loopback_listener, listener_rows
        expected = self._fixed_worker_endpoint()
        pid = getattr(self._process, "pid", None)
        if (type(ready) is not dict or expected is None or expected != self._expected_endpoint
                or ready.get("host") != expected[0]
                or type(ready.get("port")) is not int or ready["port"] != expected[1]
                or type(pid) is not int or pid <= 0 or type(ready.get("pid")) is not int or ready["pid"] != pid
                or type(ready.get("generation")) is not int or ready["generation"] != self._next_generation
                or type(ready.get("token")) is not str or not secrets.compare_digest(ready["token"], self._token)
                or type(ready.get("process_start_epoch_ms")) is not int
                or type(ready.get("instance_id")) is not str or not ready["instance_id"]):
            raise JavaWorkerError("Worker ready record differs from the fixed T037 launch binding")
        original_started = self._fixed_owner_birth()
        birth, started = _birth_identity(pid, process_identity)
        if ready["process_start_epoch_ms"] != started or started != original_started:
            raise JavaWorkerError("Worker ready process birth differs from the original child")
        listeners = _verified_loopback_listener(pid, expected[1],
            lambda port: listener_rows(port, platform_name="windows" if self.paths.is_windows else sys.platform))
        if (self._fixed_owner_birth() != original_started
                or _birth_identity(pid, process_identity) != (birth, started)):
            raise JavaWorkerError("Worker process identity changed during listener observation")
        self._listener_identity = (pid, birth, started, listeners)

    def _validate_fixed_pipe_ready(self, ready: Mapping[str, Any]) -> None:
        """Bind the pipe ready record to the original child; no TCP listener exists."""
        from ._session_server import _birth_identity
        plan = self._ipc_plan
        pid = getattr(self._process, "pid", None)
        if (type(ready) is not dict
                or set(ready) != {"type", "transport", "pipe", "pid", "process_start_epoch_ms",
                                  "generation", "instance_id"}
                or ready.get("type") != "ready" or plan is None or self._pipe_transport is None
                or plan.transport != WORKER_TRANSPORT_NAMED_PIPE or type(pid) is not int or pid <= 0
                or ready.get("transport") != WORKER_TRANSPORT_NAMED_PIPE
                or ready.get("pipe") != plan.pipe_name or "host" in ready or "port" in ready
                or type(ready.get("pid")) is not int or ready["pid"] != pid
                or type(ready.get("generation")) is not int or ready["generation"] != self._next_generation
                or type(ready.get("process_start_epoch_ms")) is not int
                or type(ready.get("instance_id")) is not str or not ready["instance_id"]):
            raise JavaWorkerError("Worker pipe ready record differs from the fixed T037 launch binding")
        original_started = self._fixed_owner_birth()
        birth, started = _birth_identity(pid, process_identity)
        if ready["process_start_epoch_ms"] != started or started != original_started:
            raise JavaWorkerError("Worker ready process birth differs from the original child")
        if (self._fixed_owner_birth() != original_started
                or _birth_identity(pid, process_identity) != (birth, started)):
            raise JavaWorkerError("Worker process identity changed during pipe admit observation")
        self._worker_instance_id = ready["instance_id"]
        self._listener_identity = (pid, birth, started, WORKER_TRANSPORT_NAMED_PIPE)

    def _open_worker_channel(self, timeout_s: float | None) -> Any:
        """Admit one Worker dial and prove its PID before anything is written."""
        transport = getattr(self, "_pipe_transport", None)
        if transport is None or self._ipc_plan is None:
            raise JavaWorkerError("named pipe Worker has no host pipe transport")
        expected_pid = getattr(self._process, "pid", None)
        if type(expected_pid) is not int or expected_pid <= 0:
            raise JavaWorkerError("named pipe Worker has no retained child PID")
        limit = 5.0 if timeout_s is None else timeout_s
        # One absolute deadline covers admission and the exchange together: time
        # spent waiting for the admit shortens the remaining channel budget
        # instead of resetting it to a fresh limit.
        deadline = time.monotonic() + limit
        channel = transport.open(timeout_s=limit, expected_client_pid=expected_pid)
        channel.set_deadline(deadline)
        return channel

    def _authenticate_worker_channel(self, channel: Any) -> None:
        """Authenticate both endpoints without sending the token over the pipe."""
        def refuse_peer(message: str, cause: Exception | None = None) -> None:
            error = JavaWorkerError(message, reply={
                "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                "transport_stage": "peer_identity", "reason": "pipe_peer_identity_unverified"})
            self._latch_operation_unknown(error)
            raise error from cause

        def observed_birth() -> int:
            try:
                return self._fixed_owner_birth()
            except Exception as error:
                refuse_peer("Worker pipe birth cannot be re-observed", error)

        expected_pid = getattr(self._process, "pid", None)
        instance_id = getattr(self, "_worker_instance_id", None)
        identity = getattr(self, "_listener_identity", None)
        if (type(expected_pid) is not int or channel.client_pid != expected_pid
                or type(instance_id) is not str or not instance_id
                or type(identity) is not tuple or len(identity) != 4
                or identity[0] != expected_pid or identity[3] != WORKER_TRANSPORT_NAMED_PIPE):
            refuse_peer("Worker pipe peer is not the retained original child")
        original_started = observed_birth()
        if original_started != identity[2]:
            refuse_peer("Worker pipe birth differs from the retained child")
        challenge = verify_worker_auth_challenge(
            channel.readline(), token=self._token, expected_instance_id=instance_id,
            expected_worker_pid=expected_pid)
        generation = challenge["generation"]
        if generation != self._generation:
            self._sync_generation({"generation": generation})
        if (observed_birth() != original_started or self._listener_identity is not identity
                or getattr(self._process, "pid", None) != expected_pid
                or channel.client_pid != expected_pid):
            refuse_peer("Worker pipe identity changed during authentication")
        channel.write(build_host_auth_proof_line(self._token, **challenge))
        channel.flush()

    def _admit_worker_channel(self, *, timeout_s: float) -> None:
        """One bounded admit used for the post-ready liveness/identity proof."""
        channel = self._open_worker_channel(timeout_s)
        with channel:
            self._authenticate_worker_channel(channel)

    def _write_endpoint(self, state: Mapping[str, Any]) -> None:
        if self.state_dir is None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        target = self.state_dir / "worker_endpoint.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(dict(state), sort_keys=True) + "\n", encoding="utf-8")
        try: os.chmod(temporary, 0o600)
        except OSError: pass
        temporary.replace(target)

    def _attach_existing(self, endpoint: Path, *, expected_source_sha256: str | None = None) -> dict[str, Any] | None:
        if not endpoint.is_file():
            return None
        try:
            saved = json.loads(endpoint.read_text(encoding="utf-8"))
            pid, port, token = int(saved["pid"]), int(saved["port"]), str(saved["token"])
            identity = process_identity(pid)
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
            raise JavaWorkerError("existing Worker endpoint is invalid; manual reconciliation is required") from exc
        saved_start = saved.get("process_start_epoch_ms")
        has_saved_start = isinstance(saved_start, int) and saved_start >= 0
        starts_differ = (has_saved_start and isinstance(identity["start_epoch_ms"], int)
                         and saved_start != identity["start_epoch_ms"])
        if not identity["alive"] or starts_differ:
            try: self._next_generation = int(saved.get("generation", 0)) + 1
            except (TypeError, ValueError): self._next_generation = 1
            # A dead child, or a confirmed PID reuse, cannot own this endpoint.
            # Removing only this private rendezvous file prevents a new child
            # from reading its stale ready record before publication.
            endpoint.unlink(missing_ok=True)
            return None
        if self.paths.is_windows and has_saved_start and identity["start_epoch_ms"] is None:
            raise JavaWorkerError("existing Worker identity cannot be verified; do not start a replacement")
        if (saved.get("server_lock_root") != str(self.paths.resolved_global_lock_root)
                or expected_source_sha256 is None or saved.get("worker_source_sha256") != expected_source_sha256):
            raise JavaWorkerError("existing Worker lock root or loaded source identity is unverified; do not adopt or replace it")
        self._port, self._generation, self._token = port, int(saved["generation"]), token
        self._next_generation = self._generation + 1
        try:
            result = self.health(timeout_s=1.0)
        except JavaWorkerError as exc:
            raise JavaWorkerError("existing Worker is alive but unreachable; do not start a replacement or replay requests",
                                  reply=exc.reply) from exc
        if result.get("connected") is True:
            server = result.get("server")
            host, separator, port_text = server.rpartition(":") if isinstance(server, str) else ("", "", "")
            try:
                if not separator or not host or not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
                    raise ValueError("invalid Worker server identity")
                addresses = socket.getaddrinfo(host, int(port_text), type=socket.SOCK_STREAM)
                for address in {item[4][0] for item in addresses}:
                    check_legacy_lock(f"{address}:{port_text}", worker=True,
                                      explicit_root=getattr(self.paths, "global_lock_root", None) is not None)
            except (ExecutionContractError, OSError, ValueError) as exc:
                self._port = self._generation = None
                raise JavaWorkerError("existing Worker server lock migration state is unverified; do not adopt or replace it") from exc
        self._process = None
        return result

    def _request(self, data: dict[str, Any], *, timeout_s: float | None,
                 require_source_binding: bool = False,
                 before_dispatch: Callable[[], None] | None = None,
                 predispatch_context: Any = None) -> dict[str, Any]:
        self._raise_if_operation_unknown()
        if getattr(self, "_startup_unknown", None) is not None:
            raise self._startup_unknown
        pipe_mode = getattr(self, "_pipe_transport", None) is not None
        if pipe_mode:
            # A pipe Worker has no fixed TCP endpoint; its identity is re-proven
            # at every admit from the retained child instead.
            if getattr(self, "_generation", None) is None:
                raise JavaWorkerError("worker is not started")
        else:
            self.endpoint  # Re-derive a T037 port from its original factory before any RPC.
            if self._port is None:
                raise JavaWorkerError("worker is not started")
        request_id = data.get("request_id")
        submitted_type = data.get("type")
        if request_id is not None and isinstance(submitted_type, str) and submitted_type not in ("health", "status"):
            self.__dict__.setdefault("_submitted_request_types", {}).setdefault(str(request_id), submitted_type)
        owner = getattr(self, "_coupled_admission_owner", None)
        if owner is not None:
            timeout_s = owner.worker_transport_cap(str(data.get("type")), 30.0 if timeout_s is None else timeout_s)
        transport_stage = "connect"
        source_operation_dispatched = False
        request_frame: bytes | None = None
        try:
            channel = (self._open_worker_channel(timeout_s) if pipe_mode else
                       socket.create_connection(("127.0.0.1", self._port),
                                                timeout=5.0 if timeout_s is None else timeout_s))
            transport_stage = "connection_setup"
            with ExitStack() as lanes:
                # The TCP makefile view must close deterministically before its
                # socket on every exit path; the named-pipe channel is one object
                # and is entered exactly once.
                lanes.enter_context(channel)
                if pipe_mode:
                    stream = channel
                else:
                    channel.settimeout(timeout_s)
                    stream = channel.makefile("rwb")
                    close_stream = getattr(stream, "close", None)
                    if callable(close_stream):
                        # Registered after the socket, so the buffered makefile
                        # view closes (and flushes) before the socket goes away
                        # on every exit path.  A makefile view without a close
                        # callable keeps the lifetime its socket already owns.
                        lanes.callback(close_stream)
                transport_stage = "authentication"
                if pipe_mode:
                    self._authenticate_worker_channel(channel)
                else:
                    stream.write((json.dumps({"token": self._token}) + "\n").encode()); stream.flush()
                    auth = json.loads(stream.readline())
                    if (not isinstance(auth, dict) or set(auth) != {"ok", "type", "generation"}
                            or auth.get("ok") is not True or auth.get("type") != "authenticated"
                            or type(auth.get("generation")) is not int or auth["generation"] < 1
                            or _structured_worker_unknown(auth)):
                        if require_source_binding:
                            error = _unknown_worker_transport_error(
                                data, stage=transport_stage, reason="authentication_rejected",
                            )
                        else:
                            error = JavaWorkerError("Worker authentication acknowledgement is unresolved", reply={
                                "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                                "request_id": request_id, "transport_stage": transport_stage, "reason": "authentication_rejected"})
                        self._latch_operation_unknown(error)
                        raise error
                if require_source_binding:
                    probe = {"type": "source_binding_capabilities", "request_id": f"bind-{uuid.uuid4().hex}"}
                    transport_stage = "source_binding_probe_write"
                    try:
                        stream.write((json.dumps(probe, separators=(",", ":")) + "\n").encode()); stream.flush()
                        transport_stage = "source_binding_probe_reply"
                        capability = json.loads(stream.readline())
                    except Exception as exc:
                        public_error = _unknown_worker_transport_error(
                            data, stage=transport_stage, reason="source_binding_probe_transport_failed",
                            cause_type=type(exc).__name__,
                        )
                        del exc
                        _raise_without_exception_context(public_error)
                    try:
                        correlated_probe = self._validate_request_reply(probe, capability)
                    except JavaWorkerError as exc:
                        public_error = _unknown_worker_transport_error(
                            data, stage=transport_stage, reason="source_binding_probe_uncorrelated",
                            cause_type=type(exc).__name__,
                        )
                        del exc
                        _raise_without_exception_context(public_error)
                    result = capability.get("result") if isinstance(capability, Mapping) else None
                    if (not correlated_probe or not isinstance(capability, Mapping)
                            or capability.get("type") != "source_binding_capabilities"
                            or capability.get("ok") is not True or capability.get("status") != "SUCCEEDED"
                            or _structured_worker_unknown(capability)
                            or not isinstance(result, Mapping)
                            or type(result.get("source_binding_protocol")) is not int
                            or result.get("source_binding_protocol") != _SOURCE_BINDING_PROTOCOL
                            or result.get("worker_build_id") != _SOURCE_BINDING_WORKER_BUILD_ID
                            or not isinstance(result.get("instance_id"), str) or not result["instance_id"]):
                        raise _unknown_worker_transport_error(
                            data, stage=transport_stage, reason="source_binding_capability_mismatch",
                        )
                    data["expected_worker_build_id"] = _SOURCE_BINDING_WORKER_BUILD_ID
                    data["expected_worker_instance_id"] = result["instance_id"]
                if require_source_binding and data.get("type") == "code_execute":
                    # Serialize once before the audit callback. A failure here
                    # can use the invocation-bound T18 witness; a later
                    # callback or final-frame failure cannot.
                    transport_stage = "request_serialization"
                    try:
                        preflight_frame = (json.dumps(data, separators=(",", ":")) + "\n").encode()
                    except Exception as exc:
                        cause_type = type(exc).__name__
                        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type):
                            cause_type = "Exception"
                        local_error = _local_request_serialization_refusal(
                            self, data, context=predispatch_context,
                            cause_type=cause_type,
                        )
                        if local_error is None:
                            public_error = _unknown_worker_serialization_error(
                                data, cause_type=cause_type, after_callback=False,
                            )
                        else:
                            public_error = local_error
                        if request_id:
                            self._known_requests[str(request_id)] = dict(public_error.reply)
                        del exc
                        _raise_without_exception_context(public_error)
                    if before_dispatch is None:
                        request_frame = preflight_frame
                if require_source_binding and before_dispatch is not None:
                    transport_stage = "before_dispatch_callback"
                    try:
                        before_dispatch()
                    except Exception as exc:
                        if isinstance(request_id, str):
                            _complete_handle_lease_request(self, request_id)
                        public_error = _unknown_worker_transport_error(
                            data, stage=transport_stage, reason="before_dispatch_callback_failed",
                            cause_type=type(exc).__name__,
                        )
                        del exc
                        _raise_without_exception_context(public_error)
                    except BaseException:
                        if isinstance(request_id, str):
                            _complete_handle_lease_request(self, request_id)
                        raise
                # Preserve the private callback contract: if it changes the
                # payload, the final frame includes that change. If its later
                # encoding fails, its callback may already have had effects,
                # so that failure remains UNKNOWN.
                if request_frame is None:
                    transport_stage = "request_serialization"
                    try:
                        request_frame = (json.dumps(data, separators=(",", ":")) + "\n").encode()
                    except Exception as exc:
                        cause_type = type(exc).__name__
                        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type):
                            cause_type = "Exception"
                        public_error = _unknown_worker_serialization_error(
                            data, cause_type=cause_type,
                            after_callback=before_dispatch is not None,
                        )
                        if request_id:
                            self._known_requests[str(request_id)] = dict(public_error.reply)
                        del exc
                        _raise_without_exception_context(public_error)
                transport_stage = "request_write"
                # Once any part of the code request is written, a transport
                # failure is an uncertain execution and must not be replayed.
                source_operation_dispatched = require_source_binding
                if require_source_binding and request_id is not None:
                    bindings = self.__dict__.setdefault("_source_request_bindings", {})
                    bindings.setdefault(str(request_id), {key: data.get(key) for key in (
                        "request_id", "type", "expected_source_sha256", "entrypoint", "tag",
                        "expected_worker_build_id", "expected_worker_instance_id")})
                stream.write(request_frame); stream.flush()
                transport_stage = "reply_read"
                reply = json.loads(stream.readline())
        except (TimeoutError, socket.timeout) as exc:
            if (require_source_binding and data.get("type") == "code_execute"
                    and transport_stage in _LOCAL_PREDISPATCH_STAGES):
                public_error = _local_source_binding_refusal(
                    self, data, context=predispatch_context,
                )
                if public_error is None:
                    public_error = _unknown_worker_transport_error(
                        data, stage=transport_stage, reason="local_predispatch_context_missing",
                        cause_type=type(exc).__name__,
                    )
                del exc
                _raise_without_exception_context(public_error)
            if request_id:
                timeout_record = {"request_id": request_id, "status": "UNKNOWN", "reason": "rpc_timeout"}
                if data.get("type") not in ("status", "health"):
                    timeout_record["type"] = data.get("type")
                self._known_requests.setdefault(str(request_id), timeout_record)
            timeout_error = JavaWorkerTimeout(
                "RPC timeout; worker request may still be executing; query the original request_id",
                reply={"status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                       "source_operation_dispatched": source_operation_dispatched,
                       "request_id": request_id, "type": data.get("type"),
                       "transport_stage": transport_stage, "errno": getattr(exc, "errno", None)},
            )
            self._latch_operation_unknown(timeout_error)
            del exc
            _raise_without_exception_context(timeout_error)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, AttributeError) as exc:
            diagnostic = {"status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                          "request_id": request_id, "type": data.get("type"),
                          "reason": "protocol_error", "transport_stage": transport_stage,
                          "cause_type": type(exc).__name__}
            if source_operation_dispatched:
                diagnostic["source_operation_dispatched"] = True
            if request_id:
                self._known_requests.setdefault(str(request_id), dict(diagnostic))
            public_error = JavaWorkerError(
                "Worker protocol error; request state is UNKNOWN", reply=diagnostic,
            )
            self._latch_operation_unknown(public_error)
            del exc
            _raise_without_exception_context(public_error)
        except ExecutionContractError as exc:
            # A bounded-frame or peer-identity refusal from the IPC transport.
            # Once a request frame may have reached the Worker, the state stays
            # UNKNOWN and is never replayed.
            diagnostic = {"status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                          "request_id": request_id, "type": data.get("type"),
                          "reason": "transport_refusal", "transport_stage": transport_stage,
                          "code": exc.code, "cause_type": type(exc).__name__}
            if source_operation_dispatched:
                diagnostic["source_operation_dispatched"] = True
            if request_id:
                self._known_requests.setdefault(str(request_id), dict(diagnostic))
            public_error = JavaWorkerError(
                "Worker transport refused the exchange; request state is UNKNOWN", reply=diagnostic)
            self._latch_operation_unknown(public_error)
            del exc
            _raise_without_exception_context(public_error)
        except OSError as exc:
            if (require_source_binding and data.get("type") == "code_execute"
                    and transport_stage in _LOCAL_PREDISPATCH_STAGES):
                public_error = _local_source_binding_refusal(
                    self, data, context=predispatch_context,
                )
                if public_error is None:
                    public_error = _unknown_worker_transport_error(
                        data, stage=transport_stage, reason="local_predispatch_context_missing",
                        cause_type=type(exc).__name__,
                    )
                del exc
                _raise_without_exception_context(public_error)
            diagnostic = {"status": "UNKNOWN", "execution_state_unknown": True,
                          "safe_retry": False, "request_id": request_id,
                          "type": data.get("type"), "reason": "transport_error",
                          "transport_stage": transport_stage, "errno": exc.errno}
            if request_id:
                self._known_requests.setdefault(str(request_id), dict(diagnostic))
            error = JavaWorkerError(f"ENGINE_UNRESPONSIVE: Worker endpoint could not be reached (stage={transport_stage}, errno={exc.errno})",
                                    reply=diagnostic)
            self._latch_operation_unknown(error)
            raise error from exc
        correlated = self._validate_request_reply(data, reply)
        if reply.get("status") == "SUCCEEDED" and "result" not in reply:
            unresolved = dict(reply)
            unresolved.update(execution_state_unknown=True, safe_retry=False,
                              reason="successful_reply_missing_result")
            error = JavaWorkerError("Worker successful reply omitted result; request state is UNKNOWN", reply=unresolved)
            if request_id is not None:
                self._known_requests.setdefault(str(request_id), dict(unresolved))
            self._latch_operation_unknown(error)
            raise error
        if data.get("type") == "status" and correlated:
            expected_type = self._known_request_type(request_id)
            if isinstance(expected_type, str) and reply.get("type") != expected_type:
                raise JavaWorkerError("Worker status type differs from the original request", reply={
                    "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                    "request_id": request_id, "code": "WORKER_RESPONSE_TYPE_MISMATCH",
                    "expected_type": expected_type, "observed_type": reply.get("type"),
                })
        source_active = (require_source_binding and reply.get("status") in ("QUEUED", "RUNNING")
                         and not _task_reply_unresolved(reply, request_id, data.get("type"),
                                                        allow_active="queue_timeout_ms" in data))
        if require_source_binding and data.get("type") == "code_execute" and not source_active:
            # Inspect the correlated receipt entirely in memory before even
            # synchronizing Worker metadata or invoking observed/audit hooks.
            reply = _validate_code_execute_receipt(data, reply)
        elif require_source_binding and data.get("type") == "code_compile" and not source_active:
            reply = _validate_code_compile_receipt(data, reply)
        kind = data.get("type")
        if kind == "status" and reply.get("status") == "SUCCEEDED":
            original_type = self._known_request_type(request_id)
            if original_type in ("code_execute", "code_compile"):
                binding = self.__dict__.get("_source_request_bindings", {}).get(str(request_id))
                if isinstance(binding, Mapping) and binding.get("type") == original_type:
                    validator = (_validate_code_execute_receipt if original_type == "code_execute"
                                 else _validate_code_compile_receipt)
                    reply = validator(binding, reply)
                if not isinstance(binding, Mapping) or reply.get("_source_binding_verified") is not True:
                    reply = dict(reply)
                    reply.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
        if kind in ("health", "status"):
            known_type = self._known_request_type(request_id) if request_id is not None else None
            generation_verified = not _control_reply_unresolved(reply, kind, request_id, known_type)
        else:
            generation_verified = correlated and not _task_reply_unresolved(
                reply, request_id, kind, allow_active="queue_timeout_ms" in data)
        if generation_verified and (kind == "health" or (kind == "connect" and reply.get("status") == "SUCCEEDED")):
            self._sync_generation(reply, kind=kind)
        if request_id is not None and correlated and (kind != "status" or generation_verified):
            self._known_requests[str(request_id)] = reply
        return reply

    def _known_request_type(self, request_id: str) -> str | None:
        submitted = self.__dict__.get("_submitted_request_types", {}).get(str(request_id))
        if isinstance(submitted, str) and submitted:
            return submitted
        known = self._known_requests.get(str(request_id))
        kind = known.get("type") if isinstance(known, Mapping) else None
        return kind if isinstance(kind, str) and kind not in ("", "health", "status") else None

    def _remember_submitted_request_type(self, request_id: str, kind: str) -> bool:
        """Recover a lost cache type from a durably recorded submission."""
        if not isinstance(kind, str) or not kind:
            return False
        known = self._known_requests.setdefault(request_id, {"request_id": request_id})
        existing = self._known_request_type(request_id)
        if existing not in (None, "", kind):
            return False
        self.__dict__.setdefault("_submitted_request_types", {})[request_id] = kind
        known["type"] = kind
        return True

    def _remember_uncorrelated_request(self, request_id: Any, reason: str) -> None:
        """Retain uncertainty for the caller's id without replacing known evidence."""
        key = str(request_id)
        if key not in self._known_requests:
            self._known_requests[key] = {
                "request_id": request_id,
                "status": "UNKNOWN",
                "reason": reason,
            }

    def _validate_request_reply(self, data: Mapping[str, Any], reply: Any) -> bool:
        """Validate the response identity before it can update Worker state.

        A boolean return means the response echoed the request id exactly and
        is eligible for the per-request cache. The small set of id-less protocol
        refusals is still returned to callers for its existing diagnostics, but
        it is not treated as a task response or cached as one.
        """
        if not isinstance(reply, Mapping):
            request_id = data.get("request_id")
            if request_id is not None:
                self._remember_uncorrelated_request(request_id, "invalid_worker_reply")
                raise JavaWorkerError(
                    "Worker response is not an object; request state is UNKNOWN",
                    reply={
                        "code": "WORKER_RESPONSE_UNCORRELATED",
                        "request_id": request_id,
                        "status": "UNKNOWN",
                        "execution_state_unknown": True,
                    },
                )
            raise JavaWorkerError("Worker returned a non-object protocol response")

        if "request_id" not in data or data.get("request_id") is None:
            return False

        request_id = data["request_id"]
        if "request_id" in reply:
            observed_id = reply["request_id"]
            if observed_id == request_id:
                return True
            reason = "worker_response_request_id_mismatch"
            failure_code = "WORKER_RESPONSE_ID_MISMATCH"
        else:
            code = reply.get("code")
            if (reply.get("ok") is False and not reply.get("status")
                    and code in _UNCORRELATED_PROTOCOL_REJECTIONS):
                return False
            reason = "worker_response_request_id_missing"
            failure_code = "WORKER_RESPONSE_ID_MISSING"

        self._remember_uncorrelated_request(request_id, reason)
        diagnostic: dict[str, Any] = {
            "code": failure_code,
            "request_id": request_id,
            "status": "UNKNOWN",
            "execution_state_unknown": True,
        }
        if "request_id" in reply:
            observed_id = reply["request_id"]
            diagnostic["observed_request_id_type"] = type(observed_id).__name__
            if isinstance(observed_id, (str, int, float, bool)) or observed_id is None:
                diagnostic["observed_request_id"] = observed_id
        if isinstance(reply.get("code"), str):
            diagnostic["observed_code"] = reply["code"]
        raise JavaWorkerError(
            "Worker response request_id did not match the submitted request; request state is UNKNOWN",
            reply=diagnostic,
        )

    def _sync_generation(self, reply: Mapping[str, Any], *, kind: str | None = None) -> None:
        if kind == "connect":
            result = reply.get("result")
            value = result.get("generation") if isinstance(result, Mapping) else None
        else:
            value = reply.get("generation")
        if value is None: return
        if type(value) is not int: return
        generation = value
        if generation < 1: raise JavaWorkerError("worker returned invalid generation")
        self._generation, self._next_generation = generation, generation + 1
        endpoint = self.state_dir / "worker_endpoint.json"
        if endpoint.is_file():
            try:
                state = json.loads(endpoint.read_text(encoding="utf-8"))
                if int(state.get("generation", 0)) != generation:
                    state["generation"] = generation
                    self._write_endpoint(state)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                # A damaged rendezvous record is an explicit recovery concern;
                # it must not alter the live worker's generation in memory.
                pass

    @contextmanager
    def operation_context(self, operation_id: str, *, on_request_event: Callable[[dict[str, Any]], None] | None = None) -> Iterator[None]:
        """Associate every submitted Java request with a durable operation id.

        The callback runs before send and after terminal/observed reply.  It is
        intentionally synchronous so a daemon can write its job event before
        the worker sees the request.  Callers must redact before durable logs;
        this module also redacts credential fields defensively.
        """
        previous = getattr(self._operation_context, "value", None)
        # Nested contexts belong to the same in-flight operation: an inner
        # scope must not clear uncertainty when control returns to its caller.
        unknowns = self.__dict__.setdefault("_unknown_operations", {})
        latch = previous[2] if previous else {"first_unknown": unknowns.get(operation_id)}
        if latch["first_unknown"] is None and operation_id in unknowns:
            latch["first_unknown"] = unknowns[operation_id]
        operation_ids = (*previous[3], operation_id) if previous else (operation_id,)
        if latch["first_unknown"] is not None:
            for active_id in operation_ids:
                unknowns.setdefault(active_id, latch["first_unknown"])
        self._operation_context.value = (operation_id, on_request_event, latch, operation_ids)
        try: yield
        finally: self._operation_context.value = previous

    def _latch_operation_unknown(self, error: BaseException) -> None:
        _quarantine_handle_lease(self)
        context = getattr(getattr(self, "_operation_context", None), "value", None)
        if context and context[2]["first_unknown"] is None:
            context[2]["first_unknown"] = error
        if context:
            unknowns = self.__dict__.setdefault("_unknown_operations", {})
            for operation_id in context[3]:
                unknowns.setdefault(operation_id, context[2]["first_unknown"])
        from ._domain_outcome import current_witness
        witness = current_witness()
        while witness is not None:
            if not witness.unknown_worker_replies:
                witness._first_worker_unknown = error
            if witness._first_worker_unknown is not error or not witness.unknown_worker_replies:
                witness.unknown_worker_replies += 1
            witness = witness._parent_witness

    def _raise_if_operation_unknown(self) -> None:
        context = getattr(getattr(self, "_operation_context", None), "value", None)
        error = context[2]["first_unknown"] if context else None
        from ._domain_outcome import current_witness
        witness = current_witness()
        if error is None and witness is not None and witness.unknown_worker_replies:
            error = getattr(witness, "_first_worker_unknown", None)
            if error is None:
                error = JavaWorkerError("Earlier Worker reply is unresolved", reply={
                    "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                })
        if error is not None:
            raise error

    def _latch_conditional_remove_unknown(self, error: BaseException) -> None:
        reply = getattr(error, "reply", None)
        diagnostic = dict(reply) if isinstance(reply, Mapping) else {}
        diagnostic.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
        with _worker_lock(self):
            if self.__dict__.get("_conditional_remove_unknown") is None:
                self.__dict__["_conditional_remove_unknown"] = diagnostic

    def _raise_if_conditional_remove_unknown(self) -> None:
        with _worker_lock(self):
            stored = self.__dict__.get("_conditional_remove_unknown")
            diagnostic = dict(stored) if isinstance(stored, Mapping) else None
        if stored is not None:
            _quarantine_handle_lease(self, reason="conditional_remove_unknown")
            if diagnostic is None:
                diagnostic = {"status": "UNKNOWN", "execution_state_unknown": True,
                              "safe_retry": False}
            raise JavaWorkerError(
                "conditional entity removal is blocked by unresolved Worker state",
                reply=diagnostic,
            )

    def _emit_request_event(self, phase: str, *, request_id: str, kind: str, payload: Mapping[str, Any], **extra: Any) -> None:
        context = getattr(self._operation_context, "value", None)
        callback = context[1] if context and context[1] is not None else self._on_request_event
        if callback is None: return
        event = {"phase": phase, "request_id": request_id, "kind": kind,
                 "operation_id": context[0] if context else "", "request_hash": _request_hash(payload),
                 "metadata": _redact(payload), **extra}
        callback(event)

    def submit(self, kind: str, payload: Mapping[str, Any], *, request_id: str | None = None,
               queue_timeout_s: float | None = None, rpc_timeout_s: float | None = None,
               _predispatch_context: Any = None,
               _handle_release_token: Any = None) -> dict[str, Any]:
        _enter_worker_submission(self, kind, _handle_release_token)
        try:
            return self._submit_under_handle_gate(
                kind, payload, request_id=request_id,
                queue_timeout_s=queue_timeout_s, rpc_timeout_s=rpc_timeout_s,
                _predispatch_context=_predispatch_context,
            )
        finally:
            _leave_worker_submission(self)

    def _submit_under_handle_gate(self, kind: str, payload: Mapping[str, Any], *,
                                  request_id: str | None = None,
                                  queue_timeout_s: float | None = None,
                                  rpc_timeout_s: float | None = None,
                                  _predispatch_context: Any = None) -> dict[str, Any]:
        self._raise_if_operation_unknown()
        if kind not in {"connect", "disconnect", "model", "modelutil", "progress_log", "license_checkout", "model_snapshot", "call", "children", "walk", "public_describe", "lock_selftest", "code_compile", "code_execute", "g2_entity_identity", "g2_nodegroup_read", "g2_nodegroup_ungroup", "g2_release_handles", "g2_remove_if_same_entity"}:
            raise JavaWorkerError("unknown private worker command")
        if kind in {"connect", "lock_selftest"}:
            host = "127.0.0.1" if kind == "lock_selftest" else payload.get("host")
            port = payload.get("port")
            if isinstance(host, str) and type(port) is int and 1 <= port <= 65535:
                try:
                    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                    for address in {item[4][0] for item in addresses}:
                        check_legacy_lock(f"{address}:{port}", worker=True,
                                          explicit_root=getattr(self.paths, "global_lock_root", None) is not None)
                except ExecutionContractError as exc:
                    raise JavaWorkerError(str(exc), reply={"status": "FAILED", "code": exc.code,
                                          "failure": {"code": exc.code, "safe_retry": False}}) from exc
                except OSError as exc:
                    raise JavaWorkerError("Worker server hostname could not be resolved before lock verification",
                                          reply={"status": "FAILED", "code": "ENGINE_UNRESPONSIVE"}) from exc
        owner = getattr(self, "_coupled_admission_owner", None)
        if owner is not None:
            cap = owner.worker_transport_cap(kind, 30.0 if rpc_timeout_s is None else rpc_timeout_s)
            rpc_timeout_s = cap
            queue_timeout_s = min(cap, cap if queue_timeout_s is None else queue_timeout_s)
        body = dict(payload); body["type"] = kind; body["request_id"] = request_id or f"wrk-{uuid.uuid4()}"
        source_binding_required = kind in {"code_compile", "code_execute"}
        if source_binding_required:
            try:
                _validate_source_snapshot_fields(body)
            except JavaWorkerError as refusal:
                self._emit_request_event("binding_refused", request_id=str(body["request_id"]), kind=kind,
                                         payload=body, status="FAILED", code=refusal.reply.get("code"))
                raise refusal
        if queue_timeout_s is not None:
            body["queue_timeout_ms"] = max(0, int(queue_timeout_s * 1000))
        identifier = str(body["request_id"])
        generated_request_id = not bool(request_id)
        with _worker_lock(self):
            request_id_preexisted = (identifier in self._known_requests
                                     or identifier in self.__dict__.get("_submitted_request_types", {}))
        _record_handle_lease_request(self, identifier)
        _begin_handle_lease_request(self, identifier, body)
        from ._ephemeral_result_ticket import before_submit, after_submit
        ephemeral_audit = None
        if not source_binding_required:
            try:
                ephemeral_audit = before_submit(self, kind, body)
                self._emit_request_event("submitted", request_id=identifier, kind=kind, payload=body)
            except BaseException:
                _complete_handle_lease_request(self, identifier)
                raise
        def mark_dispatched() -> None:
            nonlocal ephemeral_audit
            ephemeral_audit = before_submit(self, kind, body)
            self._emit_request_event("submitted", request_id=identifier, kind=kind, payload=body)
        try:
            reply = self._request(body, timeout_s=rpc_timeout_s,
                                  require_source_binding=source_binding_required,
                                  before_dispatch=mark_dispatched if source_binding_required else None,
                                  predispatch_context=_predispatch_context)
        except JavaWorkerTimeout as exc:
            exc.reply.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
            exc.execution_state_unknown = True
            self._latch_operation_unknown(exc)
            self._emit_request_event("unknown", request_id=identifier, kind=kind, payload=body, status="UNKNOWN", error=str(exc))
            raise
        except JavaWorkerError as exc:
            trusted_local_refusal = (
                source_binding_required and kind == "code_execute"
                and _local_predispatch_error_matches_call(
                    exc, worker=self, request=body, context=_predispatch_context,
                )
            )
            if trusted_local_refusal:
                self._known_requests[identifier] = dict(exc.reply)
                _complete_handle_lease_request(self, identifier)
                self._emit_request_event("binding_refused", request_id=identifier, kind=kind,
                                         payload=body, status="FAILED", code=exc.reply.get("code"),
                                         transport_stage=exc.reply.get("transport_stage"))
                raise
            # A plain JavaWorkerError may not certify that no request was
            # dispatched. Drop its dispatch assertion and publish UNKNOWN.
            # Correlated Worker FAILED replies return normally and are observed.
            failure = exc.reply.get("failure")
            safe_reply = dict(exc.reply)
            safe_reply.update(status="UNKNOWN", execution_state_unknown=True,
                              safe_retry=False, request_id=identifier)
            safe_reply.pop("source_operation_dispatched", None)
            if isinstance(failure, Mapping):
                safe_failure = dict(failure)
                safe_failure.update(execution_state_unknown=True, safe_retry=False)
                safe_failure.pop("source_operation_dispatched", None)
                safe_reply["failure"] = safe_failure
            exc.reply = safe_reply
            exc.execution_state_unknown = True
            self._latch_operation_unknown(exc)
            self._known_requests.setdefault(identifier, dict(exc.reply))
            event_fields: dict[str, Any] = {"error": "Worker request outcome is unknown"}
            if exc.reply.get("transport_stage") == "request_serialization":
                event_fields.update(
                    code="WORKER_REQUEST_SERIALIZATION_FAILED",
                    transport_stage="request_serialization",
                    reason=(exc.reply.get("reason") if exc.reply.get("reason") in {
                        "request_serialization_failed",
                        "request_serialization_after_callback_failed",
                    } else "request_serialization_failed"),
                )
            self._emit_request_event("unresponsive", request_id=identifier, kind=kind,
                                     payload=body, status="UNKNOWN", **event_fields)
            raise
        except BaseException:
            unknown = JavaWorkerError(
                "Worker request outcome is unknown", reply={
                    "status": "UNKNOWN", "execution_state_unknown": True,
                    "safe_retry": False, "request_id": identifier,
                })
            if kind == "g2_remove_if_same_entity":
                self._latch_conditional_remove_unknown(unknown)
            self._latch_operation_unknown(unknown)
            raise
        unresolved_reply = _task_reply_unresolved(reply, identifier, kind, allow_active="queue_timeout_ms" in body)
        if unresolved_reply:
            uncertain_reply = dict(reply) if isinstance(reply, Mapping) else {}
            uncertain_reply.update(execution_state_unknown=True, safe_retry=False)
            unresolved_error = JavaWorkerError("Worker request returned an unresolved reply", reply=uncertain_reply)
            self._latch_operation_unknown(unresolved_error)
        elif reply.get("status") in {"QUEUED", "RUNNING"}:
            self._track_active_request(identifier, active=True)
        if source_binding_required and kind == "code_execute" and not _source_failure_proves_no_model_dispatch(reply):
            # The Worker has returned a correlated response on the same
            # capability-checked connection. Record potential model mutation
            # here; explicit source/compiler refusals above are proven to
            # occur before ModelUtil.model(tag).
            from ._domain_outcome import record_engine_method
            record_engine_method(str(body.get("entrypoint") or "execute_java"),
                                 body.get("tag"), body.get("source_artifact"),
                                 command="code_execute", receiver="trusted_java")
        observed_reply = reply
        if unresolved_reply:
            observed_reply = dict(uncertain_reply)
        elif reply.get("status") in {"SUCCEEDED", "FAILED"}:
            _complete_handle_lease_request(self, identifier)
            if (reply.get("status") == "SUCCEEDED" and reply.get("ok") is True
                    and _reply_has_decoded_handle(kind, reply.get("result"))):
                if generated_request_id and not request_id_preexisted:
                    _mark_fresh_handle_reply(self, identifier)
                else:
                    # The Worker can replay an existing request_id from another
                    # client without identifying that replay in its receipt.
                    # Do not lease or release those handles based on local state.
                    _quarantine_handle_lease(self, reason="replayed_handle_reply")
        self._emit_request_event("observed", request_id=identifier, kind=kind, payload=body,
                                 status="UNKNOWN" if unresolved_reply else reply.get("status", ""),
                                 reply=_redact(observed_reply))
        if ephemeral_audit is not None:
            after_submit(ephemeral_audit, self, observed_reply)
        if unresolved_reply:
            return uncertain_reply
        return reply

    def _control_request(self, kind: str, *, request_id: str | None = None,
                         timeout_s: float) -> dict[str, Any]:
        self._raise_if_operation_unknown()
        if kind == "status" and request_id is not None:
            _revoke_fresh_handle_reply(self, request_id)
        body = {"type": kind}
        if request_id is not None:
            body["request_id"] = request_id
        known_type = self._known_request_type(request_id) if request_id is not None else None
        try:
            reply = self._request(body, timeout_s=timeout_s)
        except BaseException as exc:
            if isinstance(exc, JavaWorkerError):
                exc.reply.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
                exc.execution_state_unknown = True
                self._latch_operation_unknown(exc)
            else:
                self._latch_operation_unknown(JavaWorkerError(
                    "Worker control request outcome is unknown", reply={
                        "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False,
                    }))
            raise
        if _control_reply_unresolved(reply, kind, request_id, known_type):
            unresolved = dict(reply) if isinstance(reply, Mapping) else {}
            unresolved.update(execution_state_unknown=True, safe_retry=False)
            error = JavaWorkerError("Worker control request returned an unresolved reply", reply=unresolved)
            self._latch_operation_unknown(error)
            raise error
        if kind == "status" and request_id is not None and reply.get("status") in {"SUCCEEDED", "FAILED"}:
            _complete_handle_lease_request(self, request_id)
        return reply

    def health(self, *, timeout_s: float = 1.0) -> dict[str, Any]:
        return self._control_request("health", timeout_s=timeout_s)

    def runtime_metadata(self, *, timeout_s: float = 1.0) -> dict[str, Any]:
        """Non-secret Worker identity for daemon/session binding."""
        health = self.health(timeout_s=timeout_s)
        endpoint = self.state_dir / "worker_endpoint.json"
        endpoint_data: dict[str, Any] = {}
        if endpoint.is_file():
            try: endpoint_data = json.loads(endpoint.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError): pass
        pipe_mode = getattr(self, "_pipe_transport", None) is not None
        transport = endpoint_data.get("transport",
                                      WORKER_TRANSPORT_NAMED_PIPE if pipe_mode
                                      else WORKER_TRANSPORT_LOOPBACK_TCP)
        return {"host": None if transport == WORKER_TRANSPORT_NAMED_PIPE
                else endpoint_data.get("host", "127.0.0.1"),
                "port": None if transport == WORKER_TRANSPORT_NAMED_PIPE
                else endpoint_data.get("port", self._port),
                "transport": transport,
                "pipe": endpoint_data.get("pipe") if transport == WORKER_TRANSPORT_NAMED_PIPE else None,
                "pid": endpoint_data.get("pid"), "generation": health.get("generation"),
                "instance_id": health.get("instance_id", endpoint_data.get("instance_id", "")),
                "connected": health.get("connected", False), "server": health.get("server", "")}

    def release_handles(self, handles: Sequence[str], *, generation: int) -> dict[str, Any]:
        """Release this lease's exact generation-bound, non-root handle IDs."""
        return _release_handles_for_lease(self, generation, handles)

    def status(self, request_id: str, *, timeout_s: float = 1.0) -> dict[str, Any]:
        reply = self._control_request("status", request_id=request_id, timeout_s=timeout_s)
        self._track_active_request(request_id, active=reply.get("status") in {"QUEUED", "RUNNING"})
        self._emit_request_event("status_observed", request_id=request_id, kind="status", payload={}, status=reply.get("status", ""), reply=_redact(reply))
        return reply

    def _track_active_request(self, request_id: str, *, active: bool) -> None:
        from ._domain_outcome import current_witness
        witness = current_witness()
        while witness is not None:
            if active:
                witness.active_worker_requests.add(request_id)
            else:
                witness.active_worker_requests.discard(request_id)
            witness = witness._parent_witness

    def connect(self, host: str, port: int, *, encrypted: bool = False, user: str = "", password: str = "",
                request_id: str | None = None, rpc_timeout_s: float | None = None,
                queue_timeout_s: float | None = None) -> dict[str, Any]:
        return self.submit("connect", {"host": host, "port": port, "encrypted": encrypted, "user": user, "password": password},
                           request_id=request_id, rpc_timeout_s=rpc_timeout_s, queue_timeout_s=queue_timeout_s)

    def checkout_license(self, products: list[str], *, request_id: str,
                         queue_timeout_s: float, rpc_timeout_s: float) -> dict[str, Any]:
        """Issue one explicit seat-consuming request on this existing session.

        The payload contains only the product tokens. Authorization references
        stay in the control plane and are never sent to the Java Worker.
        """
        if not isinstance(products, list) or not products or len(products) > 32:
            raise JavaWorkerError("license checkout requires 1 to 32 products")
        if not isinstance(request_id, str) or not request_id:
            raise JavaWorkerError("license checkout requires a durable request_id")
        return self.submit("license_checkout", {"products": list(products)}, request_id=request_id,
                           queue_timeout_s=queue_timeout_s, rpc_timeout_s=rpc_timeout_s)

    def model_snapshot(self, model_tag: str, *, request_id: str | None = None, rpc_timeout_s: float | None = None) -> dict[str, Any]:
        return self.submit("model_snapshot", {"tag": model_tag}, request_id=request_id, rpc_timeout_s=rpc_timeout_s)

    def compile_java(self, source_name: str, entrypoint: str, *, source_bytes: bytes,
                     expected_source_sha256: str,
                     request_id: str | None = None,
                     rpc_timeout_s: float | None = None) -> dict[str, Any]:
        """Compile a source file inside the same Worker classpath.

        Compilation does not receive a Model and therefore cannot change the
        COMSOL state.  The Worker still owns the compiler invocation so the
        production classpath and diagnostics are the ones actually used by the
        bound runtime.
        """
        from ._domain_outcome import record_engine_method
        record_engine_method("compile", source_name, entrypoint, command="code_compile", receiver="trusted_java")
        return self.submit("code_compile", {**_encode_source_snapshot(source_name, source_bytes),
                           "entrypoint": entrypoint, "expected_source_sha256": expected_source_sha256},
                           request_id=request_id, rpc_timeout_s=rpc_timeout_s)

    def execute_java(self, model_tag: str, source_name: str, entrypoint: str, arguments: Mapping[str, Any], *,
                     source_bytes: bytes, expected_source_sha256: str,
                     request_id: str | None = None,
                     rpc_timeout_s: float | None = None,
                     _predispatch_context: Any = None) -> dict[str, Any]:
        """Execute a previously described source against the named Worker model."""
        return self.submit("code_execute", {"tag": model_tag, **_encode_source_snapshot(source_name, source_bytes),
                           "entrypoint": entrypoint, "arguments": dict(arguments or {}),
                           "expected_source_sha256": expected_source_sha256},
                           request_id=request_id, rpc_timeout_s=rpc_timeout_s,
                           _predispatch_context=_predispatch_context)

    def backend_snapshot(self, model_tag: str, *, request_id: str | None = None,
                         rpc_timeout_s: float | None = None) -> dict[str, Any]:
        """W05 adapter contract: a direct, validated model identity snapshot."""
        result = _decode_reply(self.model_snapshot(model_tag, request_id=request_id, rpc_timeout_s=rpc_timeout_s), self)
        if not isinstance(result, dict):
            raise JavaWorkerError("worker returned an invalid model snapshot")
        return result

    def client(self) -> "RemoteClient": return RemoteClient(self)

    def probe_children(self, node: "RemoteJava", candidates: list[Mapping[str, str]], *,
                       request_id: str | None = None, rpc_timeout_s: float | None = None) -> dict[str, Any]:
        """R02: list one node's children in a single engine-side batch.

        The worker probes every candidate collection inside its serial engine
        task.  Collections the node does not expose are omitted; every other
        failure is returned in ``errors`` - it is never silently dropped.
        """
        if not isinstance(node, RemoteJava):
            raise JavaWorkerError("probe_children requires a worker node handle")
        reply = self.submit("children", {"handle": node._handle, "generation": node._generation,
                                         "candidates": [dict(item) for item in candidates]},
                            request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        result = _decode_reply(reply, self)
        if not isinstance(result, Mapping):
            raise JavaWorkerError("worker children probe returned an invalid result")
        return dict(result)

    def walk_nodes(self, node: "RemoteJava", *, query: Mapping[str, Any], candidates: list[Mapping[str, str]],
                   max_nodes: int, max_seconds: float, skip_visited: int, limit: int,
                   request_id: str | None = None, rpc_timeout_s: float | None = None) -> dict[str, Any]:
        """R02: deterministic, budgeted node-tree walk inside one engine task.

        ``skip_visited`` replays the deterministic walk prefix for a resumed
        cursor; budgets only charge nodes beyond that prefix.  The reply is
        validated by the engine before it reaches the wire.
        """
        if not isinstance(node, RemoteJava):
            raise JavaWorkerError("walk_nodes requires a worker node handle")
        reply = self.submit("walk", {"handle": node._handle, "generation": node._generation,
                                     "query": dict(query), "candidates": [dict(item) for item in candidates],
                                     "max_nodes": int(max_nodes), "max_seconds": float(max_seconds),
                                     "skip_visited": int(skip_visited), "limit": int(limit)},
                            request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        result = _decode_reply(reply, self)
        if not isinstance(result, Mapping):
            raise JavaWorkerError("worker walk returned an invalid result")
        return dict(result)

    def describe_public(self, node: "RemoteJava") -> dict[str, Any]:
        """Actual public receiver hierarchy, generation-fenced and read-only."""
        if not isinstance(node, RemoteJava) or node._worker is not self or node._generation != self.generation:
            raise JavaWorkerError("STALE_WORKER_HANDLE")
        reply = self.submit("public_describe", {"handle": node._handle, "generation": node._generation})
        result = _decode_reply(reply, self)
        if not isinstance(result, Mapping):
            raise JavaWorkerError("invalid public interface descriptor")
        return dict(result)

    def entity_identity(self, left: "RemoteJava", right: "RemoteJava", *,
                        request_id: str | None = None, rpc_timeout_s: float | None = None) -> bool:
        """Compare two current opaque handles by Java reference identity only."""
        left = _require_d2_remote(self, left)
        right = _require_d2_remote(self, right)
        generation = self.generation
        if type(generation) is not int or generation < 1 or left._generation != generation or right._generation != generation:
            raise JavaWorkerError("STALE_WORKER_HANDLE")
        from ._domain_outcome import record_engine_method
        record_engine_method("entity_identity", left._handle, right._handle, generation,
                             command="g2_entity_identity", receiver="private-worker")
        reply = self.submit("g2_entity_identity", {"left_handle": left._handle,
                              "right_handle": right._handle, "generation": generation},
                            request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        result = _d2_success_result(reply, "g2_entity_identity")
        if set(result) != {"same_reference", "generation", "identity_scope"}:
            raise JavaWorkerError("D2 identity reply has missing or unknown fields", reply=reply)
        if (type(result["same_reference"]) is not bool or type(result["generation"]) is not int
                or result["generation"] != generation or result["identity_scope"] != "java_reference_identity"):
            raise JavaWorkerError("D2 identity reply has invalid field types or generation", reply=reply)
        return result["same_reference"]

    def remove_if_same_entity(self, collection: "RemoteJava", tag: str,
                              expected: "RemoteJava", *,
                              request_id: str | None = None,
                              rpc_timeout_s: float | None = None) -> dict[str, Any]:
        """Remove one ModelEntityList tag only when it still resolves to this handle."""
        with self._conditional_remove_gate:
            return self._remove_if_same_entity_under_gate(
                collection, tag, expected, request_id=request_id,
                rpc_timeout_s=rpc_timeout_s,
            )

    def _remove_if_same_entity_under_gate(
        self, collection: "RemoteJava", tag: str, expected: "RemoteJava", *,
        request_id: str | None = None, rpc_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self._raise_if_conditional_remove_unknown()
        self._raise_if_operation_unknown()
        collection = _require_d2_remote(self, collection)
        expected = _require_d2_remote(self, expected)
        if type(tag) is not str or not tag:
            raise JavaWorkerError("conditional entity removal requires a nonempty exact string tag")
        generation = self.generation
        if (type(generation) is not int or generation < 1
                or collection._generation != generation or expected._generation != generation):
            raise JavaWorkerError("STALE_WORKER_HANDLE")

        lease_context = tuple(state for state in _HANDLE_LEASE_CONTEXT.get()
                              if state.worker is self)
        lease = _active_handle_lease(self)
        if lease is None and lease_context:
            raise JavaWorkerError("conditional entity removal cannot use an inherited or concurrent handle lease",
                                  reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                         "safe_retry": False, "generation": generation})
        if any(value is not None for value in self.__dict__.get("_unknown_operations", {}).values()):
            _quarantine_handle_lease(self, reason="conditional_remove_unknown_operation")
            raise JavaWorkerError("conditional entity removal is blocked by an unresolved Worker operation",
                                  reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                         "safe_retry": False, "generation": generation})
        if lease is not None:
            ancestors: list[_HandleLeaseState] = []
            current: _HandleLeaseState | None = lease
            while current is not None:
                ancestors.append(current)
                current = current.parent
            if any(_handle_lease_uncertain(state) for state in ancestors):
                _quarantine_handle_lease(self, reason="conditional_remove_uncertain_lease")
                raise JavaWorkerError("conditional entity removal is blocked by uncertain handle lease state",
                                      reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                             "safe_retry": False, "generation": generation})
            with lease.lock:
                invalid_lease = (lease.generation != generation or lease.quarantined or lease.releasing)
            if invalid_lease:
                _quarantine_handle_lease(self, reason="conditional_remove_invalid_lease")
                raise JavaWorkerError("conditional entity removal requires a clean current handle lease",
                                      reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                             "safe_retry": False, "generation": generation})
            with _worker_lock(self):
                expected_owner = getattr(self, "_leased_handle_owners", {}).get(expected._handle)
            if expected_owner is None or not _lease_contains(expected_owner, lease):
                raise JavaWorkerError("expected entity handle is not owned by the active handle lease")

        from ._domain_outcome import record_engine_method
        record_engine_method("remove_if_same_entity", collection._handle, tag,
                             expected._handle, generation,
                             command="g2_remove_if_same_entity", receiver="private-worker")
        try:
            reply = self.submit("g2_remove_if_same_entity", {
                "collection_handle": collection._handle,
                "tag": tag,
                "expected_handle": expected._handle,
                "generation": generation,
            }, request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        except BaseException as exc:
            if (lease is not None
                    and _correlated_pre_dispatch_refusal(
                        exc, worker=self, state=lease)):
                raise
            _quarantine_handle_lease(self, reason="conditional_remove_unknown")
            if (isinstance(exc, (JavaWorkerTimeout, TimeoutError))
                    or (isinstance(exc, JavaWorkerError)
                        and (exc.execution_state_unknown is True
                             or _structured_worker_unknown(exc.reply)))):
                self._latch_conditional_remove_unknown(exc)
            raise

        try:
            result = _d2_success_result(reply, "g2_remove_if_same_entity")
        except JavaWorkerError as exc:
            if (not isinstance(reply, Mapping) or reply.get("status") != "FAILED"
                    or _structured_worker_unknown(reply)):
                unresolved = dict(reply) if isinstance(reply, Mapping) else {}
                unresolved.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
                error = JavaWorkerError("conditional entity removal returned an unresolved result",
                                        reply=unresolved)
                _quarantine_handle_lease(self, reason="conditional_remove_unknown")
                self._latch_conditional_remove_unknown(error)
                self._latch_operation_unknown(error)
                raise error from exc
            if _pre_dispatch_refusal_markers(reply):
                # The Java Worker marks admission refusals only inside the
                # nested failure mapping. Mirror those explicit false markers
                # onto the exception's copied reply so callers classify the
                # refusal as proven pre-dispatch instead of UNKNOWN. The
                # protocol record kept in _known_requests stays verbatim.
                exc.reply["post_dispatch"] = False
                exc.reply["execution_state_unknown"] = False
            raise
        if (set(result) != {"removed", "tag_absent_after_remove", "replaced", "generation",
                            "exclusion_scope", "cross_client_cas"}
                or type(result.get("removed")) is not bool
                or type(result.get("tag_absent_after_remove")) is not bool
                or type(result.get("generation")) is not int or result["generation"] != generation
                or type(result.get("replaced")) is not bool
                or type(result.get("exclusion_scope")) is not str
                or result["exclusion_scope"] != "worker_request_admission_lock"
                or type(result.get("cross_client_cas")) is not bool
                or result["cross_client_cas"] is not False
                or (result["removed"], result["tag_absent_after_remove"], result["replaced"]) not in {
                    (True, True, False), (False, False, False), (False, False, True),
                }):
            unresolved = dict(reply) if isinstance(reply, Mapping) else {}
            unresolved.update(status="UNKNOWN", execution_state_unknown=True, safe_retry=False)
            error = JavaWorkerError("Worker did not confirm exact generation-fenced entity removal",
                                    reply=unresolved)
            _quarantine_handle_lease(self, reason="conditional_remove_malformed_receipt")
            self._latch_conditional_remove_unknown(error)
            self._latch_operation_unknown(error)
            raise error
        return dict(result)

    def read_nodegroup(self, node: "RemoteJava", method: str, *args: Any,
                       request_id: str | None = None, rpc_timeout_s: float | None = None) -> Any:
        """Use only the exact private COMSOL 6.4 NodeGroup evidence table."""
        from ._domain_outcome import record_engine_method
        receiver_handle = getattr(node, "_handle", None)
        record_engine_method(method, *args, command="g2_nodegroup_read", receiver=receiver_handle)
        node = _require_d2_remote(self, node)
        expected_receiver, parameter_types, return_type = _d2_read_signature(method, args)
        descriptor = self.describe_public(node)
        _require_d2_public_signature(descriptor, expected_receiver, method, parameter_types, return_type)
        reply = self.submit("g2_nodegroup_read", {"handle": node._handle, "generation": node._generation,
                              "method": method, "args": list(args)},
                            request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        fresh_response = _consume_fresh_handle_reply(self, reply)
        result = _d2_success_result(reply, "g2_nodegroup_read")
        expected = {"generation", "receiver_interface", "method", "parameters", "return_type", "runtime_version", "value"}
        if set(result) != expected:
            raise JavaWorkerError("D2 read reply has missing or unknown fields", reply=reply)
        if (type(result["generation"]) is not int or result["generation"] != node._generation
                or type(result["receiver_interface"]) is not str or result["receiver_interface"] != expected_receiver
                or type(result["method"]) is not str or result["method"] != method
                or type(result["parameters"]) is not list or result["parameters"] != list(parameter_types)
                or type(result["return_type"]) is not str or result["return_type"] != return_type
                or type(result["runtime_version"]) is not str
                or not _d2_observed_version_matches(result["runtime_version"])):
            raise JavaWorkerError("D2 read reply signature, version, or generation differs from its exact contract", reply=reply)
        value = _decode_d2_typed_value(result["value"], self, node._generation,
                                       fresh_response=fresh_response)
        if method == "tags":
            if type(value) is not list or any(type(item) is not str or not item for item in value):
                raise JavaWorkerError("NodeGroupList.tags returned a malformed String[]", reply=reply)
            if len(set(value)) != len(value):
                raise JavaWorkerError("NodeGroupList.tags returned duplicate tags", reply=reply)
        elif method == "size":
            if type(value) is not int or value < 0:
                raise JavaWorkerError("NodeGroup.size returned a malformed int", reply=reply)
        elif method == "get":
            if not isinstance(value, RemoteJava):
                raise JavaWorkerError("NodeGroup.get returned no typed entity handle", reply=reply)
        elif method == "nodeGroup":
            if not isinstance(value, RemoteJava):
                raise JavaWorkerError("Model.nodeGroup returned no typed receiver handle", reply=reply)
        elif method == "feature":
            if not isinstance(value, RemoteJava):
                raise JavaWorkerError("NodeGroup.feature returned no typed list handle", reply=reply)
        elif method in {"getAfter", "getContainer"}:
            if value is not None and not isinstance(value, RemoteJava):
                raise JavaWorkerError(f"{method} returned neither null nor a typed handle", reply=reply)
        elif method == "resolveModelPath" and value is not None and type(value) is not str:
            raise JavaWorkerError("resolveModelPath returned a non-string value", reply=reply)
        return value

    def ungroup_nodegroup(self, node: "RemoteJava", tag: str, *,
                          request_id: str | None = None, rpc_timeout_s: float | None = None) -> dict[str, Any]:
        from ._domain_outcome import record_engine_method
        handle = getattr(node, "_handle", None)
        record_engine_method("ungroup", tag, command="g2_nodegroup_ungroup", receiver=handle)
        node = _require_d2_remote(self, node)
        if type(tag) is not str or not tag:
            raise JavaWorkerError("ungroup tag must be a nonempty string")
        descriptor = self.describe_public(node)
        _require_d2_public_signature(descriptor, "com.comsol.model.NodeGroupList", "ungroup",
                                     ("java.lang.String",), "void")
        reply = self.submit("g2_nodegroup_ungroup", {"handle": node._handle,
                              "generation": node._generation, "tag": tag},
                            request_id=request_id, rpc_timeout_s=rpc_timeout_s)
        result = _d2_success_result(reply, "g2_nodegroup_ungroup")
        if (set(result) != {"ungroup_dispatched", "generation", "tag", "semantic_operation", "runtime_version"}
                or result.get("ungroup_dispatched") is not True
                or type(result.get("generation")) is not int or result["generation"] != node._generation
                or type(result.get("tag")) is not str or result["tag"] != tag
                or result.get("semantic_operation") != "NodeGroupList.ungroup(String)"
                or not _d2_observed_version_matches(result.get("runtime_version"))):
            raise JavaWorkerError("D2 ungroup reply has invalid type, signature, version, or generation", reply=reply)
        return dict(result)

    def close(self) -> None:
        # Only the child started by this instance is eligible for termination. No COMSOL server is touched.
        with self._lock:
            from ._windows_t037 import _RetainedSuspendedChild, is_native_suspended_child
            recovery = type(self._process) is _RetainedSuspendedChild and is_native_suspended_child(self._process)
            terminal_retirement = False
            if getattr(self, "_startup_unknown", None) is not None and not recovery:
                child = self._process
                origin = getattr(self, "_retirement_unknown", None)
                if (type(origin) is not tuple or len(origin) != 2
                        or origin[0] is not child or origin[1] is not self._startup_unknown
                        or type(child) is not _RetainedSuspendedChild):
                    raise self._startup_unknown
                try:
                    # Only this original successful retirement may reconcile a
                    # later exit. Startup/Resume UNKNOWN has no such binding.
                    if (child is not self._fixed_process or child._owner is not self
                            or not child._returned or not child._creation_confirmed or not child._resume_confirmed
                            or child._closed or child._retirement_error is not None
                            or "process" in child._release_attempts
                            or child._process_entry.state != "ACQUIRED" or child._thread_entry.state != "RELEASED"):
                        raise self._startup_unknown
                    child._require_observable()  # Exact storage/API/registry/closers; no UNKNOWN release retry.
                    if type(child.poll()) is not int:
                        raise self._startup_unknown
                except Exception as exc:
                    if exc is self._startup_unknown:
                        raise
                    raise self._startup_unknown from exc
                terminal_retirement = True
            if type(self._process) is _RetainedSuspendedChild:
                try:
                    if recovery:
                        self._process.cleanup_owned(self, timeout=3)
                    elif terminal_retirement:
                        # Exit is already confirmed: never repeat terminate,
                        # kill or wait after the earlier uncertain retirement.
                        self._process.close_owned(self)
                    else:
                        self._process.retire_owned(self, timeout=3)
                except Exception:
                    if self._startup_unknown is None:
                        self._startup_unknown = JavaWorkerError(
                            "original native Worker retirement is UNKNOWN; owner retained",
                            reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                   "reason": "native_worker_retirement_unverified"})
                        child = self._process
                        if (not recovery and child is self._fixed_process and child._owner is self
                                and child._returned and child._creation_confirmed and child._resume_confirmed
                                and not child._closed and child._retirement_error is None
                                and "process" not in child._release_attempts
                                and child._process_entry.state == "ACQUIRED" and child._thread_entry.state == "RELEASED"):
                            self._retirement_unknown = (child, self._startup_unknown)
                    raise
            elif self._process is not None and self._process.poll() is None:
                self._process.terminate()
                try: self._process.wait(timeout=3)
                except subprocess.TimeoutExpired: self._process.kill(); self._process.wait(timeout=3)
            self._process = None; self._port = None; self._generation = None
            self._classes_dir = None
            self._fixed_process = self._fixed_launch_owner = None
            self._startup_unknown = None
            self._retirement_unknown = None
            if getattr(self, "_pipe_transport", None) is not None:
                # Each admitted instance is released with its own channel; this
                # closes the name and refuses to drop an unconfirmed handle.
                self._pipe_transport.close()
                self._pipe_transport = None
            self._ipc_plan = None
            self._birth_ipc_plan = None
            self._worker_instance_id = None


def _require_d2_remote(worker: PersistentJavaWorker, node: Any) -> "RemoteJava":
    if not isinstance(node, RemoteJava):
        raise JavaWorkerError("D2 private transport requires an actual RemoteJava handle")
    generation = worker.generation
    if (node._worker is not worker or type(generation) is not int or generation < 1
            or type(node._generation) is not int or node._generation != generation
            or type(node._handle) is not str or not node._handle):
        raise JavaWorkerError("STALE_WORKER_HANDLE")
    return node


def _d2_read_signature(method: Any, args: tuple[Any, ...]) -> tuple[str, tuple[str, ...], str]:
    if type(method) is not str or not method:
        raise JavaWorkerError("D2 read method must be a nonempty exact string")
    rows = _D2_READ_RECEIVERS.get(method)
    if rows is None:
        raise JavaWorkerError("method is not in the private D2 read table")
    receiver, overloads = rows
    if method == "nodeGroup":
        if not args:
            parameters = ()
        elif len(args) == 1 and type(args[0]) is str and args[0]:
            parameters = ("java.lang.String",)
        else:
            raise JavaWorkerError("Model.nodeGroup accepts zero arguments or one nonempty string tag")
    elif method == "get":
        if len(args) != 1 or type(args[0]) is not int or args[0] < 0 or args[0] > 2**31 - 1:
            raise JavaWorkerError("NodeGroup.get requires one exact nonnegative Java int")
        parameters = ("int",)
    else:
        if args:
            raise JavaWorkerError(f"{method} accepts no arguments on the D2 route")
        parameters = ()
    return_type = overloads.get(parameters)
    if return_type is None:
        raise JavaWorkerError("D2 read signature is not admitted")
    return receiver, parameters, return_type


def _require_d2_public_signature(descriptor: Mapping[str, Any], interface: str, method: str,
                                 parameters: tuple[str, ...], returns: str) -> None:
    if (not isinstance(descriptor, Mapping) or type(descriptor.get("runtime_version")) is not str
            or not _d2_observed_version_matches(descriptor.get("runtime_version"))):
        raise JavaWorkerError("D2 public receiver has no exact supported COMSOL version")
    interfaces = descriptor.get("interfaces")
    methods = descriptor.get("methods")
    if (type(interfaces) is not list or any(type(item) is not str for item in interfaces)
            or interface not in interfaces or type(methods) is not list):
        raise JavaWorkerError("D2 public receiver lacks its exact interface or method metadata")
    wanted_parameters = list(parameters)
    for row in methods:
        if not isinstance(row, Mapping) or set(row) != {"interface", "method", "parameters", "returns"}:
            continue
        if (row.get("interface") == interface and row.get("method") == method
                and type(row.get("parameters")) is list and row["parameters"] == wanted_parameters
                and type(row.get("returns")) is str and row["returns"] == returns):
            return
    raise JavaWorkerError(f"D2 public receiver lacks exact {interface}.{method}{parameters} -> {returns}")


def _d2_observed_version_matches(raw: Any) -> bool:
    """Compare an observed private D2 version without rewriting its raw value."""
    from ._g2_public_api import normalize_public_runtime_version
    try:
        semantic_version, _declaration_format = normalize_public_runtime_version(raw)
    except ValueError:
        return False
    return semantic_version == _D2_COMSOL_VERSION


def _d2_success_result(reply: Any, command: str) -> dict[str, Any]:
    if not isinstance(reply, Mapping):
        raise JavaWorkerError("D2 Worker reply is not an object")
    if reply.get("ok") is not True:
        raise JavaWorkerError(json.dumps(dict(reply), sort_keys=True), reply=reply)
    if (set(reply) != _D2_SUCCESS_ENVELOPE_FIELDS or type(reply.get("ok")) is not bool
            or type(reply.get("request_id")) is not str or not reply["request_id"]
            or type(reply.get("type")) is not str or reply["type"] != command
            or type(reply.get("status")) is not str or reply["status"] != "SUCCEEDED"
            or any(type(reply.get(name)) is not str or not reply[name]
                   for name in ("queued_at_ms", "started_at_ms", "completed_at_ms"))
            or not isinstance(reply.get("result"), Mapping)):
        raise JavaWorkerError("D2 Worker success envelope is malformed", reply=reply)
    return dict(reply["result"])


def _decode_d2_typed_value(value: Any, worker: PersistentJavaWorker, generation: int, *,
                           fresh_response: bool = False) -> Any:
    if isinstance(value, Mapping) and "$worker_handle" in value:
        if set(value) != {"$worker_handle", "generation", "java_type"}:
            raise JavaWorkerError("D2 typed Java handle has missing or unknown fields")
        handle = value.get("$worker_handle")
        returned_generation = value.get("generation")
        java_type = value.get("java_type")
        if (type(handle) is not str or not handle or type(returned_generation) is not int
                or returned_generation != generation or type(java_type) is not str or not java_type):
            _quarantine_handle_lease(worker)
            raise JavaWorkerError("D2 typed Java handle has malformed fields or stale generation")
        _track_fresh_remote_handle(worker, handle, generation, java_type,
                                   fresh_response=fresh_response)
        return RemoteJava(worker, handle, generation, java_type)
    return value


class RemoteJava:
    """Opaque Java object held only by the worker; stale generations fail locally."""
    def __init__(self, worker: PersistentJavaWorker, handle: str, generation: int, java_type: str = "") -> None:
        self._worker, self._handle, self._generation, self.java_type = worker, handle, generation, java_type

    def _call(self, method: str, *args: Any, request_id: str | None = None,
              queue_timeout_s: float | None = None, rpc_timeout_s: float | None = None) -> Any:
        if self._generation != self._worker.generation:
            _quarantine_handle_lease(self._worker)
            raise JavaWorkerError("STALE_WORKER_HANDLE", reply={
                "status": "FAILED", "code": "STALE_WORKER_HANDLE",
                "failure": {"code": "STALE_WORKER_HANDLE"},
            })
        # C01 dispatch witness: record the method actually dispatched to the
        # worker so the managed backend can prove whether a mutation-class call
        # was issued, instead of trusting an exception class name.  The import is
        # local because ``_domain_outcome`` is a plain-python contract module
        # with no worker dependency.
        from ._domain_outcome import record_engine_method
        record_engine_method(method, *args, command="call", receiver=self._handle)
        reply = self._worker.submit("call", {"handle": self._handle, "generation": self._generation, "method": method, "args": list(args)},
                                    request_id=request_id, queue_timeout_s=queue_timeout_s,
                                    rpc_timeout_s=rpc_timeout_s)
        return _decode_reply(reply, self._worker)

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)
        return lambda *args, **kwargs: self._call(method, *args, **kwargs)


class RemoteModel(RemoteJava):
    @property
    def java(self) -> "RemoteModel": return self

    def name(self) -> str:
        return str(self._call("label"))

    def solve(self, study: str = "", **kwargs: Any) -> Any:
        studies = self._call("study")
        if not study:
            tags = studies._call("tags", **kwargs)
            if len(tags) != 1:
                raise JavaWorkerError("study tag is required when the model has zero or multiple studies")
            return self._call("study", str(tags[0]), **kwargs)._call("run", **kwargs)
        tags = [str(tag) for tag in studies._call("tags", **kwargs)]
        if study in tags:
            return self._call("study", study, **kwargs)._call("run", **kwargs)
        matched = [tag for tag in tags if str(self._call("study", tag, **kwargs)._call("label", **kwargs)) == study]
        if len(matched) != 1:
            raise JavaWorkerError("study label did not resolve to exactly one study tag")
        return self._call("study", matched[0], **kwargs)._call("run", **kwargs)

    def _raw_save(self, path: str, *, save_copy: bool = True, **kwargs: Any) -> Any:
        """Engine save used only by the atomic publisher's temporary callback."""
        if not path:
            raise JavaWorkerError("raw save requires the atomic publisher's temporary path")
        return self._call("save", path, save_copy, **kwargs)

    def save(self, path: str = "", copy: bool | str = True, *, overwrite: bool = True,
             **kwargs: Any) -> Any:
        if not isinstance(overwrite, bool):
            raise JavaWorkerError("overwrite must be boolean")
        if isinstance(copy, str):
            if copy not in {"java", "m"}:
                raise JavaWorkerError("source export type must be 'java' or 'm'")
            if not path:
                raise JavaWorkerError("source export requires an explicit project-relative filename")
            from comsol_mcp._execution_contract import canonical_project_path
            target = canonical_project_path(self._worker.paths.resolved_project_root, path)
            return _atomic_export_file(
                target,
                lambda temporary: self._call("save", str(temporary), copy, **kwargs),
                self._worker.paths.resolved_project_root,
                overwrite=overwrite,
            )
        if not isinstance(copy, bool):
            raise JavaWorkerError("saveCopy must be boolean or an explicit source file type")
        saved_path = str(self._call("getFilePath", **kwargs) or "").strip() if not path else str(path)
        if not saved_path:
            raise JavaWorkerError("model has no file path; an explicit project-relative save path is required")
        # Preserve the existing managed-adapter contract: bool ``copy`` is an
        # accepted MPh compatibility argument, while the managed publisher
        # always uses COMSOL saveCopy=true to keep its temporary file from
        # becoming the model's remembered save location. ``overwrite`` is a
        # separate local publication policy and never enters the Java call.
        target = Path(saved_path)
        from comsol_mcp._atomic_save import atomic_save
        return atomic_save(target, lambda temporary: self._raw_save(str(temporary), save_copy=True, **kwargs),
                           project_root=self._worker.paths.resolved_project_root,
                           overwrite=overwrite)


class RemoteClient:
    """MPh-shaped compatibility facade; all engine work remains in Java."""
    def __init__(self, worker: PersistentJavaWorker) -> None: self._worker = worker
    @property
    def java(self) -> "RemoteClient": return self
    def connect(self, port: int, host: str = "localhost", **kwargs: Any) -> Any:
        """Match MPh's connect(port, host) argument order for legacy wrappers."""
        return _decode_reply(self._worker.connect(host, int(port), **kwargs), self._worker)
    def disconnect(self, **kwargs: Any) -> Any: return _decode_reply(self._worker.submit("disconnect", {}, **kwargs), self._worker)
    def model(self, tag: str, **kwargs: Any) -> RemoteModel:
        return _as_model(_decode_reply(self._worker.submit("model", {"tag": tag}, **kwargs), self._worker))
    def models(self, **kwargs: Any) -> list[RemoteModel]:
        tags = _decode_reply(self._worker.submit("modelutil", {"method": "tags", "args": []}, **kwargs), self._worker)
        return [self.model(str(tag), **kwargs) for tag in tags]
    def tags(self, **kwargs: Any) -> Any:
        return _decode_reply(self._worker.submit("modelutil", {"method": "tags", "args": []}, **kwargs), self._worker)
    def uniquetag(self, prefix: str, **kwargs: Any) -> Any:
        return _decode_reply(self._worker.submit("modelutil", {"method": "uniquetag", "args": [prefix]}, **kwargs), self._worker)
    def getComsolVersion(self, **kwargs: Any) -> Any:
        return _decode_reply(self._worker.submit("modelutil", {"method": "getComsolVersion", "args": []}, **kwargs), self._worker)
    def modelsUsedByOtherClients(self, **kwargs: Any) -> Any:
        """Return tags COMSOL reports as currently used by other clients."""
        return _decode_reply(self._worker.submit("modelutil", {"method": "modelsUsedByOtherClients", "args": []}, **kwargs), self._worker)
    def set_progress_log(self, path: str | None, **kwargs: Any) -> dict[str, Any]:
        """Set or disable the private Worker client's ModelUtil progress sink."""
        from ._domain_outcome import record_engine_method
        record_engine_method("showProgress", path, command="progress_log", receiver="modelutil")
        result = _decode_reply(self._worker.submit("progress_log", {"path": path}, **kwargs), self._worker)
        if not isinstance(result, dict):
            raise JavaWorkerError("Worker returned an invalid progress-log receipt")
        return result
    def create(self, name: str, **kwargs: Any) -> RemoteModel:
        """Create with a generated tag; the caller's value is a display label."""
        from ._domain_outcome import record_engine_method
        tag = str(self.uniquetag("mcp", **kwargs))
        record_engine_method("create", tag, command="modelutil", receiver="modelutil")
        model = _as_model(_decode_reply(self._worker.submit("modelutil", {"method": "create", "args": [tag]}, **kwargs), self._worker))
        model.label(name, **kwargs)
        return model
    def load(self, path: str, tag: str | None = None, **kwargs: Any) -> RemoteModel:
        from ._domain_outcome import record_engine_method
        tag = tag or f"mcp_{uuid.uuid4().hex[:12]}"
        record_engine_method("load", tag, str(path), command="modelutil", receiver="modelutil")
        return _as_model(_decode_reply(self._worker.submit("modelutil", {"method": "load", "args": [tag, str(path)]}, **kwargs), self._worker))
    def remove(self, tag: str | RemoteJava, **kwargs: Any) -> Any:
        from ._domain_outcome import record_engine_method
        if isinstance(tag, RemoteJava):
            tag = str(tag.tag(**kwargs))
        record_engine_method("remove", str(tag), command="modelutil", receiver="modelutil")
        return _decode_reply(self._worker.submit("modelutil", {"method": "remove", "args": [tag]}, **kwargs), self._worker)


def _release_handles_for_lease(worker: PersistentJavaWorker, generation: int,
                               handles: Sequence[str]) -> dict[str, Any]:
    """Release only IDs currently owned by this clean lease and generation.

    The Java receipt is exactly ``{generation, released_count}``. A fresh
    lease expects every requested handle to be present, so a short count or
    any refusal or ambiguous receipt quarantines the lease. Each request
    carries at most 512 IDs. This helper never retries a release request.
    """
    if type(worker) is not PersistentJavaWorker:
        raise TypeError("release_handles requires a PersistentJavaWorker")
    state = _active_handle_lease(worker)
    if state is None:
        raise JavaWorkerError("release_handles requires the active handle lease")
    with state.lock:
        state.release_attempted = True
    if type(generation) is not int or generation < 1:
        _quarantine_handle_lease(worker)
        raise JavaWorkerError("handle release generation must be a positive exact integer")
    if worker.generation != generation:
        _quarantine_handle_lease(worker)
        raise JavaWorkerError("handle release generation is stale", reply={
            "status": "FAILED", "code": "STALE_WORKER_HANDLE",
            "generation": generation, "safe_retry": False,
        })
    if not isinstance(handles, Sequence) or isinstance(handles, (str, bytes, bytearray)):
        _quarantine_handle_lease(worker)
        raise JavaWorkerError("handle release IDs must be a sequence")
    values = list(handles)
    if (any(type(handle) is not str or not _WORKER_HANDLE_ID_RE.fullmatch(handle)
            for handle in values)
            or len(set(values)) != len(values)):
        _quarantine_handle_lease(worker)
        raise JavaWorkerError("handle release IDs must be unique canonical Worker UUID handles")

    with state.lock:
        if (state.generation != generation or state.quarantined or not state.releasing
                or not set(values).issubset(state.handles)):
            state.quarantined = True
            state.quarantine_reasons.add("release_rejected")
            raise JavaWorkerError("handle release IDs are not wholly owned by this clean lease")
    released_count = 0
    gate = worker._handle_submission_gate
    with worker._handle_release_serial:
        release_token = object()
        owner_thread = threading.get_ident()
        with gate:
            if (worker._handle_release_owner_thread is not None
                    or worker._active_handle_submitters):
                _quarantine_handle_lease(worker)
                raise JavaWorkerError("Cannot release handles while another Worker request is submitting",
                                      reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                             "safe_retry": False})
            worker._handle_release_owner_thread = owner_thread
            worker._handle_release_token = release_token
        try:
            if worker.generation != generation or _handle_lease_uncertain(state):
                _quarantine_handle_lease(worker)
                raise JavaWorkerError("Worker generation or request state changed before handle release",
                                      reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                             "safe_retry": False, "generation": generation,
                                             "released_count": released_count})
            for offset in range(0, len(values), _MAX_RELEASE_HANDLES):
                chunk = values[offset:offset + _MAX_RELEASE_HANDLES]
                if (worker.generation != generation or _handle_lease_uncertain(state)):
                    _quarantine_handle_lease(worker)
                    raise JavaWorkerError("Worker generation or request state changed before handle release",
                                          reply={"status": "UNKNOWN", "execution_state_unknown": True,
                                                 "safe_retry": False, "generation": generation,
                                                 "released_count": released_count})
                try:
                    reply = worker.submit("g2_release_handles", {
                        "generation": generation, "handles": chunk,
                    }, rpc_timeout_s=_HANDLE_RELEASE_RPC_TIMEOUT_S,
                       _handle_release_token=release_token)
                except JavaWorkerTimeout as exc:
                    # A finite wait does not cancel the Worker command. Preserve
                    # UNKNOWN and the confirmed count, quarantine, and never retry.
                    _quarantine_handle_lease(worker)
                    exc.reply.update(
                        status="UNKNOWN", execution_state_unknown=True,
                        safe_retry=False, generation=generation,
                        released_count=released_count,
                        release_count_unknown=True,
                    )
                    exc.execution_state_unknown = True
                    raise
                except BaseException:
                    _quarantine_handle_lease(worker)
                    raise
                result = reply.get("result") if isinstance(reply, Mapping) else None
                if (not isinstance(reply, Mapping) or reply.get("ok") is not True
                        or reply.get("status") != "SUCCEEDED"
                        or reply.get("type") != "g2_release_handles"
                        or not isinstance(result, Mapping)
                        or set(result) != {"generation", "released_count"}
                        or type(result.get("generation")) is not int
                        or result.get("generation") != generation
                        or type(result.get("released_count")) is not int
                        or result["released_count"] != len(chunk)):
                    _quarantine_handle_lease(worker)
                    failure = dict(reply) if isinstance(reply, Mapping) else {
                        "status": "UNKNOWN", "execution_state_unknown": True,
                    }
                    failure.update(safe_retry=False)
                    raise JavaWorkerError("Worker did not confirm the exact generation-fenced handle release",
                                          reply=failure)
                released_count += result["released_count"]
                with _worker_lock(worker):
                    with state.lock:
                        state.handles.difference_update(chunk)
                    for handle in chunk:
                        if worker._leased_handle_owners.get(handle) is state:
                            worker._leased_handle_owners.pop(handle, None)
            return {"generation": generation, "released_count": released_count}
        finally:
            with gate:
                if (worker._handle_release_owner_thread == owner_thread
                        and worker._handle_release_token is release_token):
                    worker._handle_release_owner_thread = None
                    worker._handle_release_token = None
                    gate.notify_all()


#: Worker refusal codes the Java dispatcher raises from its own pre-invocation
#: allow-list / receiver / arity gates, before any reflective lookup reaches
#: ``Method.invoke(...)`` and before any typed COMSOL engine call.
_PRE_INVOCATION_ALLOWLIST_CODES = frozenset({"METHOD_REJECTED", "MODEL_UTIL_METHOD_REJECTED"})


def _pre_invocation_allowlist_refusal(reply: Any) -> bool:
    """Exact proof that a FAILED reply was refused by a pre-invocation gate.

    R44-1: a Worker gate refusal dispatched nothing, so the engine execution
    state is observed and unchanged and the caller may keep using this Worker.
    The Java Worker publishes ``execution_state_unknown=false``,
    ``post_dispatch=false``, ``allowlist_rejected=true`` and
    ``pre_invocation_refusal=true`` inside the nested failure mapping.

    Every marker present at either level must be exactly ``False``
    (identity-checked, so ``None``, ``0`` or any other value fails closed),
    both markers must be asserted at least once, both positive pre-invocation
    markers must be exactly ``True``, and any contradictory or structured
    UNKNOWN signal fails closed.  R47-1: the positive markers may be nested
    only, but an outer echo that is anything other than exactly ``True``
    contradicts the nested proof, so it fails closed as well.  A plain
    post-invocation ``SecurityException`` - even one whose message reads
    ``METHOD_REJECTED`` - carries ``execution_state_unknown=true`` and is never
    classified here.
    """
    if (not isinstance(reply, Mapping) or reply.get("ok") is not False
            or reply.get("status") != "FAILED"):
        return False
    failure = reply.get("failure")
    if not isinstance(failure, Mapping):
        return False
    code = failure.get("code")
    if type(code) is not str or code not in _PRE_INVOCATION_ALLOWLIST_CODES:
        return False
    if reply.get("code") is not None and reply.get("code") != code:
        return False
    if _worker_unknown_outcome_code(code):
        return False
    for key in ("post_dispatch", "execution_state_unknown"):
        if key in reply and reply[key] is not False:
            return False
        if key in failure and failure[key] is not False:
            return False
        if reply.get(key) is not False and failure.get(key) is not False:
            return False
    for key in ("allowlist_rejected", "pre_invocation_refusal"):
        if (key in reply and reply[key] is not True) or failure.get(key) is not True:
            return False
    return not _structured_worker_unknown(reply)


def _incomplete_allowlist_refusal(reply: Any) -> bool:
    """True when a reply claims a pre-invocation allow-list gate without proof.

    R46-1: a refusal that names an allow-list code, or that asserts a
    pre-invocation marker, is only determinate when
    ``_pre_invocation_allowlist_refusal`` accepts the whole envelope.  A reply
    that claims such a refusal but omits ``post_dispatch``, omits or fails to
    assert ``allowlist_rejected``/``pre_invocation_refusal``, or carries a
    ``post_dispatch`` contradicting the refusal, never proves that nothing was
    dispatched, so it must be published as unresolved instead of being accepted
    as a determinate FAILED reply.  A reply that claims nothing is untouched.
    """
    if not isinstance(reply, Mapping) or reply.get("status") == "SUCCEEDED":
        return False
    failure = reply.get("failure")
    failure = failure if isinstance(failure, Mapping) else {}
    claimed = False
    for observed in (reply.get("code"), failure.get("code")):
        if type(observed) is str and observed in _PRE_INVOCATION_ALLOWLIST_CODES:
            claimed = True
    for key in ("allowlist_rejected", "pre_invocation_refusal"):
        if reply.get(key) is True or failure.get(key) is True:
            claimed = True
    if not claimed:
        return False
    return not _pre_invocation_allowlist_refusal(reply)


def _decode_reply(reply: Mapping[str, Any], worker: PersistentJavaWorker) -> Any:
    if (reply.get("execution_state_unknown") is True
            or (reply.get("status") == "SUCCEEDED" and "result" not in reply)
            or _incomplete_allowlist_refusal(reply)):
        worker._raise_if_operation_unknown()
        unresolved = dict(reply)
        unresolved.update(execution_state_unknown=True, safe_retry=False)
        error = JavaWorkerError("Worker request returned an unresolved reply", reply=unresolved)
        worker._latch_operation_unknown(error)
        raise error
    if reply.get("status") in {"QUEUED", "RUNNING"}:
        return dict(reply)
    if not reply.get("ok", False):
        # Preserve the structured failure for the execution-state guard.  The
        # serialized message is intentionally unchanged for callers that only
        # consume ``str(exc)``.
        failure = reply.get("failure")
        if _pre_invocation_allowlist_refusal(reply):
            # R44-1: nothing was dispatched, so neither the handle lease nor
            # the operation state is uncertain.  Quarantining here would block
            # every later Worker call for a determinate "this build has no such
            # allow-list entry" answer; the refusal is raised as data instead.
            refusal = JavaWorkerError(json.dumps(dict(reply), sort_keys=True), reply=reply)
            refusal.code = str(failure.get("code"))
            raise refusal
        # R47-2: a raw failure reply can reach the decoder without ever having
        # been correlated by submit()/status(), so the nested unknown signals
        # submit would have latched must latch here too.  Otherwise a later
        # request in the same operation reaches transport while the earlier
        # outcome is still unobserved.
        unresolved_failure = (
            _incomplete_allowlist_refusal(reply)
            or _structured_worker_unknown(reply)
            or _protocol_worker_unknown(reply)
            or (reply.get("status") == "FAILED" and (
                reply.get("ok") is not False
                or not isinstance(failure, Mapping)
                or not isinstance(failure.get("code"), str)
                or not failure.get("code")
                or (reply.get("execution_state_unknown") is not False
                    and failure.get("execution_state_unknown") is not False))))
        if unresolved_failure:
            worker._raise_if_operation_unknown()
            unresolved = dict(reply)
            unresolved.update(execution_state_unknown=True, safe_retry=False)
            error = JavaWorkerError("Worker request returned an unresolved reply",
                                    reply=unresolved)
            worker._latch_operation_unknown(error)
            raise error
        correlated_terminal_failure = (
            reply.get("ok") is False and reply.get("status") == "FAILED"
            and type(reply.get("request_id")) is str and bool(reply.get("request_id"))
            and type(reply.get("type")) is str and bool(reply.get("type"))
            and isinstance(failure, Mapping) and type(failure.get("code")) is str
            and bool(failure.get("code"))
            and not _task_reply_unresolved(reply, reply["request_id"], reply["type"])
        )
        _quarantine_handle_lease(
            worker,
            reason="terminal_worker_failure" if correlated_terminal_failure else "unexpected_worker_failure",
        )
        raise JavaWorkerError(json.dumps(dict(reply), sort_keys=True), reply=reply)
    result = reply.get("result")
    if isinstance(result, Mapping) and "$worker_handle" in result:
        fresh_response = _consume_fresh_handle_reply(worker, reply)
        handle = result["$worker_handle"]
        generation = result["generation"]
        java_type = result.get("java_type", "")
        _track_fresh_remote_handle(worker, handle, generation, java_type,
                                   fresh_response=fresh_response)
        try:
            return RemoteJava(worker, str(handle), int(generation), str(java_type))
        except (TypeError, ValueError):
            _quarantine_handle_lease(worker)
            raise
    return result


def _as_model(value: Any) -> RemoteModel:
    if not isinstance(value, RemoteJava):
        _quarantine_handle_lease(getattr(value, "_worker", None))
        raise JavaWorkerError("worker did not return a model handle")
    _promote_remote_root(value)
    return RemoteModel(value._worker, value._handle, value._generation, value.java_type)


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        sensitive = {"token", "password", "secret", "authorization", "source_snapshot_b64",
                     "source_bytes", "source_bytes_b64", "source_text", "source_contents"}
        result = {str(key): "<redacted>" if str(key).lower() in sensitive else _redact(item)
                  for key, item in value.items()}
        if value.get("type") == "progress_log" and "path" in result:
            result["path"] = "<private-progress-file>"
        return result
    if isinstance(value, list): return [_redact(item) for item in value]
    return value


def _request_hash(payload: Mapping[str, Any]) -> str:
    """Hash semantic worker content without persisting sensitive values."""
    semantic = {str(key): value for key, value in payload.items() if key not in {"request_id", "queue_timeout_ms"}}
    return hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
