#!/usr/bin/env python3
"""Pure model operation helpers: parameters, expressions, metrics, tree, geometry."""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import json
import math
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping, Sequence


# ---------------------------------------------------------------------------
# Parameter helpers
# ---------------------------------------------------------------------------
def _parameter_rows(model: Any) -> list[dict[str, str]]:
    names = list(model.java.param().varnames())
    rows = []
    for name in names:
        key = str(name)
        rows.append(
            {
                "name": key,
                "expression": str(model.java.param().get(key)),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Expression evaluation helpers
# ---------------------------------------------------------------------------
def _coerce_eval_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _coerce_eval_value(item) for key, item in value.items()}
    if hasattr(value, "tolist"):
        try:
            return value.tolist()
        except BaseException as exc:
            _preserve_worker_unknown(exc, "numeric array conversion")
            if not isinstance(exc, Exception):
                raise
            pass
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_coerce_eval_value(item) for item in value]
    # JPype Java arrays are iterable but are neither Python lists nor tuples.
    # Keep strings/scalars above so an arbitrary Java object is not mistaken
    # for a collection merely because it has an iterator.
    try:
        return [_coerce_eval_value(item) for item in value]
    except BaseException as exc:
        _preserve_worker_unknown(exc, "numeric array iteration")
        if not isinstance(exc, (TypeError, AttributeError)):
            raise
        pass
    return str(value)


def _last_scalar(value: Any) -> Any:
    current = value
    while isinstance(current, list) and current:
        current = current[-1]
    return current


class NumericalCleanupError(RuntimeError):
    """Evaluation must stop when its temporary result state is unresolved."""


class EvaluationStateUnknownError(NumericalCleanupError):
    """A Worker failure leaves the engine state unresolved; retries are unsafe."""

    code = "EXECUTION_STATE_UNKNOWN"
    execution_state_unknown = True
    safe_retry = False


class EvaluationBindingError(RuntimeError):
    """The selected result source cannot be proven to match the numeric read."""


class EvaluationFeatureIdentityError(EvaluationBindingError):
    """A temporary numerical feature no longer resolves to its original entity."""

    code = "TEMPORARY_FEATURE_IDENTITY_DRIFT"


class EvaluationSourceDriftError(EvaluationBindingError):
    """A result batch changed its retained dataset or solution entity."""

    code = "NATIVE_RESULT_BINDING_DRIFT"


class EvaluationResultError(RuntimeError):
    """The numerical payload is malformed or cannot be published faithfully."""


def _worker_failure_is_unknown(exc: BaseException) -> bool:
    """Use the shared Worker classification; never infer UNKNOWN from message text."""
    if isinstance(exc, EvaluationStateUnknownError):
        return True
    try:
        from ._g2_engine import _worker_failure_unknown

        if _worker_failure_unknown(exc):
            return True
    except Exception:
        # The structural signals below are a local fallback if the G2 helper is
        # unavailable during import or an isolated unit fixture.
        pass
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (getattr(current, "code", None) == "EXECUTION_STATE_UNKNOWN"
                or getattr(current, "execution_state_unknown", None) is True
                or getattr(current, "engine_state_unknown", None) is True
                or (getattr(current, "code", None) == "ENGINE_UNRESPONSIVE"
                    and getattr(current, "safe_retry", None) is False)):
            return True
        for field in ("failure", "reply", "details"):
            payload = getattr(current, field, None)
            if isinstance(payload, Mapping) and (
                    payload.get("code") == "EXECUTION_STATE_UNKNOWN"
                    or payload.get("execution_state_unknown") is True
                    or payload.get("engine_state_unknown") is True
                    or (payload.get("code") == "ENGINE_UNRESPONSIVE"
                        and payload.get("safe_retry") is False)):
                return True
        current = current.__cause__
    return False


def _preserve_worker_unknown(exc: BaseException, operation: str) -> None:
    """Raise the existing non-retryable UNKNOWN path for a structured Worker failure."""
    if isinstance(exc, EvaluationStateUnknownError):
        raise exc
    if not _worker_failure_is_unknown(exc):
        return
    error = EvaluationStateUnknownError(
        f"COMSOL {operation} ended in an unknown Worker state; evaluation stopped"
    )
    error.details = {
        "execution_state_unknown": True,
        "safe_retry": False,
        "operation": operation,
        "cause_type": type(exc).__name__,
        "cause_message": str(exc)[:400],
    }
    raise error from exc


def _engine_call(node: Any, method: str, *args: Any) -> Any:
    """Call one allowlisted engine method while preserving a Worker UNKNOWN."""
    try:
        getter = getattr(node, method)
        return getter(*args)
    except BaseException as exc:
        _preserve_worker_unknown(exc, method)
        if not isinstance(exc, Exception):
            raise
        raise


#: Per-request inventory of the temporary nodes this layer owned.  A contextvar
#: (not a module global) keeps concurrent requests from mixing their records.
_TEMPORARY_NODES: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "comsol_mcp_temporary_nodes", default=None
)
_TEMPORARY_OWNER: contextvars.ContextVar[Mapping[str, Any] | None] = contextvars.ContextVar(
    "comsol_mcp_temporary_node_owner", default=None
)
_AGGREGATE_BINDING_RECEIPTS: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "comsol_mcp_aggregate_binding_receipts", default=None
)
_EVALUATION_SOURCE_ANCHOR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "comsol_mcp_evaluation_source_anchor", default=None
)
_EVALUATION_VALUE_SOURCE_ANCHOR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "comsol_mcp_evaluation_value_source_anchor", default=None
)
_OPAQUE_EVALUATION_SOURCE_IDENTITY = ("opaque",)


@contextlib.contextmanager
def temporary_node_inventory(*, owner: Mapping[str, Any] | None = None) -> Iterator[list[dict[str, Any]]]:
    """Collect the ownership/cleanup inventory of this request's temporary nodes.

    Nothing here is a second evaluation path: the records are written by the one
    owned-node context manager (:func:`_temporary_numerical_feature`) that every
    evaluation already goes through, and the caller only publishes them.
    """
    records: list[dict[str, Any]] = []
    node_token = _TEMPORARY_NODES.set(records)
    owner_token = _TEMPORARY_OWNER.set(owner)
    receipt_token = _AGGREGATE_BINDING_RECEIPTS.set([])
    source_token = _EVALUATION_SOURCE_ANCHOR.set({"identity": None, "entity_refs": None})
    value_source_token = _EVALUATION_VALUE_SOURCE_ANCHOR.set(
        {"identity": None, "route": None, "conflict": False}
    )
    try:
        yield records
    finally:
        _EVALUATION_VALUE_SOURCE_ANCHOR.reset(value_source_token)
        _EVALUATION_SOURCE_ANCHOR.reset(source_token)
        _AGGREGATE_BINDING_RECEIPTS.reset(receipt_token)
        _TEMPORARY_NODES.reset(node_token)
        _TEMPORARY_OWNER.reset(owner_token)


def _record_temporary_node(record: dict[str, Any]) -> None:
    records = _TEMPORARY_NODES.get()
    if records is not None:
        records.append(record)


def _temporary_owner_descriptor(owner: Mapping[str, Any] | None) -> dict[str, Any]:
    """Owner of a temporary node: explicit caller, else the request context."""
    source = owner if owner is not None else _TEMPORARY_OWNER.get()
    source = source or {}
    descriptor = {
        "operation": str(source.get("operation") or "evaluation"),
        "policy": str(source.get("policy") or "ephemeral_mutation"),
        "scope": "mcp_owned_result_numerical_node",
        "tag_allocated_from": "random uuid4 hex, never reused from the model",
    }
    for key in ("request", "request_id", "tool", "context"):
        if source.get(key) is not None:
            descriptor[key] = source[key]
    return descriptor


def _same_engine_entity(original: Any, current: Any, label: str, stage: str) -> bool:
    """Compare resolved engine entities without dispatching an unlisted Java method."""
    if current is None:
        raise EvaluationBindingError(f"{label} could not be re-resolved at {stage}")
    missing = object()
    try:
        worker = getattr(original, "_worker", missing)
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"{label} identity")
        if not isinstance(exc, Exception):
            raise
        raise EvaluationBindingError(f"{label} identity could not be established at {stage}") from exc
    if worker is missing:
        return original is current
    try:
        compare = getattr(worker, "entity_identity", None)
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"{label} identity")
        if not isinstance(exc, Exception):
            raise
        raise EvaluationBindingError(f"{label} identity could not be established at {stage}") from exc
    if not callable(compare):
        raise EvaluationBindingError(f"{label} identity helper is unavailable at {stage}")
    try:
        same = compare(original, current)
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"{label} identity")
        if not isinstance(exc, Exception):
            raise
        raise EvaluationBindingError(f"{label} identity could not be established at {stage}") from exc
    if type(same) is not bool:
        raise EvaluationBindingError(f"{label} identity is unresolved at {stage}")
    return same


def _resolve_model_result_entity(model: Any, kind: str, tag: str) -> Any:
    """Resolve a dataset, solution, or numerical feature by its public collection tag."""
    java = getattr(model, "java", None)
    if java is None:
        raise EvaluationBindingError(f"the model exposes no Java handle for {kind} identity")
    try:
        if kind == "solution":
            entity = _engine_call(java, "sol", tag)
        else:
            results = _engine_call(java, "result")
            collection = {"dataset": "dataset", "feature": "numerical"}.get(kind)
            if collection is None:
                raise ValueError(f"unsupported result entity kind {kind!r}")
            entity = _engine_call(results, collection, tag)
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"{kind} identity resolution")
        if not isinstance(exc, Exception):
            raise
        raise EvaluationBindingError(f"{kind} {tag!r} could not be re-resolved") from exc
    if entity is None:
        raise EvaluationBindingError(f"{kind} {tag!r} could not be re-resolved")
    return entity


def _resolve_temporary_numerical_feature(model: Any, tag: str) -> tuple[Any, Any]:
    """Resolve the current numerical collection and its tag before owned-node cleanup."""
    java = getattr(model, "java", None)
    if java is None:
        raise EvaluationBindingError("the model exposes no Java handle for temporary feature cleanup")
    try:
        results = _engine_call(java, "result")
        numerical = _engine_call(results, "numerical")
        feature = _engine_call(results, "numerical", tag)
    except BaseException as exc:
        _preserve_worker_unknown(exc, "temporary numerical feature identity resolution")
        if not isinstance(exc, Exception):
            raise
        raise EvaluationBindingError(
            f"temporary numerical feature {tag!r} could not be re-resolved before cleanup"
        ) from exc
    if numerical is None or feature is None:
        raise EvaluationBindingError(
            f"temporary numerical feature {tag!r} could not be re-resolved before cleanup"
        )
    return numerical, feature


_MISSING_HELPER = object()


def _declared_python_helper(target: Any, name: str) -> Callable[..., Any] | None:
    """Return a statically present Python helper without triggering __getattr__."""
    try:
        member = inspect.getattr_static(target, name, _MISSING_HELPER)
        class_member = inspect.getattr_static(type(target), name, _MISSING_HELPER)
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"{name} helper discovery")
        if not isinstance(exc, Exception):
            raise
        return None
    if member is _MISSING_HELPER:
        return None
    if member is class_member and isinstance(member, (staticmethod, classmethod)):
        method = member.__get__(target, type(target))
    elif member is class_member and inspect.isfunction(member):
        method = member.__get__(target, type(target))
    elif inspect.ismethod(member) and member.__self__ is target:
        method = member
    elif inspect.isfunction(member) or callable(member):
        # An explicitly installed instance function/callable is allowed; its
        # presence was established statically, with no dynamic attribute read.
        method = member
    else:
        return None
    return method if callable(method) else None


def _is_remote_java_proxy(target: Any) -> bool:
    """Identify the dynamic Java proxy without probing any Java method name."""
    try:
        from ._java_worker import RemoteJava
    except Exception:
        return False
    return isinstance(target, RemoteJava)


def _conditional_remove_unknown_error(
    tag: str,
    outcome: str,
    *,
    cause: BaseException | None = None,
) -> EvaluationStateUnknownError:
    """Build a non-retryable error for a conditional remove with no reliable outcome."""
    if cause is None:
        cause = RuntimeError("conditional-removal outcome was not authoritatively reported")
    error = EvaluationStateUnknownError(
        f"temporary numerical feature {tag!r} conditional removal ended in an unknown state"
    )
    error.details = {
        "execution_state_unknown": True,
        "safe_retry": False,
        "operation": "conditional_remove_if_same_entity",
        "outcome": outcome,
        "cause_type": type(cause).__name__,
        "cause_message": str(cause)[:400],
    }
    error.__cause__ = cause
    error.__suppress_context__ = True
    return error


def _raise_conditional_remove_unknown(
    tag: str,
    outcome: str,
    *,
    cause: BaseException | None = None,
) -> None:
    error = _conditional_remove_unknown_error(tag, outcome, cause=cause)
    if cause is not None:
        raise error from cause
    raise error


def _collection_conditional_remove_outcome(receipt: Any, tag: str) -> str | None:
    """Validate a local helper receipt without claiming authority over other actors."""
    try:
        if not isinstance(receipt, Mapping):
            return None
        if (receipt.get("authoritative") is not True
                or receipt.get("atomic") is not True
                or receipt.get("actor_scope") != "all_competing_server_actors"):
            return None
        if receipt.get("tag") != tag:
            return None
        status = receipt.get("status")
        matched_expected = receipt.get("matched_expected")
        verified_removed = receipt.get("verified_removed")
        if (status == "removed" and matched_expected is True
                and verified_removed is True):
            return "removed"
        if (status == "identity_mismatch" and matched_expected is False
                and verified_removed is False):
            return "replacement"
        if (status == "missing" and matched_expected is False
                and verified_removed is False):
            return "missing"
        if (status == "unknown"
                and (matched_expected is False or matched_expected is None)
                and (verified_removed is False or verified_removed is None)):
            return "unknown"
        # Contradictory combinations, including removed without verification, remain malformed.
    except BaseException:
        return None
    return None


def _worker_conditional_remove_outcome(receipt: Any, generation: int) -> str | None:
    """Validate the Worker-local conditional-remove receipt and return its bounded outcome."""
    expected_fields = {
        "removed", "tag_absent_after_remove", "replaced", "generation",
        "exclusion_scope", "cross_client_cas",
    }
    try:
        if not isinstance(receipt, Mapping):
            return None
        if set(receipt) != expected_fields:
            return None
        if (type(receipt["generation"]) is not int
                or receipt["generation"] < 1
                or receipt["generation"] != generation):
            return None
        removed = receipt["removed"]
        tag_absent = receipt["tag_absent_after_remove"]
        replaced = receipt["replaced"]
        if any(type(value) is not bool for value in (removed, tag_absent, replaced)):
            return None
        if (receipt["exclusion_scope"] != "worker_request_admission_lock"
                or receipt["cross_client_cas"] is not False):
            return None
    except BaseException:
        return None
    triple = (removed, tag_absent, replaced)
    return {
        (True, True, False): "removed",
        (False, False, False): "missing",
        (False, False, True): "replacement",
    }.get(triple)


def _explicit_worker_unknown(exc: BaseException | None) -> bool:
    """Recognize positive UNKNOWN evidence separately from conservative fallbacks."""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (getattr(current, "execution_state_unknown", None) is True
                or getattr(current, "engine_state_unknown", None) is True
                or getattr(current, "code", None) == "EXECUTION_STATE_UNKNOWN"
                or (getattr(current, "code", None) == "ENGINE_UNRESPONSIVE"
                    and getattr(current, "safe_retry", None) is False)):
            return True
        reply = getattr(current, "reply", None)
        if isinstance(reply, Mapping):
            failure = reply.get("failure")
            if (reply.get("status") == "UNKNOWN"
                    or reply.get("execution_state_unknown") is True
                    or reply.get("code") == "EXECUTION_STATE_UNKNOWN"
                    or (isinstance(failure, Mapping)
                        and (failure.get("execution_state_unknown") is True
                             or failure.get("code") == "EXECUTION_STATE_UNKNOWN"))):
                return True
        current = current.__cause__ or current.__context__
    return False


def _unknown_worker_code(code: Any) -> bool:
    """True for Worker codes that denote an unknown or unobserved outcome.

    Such codes are never a known pre-dispatch refusal, even when accompanied
    by false post_dispatch/execution_state_unknown markers.
    """
    return (isinstance(code, str)
            and ("UNKNOWN" in code
                 or code in ("WORKER_UNRESPONSIVE", "ENGINE_UNRESPONSIVE",
                             "RPC_TIMEOUT", "SERIALIZATION_FAILED")))


def _pre_dispatch_worker_error(
    exc: BaseException, *, direct_only: bool = False,
) -> tuple[BaseException, str] | None:
    """Return an explicitly refused Worker call, never inferring from prose.

    The Worker publishes the post_dispatch and execution_state_unknown markers
    either on the top level of a reply or inside its nested failure mapping.
    Both markers are required, and every present value must be exactly False.
    A True or non-boolean marker at either level contradicts the other level,
    so the whole chain stays UNKNOWN and the caller fails closed.
    The refusal code must be a non-empty, non-unknown outcome code; a reply
    without an explicit known code is never treated as a known refusal.
    """
    if _explicit_worker_unknown(exc):
        return None
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        reply = getattr(current, "reply", None)
        if isinstance(reply, Mapping):
            if reply.get("status") == "UNKNOWN":
                return None
            failure = reply.get("failure")
            if failure is not None and not isinstance(failure, Mapping):
                return None
            levels = [reply] if failure is None else [reply, failure]
            markers_complete = True
            for key in ("post_dispatch", "execution_state_unknown"):
                present = [level[key] for level in levels if key in level]
                if any(value is not False for value in present):
                    # An explicit True, None, or non-boolean marker at either
                    # level contradicts the other level: fail closed.
                    return None
                if not present:
                    markers_complete = False
            if markers_complete:
                nested_code = (failure.get("code")
                               if isinstance(failure, Mapping) else None)
                top_code = reply.get("code")
                codes = [code for code in (nested_code, top_code)
                         if isinstance(code, str) and code]
                if not codes or any(_unknown_worker_code(c) for c in codes):
                    return None
                code = (nested_code
                        if isinstance(nested_code, str) and nested_code
                        else top_code)
                return current, code
        current = None if direct_only else current.__cause__ or current.__context__
    return None


def _pre_dispatch_cleanup_error(worker_error: BaseException, code: str) -> NumericalCleanupError:
    error = NumericalCleanupError(
        f"temporary numerical feature conditional removal was refused before dispatch: {worker_error}"
    )
    error.code = "PRE_DISPATCH_REFUSED"
    error.details = {
        "original_code": code,
        "post_dispatch": False,
        "execution_state_unknown": False,
        "safe_retry": False,
    }
    error.__cause__ = worker_error
    error.__suppress_context__ = True
    return error


def _remote_cleanup_exclusion_proof(collection: Any) -> tuple[dict[str, Any] | None, str]:
    """Verify the configured G2 receipt against this RemoteJava Worker and endpoint."""
    try:
        from ._g2_isolation import configured_receipt, verify_owned_server
        from ._java_worker import PersistentJavaWorker, RemoteJava

        if not isinstance(collection, RemoteJava):
            return None, "remote numerical collection identity is unavailable"
        worker = inspect.getattr_static(collection, "_worker", _MISSING_HELPER)
        generation = inspect.getattr_static(collection, "_generation", _MISSING_HELPER)
        if (not isinstance(worker, PersistentJavaWorker)
                or type(generation) is not int or generation < 1):
            return None, "remote numerical collection Worker identity is incomplete"
        if worker.generation != generation:
            return None, "remote numerical collection belongs to a stale Worker generation"
        receipt = configured_receipt()
        if receipt is None:
            return None, "no configured G2 isolation receipt is available"
        runtime = worker.runtime_metadata()
        if not isinstance(runtime, Mapping):
            return None, "Worker runtime metadata is unavailable"
        worker_pid = runtime.get("pid")
        runtime_generation = runtime.get("generation")
        endpoint = runtime.get("server")
        if (type(worker_pid) is not int or worker_pid <= 1
                or type(runtime_generation) is not int
                or runtime_generation != generation
                or runtime.get("connected") is not True):
            return None, "Worker PID, generation, or connected state does not match the RemoteJava collection"
        if not isinstance(endpoint, str) or not endpoint.startswith("127.0.0.1:"):
            return None, "Worker metadata has no exact IPv4 loopback COMSOL endpoint"
        host, separator, port_text = endpoint.rpartition(":")
        try:
            port = int(port_text)
        except ValueError:
            return None, "Worker metadata has an invalid COMSOL endpoint port"
        if (separator != ":" or host != "127.0.0.1" or not 1 <= port <= 65535
                or port_text != str(port)):
            return None, "Worker metadata has an inconsistent COMSOL endpoint"
        proof = verify_owned_server(receipt, endpoint=endpoint, worker_pid=worker_pid)
        if not isinstance(proof, Mapping):
            return None, "configured G2 isolation receipt did not return proof metadata"
        proof_scope = proof.get("proof_scope")
        established = proof.get("established_client_pids")
        if (proof.get("verified") is not True
                or proof.get("endpoint") != endpoint
                or proof.get("worker_pid") != worker_pid
                or type(proof.get("pid")) is not int or proof.get("pid") <= 1
                or not isinstance(established, (list, tuple))
                or worker_pid not in established
                or not isinstance(proof_scope, str)
                or not proof_scope.strip()):
            return None, "configured G2 proof does not match this connected Worker and server"
        return {
            "worker_pid": worker_pid,
            "worker_generation": generation,
            "endpoint": endpoint,
            "proof_scope": proof_scope,
        }, ""
    except Exception as exc:
        return None, f"owned-server isolation verification failed ({type(exc).__name__})"


def _worker_remove_if_same_entity(
    collection: Any,
    tag: str,
    expected_feature: Any,
) -> tuple[Any, str | None]:
    """Call the declared Worker CAS; its per-Worker gate is not an external actor fence."""
    collection_worker = inspect.getattr_static(collection, "_worker", _MISSING_HELPER)
    feature_worker = inspect.getattr_static(expected_feature, "_worker", _MISSING_HELPER)
    if (collection_worker is _MISSING_HELPER or collection_worker is None
            or feature_worker is not collection_worker):
        return None, None
    remove = _declared_python_helper(collection_worker, "remove_if_same_entity")
    if remove is None:
        return None, None
    try:
        inspect.signature(remove).bind(collection, tag, expected_feature)
    except (TypeError, ValueError):
        return None, None
    try:
        generation = collection_worker.generation
    except BaseException as exc:
        _raise_conditional_remove_unknown(
            tag, "Worker generation was unavailable before conditional removal", cause=exc,
        )
    if type(generation) is not int or generation < 1:
        _raise_conditional_remove_unknown(
            tag, "Worker generation was missing or invalid before conditional removal",
        )
    try:
        receipt = remove(collection, tag, expected_feature)
    except BaseException as exc:
        pre_dispatch = _pre_dispatch_worker_error(exc, direct_only=True)
        if pre_dispatch is not None:
            worker_error, code = pre_dispatch
            raise _pre_dispatch_cleanup_error(worker_error, code) from worker_error
        _raise_conditional_remove_unknown(
            tag, "Worker conditional-remove call raised after dispatch", cause=exc,
        )
    outcome = _worker_conditional_remove_outcome(receipt, generation)
    if outcome is None:
        _raise_conditional_remove_unknown(
            tag, "Worker conditional-remove receipt is missing, malformed, or has an invalid outcome",
        )
    return receipt, outcome


def _collection_remove_if_same_entity(
    collection: Any,
    tag: str,
    expected_feature: Any,
) -> tuple[Any, str | None]:
    """Invoke a statically declared local collection helper; never use ordinary remove."""
    remove = _declared_python_helper(collection, "remove_if_same_entity")
    if remove is None:
        return None, None
    try:
        inspect.signature(remove).bind(tag, expected_feature)
    except (TypeError, ValueError):
        return None, None
    try:
        receipt = remove(tag, expected_feature)
    except BaseException as exc:
        _raise_conditional_remove_unknown(
            tag, "collection conditional-remove call raised after dispatch", cause=exc,
        )
    outcome = _collection_conditional_remove_outcome(receipt, tag)
    if outcome is None:
        _raise_conditional_remove_unknown(
            tag, "collection conditional-remove receipt is missing or malformed",
        )
    return receipt, outcome


def temporary_node_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate an inventory into the ``cleanup`` evidence block of a reply.

    ``created``/``removed``/``verified_removed``/``cleanup_failed`` are the
    booleans the shared C01 contract reads (``_domain_outcome``); the
    ``*_count`` keys are the evidence behind them.
    """
    created = [row for row in records if row.get("created")]
    local_verified = [
        row for row in created
        if (row.get("cleanup_status") == "LOCAL_COLLECTION_CAS_VERIFIED"
            and row.get("verified_removed") is True
            and row.get("cross_client_atomic_verified") is True)
    ]
    worker_removed = [
        row for row in created
        if (row.get("cleanup_status") == "WORKER_LOCKED_CONDITIONAL_REMOVE"
            and row.get("worker_locked_removed") is True
            and row.get("removed") is True)
    ]

    def cleanup_resolved(row: Mapping[str, Any]) -> bool:
        if row.get("cleanup_status") == "LOCAL_COLLECTION_CAS_VERIFIED":
            return (row.get("verified_removed") is True
                    and row.get("cross_client_atomic_verified") is True)
        if row.get("cleanup_status") == "WORKER_LOCKED_CONDITIONAL_REMOVE":
            return (row.get("worker_locked_removed") is True
                    and row.get("removed") is True
                    and row.get("tag_absent") is True
                    and row.get("cross_client_atomic_verified") is False)
        return False

    unremoved = [row["tag"] for row in created if not cleanup_resolved(row)]
    unknown = any(row.get("cleanup_status") == "SKIPPED_AFTER_UNKNOWN" for row in records)
    nonatomic = any(
        row.get("cleanup_status") == "NONATOMIC_CLEANUP_UNVERIFIED"
        for row in records
    )
    summary: dict[str, Any] = {
        "policy": "ephemeral_mutation",
        "nodes": len(records),
        "created": bool(created),
        "removed": all(row.get("removed") is True for row in created) if created else True,
        "tag_absent": all(row.get("tag_absent") is True for row in created) if created else True,
        "verified_removed": len(local_verified) == len(created),
        "cross_client_atomic_verified": bool(created) and len(local_verified) == len(created),
        "worker_locked_removed": bool(created) and len(worker_removed) == len(created),
        "cleanup_failed": bool(unremoved),
        "created_count": len(created),
        "removed_count": sum(1 for row in created if row.get("removed")),
        "verified_removed_count": len(local_verified),
        "worker_locked_removed_count": len(worker_removed),
        "unremoved_tags": unremoved,
        "owner_operations": sorted({str(row.get("owner", {}).get("operation")) for row in records}),
        "note": "local collection CAS verification and Worker-local conditional removal are counted "
                "separately; the Worker request-admission lock does not exclude other clients",
    }
    if unknown:
        summary.update({
            "status": "UNKNOWN",
            "execution_state_unknown": True,
            "safe_retry": False,
        })
    elif nonatomic:
        summary["status"] = "NONATOMIC_CLEANUP_UNVERIFIED"
    if unremoved:
        summary["error"] = {
            "code": ("EXECUTION_STATE_UNKNOWN" if unknown else
                     "NONATOMIC_CLEANUP_UNVERIFIED" if nonatomic else
                     "TEMPORARY_CLEANUP_FAILED"),
            "message": f"temporary numerical cleanup did not verify removal of {unremoved}",
            "safe_retry": False,
            "tags": unremoved,
        }
    return summary


def _raise_with_cleanup_error(primary: BaseException | None, cleanup: BaseException | None) -> None:
    """Never turn a failed cleanup into a successful evaluation."""
    pre_dispatch = _pre_dispatch_worker_error(cleanup) if cleanup is not None else None
    if pre_dispatch is not None and not _explicit_worker_unknown(primary):
        worker_error, original_code = pre_dispatch
        error = NumericalCleanupError(
            f"Temporary numerical cleanup failed: {cleanup}"
            if primary is None else
            f"{primary}; additionally, temporary numerical cleanup failed: {cleanup}"
        )
        error.code = "PRE_DISPATCH_REFUSED"
        error.safe_retry = False
        if primary is None:
            raise error from worker_error
        # A separate prior failure stays the propagated cause, with the
        # refusal evidence kept machine-readable. A handle-lease release
        # exception for a proven pre-dispatch refusal follows only the
        # explicit cause chain, so this mixed failure cannot borrow the busy
        # refusal to treat an independently failed operation as clean.
        error.details = {
            "original_code": original_code,
            "post_dispatch": False,
            "execution_state_unknown": False,
            "safe_retry": False,
            "prior_evaluation_failure": {
                "type": type(primary).__name__,
                "message": str(primary)[:300],
            },
        }
        raise error from primary
    if cleanup is not None and _worker_failure_is_unknown(cleanup):
        try:
            _preserve_worker_unknown(cleanup, "temporary numerical cleanup")
        except EvaluationStateUnknownError as unknown:
            details = getattr(unknown, "details", None)
            if not isinstance(details, dict):
                details = {}
            details["execution_state_unknown"] = True
            details["safe_retry"] = False
            if primary is not None:
                details["prior_evaluation_failure"] = {
                    "type": type(primary).__name__,
                    "message": str(primary)[:300],
                }
                unknown.args = (
                    f"{primary}; additionally, Temporary numerical cleanup failed: {unknown}",
                )
            else:
                unknown.args = (f"Temporary numerical cleanup failed: {unknown}",)
            unknown.details = details
            raise
    if (isinstance(cleanup, NumericalCleanupError)
            and isinstance(cleanup.__cause__, EvaluationFeatureIdentityError)
            and not _worker_failure_is_unknown(primary)):
        if primary is None:
            raise cleanup
        raise NumericalCleanupError(
            f"{primary}; additionally, temporary numerical cleanup failed: {cleanup}"
        ) from cleanup.__cause__
    if (primary is None and isinstance(cleanup, NumericalCleanupError)
            and getattr(cleanup, "code", None) == "REMOTE_EXCLUSION_UNPROVEN"):
        error = NumericalCleanupError(f"Temporary numerical cleanup failed: {cleanup}")
        error.code = "REMOTE_EXCLUSION_UNPROVEN"
        error.safe_retry = False
        raise error from cleanup
    if primary is not None and cleanup is not None:
        raise NumericalCleanupError(f"{primary}; additionally, temporary numerical cleanup failed: {cleanup}") from primary
    if primary is not None:
        raise primary
    if cleanup is not None:
        raise NumericalCleanupError(f"Temporary numerical cleanup failed: {cleanup}") from cleanup


@contextmanager
def _temporary_numerical_feature(model: Any, feature_type: str, *,
                                 owner: Mapping[str, Any] | None = None,
                                 feature_tag_out: list[str] | None = None):
    """Create and remove exactly one MCP-owned numerical feature.

    Result numerical collections can contain user Derived Values, tables, and
    plots.  Tags are deliberately random, and cleanup removes only this tag.

    Every temporary node is recorded in the active :func:`temporary_node_inventory`
    (when one is installed) with its tag, owner operation, the engine's tag list
    before and after, and the conditional helper's reported outcome. Tag readback
    is diagnostic only: it cannot identify a same-tag entity or establish a
    cross-client fence. A Worker gate covers calls through that Worker only. Live evidence
    ``evidence/phase4_1/runs/20260920T235502Z-g3_1-m1/cases/GUARD_T033``: the
    evaluation reply reported ``ephemeral_mutation: true`` but no inventory at
    all, so "the evaluation cleaned only its own nodes" could not be established.
    """
    results = _engine_call(model.java, "result")
    numerical = _engine_call(results, "numerical")
    existing = {str(item) for item in list(_engine_call(numerical, "tags"))}
    tag = ""
    for _ in range(8):
        candidate = f"mcp_eval_{uuid.uuid4().hex}"
        if candidate not in existing:
            tag = candidate
            break
    if not tag:
        raise RuntimeError("Could not allocate an unused MCP temporary numerical tag.")
    record: dict[str, Any] = {
        "tag": tag,
        "feature_type": feature_type,
        "owner": _temporary_owner_descriptor(owner),
        "created": False,
        "creation_identity_verified": None,
        "removed": False,
        "verified_removed": None,
        "tag_absent": None,
        "tag_absent_after_remove": None,
        "worker_locked_removed": False,
        "cross_client_atomic_verified": False,
        "exclusion_scope": None,
        "tags_before": sorted(existing),
        "tags_after": None,
    }
    _record_temporary_node(record)
    primary: BaseException | None = None
    created = False
    owned_feature: Any = None
    created_feature: Any = None
    try:
        try:
            if _is_remote_java_proxy(numerical):
                # R42-4: owned-server exclusion must be provable before this
                # request mutates the shared model. A missing or mismatched
                # proof is knowable here, so nothing is created and no removal
                # is dispatched; the cleanup-time recheck below still runs.
                preflight_proof, preflight_error = _remote_cleanup_exclusion_proof(
                    numerical,
                )
                if preflight_proof is None:
                    message = (
                        f"remote numerical feature {tag!r} was not created because "
                        f"owned-server exclusion for conditional cleanup is unproven: "
                        f"{preflight_error}"
                    )
                    record.update({
                        "cleanup_status": "REMOTE_EXCLUSION_UNPROVEN",
                        "cleanup_failed": True,
                        "dispatched": False,
                        "removed": False,
                        "verified_removed": False,
                        "worker_locked_removed": False,
                        "cross_client_atomic_verified": False,
                        "competing_clients_excluded": False,
                        "cleanup_error": {
                            "code": "REMOTE_EXCLUSION_UNPROVEN",
                            "message": message[:300],
                            "safe_retry": False,
                        },
                    })
                    error = NumericalCleanupError(message)
                    error.code = "REMOTE_EXCLUSION_UNPROVEN"
                    error.safe_retry = False
                    raise error
            created_feature = _engine_call(numerical, "create", tag, feature_type)
        except EvaluationStateUnknownError:
            # create may have committed before the Worker lost its reply.
            created = True
            record["created"] = True
            record["create_state_unknown"] = True
            raise
        created = True
        record["created"] = True
        resolved_feature = _engine_call(results, "numerical", tag)
        if created_feature is None:
            # Without the create() return handle, a same-tag readback cannot
            # prove that this request owns the entity it found. No evaluation
            # or cleanup dispatch is safe absent a create-to-capture exclusion.
            owned_feature = resolved_feature
            record["creation_identity_verified"] = False
            raise EvaluationFeatureIdentityError(
                f"temporary numerical feature {tag!r} creation did not return an identity handle"
            )
        if not _same_engine_entity(
            created_feature, resolved_feature, "temporary numerical feature", "after_create"
        ):
            # Keep the handle actually returned by create() as the cleanup
            # expectation; the tag now resolves to a different entity.
            owned_feature = created_feature
            record["creation_identity_verified"] = False
            record["creation_identity_mismatch"] = True
            raise EvaluationFeatureIdentityError(
                f"temporary numerical feature {tag!r} changed between create() and tag capture"
            )
        owned_feature = created_feature
        record["creation_identity_verified"] = True
        if feature_tag_out is not None:
            feature_tag_out[:] = [tag]
        yield owned_feature
    except BaseException as exc:
        primary = exc
    cleanup: BaseException | None = None
    if created:
        if _worker_failure_is_unknown(primary) or record.get("create_state_unknown"):
            record["cleanup_status"] = "SKIPPED_AFTER_UNKNOWN"
            record["cleanup_failed"] = True
            record["cleanup_error"] = {
                "code": "EXECUTION_STATE_UNKNOWN",
                "message": "temporary node cleanup was not dispatched after Worker UNKNOWN",
                "safe_retry": False,
            }
            cleanup = NumericalCleanupError(
                f"the temporary numerical node {tag!r} was not cleaned after Worker UNKNOWN"
            )
        elif record.get("creation_identity_mismatch") is True:
            record["cleanup_status"] = "SKIPPED_AFTER_REPLACEMENT"
            record["cleanup_failed"] = True
            record["replacement_preserved"] = True
            record["verified_removed"] = None
            record["cleanup_error"] = {
                "code": "TEMPORARY_FEATURE_REPLACED",
                "message": f"same-tag replacement for {tag!r} was preserved before evaluation",
                "safe_retry": False,
            }
            identity_error = primary if isinstance(primary, EvaluationFeatureIdentityError) else EvaluationFeatureIdentityError(
                f"temporary numerical feature {tag!r} was replaced before evaluation"
            )
            cleanup = NumericalCleanupError(str(identity_error))
            cleanup.__cause__ = identity_error
            cleanup.__suppress_context__ = True
        elif record.get("creation_identity_verified") is not True:
            record["cleanup_status"] = "NONATOMIC_CLEANUP_UNVERIFIED"
            record["cleanup_failed"] = True
            record["verified_removed"] = None
            record["cleanup_error"] = {
                "code": "NONATOMIC_CLEANUP_UNVERIFIED",
                "message": "the feature returned by create() was not matched to the tag before evaluation",
                "safe_retry": False,
            }
            cleanup = NumericalCleanupError(
                f"temporary numerical feature {tag!r} ownership was not established; cleanup was not dispatched"
            )
        else:
            try:
                current_numerical, current_feature = _resolve_temporary_numerical_feature(model, tag)
                if not _same_engine_entity(owned_feature, current_feature,
                                           "temporary numerical feature", "before_cleanup"):
                    identity_error = EvaluationFeatureIdentityError(
                        f"temporary numerical feature {tag!r} was replaced before cleanup"
                    )
                    record["cleanup_status"] = "SKIPPED_AFTER_REPLACEMENT"
                    record["cleanup_failed"] = True
                    record["replacement_preserved"] = True
                    record["verified_removed"] = None
                    record["cleanup_error"] = {
                        "code": "TEMPORARY_FEATURE_REPLACED",
                        "message": f"same-tag replacement for {tag!r} was preserved; owned feature cleanup is unresolved",
                        "safe_retry": False,
                    }
                    cleanup = NumericalCleanupError(str(identity_error))
                    cleanup.__cause__ = identity_error
                    cleanup.__suppress_context__ = True
                else:
                    remote_collection = _is_remote_java_proxy(current_numerical)
                    if remote_collection:
                        proof, proof_error = _remote_cleanup_exclusion_proof(current_numerical)
                        if proof is None:
                            message = (
                                f"remote numerical cleanup for {tag!r} was refused because "
                                f"owned-server exclusion is unproven: {proof_error}"
                            )
                            record.update({
                                "cleanup_status": "REMOTE_EXCLUSION_UNPROVEN",
                                "cleanup_failed": True,
                                "dispatched": False,
                                "removed": False,
                                "verified_removed": False,
                                "worker_locked_removed": False,
                                "cross_client_atomic_verified": False,
                                "competing_clients_excluded": False,
                                "cleanup_error": {
                                    "code": "REMOTE_EXCLUSION_UNPROVEN",
                                    "message": message[:300],
                                    "safe_retry": False,
                                },
                            })
                            error = NumericalCleanupError(message)
                            error.code = "REMOTE_EXCLUSION_UNPROVEN"
                            error.safe_retry = False
                            raise error
                        record["exclusion_scope"] = "owned_server_isolated_worker"
                        record["competing_clients_excluded"] = True
                        record["exclusion_proof_scope"] = proof["proof_scope"]
                        record["competing_clients_excluded_at_verification"] = True
                        record["competing_clients_exclusion_is_snapshot"] = True
                        record["competing_clients_exclusion_residual_risk"] = (
                            "a new client could connect after verification and before conditional removal"
                        )
                        record["worker_generation"] = proof["worker_generation"]
                        record["dispatched"] = True
                        # RemoteJava methods are never synthesized through
                        # __getattr__; the configured G2 receipt proves which
                        # Worker and connected COMSOL endpoint this call uses.
                        receipt, outcome = _worker_remove_if_same_entity(
                            current_numerical, tag, owned_feature
                        )
                        record["dispatched"] = True
                    else:
                        receipt, outcome = _collection_remove_if_same_entity(
                            current_numerical, tag, owned_feature,
                        )

                    if remote_collection and isinstance(receipt, Mapping):
                        record["tag_absent_after_remove"] = receipt.get(
                            "tag_absent_after_remove"
                        )
                        record["tag_absent"] = (
                            None if outcome == "missing"
                            else receipt.get("tag_absent_after_remove")
                        )
                        record["worker_exclusion_scope"] = receipt.get("exclusion_scope")
                        record["cross_client_atomic_verified"] = False
                    elif isinstance(receipt, Mapping):
                        record["exclusion_scope"] = receipt.get("actor_scope")

                    if outcome == "removed":
                        record["removed"] = True
                        if remote_collection:
                            record["verified_removed"] = False
                            record["worker_locked_removed"] = True
                            record["cross_client_atomic_verified"] = False
                            record["cleanup_status"] = "WORKER_LOCKED_CONDITIONAL_REMOVE"
                        else:
                            record["verified_removed"] = True
                            record["cross_client_atomic_verified"] = True
                            record["cleanup_status"] = "LOCAL_COLLECTION_CAS_VERIFIED"
                    elif outcome == "replacement":
                        identity_error = EvaluationFeatureIdentityError(
                            f"Worker conditional removal found a same-tag replacement for {tag!r}"
                        )
                        record["cleanup_status"] = "SKIPPED_AFTER_REPLACEMENT"
                        record["cleanup_failed"] = True
                        record["replacement_preserved"] = True
                        record["verified_removed"] = None
                        record["cleanup_error"] = {
                            "code": "TEMPORARY_FEATURE_REPLACED",
                            "message": f"same-tag replacement for {tag!r} was preserved; owned feature cleanup is unresolved",
                            "safe_retry": False,
                        }
                        cleanup = NumericalCleanupError(str(identity_error))
                        cleanup.__cause__ = identity_error
                        cleanup.__suppress_context__ = True
                    elif outcome == "missing":
                        record["cleanup_status"] = "SKIPPED_AFTER_CAS_MISSING"
                        record["cleanup_failed"] = True
                        record["verified_removed"] = None
                        record["cleanup_error"] = {
                            "code": "TEMPORARY_FEATURE_MISSING",
                            "message": f"temporary numerical feature {tag!r} was absent at the conditional-removal boundary",
                            "safe_retry": False,
                        }
                        cleanup = NumericalCleanupError(
                            f"temporary numerical feature {tag!r} was not present for verified removal"
                        )
                    elif outcome == "cleanup_error":
                        record["removed"] = False
                        record["verified_removed"] = False
                        record["cleanup_status"] = "SKIPPED_AFTER_CAS_REJECTED"
                        record["cleanup_failed"] = True
                        record["cleanup_error"] = {
                            "code": "TEMPORARY_FEATURE_CAS_REJECTED",
                            "message": f"Worker conditional removal did not remove temporary feature {tag!r}",
                            "safe_retry": False,
                        }
                        cleanup = NumericalCleanupError(
                            f"Worker conditional removal did not remove temporary feature {tag!r}"
                        )
                    elif outcome == "unknown":
                        record["cleanup_status"] = "SKIPPED_AFTER_UNKNOWN"
                        record["cleanup_failed"] = True
                        record["removed"] = False
                        record["verified_removed"] = None
                        record["cleanup_error"] = {
                            "code": "EXECUTION_STATE_UNKNOWN",
                            "message": "conditional-removal receipt reported an unknown outcome",
                            "safe_retry": False,
                        }
                        cleanup = _conditional_remove_unknown_error(
                            tag, "conditional-remove receipt reported an unknown outcome",
                        )
                    else:
                        record["cleanup_status"] = "NONATOMIC_CLEANUP_UNVERIFIED"
                        record["cleanup_failed"] = True
                        record["verified_removed"] = None
                        record["cleanup_error"] = {
                            "code": "NONATOMIC_CLEANUP_UNVERIFIED",
                            "message": "no statically declared conditional-removal helper is available",
                            "safe_retry": False,
                        }
                        cleanup = NumericalCleanupError(
                            f"temporary numerical feature {tag!r} was left in place because conditional removal is unavailable"
                        )
            except BaseException as exc:
                pre_dispatch = _pre_dispatch_worker_error(exc)
                if pre_dispatch is not None:
                    worker_error, code = pre_dispatch
                    cleanup = _pre_dispatch_cleanup_error(worker_error, code)
                    record.update({
                        "cleanup_status": "PRE_DISPATCH_REFUSED",
                        "cleanup_failed": True,
                        "dispatched": False,
                        "removed": False,
                        "verified_removed": False,
                        "worker_locked_removed": False,
                        "cross_client_atomic_verified": False,
                        "cleanup_error": {
                            "code": code,
                            "message": str(worker_error)[:300],
                            "post_dispatch": False,
                            "execution_state_unknown": False,
                            "safe_retry": False,
                        },
                    })
                elif getattr(exc, "code", None) == "REMOTE_EXCLUSION_UNPROVEN":
                    cleanup = exc
                    record.update({
                        "cleanup_status": "REMOTE_EXCLUSION_UNPROVEN",
                        "cleanup_failed": True,
                        "dispatched": False,
                        "removed": False,
                        "verified_removed": False,
                        "worker_locked_removed": False,
                        "cross_client_atomic_verified": False,
                        "competing_clients_excluded": False,
                        "cleanup_error": {
                            "code": "REMOTE_EXCLUSION_UNPROVEN",
                            "message": str(exc)[:300],
                            "safe_retry": False,
                        },
                    })
                elif isinstance(exc, EvaluationFeatureIdentityError):
                    identity_error = exc
                    cleanup = NumericalCleanupError(
                        f"temporary numerical feature {tag!r} identity changed or could not be established; cleanup was skipped"
                    )
                    cleanup.__cause__ = identity_error
                    cleanup.__suppress_context__ = True
                    record["cleanup_status"] = "SKIPPED_AFTER_IDENTITY_UNPROVEN"
                    record["cleanup_failed"] = True
                    record["verified_removed"] = None
                    record["cleanup_error"] = {
                        "code": "TEMPORARY_FEATURE_IDENTITY_UNPROVEN",
                        "message": str(exc)[:300],
                        "safe_retry": False,
                    }
                elif isinstance(exc, EvaluationBindingError):
                    cleanup = NumericalCleanupError(
                        f"temporary numerical feature {tag!r} identity was unresolved; cleanup was skipped"
                    )
                    record["cleanup_status"] = "SKIPPED_AFTER_IDENTITY_UNPROVEN"
                    record["cleanup_failed"] = True
                    record["verified_removed"] = None
                    record["cleanup_error"] = {
                        "code": "TEMPORARY_FEATURE_IDENTITY_UNPROVEN",
                        "message": str(exc)[:300],
                        "safe_retry": False,
                    }
                else:
                    cleanup = exc
                    record["cleanup_error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}
                if pre_dispatch is None and _worker_failure_is_unknown(exc):
                    record["cleanup_status"] = "SKIPPED_AFTER_UNKNOWN"
                    record["cleanup_failed"] = True
                    record["removed"] = False
                    record["verified_removed"] = None
                    unknown_details = getattr(exc, "details", None)
                    record["cleanup_error"] = {
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": str(exc)[:300],
                        "safe_retry": False,
                    }
                    if isinstance(unknown_details, Mapping):
                        for key in ("cause_type", "cause_message"):
                            if key in unknown_details:
                                record["cleanup_error"][key] = unknown_details[key]
    if (created
            and record.get("cleanup_status") != "SKIPPED_AFTER_UNKNOWN"
            and not _worker_failure_is_unknown(cleanup)):
        # The removal claim is verified against the engine's own tag list, not
        # against the absence of an exception.
        try:
            remaining = sorted(str(item) for item in list(_engine_call(numerical, "tags")))
            record["tags_after"] = remaining
            record["tag_absent_after_readback"] = tag not in remaining
            if record.get("cleanup_status") == "LOCAL_COLLECTION_CAS_VERIFIED":
                record["tag_absent"] = tag not in remaining
            if record.get("cleanup_status") in {
                    "REMOTE_EXCLUSION_UNPROVEN", "PRE_DISPATCH_REFUSED"}:
                record["verified_removed"] = False
            elif record.get("cleanup_status") in {
                    "SKIPPED_AFTER_REPLACEMENT", "SKIPPED_AFTER_IDENTITY_UNPROVEN",
                    "SKIPPED_AFTER_CAS_MISSING", "NONATOMIC_CLEANUP_UNVERIFIED"}:
                record["verified_removed"] = None
            elif record.get("cleanup_status") == "SKIPPED_AFTER_CAS_REJECTED":
                record["verified_removed"] = False
            elif record.get("cleanup_status") not in {
                    "LOCAL_COLLECTION_CAS_VERIFIED", "WORKER_LOCKED_CONDITIONAL_REMOVE"}:
                # Readback is diagnostic only: it cannot identify which same-tag
                # entity was removed and never upgrades cleanup to verified.
                record["verified_removed"] = False if tag in remaining else None
            if (record.get("cleanup_status") == "WORKER_LOCKED_CONDITIONAL_REMOVE"
                    and record.get("tag_absent") is not True and cleanup is None):
                record["cleanup_error"] = {
                    "type": "VerificationFailed",
                    "message": f"the Worker receipt did not confirm that temporary tag {tag!r} was absent",
                }
                cleanup = NumericalCleanupError(
                    f"the temporary numerical node {tag!r} absence was not confirmed by the Worker"
                )
            elif (record.get("cleanup_status") not in {
                    "LOCAL_COLLECTION_CAS_VERIFIED", "WORKER_LOCKED_CONDITIONAL_REMOVE"}
                    and not record["verified_removed"] and cleanup is None):
                record["cleanup_error"] = {
                    "type": "VerificationFailed",
                    "message": f"the temporary node {tag!r} was not removed by a verified atomic compare-and-remove",
                }
                cleanup = NumericalCleanupError(
                    f"the temporary numerical node {tag!r} removal was not authoritatively verified"
                )
        except BaseException as exc:
            record["tags_after"] = None
            record["verified_removed"] = None
            record["verification_error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}
            if _worker_failure_is_unknown(exc):
                record["cleanup_status"] = "SKIPPED_AFTER_UNKNOWN"
                cleanup = exc
            elif cleanup is None:
                cleanup = NumericalCleanupError(
                    f"the temporary numerical node {tag!r} removal could not be verified: {exc}"
                )
    _raise_with_cleanup_error(primary, cleanup)


def _rectangular_numeric_shape(value: Any, *, label: str) -> list[int]:
    """Validate a finite rectangular numeric payload and return its full shape."""
    if _value_is_empty(value):
        return _value_shape(value)

    def visit(current: Any, path: str) -> list[int]:
        if isinstance(current, (list, tuple)):
            children = [visit(item, f"{path}[{index}]") for index, item in enumerate(current)]
            if children and any(shape != children[0] for shape in children[1:]):
                raise EvaluationResultError(f"{label} returned a ragged or shape-mismatched result at {path}")
            return [len(current), *(children[0] if children else [])]
        if isinstance(current, bool) or not isinstance(current, (int, float)):
            raise EvaluationResultError(f"{label} returned a non-numeric value at {path}")
        try:
            finite = math.isfinite(float(current))
        except (OverflowError, ValueError):
            finite = False
        if not finite:
            raise EvaluationResultError(f"{label} returned a non-finite value at {path}: {current!r}")
        return []

    return visit(value, label)


def _finite_float(value: Any, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationResultError(f"{label} did not return a real number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise EvaluationResultError(f"{label} returned an out-of-range number") from exc
    if not math.isfinite(number):
        raise EvaluationResultError(f"{label} returned a non-finite value: {number!r}")
    return number


def _feature_value(
    feature: Any,
    *,
    guard: Callable[[str], None],
    data_fallback: bool = False,
) -> Any:
    """Read finite, shape-consistent real/imag data with source guards."""
    if not callable(guard):
        raise EvaluationBindingError("a numerical result requires a source binding guard")

    def check(stage: str) -> None:
        guard(stage)

    real_name = "getData" if data_fallback else "getReal"
    imag_name = "getImagData" if data_fallback else "getImag"
    try:
        checker = getattr(feature, "isComplex", None)
    except BaseException as exc:
        _preserve_worker_unknown(exc, "isComplex")
        raise
    check("before_isComplex")
    if callable(checker):
        status = _engine_call(feature, "isComplex")
        if type(status) is not bool:
            raise EvaluationResultError("NumericalFeature.isComplex() did not return a boolean")
        complex_flag = status
    else:
        raise EvaluationResultError("NumericalFeature.isComplex() is unavailable")
    check("after_isComplex")

    try:
        getter = getattr(feature, real_name, None)
    except BaseException as exc:
        _preserve_worker_unknown(exc, real_name)
        raise
    if not callable(getter):
        raise RuntimeError("Numerical feature does not expose the requested result accessor.")
    check(f"before_{real_name}")
    real = _coerce_eval_value(_engine_call(feature, real_name))
    check(f"after_{real_name}")
    real_shape = _rectangular_numeric_shape(real, label=real_name)
    if complex_flag:
        try:
            imag_getter = getattr(feature, imag_name, None)
        except BaseException as exc:
            _preserve_worker_unknown(exc, imag_name)
            raise
        if not callable(imag_getter):
            raise RuntimeError("Complex numerical result cannot be returned safely: getImag is unavailable (W17 typed complex support pending).")
        try:
            check(f"before_{imag_name}")
            imag = _coerce_eval_value(_engine_call(feature, imag_name))
            check(f"after_{imag_name}")
            imag_shape = _rectangular_numeric_shape(imag, label=imag_name)
            if imag_shape != real_shape:
                raise EvaluationResultError(
                    f"complex result component shapes differ: {real_name}={real_shape}, "
                    f"{imag_name}={imag_shape}"
                )
            return {"real": real, "imag": imag}
        except (NumericalCleanupError, EvaluationBindingError, EvaluationResultError):
            raise
        except Exception as exc:
            _preserve_worker_unknown(exc, imag_name)
            raise RuntimeError(f"Complex numerical result cannot be returned safely: {imag_name} failed: {exc}") from exc
    return real


def _select_inner(values: Any, time_point: str) -> Any:
    """Select the solution axis, retaining expression and spatial dimensions."""
    if isinstance(values, dict):
        return {key: _select_inner(value, time_point) for key,value in values.items()}
    if time_point in ("", "all"):
        return values
    if time_point in ("first", "last"):
        index = 0 if time_point == "first" else -1
    elif time_point.isdigit() and int(time_point)>0:
        index = int(time_point)-1
    else:
        raise ValueError("time_point must be first, last, all, or a positive solution index.")
    # Preserve an empty engine result so the caller can classify it as empty;
    # there is no solution-axis element to select in e.g. ``[[]]``.
    if isinstance(values, (list, tuple)) and _value_is_empty(values):
        return values
    try:
        return [[row[index]] for row in values]
    except (IndexError, TypeError) as exc:
        raise EvaluationResultError(
            f"time_point {time_point!r} does not match the numerical solution shape"
        ) from exc


def _value_shape(value: Any) -> list[int]:
    """The dimension shape of an evaluated structure (C04 records the result shape)."""
    shape: list[int] = []
    current = value
    while isinstance(current, (list, tuple)):
        shape.append(len(current))
        current = current[0] if current else None
    return shape


def _value_is_empty(value: Any) -> bool:
    """True when the engine published no value at all (no scalar leaf anywhere).

    ``[]`` from ``getReal()`` is *not* a value: on a model whose results route has no
    compatible dataset, the engine answers an empty matrix and no error, so the reply has to
    report that instead of publishing ``ok: true`` with nothing in it (m1d W13_T006:
    ``q1_probe: expected 2.0, observed None`` next to ``"value": [], "ok": true``).
    """
    if isinstance(value, Mapping):
        return all(_value_is_empty(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_value_is_empty(item) for item in value)
    return value is None


def _engine_probe(node: Any, method: str, *args: Any) -> tuple[Any, str | None]:
    """Call an optional engine accessor, reporting - never hiding - a failure."""
    try:
        getter = getattr(node, method, None)
    except BaseException as exc:
        _preserve_worker_unknown(exc, method)
        if not isinstance(exc, Exception):
            raise
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"
    if not callable(getter):
        return None, f"{method}() is not exposed by this engine handle"
    try:
        return getter(*args), None
    except BaseException as exc:  # noqa: BLE001 - a probe reports, it never raises
        _preserve_worker_unknown(exc, method)
        if not isinstance(exc, Exception):
            raise
        return None, f"{type(exc).__name__}: {str(exc)[:200]}"


def _engine_list(value: Any, operation: str) -> list[Any]:
    """Materialize an engine collection without converting UNKNOWN into absence."""
    try:
        return list(value)
    except BaseException as exc:
        _preserve_worker_unknown(exc, operation)
        raise


def _engine_owner(model: Any) -> tuple[Any, str | None]:
    """The engine's own ``result()`` accessor of a model handle, or why it is unavailable."""
    java = getattr(model, "java", None)
    if java is None:
        return None, "the model handle exposes no java accessor"
    return _engine_probe(java, "result")


def _dataset_inventory(model: Any) -> dict[str, Any]:
    """Read the model's datasets and stored solutions from the engine, without inferring any.

    The evaluation's data binding is engine state, so it is read back through the documented
    collections (``model.result().dataset().tags()`` and the dataset's own ``solution``/``getType``
    properties, ``model.sol().tags()``).  Nothing here picks a dataset from a name convention: when
    the collection cannot be read the inventory says so and no binding is claimed.
    """
    inventory: dict[str, Any] = {
        "datasets": [], "solutions": [], "readback": {},
        "source": "model.result().dataset().tags() + dataset getType()/getString('solution'); model.sol().tags()",
    }
    results, result_error = _engine_owner(model)
    if results is None:
        inventory["reason"] = f"the model's result collection is not readable ({result_error})"
        return inventory
    collection, collection_error = _engine_probe(results, "dataset")
    if collection is None:
        inventory["reason"] = f"the model publishes no dataset collection ({collection_error})"
        return inventory
    tags, tags_error = _engine_probe(collection, "tags")
    if tags is None:
        inventory["reason"] = f"the dataset tag list is not readable ({tags_error})"
        return inventory
    inventory["readback"]["dataset_tags"] = [str(tag) for tag in _engine_list(tags, "dataset tags")]
    for tag in inventory["readback"]["dataset_tags"]:
        node, node_error = _engine_probe(collection, "get", tag)
        if node is None and results is not None:
            node, node_error = _engine_probe(results, "dataset", tag)
        row: dict[str, Any] = {"tag": tag, "type": None, "solution": None}
        if node is None:
            row["error"] = node_error
        else:
            node_type, _type_error = _engine_probe(node, "getType")
            row["type"] = node_type if isinstance(node_type, str) else None
            solution, _solution_error = _engine_probe(node, "getString", "solution")
            row["solution"] = solution if isinstance(solution, str) and solution else None
        inventory["datasets"].append(row)
    solutions, solutions_error = _engine_probe(getattr(model, "java", None), "sol")
    if solutions is not None:
        tags, _solution_tags_error = _engine_probe(solutions, "tags")
        if tags is not None:
            inventory["readback"]["solution_tags"] = [str(tag) for tag in _engine_list(tags, "solution tags")]
    inventory["solutions"] = list(inventory["readback"].get("solution_tags") or [])
    if not inventory["datasets"]:
        inventory["reason"] = ("the engine lists no dataset at all for this model; a results-node "
                              "evaluation has no data to read")
    return inventory


def _evaluation_binding_identity(binding: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Return the observable dataset/solution identity, or None for legacy opaque mocks."""
    inventory = binding.get("inventory")
    readback = inventory.get("readback") if isinstance(inventory, Mapping) else None
    tags = readback.get("dataset_tags") if isinstance(readback, Mapping) else None
    if binding.get("binding_error"):
        raise EvaluationBindingError(str(binding["binding_error"]))
    dataset = binding.get("dataset")
    solution = binding.get("solution")
    if isinstance(dataset, str) and dataset and isinstance(solution, str) and solution:
        if isinstance(tags, list) and dataset not in tags:
            raise EvaluationBindingError(
                f"the explicit dataset {dataset!r} is absent from the engine dataset inventory"
            )
        return ("dataset", dataset, solution)
    if dataset or solution:
        raise EvaluationBindingError(
            "the explicit dataset/solution identity is incomplete and cannot be treated as an opaque mock"
        )
    if not isinstance(tags, list):
        return None
    if not tags:
        return ("none",)
    raise EvaluationBindingError(
        "the engine lists datasets but does not establish one complete dataset/solution identity"
    )


def _capture_evaluation_value_source(
    binding: Mapping[str, Any] | None,
    provenance: Mapping[str, Any] | None = None,
    *,
    route: str | None = None,
) -> tuple[str, ...]:
    """Anchor the source that actually produced a numeric value, separately from its candidate binding.

    The initial results-node read may be empty before ``model.param().evaluate`` produces a
    data-independent value. In that case the candidate dataset remains guarded by
    ``_EVALUATION_SOURCE_ANCHOR``, while this value-source anchor records ``none``. Only callers
    that have a nonempty numeric value should call this helper.
    """
    actual_route = route
    if isinstance(provenance, Mapping):
        recorded_route = provenance.get("route")
        if isinstance(recorded_route, str):
            actual_route = recorded_route

    if actual_route == "engine:model.param().evaluate":
        identity = ("none",)
    else:
        dataset = provenance.get("dataset") if isinstance(provenance, Mapping) else None
        solution = provenance.get("solution") if isinstance(provenance, Mapping) else None
        if dataset is not None or solution is not None:
            if not (isinstance(dataset, str) and dataset
                    and isinstance(solution, str) and solution):
                raise EvaluationBindingError(
                    "the numeric result source has an incomplete dataset/solution identity"
                )
            identity = ("dataset", dataset, solution)
            candidate = _evaluation_binding_identity(binding) if isinstance(binding, Mapping) else None
            if candidate is not None and candidate != identity:
                raise EvaluationSourceDriftError(
                    "the numeric result source differs from its guarded dataset/solution binding"
                )
        else:
            candidate = _evaluation_binding_identity(binding) if isinstance(binding, Mapping) else None
            if candidate is None and isinstance(provenance, Mapping):
                feature_binding = provenance.get("binding")
                if (isinstance(feature_binding, Mapping)
                        and feature_binding.get("bound") == _EVALUATION_DATA_NONE
                        and feature_binding.get("bound_verified") is True):
                    candidate = ("none",)
            identity = _OPAQUE_EVALUATION_SOURCE_IDENTITY if candidate is None else candidate

    anchor = _EVALUATION_VALUE_SOURCE_ANCHOR.get()
    if not isinstance(anchor, dict):
        return identity
    current = anchor.get("identity")
    if current is None:
        anchor["identity"] = identity
        anchor["route"] = actual_route
        return identity
    if current != identity:
        anchor["conflict"] = True
        anchor["conflicting_identity"] = identity
        raise EvaluationSourceDriftError(
            "the evaluation batch changed the source that produced its numeric values"
        )
    return identity


def _evaluation_value_source_state() -> dict[str, Any] | None:
    """Return the request-local value-source receipt without exposing any engine handles."""
    anchor = _EVALUATION_VALUE_SOURCE_ANCHOR.get()
    if not isinstance(anchor, dict):
        return None
    return {
        "identity": anchor.get("identity"),
        "route": anchor.get("route"),
        "conflict": anchor.get("conflict") is True,
    }


def _record_aggregate_binding_receipt(
    model: Any,
    binding: Mapping[str, Any],
    bound: Mapping[str, Any] | None,
    entity_refs: Mapping[str, Any] | None = None,
) -> None:
    """Save a one-use, request-scoped receipt for the caller's immediate provenance read."""
    receipts = _AGGREGATE_BINDING_RECEIPTS.get()
    if receipts is None:
        return
    source_refs = None
    if isinstance(entity_refs, Mapping):
        source_refs = {
            key: entity_refs.get(key)
            for key in ("dataset", "dataset_tag", "solution", "solution_tag")
        }
    receipts.append({
        "model": model,
        "identity": _evaluation_binding_identity(binding),
        "entity_refs": source_refs,
        "solution_tags_observed": "solution_tags" in binding.get("inventory", {}).get("readback", {}),
        "bound": bound.get("bound") if isinstance(bound, Mapping) else None,
        "bound_verified": bound.get("bound_verified") if isinstance(bound, Mapping) else None,
        "consumed": False,
    })


def _consume_aggregate_binding_receipt(model: Any, binding: dict[str, Any]) -> None:
    """Match the public post-aggregate snapshot to its exact feature readback once."""
    receipts = _AGGREGATE_BINDING_RECEIPTS.get()
    if receipts is None:
        return
    receipt = next((
        item for item in reversed(receipts)
        if item.get("model") is model and item.get("consumed") is False
    ), None)
    if receipt is None:
        return
    receipt["consumed"] = True
    readback = binding.get("inventory", {}).get("readback", {})
    if receipt.get("solution_tags_observed") and "solution_tags" not in readback:
        anchor = _EVALUATION_SOURCE_ANCHOR.get()
        if isinstance(anchor, dict) and anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                "the operation's first solution inventory became unreadable before provenance was stamped"
            )
        raise EvaluationBindingError("the aggregate solution inventory became unreadable before provenance was stamped")
    try:
        observed = _evaluation_binding_identity(binding)
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        anchor = _EVALUATION_SOURCE_ANCHOR.get()
        if isinstance(anchor, dict) and anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                "the aggregate dataset/solution became incomplete before public provenance was stamped"
            ) from exc
        raise
    if observed != receipt.get("identity"):
        anchor = _EVALUATION_SOURCE_ANCHOR.get()
        if isinstance(anchor, dict) and anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                "the aggregate dataset/solution changed before public provenance was stamped"
            )
        raise EvaluationBindingError(
            "the aggregate dataset/solution changed before public provenance was stamped"
        )
    source_refs = receipt.get("entity_refs")
    if isinstance(source_refs, Mapping) and source_refs.get("dataset_tag"):
        _guard_evaluation_entity_refs(model, source_refs, "before_public_provenance")
    binding["bound"] = receipt.get("bound")
    binding["bound_verified"] = receipt.get("bound_verified")


def _evaluation_binding(model: Any, requested_dataset: str | None = None) -> dict[str, Any]:
    """The dataset/solution an evaluation is bound to, read back from the engine (C04/F03).

    The documented default of an evaluation feature's ``data`` property is *First compatible
    dataset*; when this model publishes one, it is named explicitly so the reply can say which
    dataset/solution a value belongs to, and so a model that carries a solution is never left to
    the engine's implicit choice. When the engine's own dataset readback proves that the model
    publishes no dataset at all, the feature is bound to the documented value ``none`` instead.
    """
    inventory = _dataset_inventory(model)
    chosen: dict[str, Any] | None = None
    stored = set(inventory["solutions"])
    solutions_observable = "solution_tags" in inventory.get("readback", {})
    owner = _TEMPORARY_OWNER.get()
    metric_context = isinstance(owner, Mapping) and owner.get("operation") == "get_core_metrics"
    request = owner.get("request") if metric_context else None
    metric_solution = request.get("solution") if isinstance(request, Mapping) else None

    if requested_dataset:
        for row in inventory["datasets"]:
            if row.get("tag") == requested_dataset:
                chosen = row
                break

    readback = inventory.get("readback")
    dataset_tags = readback.get("dataset_tags") if isinstance(readback, Mapping) else None
    binding_observable = isinstance(dataset_tags, list)

    if chosen is None and not requested_dataset:
        for row in inventory["datasets"]:
            if (row.get("solution")
                    and (not metric_context or row["solution"] == metric_solution)
                    and (not solutions_observable or row["solution"] in stored)):
                chosen = row
                break

    has_solution = bool((chosen or {}).get("solution"))
    solution_is_stored = bool(
        chosen and has_solution and (not solutions_observable or chosen["solution"] in stored)
    )
    binding_complete = bool(chosen and solution_is_stored)

    binding: dict[str, Any] = {
        "dataset": (chosen or {}).get("tag"),
        "solution": (chosen or {}).get("solution"),
        "dataset_type": (chosen or {}).get("type"),
        "inventory": inventory,
        "binding_complete": binding_complete,
        "binding_observable": binding_observable,
        "policy": ("the evaluation feature's documented ``data`` property: a named dataset is set and "
                   "read back when the model publishes one; when the engine's own readback proves that "
                   "the model publishes no dataset, the documented value ``none`` is set and read back "
                   "instead of leaving the *First compatible dataset* default in place"),
    }
    if metric_context and metric_solution and not binding_observable:
        binding["binding_error"] = "metric dataset/solution binding is unreadable"
        binding["reason"] = "the metric solution tag cannot be matched to an observable dataset"
    elif metric_context and (metric_solution or dataset_tags) and (
            not metric_solution or chosen is None or chosen.get("solution") != metric_solution):
        binding["binding_error"] = "metric dataset does not match the reported solution tag"
        binding["reason"] = "no verified dataset matches the metric solution tag"
    elif binding_observable and dataset_tags and not solutions_observable:
        binding["binding_error"] = "binding incomplete: the stored solution inventory is unreadable"
        binding["reason"] = "binding incomplete: dataset/solution membership could not be verified"
    elif requested_dataset and chosen is None and binding_observable:
        binding["binding_error"] = f"binding incomplete: requested dataset {requested_dataset!r} is absent"
        binding["reason"] = "binding incomplete: requested dataset is absent from the engine dataset list"
    elif chosen is None and binding_observable and dataset_tags:
        binding["binding_error"] = "binding incomplete: no published dataset has an authoritative solution"
        binding["reason"] = "binding incomplete: the dataset list is readable but its dataset/solution pair is unresolved"
    elif chosen is None:
        binding["reason"] = inventory.get("reason") or "the model publishes no dataset to bind"
    elif not has_solution and inventory["datasets"]:
        binding["binding_error"] = f"binding incomplete: dataset {chosen.get('tag')} has no authoritative solution link"
        binding["reason"] = "binding incomplete: dataset tag present but solution link is unresolved"
    elif chosen is not None and solutions_observable and not solution_is_stored:
        binding["binding_error"] = (
            f"binding incomplete: dataset {chosen.get('tag')} links to a solution absent from model.sol().tags()"
        )
        binding["reason"] = "binding incomplete: dataset solution is absent from the stored solution list"
    _consume_aggregate_binding_receipt(model, binding)
    return binding


# ---------------------------------------------------------------------------
# The evaluation feature's documented ``data`` property (m1e, W13_T006)
# ---------------------------------------------------------------------------
#: The property that names the dataset an evaluation feature reads.
_EVALUATION_DATA_PROPERTY = "data"

#: The documented value of that property that states the evaluation needs no solution data.
_EVALUATION_DATA_NONE = "none"

#: Local-corpus citations for the data-independent results route.  ``data`` has a *finite documented
#: value set*, and ``none`` is part of it on every evaluation feature this module creates - so an
#: evaluation on a model that publishes no dataset is a documented configuration, not an empty read
#: waiting to happen (m1e W13_T006 read ``value_shape [0]`` next to ``ok: true`` because the property
#: was left at its *First compatible dataset* default on a model that has no dataset).
_EVALUATION_DATA_CITATIONS: tuple[dict[str, str], ...] = (
    {
        "claim": ("an evaluation feature's ``data`` property takes ``none | parent | dataset name`` and "
                  "defaults to *First compatible dataset*; ``none`` is the documented value for an "
                  "evaluation that refers to no dataset"),
        "doc_id": "4454",
        "title": "COMSOL 6.4 - EvalGlobal",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/comsol_api_results.52.051.html",
        "sha256": "17429de155e56bb06014875e959117db215db23bb12baf7bb95daffa7e77d445",
    },
    {
        "claim": ("the API-only ``Global`` numerical feature publishes the same ``data`` values "
                  "(``none | parent | dataset name``, default *First compatible dataset*)"),
        "doc_id": "4469",
        "title": "COMSOL 6.4 - Global (Numerical)",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/comsol_api_results.52.066.html",
        "sha256": "4365366d59e13e3d52a13995a3c219065673d88d4ccf5150413e400331926d77",
    },
    {
        "claim": "the ``Eval`` feature publishes the same ``none`` value for ``data`` (``none | dataset name``)",
        "doc_id": "4452",
        "title": "COMSOL 6.4 - Eval",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/comsol_api_results.52.049.html",
        "sha256": "0b8b0aa399980893752fbe8f8b7d5085f81204f037f9cdcab9ac4f12da6db3ec",
    },
    {
        "claim": ("``String[] getAllowedPropertyValues(String name)`` returns the allowed values of a named "
                  "property when it is a finite set, so the engine itself can be asked which ``data`` values "
                  "are legal on this build"),
        "doc_id": "4080",
        "title": "COMSOL 6.4 - Methods Associated to Set, SetIndex, and the Various Get Methods",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/comsol_api_general.47.09.html",
        "sha256": "36e103782ccbc0c0306644743cbd480542379dd20bd36220db5db78f2133c151",
    },
    {
        "claim": ("a shipped application example selects ``None`` in a results node's *Dataset* list - used "
                  "there to evaluate expressions that the selected dataset cannot resolve"),
        "doc_id": "17625",
        "title": "COMSOL 6.4 model example - Double-Pendulum Dynamics",
        "path": ("doc/help/wtpwebapps/ROOT/doc/com.comsol.help.models.mbd.double_pendulum/"
                 "models.mbd.double_pendulum.pdf"),
        "sha256": "01bbc440e99422fc85ad47e79cfe119f0ab620d8e0bf74035f0730b591ffbd25",
    },
)

#: Local-corpus citations for the *other* documented evaluator, ``model.param().evaluate``: it resolves
#: the collection of **global** model parameters, so it can never answer for a component variable
#: (m1e W13_T006 ``q1``: ``FlException: Unknown_model_parameter`` on both ``q1`` and ``comp1.q1``).
_GLOBAL_PARAMETER_EVALUATOR_CITATIONS: tuple[dict[str, str], ...] = (
    {
        "claim": ("``model.param()`` is a collection of *global* model parameters and "
                  "``model.param().evaluate(<param>)`` evaluates the value of the parameter; a component "
                  "variable is not a parameter of that collection"),
        "doc_id": "4121",
        "title": "COMSOL 6.4 - model.param() and model.result().param()",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/comsol_api_general.47.50.html",
        "sha256": "6af88c1366f47cb021e76d1dad4ae72ff407adfac74b9e91180912060f57e99a",
    },
    {
        "claim": ("the Application Programming Guide's *Accessing a Global Parameter* section evaluates a "
                  "global parameter with ``model.param().evaluate(\"L\")``; variables are a separate "
                  "collection, accessed through ``model.variable(<tag>)``"),
        "doc_id": "3961",
        "title": "COMSOL 6.4 - Parameters and Variables",
        "path": "doc/help/wtpwebapps/ROOT/doc/com.comsol.help.comsol/application_programming_guide.15.21.html",
        "sha256": "b1c830ce7d4511c3a28a19a1ae041e4e737242fbc414f9bd6a062421b9412b11",
    },
)

#: ``chunk`` ids of the two property tables these records quote, for a reader of the corpus.
_EVALUATION_DATA_CHUNKS = {"4454": 17235, "4452": 17232, "4469": 17261, "4080": 16690, "4121": 9676, "3961": 16481}

#: ``javap -cp plugins/com.comsol.api_1.0.0.jar com.comsol.model.PropFeature`` (installed COMSOL
#: 6.4.0.293 API jar): the property accessors the route below uses are on the feature handle itself.
#: ``set(String,String)`` / ``getString(String)`` / ``getAllowedPropertyValues(String)``.
_EVALUATION_PROPERTY_ACCESSORS = ("set(String,String)", "getString(String)",
                                  "getAllowedPropertyValues(String)")


def _citation_rows(citations: Sequence[Mapping[str, str]]) -> list[dict[str, Any]]:
    """A fresh copy of a citation tuple, so a published record never shares mutable state."""
    rows: list[dict[str, Any]] = []
    for row in citations:
        copied: dict[str, Any] = dict(row)
        chunk = _EVALUATION_DATA_CHUNKS.get(str(copied.get("doc_id")))
        if chunk is not None:
            copied["chunk_id"] = chunk
        rows.append(copied)
    return rows


def _documented_data_state(binding: Mapping[str, Any] | None) -> str | None:
    """``none`` when the engine's own readback *proves* the model publishes no dataset.

    ``None`` means "not proven here" - no inventory at all, or a dataset collection that could not be
    read.  The feature's ``data`` property is then left at its documented *First compatible dataset*
    default instead of being pinned to ``none`` on an unread state.
    """
    if not isinstance(binding, Mapping) or binding.get("dataset"):
        return None
    inventory = binding.get("inventory")
    if not isinstance(inventory, Mapping):
        return None
    readback = inventory.get("readback")
    if not isinstance(readback, Mapping):
        return None
    tags = readback.get("dataset_tags")
    return _EVALUATION_DATA_NONE if isinstance(tags, list) and not tags else None


def _engine_property_metadata(feature: Any, name: str) -> dict[str, Any]:
    """The engine's own metadata for one property of a feature (doc 4080 / the G2 vocabulary).

    ``getValueType`` and ``getAllowedPropertyValues`` are the documented metadata accessors of a
    property; the shared reader of :mod:`comsol_mcp._g2_contract` is used so the ``data`` property of
    this route is described exactly as every other property write point in the package describes one
    (value type, getter, Java signature, allowed values).  When the build publishes no allowed-value
    set, the engine's own message is read directly and kept - a missing metadata is recorded, never
    guessed at.
    """
    probe: dict[str, Any] = {"name": name}

    def on_probe_error(exc: Exception, method: str) -> None:
        _preserve_worker_unknown(exc, f"property metadata {method}")

    try:
        from ._g2_contract import property_schema_from_engine

        probe = dict(property_schema_from_engine(
            feature, name, on_probe_error=on_probe_error
        ))
    except BaseException as exc:  # noqa: BLE001 - metadata is evidence, never a hard dependency
        _preserve_worker_unknown(exc, f"property metadata {name}")
        if not isinstance(exc, Exception):
            raise
        probe["metadata_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    values = probe.get("allowed_values")
    if values is not None and not isinstance(values, list):
        values = [str(item) for item in _engine_list(values, f"allowed values for {name}")]
    if values is None:
        _raw, raw_error = _engine_probe(feature, "getAllowedPropertyValues", name)
        probe["allowed_values_error"] = raw_error or "the engine published no allowed-value set for this property"
    else:
        probe["allowed_values_error"] = None
    probe["allowed_values"] = values
    return probe


def _bind_evaluation_dataset(feature: Any, binding: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Set the feature's documented ``data`` property and verify the readback.

    Two documented states are set explicitly, and both are read back:

    * a **named dataset** whenever the model publishes one (``data`` = the dataset tag);
    * ``none`` - the documented data-independent value - when the engine's own dataset readback
      *proves* the model publishes no dataset at all.  The documented default is *First compatible
      dataset*; on a model without a dataset that default resolves to nothing, so the engine answers
      an empty matrix and no error (m1e W13_T006: ``value_shape [0]`` next to ``ok: true``).  This
      route sets ``none`` *instead of* that default, before the feature runs and before the engine's
      global-parameter evaluator is asked.

    Nothing is claimed without a readback: the record carries the state the route asked for
    (``data_mode``), what the engine read back, whether that matched (``bound_verified``) and, when
    it did not, the engine's own message (``bind_error``) - plus, from the engine itself
    (``getAllowedPropertyValues(String)``), which values this build allows for the property.  A
    Legacy mocks with no observable dataset identity keep the optional behavior. Once inventory
    readback establishes a dataset or proves an empty dataset list, setter and readback failures are
    fatal and the feature is not run.
    """
    if not isinstance(binding, Mapping):
        return None
    record = dict(binding)
    record.pop("inventory", None)
    binding_required = _evaluation_binding_identity(binding) is not None
    tag = binding.get("dataset")
    wanted = str(tag) if tag else _documented_data_state(binding)
    record["data_mode"] = "dataset" if tag else wanted
    if not wanted:
        # Nothing was set: either the model publishes a dataset and the tag was set above, or its
        # dataset collection could not be read - and an unproven state is never pinned to ``none``.
        record["bound"] = None
        record["bound_verified"] = None
        if not tag:
            record["data_reason"] = (
                "the engine's dataset readback does not prove that this model publishes no dataset, so "
                "the documented *First compatible dataset* default is left in place")
        if binding_required:
            raise EvaluationBindingError(
                "the engine established a result identity but no data-property value can be bound"
            )
        return record
    setter = getattr(feature, "set", None)
    if not callable(setter):
        record["bound"] = None
        record["bound_verified"] = None
        record["bind_error"] = "the evaluation feature exposes no setter for the data property"
        if binding_required:
            raise EvaluationBindingError(record["bind_error"])
        return record
    if not tag:
        record["data_citation"] = _citation_rows(_EVALUATION_DATA_CITATIONS)
    try:
        _engine_call(feature, "set", _EVALUATION_DATA_PROPERTY, wanted)
    except BaseException as exc:  # noqa: BLE001 - reported, never fatal: the default may still apply
        _preserve_worker_unknown(exc, "set(data)")
        if not isinstance(exc, Exception):
            raise
        record["bound"] = None
        record["bound_verified"] = False
        record["bind_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        if binding_required:
            raise EvaluationBindingError(
                f"the required data binding {wanted!r} could not be set: {exc}"
            ) from exc
        return record
    readback, readback_error = _engine_probe(feature, "getString", _EVALUATION_DATA_PROPERTY)
    record["bound"] = readback if isinstance(readback, str) and readback else None
    record["bound_verified"] = bool(isinstance(readback, str) and readback == wanted)
    record["bind_error"] = None if record["bound_verified"] else (
        readback_error or f"the engine read back {readback!r} instead of the requested value {wanted!r}")
    if binding_required and record["bound_verified"] is not True:
        raise EvaluationBindingError(
            f"the required data binding {wanted!r} was not verified: {record['bind_error']}"
        )
    if not tag:
        # The engine's own answer to "is ``none`` a legal ``data`` value on this build?" - read with
        # the shared property-metadata vocabulary, so the record also says which getter/Java signature
        # this property has.
        probe = _engine_property_metadata(feature, _EVALUATION_DATA_PROPERTY)
        record["data_property"] = probe
        values = probe["allowed_values"]
        record["allowed_values"] = values
        record["allowed_values_error"] = probe["allowed_values_error"]
        record["allowed_values_include_none"] = (
            _EVALUATION_DATA_NONE in values) if values is not None else None
    return record


def _expression_evaluator_candidates(model: Any, expression: str) -> list[str]:
    """The expression texts to try at the model expression evaluator, in order.

    A component variable is addressed with its component qualifier in the model expression scope,
    so the qualified spelling is tried *after* the expression as given - never instead of it, and
    only when the model has exactly one component (otherwise no single qualification is defined).
    """
    candidates = [expression]
    java = getattr(model, "java", None)
    components = None
    if java is not None:
        components, _error = _engine_probe(java, "component")
    if components is not None:
        tags, _tags_error = _engine_probe(components, "tags")
        tags = [str(tag) for tag in _engine_list(tags, "component tags")] if tags is not None else []
        if len(tags) == 1 and not expression.startswith(f"{tags[0]}."):
            candidates.append(f"{tags[0]}.{expression}")
    return candidates


def _global_parameter_scope(model: Any, container: Any, expression: str) -> dict[str, Any]:
    """What the engine's ``model.param()`` evaluator can resolve, read from the engine itself.

    ``model.param()`` is the collection of **global** model parameters (doc 4121): the evaluator
    documented for it answers for a parameter, never for a component variable, which is why every
    spelling of ``q1`` was refused with ``FlException: Unknown_model_parameter`` in the m1e run.  The
    parameter names are read back so the reply states whether the requested expression could ever be
    resolved by this leg - and the citations say which document says so.
    """
    names, names_error = _engine_probe(container, "varnames") if container is not None else (
        None, "the model expression evaluator is not reachable")
    parameter_names = [str(name) for name in _engine_list(names, "parameter names")] if names is not None else None
    return {
        "evaluator": ("model.param() - the collection of *global* model parameters; "
                      "model.param().evaluate(<param>) evaluates the value of the parameter"),
        "resolves": "global model parameters (and expressions over them) only",
        "global_parameters": parameter_names,
        "global_parameters_error": None if parameter_names is not None else names_error,
        "expression_is_global_parameter": (
            None if parameter_names is None else expression in parameter_names),
        "note": ("a component variable is not a parameter of this collection: the documented accessor "
                 "for variables is model.variable(<tag>), and this leg is therefore tried only *after* "
                 "the data-independent results route (data='none')"),
        "citations": _citation_rows(_GLOBAL_PARAMETER_EVALUATOR_CITATIONS),
    }


def _evaluate_engine_expression(model: Any, expression: str) -> tuple[Any, dict[str, Any]]:
    """Evaluate a data-independent expression with the engine's own documented evaluator.

    ``ParamBase`` documents ``double evaluate(String expression)`` ("Evaluates an expression,
    including functions, parameters and units") together with ``evaluateComplex``; the Application
    Programming Guide's "Accessing a Global Parameter" section uses exactly
    ``model.param().evaluate("L")``.

    Scope (m1e W13_T006): that collection holds the **global model parameters** (doc 4121), so this
    leg can only ever answer for a global parameter or an expression over them - a component variable
    such as ``q1`` is refused by the engine itself (``FlException: Unknown_model_parameter``).  It is
    therefore the *last* leg of the chain: the results route is asked first, with the documented
    ``data`` state set explicitly, and this leg only when that route read no values at all.  Whatever
    the engine answers - the value or its own refusal message - is recorded per attempt, together with
    the read-back scope above; nothing is computed in Python.
    """
    record: dict[str, Any] = {
        "route": "engine:model.param().evaluate",
        "reason": ("the results-node route published no value; the model expression evaluator is the "
                   "engine's own documented evaluator for the expressions that need no solution data, "
                   "and it resolves the *global* model parameters (doc 4121)"),
        "attempts": [],
        "dataset": None,
        "solution": None,
    }
    java = getattr(model, "java", None)
    container = None
    container_error = "the model handle exposes no java accessor"
    if java is not None:
        container, container_error = _engine_probe(java, "param")
    record["scope"] = _global_parameter_scope(model, container, expression)
    if container is None:
        record["refused"] = f"the model expression evaluator is not reachable ({container_error})"
        for text in _expression_evaluator_candidates(model, expression):
            record["attempts"].append({"expression": text, "ok": False, "error": record["refused"]})
        return None, record
    value: Any = None
    for text in _expression_evaluator_candidates(model, expression):
        real, real_error = _engine_probe(container, "evaluate", text)
        if real_error is None and isinstance(real, (int, float)) and not isinstance(real, bool):
            real = _finite_float(real, label="model.param().evaluate")
            record["attempts"].append({"expression": text, "call": "evaluate", "ok": True,
                                       "value": real})
            record["evaluated_expression"] = text
            record["engine_call"] = "model.param().evaluate(String)"
            return real, record
        complex_value, complex_error = _engine_probe(container, "evaluateComplex", text)
        if (complex_error is None and isinstance(complex_value, (list, tuple))
                and len(complex_value) == 2):
            real_part, imag_part = complex_value
            real_part = _finite_float(real_part, label="model.param().evaluateComplex real component")
            imag_part = _finite_float(imag_part, label="model.param().evaluateComplex imaginary component")
            record["attempts"].append({"expression": text, "call": "evaluateComplex", "ok": True,
                                       "value": {"real": real_part, "imag": imag_part}})
            record["evaluated_expression"] = text
            record["engine_call"] = "model.param().evaluateComplex(String)"
            return {"real": real_part, "imag": imag_part}, record
        record["attempts"].append({"expression": text, "ok": False, "evaluate_error": real_error,
                                   "evaluateComplex_error": complex_error})
        if value is None:
            value = real if real is not None else complex_value
    record["refused"] = ("the engine's expression evaluator refused every spelling of this expression: "
                         "it resolves the collection of *global* model parameters, so a component "
                         "variable is never resolvable here (see scope.expression_is_global_parameter); "
                         "its own message is recorded per attempt")
    return None, record


def _configure_eval(feature: Any, expression: str, time_point: str,
                    binding: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    _engine_call(feature, "set", "expr", [expression])
    # Eval lacks looplevelinput; stationary datasets have no loop level.
    # Fetch the API's complete shape and select the solution axis explicitly.
    # C04: when the model publishes a dataset, the feature is bound to it *by name* and the
    # readback is recorded, so the reply can say which dataset/solution the value belongs to.
    return _bind_evaluation_dataset(feature, binding)


def _capture_evaluation_source_refs(model: Any, binding: Mapping[str, Any]) -> dict[str, Any]:
    """Retain the first observable source identity for this whole tool operation."""
    refs: dict[str, Any] = {
        "dataset": None, "dataset_tag": None, "solution": None, "solution_tag": None,
    }
    anchor = _EVALUATION_SOURCE_ANCHOR.get()
    try:
        identity = _evaluation_binding_identity(binding)
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        if isinstance(anchor, dict) and anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                "the operation's first dataset/solution binding became incomplete"
            ) from exc
        raise
    observed_identity = (
        _OPAQUE_EVALUATION_SOURCE_IDENTITY if identity is None else identity
    )
    if isinstance(anchor, dict):
        anchored_identity = anchor.get("identity")
        if anchored_identity is not None and anchored_identity != observed_identity:
            raise EvaluationSourceDriftError(
                "the evaluation batch changed its first dataset/solution identity"
            )
    if identity is None:
        if isinstance(anchor, dict) and anchor.get("identity") is None:
            anchor["identity"] = _OPAQUE_EVALUATION_SOURCE_IDENTITY
            anchor["entity_refs"] = None
        return refs
    if identity == ("none",):
        if isinstance(anchor, dict):
            anchored_identity = anchor.get("identity")
            if anchored_identity is None:
                anchor["identity"] = identity
                anchor["entity_refs"] = dict(refs)
            elif anchored_identity != identity:
                raise EvaluationSourceDriftError(
                    "the evaluation batch changed its first bound dataset/solution identity"
                )
        return refs
    if identity[0] != "dataset":
        if (isinstance(anchor, dict) and anchor.get("identity") is not None
                and anchor.get("identity") != identity):
            raise EvaluationSourceDriftError(
                "the evaluation batch no longer has its first bound dataset/solution identity"
            )
        return refs
    dataset_tag = binding.get("dataset")
    solution_tag = binding.get("solution")
    if not isinstance(dataset_tag, str) or not dataset_tag or not isinstance(solution_tag, str) or not solution_tag:
        raise EvaluationBindingError("the selected dataset/solution tags are incomplete")
    source_was_anchored = (
        isinstance(anchor, dict) and anchor.get("identity") is not None
    )
    try:
        dataset = _resolve_model_result_entity(model, "dataset", dataset_tag)
        solution = _resolve_model_result_entity(model, "solution", solution_tag)
        linked_solution = _engine_call(dataset, "getString", "solution")
    except EvaluationStateUnknownError:
        raise
    except BaseException as exc:
        _preserve_worker_unknown(exc, "evaluation source identity capture")
        if not isinstance(exc, Exception):
            raise
        if source_was_anchored:
            raise EvaluationSourceDriftError(
                "the operation's first dataset/solution could not be re-resolved for an item"
            ) from exc
        raise
    if not isinstance(linked_solution, str) or linked_solution != solution_tag:
        if source_was_anchored:
            raise EvaluationSourceDriftError(
                "the operation's first dataset/solution link changed before an item"
            )
        raise EvaluationBindingError(
            f"dataset {dataset_tag!r} did not retain its selected solution link"
        )
    refs.update({
        "dataset": dataset,
        "dataset_tag": dataset_tag,
        "solution": solution,
        "solution_tag": solution_tag,
    })
    if not isinstance(anchor, dict):
        return refs

    if anchor.get("identity") is None:
        # Re-resolve the complete pair before establishing the operation anchor;
        # same-tag changes during this first capture are not a valid baseline.
        try:
            _guard_evaluation_entity_refs(
                model, refs, "first_batch_source_capture", include_feature=False
            )
            linked_solution = _engine_call(dataset, "getString", "solution")
            if not isinstance(linked_solution, str) or linked_solution != solution_tag:
                raise EvaluationBindingError("the first dataset/solution link changed during capture")
        except EvaluationStateUnknownError:
            raise
        except EvaluationBindingError as exc:
            raise EvaluationSourceDriftError(
                "the first dataset/solution identity could not be captured consistently"
            ) from exc
        anchor["identity"] = identity
        anchor["entity_refs"] = dict(refs)
        return refs

    anchored_identity = anchor.get("identity")
    anchored_refs = anchor.get("entity_refs")
    if identity != anchored_identity or not isinstance(anchored_refs, Mapping):
        raise EvaluationSourceDriftError(
            "the evaluation batch changed its dataset/solution tags after the first bound item"
        )
    try:
        same_dataset = _same_engine_entity(
            anchored_refs.get("dataset"), dataset, "dataset", "batch_item_capture"
        )
        same_solution = _same_engine_entity(
            anchored_refs.get("solution"), solution, "solution", "batch_item_capture"
        )
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        raise EvaluationSourceDriftError(
            "the evaluation batch could not revalidate its first dataset/solution entities"
        ) from exc
    if not same_dataset or not same_solution:
        raise EvaluationSourceDriftError(
            "the evaluation batch replaced its first dataset or solution entity"
        )
    try:
        _guard_evaluation_entity_refs(
            model, anchored_refs, "batch_item_capture", include_feature=False
        )
        linked_solution = _engine_call(anchored_refs["dataset"], "getString", "solution")
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        raise EvaluationSourceDriftError(
            "the evaluation batch changed its first dataset/solution binding before an item"
        ) from exc
    if not isinstance(linked_solution, str) or linked_solution != anchored_identity[2]:
        raise EvaluationSourceDriftError(
            "the first dataset changed its selected solution link during the evaluation batch"
        )
    # Reuse the first item's opaque handles. They remain internal and are never
    # copied into provenance or the public JSON response.
    return dict(anchored_refs)


def _capture_evaluation_entity_refs(
    model: Any,
    source_refs: Mapping[str, Any],
    feature: Any,
    feature_tag: str,
) -> dict[str, Any]:
    """Retain this temporary feature's original handle alongside the selected source handles."""
    if not isinstance(feature_tag, str) or not feature_tag:
        raise EvaluationBindingError("the temporary numerical feature tag is unavailable")
    try:
        current_feature = _resolve_model_result_entity(model, "feature", feature_tag)
        same_feature = _same_engine_entity(
            feature, current_feature, "numerical feature", "initial_capture"
        )
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        raise EvaluationFeatureIdentityError(
            f"numerical feature {feature_tag!r} identity was unresolved during initial capture"
        ) from exc
    if not same_feature:
        raise EvaluationFeatureIdentityError(
            f"numerical feature {feature_tag!r} changed during initial capture"
        )
    refs = dict(source_refs)
    refs["feature"] = feature
    refs["feature_tag"] = feature_tag
    return refs


def _guard_evaluation_entity_refs(
    model: Any,
    entity_refs: Mapping[str, Any],
    stage: str,
    *,
    include_feature: bool = True,
) -> None:
    """Re-resolve source and feature tags, then compare them with the retained handles."""
    dataset_tag = entity_refs.get("dataset_tag")
    solution_tag = entity_refs.get("solution_tag")
    if bool(dataset_tag) != bool(solution_tag):
        raise EvaluationBindingError(f"dataset/solution references are incomplete at {stage}")
    if dataset_tag:
        dataset = entity_refs.get("dataset")
        solution = entity_refs.get("solution")
        if dataset is None or solution is None:
            raise EvaluationBindingError(f"dataset/solution identity was not captured before {stage}")
        try:
            current_dataset = _resolve_model_result_entity(model, "dataset", str(dataset_tag))
            current_solution = _resolve_model_result_entity(model, "solution", str(solution_tag))
            if not _same_engine_entity(dataset, current_dataset, "dataset", stage):
                raise EvaluationBindingError(f"dataset entity changed at {stage}")
            if not _same_engine_entity(solution, current_solution, "solution", stage):
                raise EvaluationBindingError(f"solution entity changed at {stage}")
        except EvaluationStateUnknownError:
            raise
        except EvaluationBindingError as exc:
            anchor = _EVALUATION_SOURCE_ANCHOR.get()
            if isinstance(anchor, dict) and anchor.get("identity") is not None:
                raise EvaluationSourceDriftError(
                    f"the operation's first dataset/solution identity changed or became unverifiable at {stage}"
                ) from exc
            raise
    if include_feature and entity_refs.get("feature_tag"):
        feature = entity_refs.get("feature")
        if feature is None:
            raise EvaluationFeatureIdentityError(
                f"numerical feature identity was not captured before {stage}"
            )
        try:
            current_feature = _resolve_model_result_entity(
                model, "feature", str(entity_refs["feature_tag"])
            )
            same_feature = _same_engine_entity(
                feature, current_feature, "numerical feature", stage
            )
        except EvaluationStateUnknownError:
            raise
        except EvaluationBindingError as exc:
            raise EvaluationFeatureIdentityError(
                f"numerical feature identity was unresolved at {stage}"
            ) from exc
        if not same_feature:
            raise EvaluationFeatureIdentityError(
                f"numerical feature entity changed at {stage}"
            )


def _guard_evaluation_operation_source(
    model: Any,
    binding: Mapping[str, Any] | None = None,
    stage: str = "after_item_cleanup",
) -> Mapping[str, Any] | None:
    """Recheck the operation's anchored source after a complete item cleanup."""
    anchor = _EVALUATION_SOURCE_ANCHOR.get()
    if not isinstance(anchor, dict) or anchor.get("identity") is None:
        return None

    identity = anchor.get("identity")
    refs = anchor.get("entity_refs")
    if identity == _OPAQUE_EVALUATION_SOURCE_IDENTITY:
        try:
            current_binding = binding if isinstance(binding, Mapping) else _evaluation_binding(model)
            if _evaluation_binding_identity(current_binding) is not None:
                raise EvaluationSourceDriftError(
                    f"the operation's previously opaque dataset/solution identity became observable at {stage}"
                )
        except EvaluationStateUnknownError:
            raise
        except BaseException as exc:
            _preserve_worker_unknown(exc, f"evaluation source validation {stage}")
            if not isinstance(exc, Exception):
                raise
            if isinstance(exc, EvaluationSourceDriftError):
                raise
            raise EvaluationSourceDriftError(
                f"the operation's opaque dataset/solution state could not be revalidated at {stage}"
            ) from exc
        return current_binding

    if identity == ("none",):
        try:
            current_binding = binding if isinstance(binding, Mapping) else _evaluation_binding(model)
            if _evaluation_binding_identity(current_binding) != identity:
                raise EvaluationSourceDriftError(
                    f"the operation's dataset/solution tags changed or became readable at {stage}"
                )
        except EvaluationStateUnknownError:
            raise
        except BaseException as exc:
            _preserve_worker_unknown(exc, f"evaluation source validation {stage}")
            if not isinstance(exc, Exception):
                raise
            if isinstance(exc, EvaluationSourceDriftError):
                raise
            raise EvaluationSourceDriftError(
                f"the operation's unbound dataset/solution state could not be revalidated at {stage}"
            ) from exc
        return current_binding

    if (not isinstance(identity, tuple) or len(identity) != 3
            or identity[0] != "dataset"
            or not isinstance(refs, Mapping)
            or refs.get("dataset_tag") != identity[1]
            or refs.get("solution_tag") != identity[2]
            or refs.get("dataset") is None
            or refs.get("solution") is None):
        raise EvaluationSourceDriftError(
            f"the operation's anchored dataset/solution references are incomplete at {stage}"
        )

    try:
        current_binding = binding if isinstance(binding, Mapping) else _evaluation_binding(model)
        current_identity = _evaluation_binding_identity(current_binding)
        if current_identity != identity:
            raise EvaluationSourceDriftError(
                f"the operation's dataset/solution tags changed or became unreadable at {stage}"
            )
        _guard_evaluation_entity_refs(model, refs, stage, include_feature=False)
        linked_solution = _engine_call(refs["dataset"], "getString", "solution")
    except EvaluationStateUnknownError:
        raise
    except BaseException as exc:
        _preserve_worker_unknown(exc, f"evaluation source validation {stage}")
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, EvaluationSourceDriftError):
            raise
        raise EvaluationSourceDriftError(
            f"the operation's dataset/solution source could not be revalidated at {stage}"
        ) from exc

    if not isinstance(linked_solution, str) or linked_solution != identity[2]:
        raise EvaluationSourceDriftError(
            f"the operation's dataset-to-solution link changed at {stage}"
        )
    return current_binding


def _guard_evaluation_binding(
    model: Any,
    feature: Any | None,
    binding: Mapping[str, Any],
    bound: Mapping[str, Any] | None,
    expected_identity: tuple[str, ...] | None,
    stage: str,
    *,
    entity_refs: Mapping[str, Any] | None = None,
) -> None:
    """Require the engine and feature to retain the source selected before evaluation."""
    operation_anchor = _EVALUATION_SOURCE_ANCHOR.get()
    observed_expected_identity = (
        _OPAQUE_EVALUATION_SOURCE_IDENTITY if expected_identity is None else expected_identity
    )
    if (isinstance(operation_anchor, dict)
            and operation_anchor.get("identity") is not None
            and observed_expected_identity != operation_anchor.get("identity")):
        raise EvaluationSourceDriftError(
            f"the evaluation item no longer uses the operation's first dataset/solution at {stage}"
        )
    if expected_identity is None:
        # Legacy mocks may remain opaque, but their initial state is not evidence
        # that the source is unbound. A later observable identity is drift.
        try:
            current = _evaluation_binding(model)
            current_identity = _evaluation_binding_identity(current)
        except EvaluationStateUnknownError:
            raise
        except EvaluationBindingError as exc:
            if isinstance(operation_anchor, dict) and operation_anchor.get("identity") is not None:
                raise EvaluationSourceDriftError(
                    f"the operation's opaque dataset/solution identity changed at {stage}"
                ) from exc
            raise
        if current_identity is not None:
            if (isinstance(operation_anchor, dict)
                    and operation_anchor.get("identity") == _OPAQUE_EVALUATION_SOURCE_IDENTITY):
                raise EvaluationSourceDriftError(
                    f"the operation's previously opaque dataset/solution identity became observable at {stage}"
                )
            raise EvaluationBindingError(
                f"dataset identity became observable at {stage}; the original source was unknown"
            )
        if entity_refs is not None:
            _guard_evaluation_entity_refs(model, entity_refs, stage)
        if feature is not None:
            actual, error = _engine_probe(feature, "getString", _EVALUATION_DATA_PROPERTY)
            missing = "getString() is not exposed by this engine handle"
            if error and error != missing:
                raise EvaluationBindingError(f"feature data readback failed at {stage}: {error}")
            if actual is not None and (not isinstance(actual, str) or actual):
                raise EvaluationBindingError(
                    f"feature data binding {actual!r} is not supported by an observable dataset/solution at {stage}"
                )
        return

    try:
        current = _evaluation_binding(model)
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        if isinstance(operation_anchor, dict) and operation_anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                f"the operation's first dataset/solution could not be revalidated at {stage}"
            ) from exc
        raise
    try:
        current_identity = _evaluation_binding_identity(current)
    except EvaluationStateUnknownError:
        raise
    except EvaluationBindingError as exc:
        if isinstance(operation_anchor, dict) and operation_anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                f"the operation's first dataset/solution became incomplete at {stage}"
            ) from exc
        raise
    original_inventory = binding.get("inventory")
    current_inventory = current.get("inventory")
    original_readback = original_inventory.get("readback", {}) if isinstance(original_inventory, Mapping) else {}
    current_readback = current_inventory.get("readback", {}) if isinstance(current_inventory, Mapping) else {}
    if "solution_tags" in original_readback and "solution_tags" not in current_readback:
        if isinstance(operation_anchor, dict) and operation_anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                f"the operation's first solution inventory became unreadable at {stage}"
            )
        raise EvaluationBindingError(f"solution inventory became unreadable at {stage}")
    if current_identity != expected_identity:
        if isinstance(operation_anchor, dict) and operation_anchor.get("identity") is not None:
            raise EvaluationSourceDriftError(
                f"the operation's first dataset/solution changed at {stage}"
            )
        raise EvaluationBindingError(
            f"dataset/solution identity changed at {stage}: expected {expected_identity!r}, "
            f"observed {current_identity!r}"
        )
    if entity_refs is not None:
        _guard_evaluation_entity_refs(model, entity_refs, stage)
    if feature is None:
        return
    if not isinstance(bound, Mapping) or bound.get("bound_verified") is not True:
        raise EvaluationBindingError(f"feature data binding was not verified before {stage}")
    actual, error = _engine_probe(feature, "getString", _EVALUATION_DATA_PROPERTY)
    expected_data = bound.get("bound")
    if not isinstance(actual, str) or actual != expected_data:
        raise EvaluationBindingError(
            f"feature data binding changed at {stage}: expected {expected_data!r}, "
            f"observed {actual!r}" + (f" ({error})" if error else "")
        )


def _guarded_feature_run(
    model: Any,
    feature: Any,
    binding: Mapping[str, Any],
    bound: Mapping[str, Any] | None,
    expected_identity: tuple[str, ...] | None,
    entity_refs: Mapping[str, Any] | None = None,
) -> None:
    _guard_evaluation_binding(
        model, feature, binding, bound, expected_identity, "before_run", entity_refs=entity_refs
    )
    try:
        _engine_call(feature, "run")
    except BaseException as exc:
        _preserve_worker_unknown(exc, "run")
        if not isinstance(exc, Exception):
            raise
        _guard_evaluation_binding(
            model, feature, binding, bound, expected_identity, "after_run_failure",
            entity_refs=entity_refs,
        )
        raise
    _guard_evaluation_binding(
        model, feature, binding, bound, expected_identity, "after_run", entity_refs=entity_refs
    )


def _eval_engine_calls(data_value: Any = None, *, reader: str = "getReal") -> list[str]:
    """The engine calls one evaluation leg makes, including its ``data`` property write.

    ``data_value`` is what the feature's documented ``data`` property carries when the leg runs
    (a dataset tag, ``none``, or ``None`` when nothing was set).
    """
    calls = ["result().numerical(<owned tag>).set('expr', ...)"]
    if data_value:
        calls.append(f"result().numerical(<owned tag>).set('{_EVALUATION_DATA_PROPERTY}', '{data_value}')")
    calls.append("result().numerical(<owned tag>).run()")
    calls.append(f"result().numerical(<owned tag>).{reader}()")
    return calls


def _evaluate_expression_safely(model: Any, expression: str, time_point: str = "last",
                                provenance: dict[str, Any] | None = None) -> Any:
    """Evaluate via owned result nodes, never MPh ``model.evaluate``.

    MPh 1.4 can leak result nodes on both successful and failing evaluation.
    The returned Java result is deliberately kept intact (rather than sliced)
    so this safety fix does not silently discard time/result dimensions.

    ``provenance`` is the C04 sink: when a caller passes one, this function records which engine
    route produced the value, the dataset/solution it was bound to and how the binding was
    verified.  That sink selects the diagnosing chain, which has three legs:

    1. the owned ``EvalGlobal`` node, with its documented ``data`` property **set explicitly** - to
       the named dataset when the model publishes one, otherwise to the documented ``none`` value
       (doc 4454).  On a model that publishes no dataset the documented default (*First compatible
       dataset*) resolves to nothing and the read is empty without an error (m1e W13_T006:
       ``value_shape [0]``), so the data-independent state is stated instead of assumed;
    2. the engine's own global-parameter evaluator (``model.param().evaluate``) - only when leg 1
       read no value at all, and only meaningful for the *global* model parameters (doc 4121): a
       component variable is refused by the engine there and the refusal is kept verbatim;
    3. a truthful failure - an empty read is reported with the route it took, the data state it ran
       in and every engine message, and is never published as a value.

    A caller without a provenance sink still uses the same guarded source binding; only diagnostic
    recording is omitted.
    """
    record = provenance if isinstance(provenance, dict) else None
    binding: Mapping[str, Any] | None = None
    feature_binding: Mapping[str, Any] | None = None
    binding_identity: tuple[str, ...] | None = None
    source_refs: dict[str, Any] | None = None
    entity_refs: dict[str, Any] | None = None
    try:
        feature_tag_out: list[str] = []
        with _temporary_numerical_feature(
            model, "EvalGlobal", feature_tag_out=feature_tag_out
        ) as feature:
            binding = _evaluation_binding(model)
            binding_identity = _evaluation_binding_identity(binding)
            source_refs = _capture_evaluation_source_refs(model, binding)
            entity_refs = _capture_evaluation_entity_refs(
                model, source_refs, feature, feature_tag_out[0] if feature_tag_out else ""
            )
            inventory = binding.get("inventory")
            feature_binding = _configure_eval(feature, expression, time_point, binding)
            _guarded_feature_run(
                model, feature, binding, feature_binding, binding_identity, entity_refs
            )
            guard = lambda stage: _guard_evaluation_binding(
                model, feature, binding, feature_binding, binding_identity, stage,
                entity_refs=entity_refs,
            )
            value = _select_inner(
                _feature_value(
                    feature, guard=guard,
                ),
                time_point,
            )
            _guard_evaluation_binding(
                model, feature, binding, feature_binding, binding_identity,
                "after_numeric_read", entity_refs=entity_refs,
            )
            datum = feature_binding if isinstance(feature_binding, Mapping) else {}
            data_value = datum.get("bound")
            data_mode = datum.get("data_mode")
            if record is not None:
                record["route"] = "results:EvalGlobal"
                record["result_source"] = "getReal"
                record["data_mode"] = data_mode
                record["engine_calls"] = _eval_engine_calls(data_value)
                record["attempts"] = [{"route": "results:EvalGlobal", "data": data_value, "ok": True,
                                       "value_shape": _value_shape(value)}]
                record["dataset"] = binding.get("dataset")
                record["solution"] = binding.get("solution")
                if isinstance(feature_binding, Mapping):
                    record["binding"] = dict(feature_binding)
                else:
                    record["binding"] = {
                        key: value_ for key, value_ in binding.items() if key != "inventory"
                    }
                record["dataset_inventory"] = inventory
            if record is None or not _value_is_empty(value):
                return value
            if _value_is_empty(value):
                for candidate in _expression_evaluator_candidates(model, expression)[1:]:
                    try:
                        _guard_evaluation_binding(
                            model, feature, binding, feature_binding, binding_identity,
                            "before_candidate_expression", entity_refs=entity_refs,
                        )
                        _engine_call(feature, "set", "expr", [candidate])
                        _guard_evaluation_binding(
                            model, feature, binding, feature_binding, binding_identity,
                            "after_candidate_expression", entity_refs=entity_refs,
                        )
                        _guarded_feature_run(
                            model, feature, binding, feature_binding, binding_identity,
                            entity_refs,
                        )
                        candidate_value = _select_inner(
                            _feature_value(
                                feature,
                                guard=lambda stage: _guard_evaluation_binding(
                                    model, feature, binding, feature_binding,
                                    binding_identity, stage, entity_refs=entity_refs,
                                ),
                            ),
                            time_point,
                        )
                        _guard_evaluation_binding(
                            model, feature, binding, feature_binding, binding_identity,
                            "after_candidate_numeric_read", entity_refs=entity_refs,
                        )
                        if not _value_is_empty(candidate_value):
                            value = candidate_value
                            if record is not None:
                                record["evaluated_expression"] = candidate
                                record["attempts"].append({
                                    "route": "results:EvalGlobal",
                                    "expression": candidate,
                                    "data": data_value,
                                    "ok": True,
                                    "value_shape": _value_shape(value),
                                })
                            return value
                    except (NumericalCleanupError, EvaluationBindingError, EvaluationResultError):
                        raise
                    except Exception:
                        pass
            # The results route answered with no values at all (an empty matrix, no error) although its
            # documented ``data`` property was set *before* it ran - to the named dataset, or to the
            # documented ``none`` state when the model publishes no dataset (the state m1e W13_T006 was
            # missing: the feature kept the *First compatible dataset* default and read nothing).  A
            # constant, a parameter or a variable does not need solution data, so the engine's own
            # documented evaluator is asked next; its scope says it resolves the *global* model
            # parameters only, and the results-route attempt is kept either way.
            _guard_evaluation_binding(
                model, feature, binding, feature_binding, binding_identity,
                "before_parameter_fallback", entity_refs=entity_refs,
            )
            fallback_value, fallback = _evaluate_engine_expression(model, expression)
            _guard_evaluation_binding(
                model, feature, binding, feature_binding, binding_identity,
                "after_parameter_fallback", entity_refs=entity_refs,
            )
            record["attempts"].append({key: value_ for key, value_ in fallback.items()
                                       if key not in {"attempts", "reason", "scope", "citations"}})
            if isinstance(fallback.get("attempts"), list) and fallback["attempts"]:
                record["expression_evaluator_attempts"] = fallback["attempts"]
                first = fallback["attempts"][0]
                record["attempts"][-1].setdefault("error", first.get("evaluate_error") or first.get("error"))
            record["expression_evaluator"] = fallback
            if fallback_value is not None:
                record["route"] = fallback["route"]
                record["result_source"] = fallback.get("engine_call")
                record["dataset"] = None
                record["solution"] = None
                record["shape"] = _value_shape(fallback_value)
                record["evaluated_expression"] = fallback.get("evaluated_expression")
                return fallback_value
            record["empty_results_read"] = {
                "reason": ("the results-node route returned no value at all for this expression in its "
                           "documented data state (see ``data``), and the model expression evaluator - "
                           "which resolves the *global* model parameters only - did not answer either; "
                           "see expression_evaluator"),
                "route": "results:EvalGlobal",
                "data": data_value,
                "data_mode": data_mode,
                "dataset": datum.get("dataset"),
                "solution": datum.get("solution"),
                "result_shape": _value_shape(value),
                "citations": datum.get("data_citation") or _citation_rows(_EVALUATION_DATA_CITATIONS),
            }
            return value
    except NumericalCleanupError:
        raise
    except (EvaluationBindingError, EvaluationResultError):
        raise
    except Exception as global_exc:
        _preserve_worker_unknown(global_exc, "EvalGlobal")
        if binding is not None:
            _guard_evaluation_binding(
                model, None, binding, feature_binding, binding_identity,
                "before_eval_fallback", entity_refs=source_refs,
            )
        # EvalGlobal is insufficient for spatial fields. Eval/getData is an
        # owned fallback and its independent failure is retained for diagnosis.
        datum: dict[str, Any] = {}
        try:
            fallback_feature_tag_out: list[str] = []
            with _temporary_numerical_feature(
                model, "Eval", feature_tag_out=fallback_feature_tag_out
            ) as feature:
                fallback_binding = binding if binding is not None else _evaluation_binding(model)
                fallback_identity = _evaluation_binding_identity(fallback_binding)
                fallback_source_refs = source_refs or _capture_evaluation_source_refs(
                    model, fallback_binding
                )
                fallback_entity_refs = _capture_evaluation_entity_refs(
                    model, fallback_source_refs, feature,
                    fallback_feature_tag_out[0] if fallback_feature_tag_out else "",
                )
                inventory = fallback_binding.get("inventory")
                fallback_feature_binding = _configure_eval(
                    feature, expression, time_point, fallback_binding
                )
                _guarded_feature_run(
                    model, feature, fallback_binding, fallback_feature_binding,
                    fallback_identity, fallback_entity_refs,
                )
                value = _select_inner(
                    _feature_value(
                        feature,
                        data_fallback=True,
                        guard=lambda stage: _guard_evaluation_binding(
                            model, feature, fallback_binding, fallback_feature_binding,
                            fallback_identity, stage, entity_refs=fallback_entity_refs,
                        ),
                    ),
                    time_point,
                )
                _guard_evaluation_binding(
                    model, feature, fallback_binding, fallback_feature_binding,
                    fallback_identity, "after_numeric_read", entity_refs=fallback_entity_refs,
                )
                datum = (fallback_feature_binding
                         if isinstance(fallback_feature_binding, Mapping) else {})
                if record is not None:
                    record["route"] = "results:Eval(getData)"
                    record["result_source"] = "getData"
                    record["data_mode"] = datum.get("data_mode")
                    record["engine_calls"] = _eval_engine_calls(datum.get("bound"), reader="getData")
                    record.setdefault("attempts", []).append(
                        {"route": "results:Eval(getData)", "data": datum.get("bound"), "ok": True,
                         "value_shape": _value_shape(value)})
                    record["dataset"] = fallback_binding.get("dataset")
                    record["solution"] = fallback_binding.get("solution")
                    record["binding"] = dict(datum)
                    record["dataset_inventory"] = inventory
                return value
        except (NumericalCleanupError, EvaluationBindingError, EvaluationResultError):
            raise
        except Exception as eval_exc:
            _preserve_worker_unknown(eval_exc, "Eval fallback")
            if record is not None:
                data_value = datum.get("bound") if isinstance(datum, Mapping) else None
                record.setdefault("attempts", []).append(
                    {"route": "results:EvalGlobal", "data": data_value, "ok": False,
                     "error": str(global_exc)[:400]})
                record.setdefault("attempts", []).append(
                    {"route": "results:Eval(getData)", "ok": False, "error": str(eval_exc)[:400]})
            raise RuntimeError(f"EvalGlobal failed: {global_exc}; Eval/getData fallback failed: {eval_exc}") from eval_exc


def _evaluate_named_expressions(model: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each expression entry must be an object.")
        name = str(item.get("name", "")).strip()
        expression = str(item.get("expression", "")).strip()
        if not name:
            raise ValueError("Expression name is required.")
        if not expression:
            raise ValueError(f'Expression is required for "{name}".')
        row: dict[str, Any] = {"name": name, "expression": expression}
        try:
            raw = _evaluate_expression_safely(model, expression)
            value = _coerce_eval_value(raw)
            row["value"] = value
            row["last_value"] = _coerce_eval_value(_last_scalar(value))
            row["ok"] = True
        except Exception as exc:
            _preserve_worker_unknown(exc, "named expression evaluation")
            row["ok"] = False
            row["error"] = str(exc)
        results.append(row)
    return results


def _numeric_result(
    name: str,
    expression: str,
    value: Any = None,
    *,
    ok: bool = True,
    error: str = "",
    error_code: str = "",
) -> dict[str, Any]:
    row: dict[str, Any] = {"name": name, "expression": expression, "ok": ok}
    if ok:
        row["value"] = value
        row["last_value"] = _coerce_eval_value(_last_scalar(value))
    else:
        row["error"] = error or "NA"
        if error_code:
            row["error_code"] = error_code
    return row


# ---------------------------------------------------------------------------
# Core metrics helpers
# ---------------------------------------------------------------------------
def _find_initialized_solution_tag(model: Any) -> str:
    solutions = _engine_call(model.java, "sol")
    for tag in _engine_list(_engine_call(solutions, "tags"), "solution tags"):
        tag_str = str(tag)
        try:
            solution = _engine_call(model.java, "sol", tag_str)
            if _engine_call(solution, "isInitialized"):
                return tag_str
        except Exception as exc:
            _preserve_worker_unknown(exc, "solution initialization read")
            continue
    return ""


def _read_last_time_day(model: Any, sol_tag: str) -> float | None:
    if not sol_tag:
        return None
    try:
        values = model.java.sol(sol_tag).getPVals()
        if values is not None and len(values) > 0:
            last_value = float(values[-1])
            return last_value / 86400.0 if abs(last_value) > 1e3 else last_value
    except Exception:
        return None
    return None


def _eval_global_last(model: Any, expression: str) -> float | None:
    try:
        return float(_last_scalar(_evaluate_expression_safely(model, expression, "last")))
    except (NumericalCleanupError, EvaluationBindingError, EvaluationResultError):
        raise
    except Exception as exc:
        _preserve_worker_unknown(exc, "global last evaluation")
        return None


def _eval_domain_average_last(model: Any, expression: str, domains: list[int]) -> float | None:
    try:
        with _temporary_numerical_feature(model, "IntSurface") as feature:
            feature.selection().geom("geom1", 2)
            feature.selection().set(domains)
            feature.set("intvolume", True)
            feature.set("expr", [expression, "1"])
            feature.set("looplevelinput", ["last"])
            feature.run()
            values = feature.getReal()
            return float(values[0][0] / values[1][0])
    except Exception:
        return None


def _eval_boundary_average_last(model: Any, expression: str, boundaries: list[int]) -> float | None:
    try:
        with _temporary_numerical_feature(model, "IntLine") as feature:
            feature.selection().geom("geom1", 1)
            feature.selection().set(boundaries)
            feature.set("intsurface", True)
            feature.set("expr", [expression, "1"])
            feature.set("looplevelinput", ["last"])
            feature.run()
            values = feature.getReal()
            return float(values[0][0] / values[1][0])
    except Exception:
        return None


def _eval_extremum_last(model: Any, feature_type: str, expression: str, domains: list[int]) -> float | None:
    try:
        with _temporary_numerical_feature(model, feature_type) as feature:
            feature.selection().geom("geom1", 2)
            feature.selection().set(domains)
            feature.set("expr", [expression])
            feature.set("looplevelinput", ["last"])
            feature.run()
            return float(feature.getReal()[0][0])
    except Exception:
        return None


def _get_model_dimension(model: Any) -> int:
    """Read the configured dimension or an unambiguous geometry dimension.

    Physics auto-detection called methods outside the PersistentComsolWorker
    allowlist. A single component with a single geometry can instead be read
    through the allowlisted GeomSequence.getSDim(); ambiguity stays unknown.
    """
    try:
        from comsol_mcp._state import _read_workflow_state
        state = _read_workflow_state()
        dim = int(state.get("model_dimension", 0))
        if dim in (1, 2, 3):
            return dim
    except Exception:
        pass
    try:
        java = model.java
        components = _engine_list(_engine_call(_engine_call(java, "component"), "tags"), "component tags")
        if len(components) != 1:
            return 0
        component = _engine_call(java, "component", str(components[0]))
        geometries = _engine_list(_engine_call(_engine_call(component, "geom"), "tags"), "geometry tags")
        if len(geometries) != 1:
            return 0
        geometry = _engine_call(component, "geom", str(geometries[0]))
        dim = _engine_call(geometry, "getSDim")
        return dim if type(dim) is int and dim in (1, 2, 3) else 0
    except NumericalCleanupError:
        raise
    except Exception as exc:
        _preserve_worker_unknown(exc, "geometry dimension")
    return 0


def _evaluate_aggregate(
    model: Any,
    expression: str,
    aggregate: str,
    domains: list[int] | None = None,
    boundaries: list[int] | None = None,
    time_point: str = "last",
    provenance: dict[str, Any] | None = None,
) -> Any:
    """Evaluate an expression with aggregation. Returns scalar for aggregated, raw for 'none'.

    Automatically selects correct COMSOL result feature type based on model dimension:
    - 3D: domains→Volume, boundaries→Surface
    - 2D: domains→Surface, boundaries→Line
    - 1D: domains→Line, boundaries→Point
    """
    record = provenance if isinstance(provenance, dict) else None
    aggregate = (aggregate or "none").lower().strip()
    if aggregate == "none":
        if domains or boundaries:
            raise ValueError(
                "aggregate 'none' evaluates the global expression without a "
                f"selection and cannot apply domains or boundaries; got "
                f"domains={domains!r}, boundaries={boundaries!r}. Use aggregate "
                "max, min, avg, or integral to aggregate over an explicit selection."
            )
        return _evaluate_expression_safely(model, expression, time_point, record)

    # Get spatial dimension from workflow config or auto-detect
    dim = _get_model_dimension(model)
    if dim == 0:
        raise ValueError("Cannot aggregate without an explicit model dimension; configure the workflow or model geometry.")

    # Map: (dim, entity) → suffix for max/min/int
    # 3D: domains=Volume, boundaries=Surface
    # 2D: domains=Surface, boundaries=Line
    # 1D: domains=Line, boundaries=Point (rare)
    if boundaries:
        geom_dim = max(dim - 1, 1)  # boundary is (dim-1) entity
    elif domains:
        geom_dim = dim
    else:
        geom_dim = dim

    dim_suffix = {3: "Volume", 2: "Surface", 1: "Line"}.get(geom_dim, "Surface")

    # Choose correct COMSOL result feature type
    if aggregate == "max":
        if domains or boundaries:
            ftype = f"Max{dim_suffix}"
        else:
            ftype = f"Max{dim_suffix}"
    elif aggregate == "min":
        if domains or boundaries:
            ftype = f"Min{dim_suffix}"
        else:
            ftype = f"Min{dim_suffix}"
    elif aggregate == "avg":
        if domains or boundaries:
            ftype = f"Int{dim_suffix}"
        else:
            ftype = "EvalGlobal"
    elif aggregate == "integral":
        ftype = f"Int{dim_suffix}"
    else:
        raise ValueError(f'Unknown aggregate "{aggregate}". Use max, min, avg, integral, or none.')

    binding = _evaluation_binding(model)
    binding_identity = _evaluation_binding_identity(binding)
    source_refs = _capture_evaluation_source_refs(model, binding)
    feature_tag_out: list[str] = []
    with _temporary_numerical_feature(
        model, ftype, feature_tag_out=feature_tag_out
    ) as feature:
        entity_refs = _capture_evaluation_entity_refs(
            model, source_refs, feature, feature_tag_out[0] if feature_tag_out else ""
        )
        if domains:
            selection = _engine_call(feature, "selection")
            _engine_call(selection, "geom", "geom1", dim)
            _engine_call(selection, "set", domains)
        elif boundaries:
            selection = _engine_call(feature, "selection")
            _engine_call(selection, "geom", "geom1", max(dim - 1, 1))
            _engine_call(selection, "set", boundaries)
        expressions = [expression, "1"] if aggregate == "avg" and (domains or boundaries) else [expression]
        _engine_call(feature, "set", "expr", expressions)
        feature_binding = _bind_evaluation_dataset(feature, binding)
        _guarded_feature_run(
            model, feature, binding, feature_binding, binding_identity, entity_refs
        )
        values = _select_inner(
            _feature_value(
                feature,
                guard=lambda stage: _guard_evaluation_binding(
                    model, feature, binding, feature_binding, binding_identity, stage,
                    entity_refs=entity_refs,
                ),
            ),
            time_point,
        )
        if isinstance(values, dict):
            raise EvaluationResultError(
                "Complex aggregation is not supported by this legacy metric path (W17 typed complex support pending)."
            )
        if aggregate == "avg" and (domains or boundaries):
            try:
                numerator, denominator = values[0][0], values[1][0]
            except (IndexError, TypeError) as exc:
                raise EvaluationResultError("average aggregation returned an unexpected result shape") from exc
            denominator = _finite_float(denominator, label="average denominator")
            numerator = _finite_float(numerator, label="average numerator")
            if denominator == 0:
                raise EvaluationResultError("average aggregation returned a zero denominator")
            result = _finite_float(numerator / denominator, label="average aggregation")
        elif time_point == "all":
            result = values
        else:
            try:
                result = _finite_float(values[0][0], label=f"{aggregate} aggregation")
            except (IndexError, TypeError) as exc:
                raise EvaluationResultError(f"{aggregate} aggregation returned an unexpected result shape") from exc
        # The request-scoped receipt is consumed by _tools_params' immediately
        # following provenance snapshot. Its exact model identity is compared
        # there, so the public binding cannot silently drift after the numeric read.
        _guard_evaluation_binding(
            model, feature, binding, feature_binding, binding_identity, "after_numeric_read",
            entity_refs=entity_refs,
        )
        _record_aggregate_binding_receipt(model, binding, feature_binding, entity_refs)
        if record is not None:
            data_value = (
                feature_binding.get("bound")
                if isinstance(feature_binding, Mapping)
                else None
            )
            data_mode = (
                feature_binding.get("data_mode")
                if isinstance(feature_binding, Mapping)
                else None
            )
            route = f"results:aggregate:{aggregate}"
            record.update({
                "route": route,
                "result_source": "getReal",
                "data_mode": data_mode,
                "engine_calls": _eval_engine_calls(data_value),
                "attempts": [{
                    "route": route,
                    "data": data_value,
                    "ok": True,
                    "value_shape": _value_shape(values),
                }],
                "dataset": binding.get("dataset"),
                "solution": binding.get("solution"),
                "binding": (
                    dict(feature_binding)
                    if isinstance(feature_binding, Mapping)
                    else {key: value_ for key, value_ in binding.items()
                          if key != "inventory"}
                ),
                "dataset_inventory": binding.get("inventory"),
                "aggregate": aggregate,
                "time_point": time_point,
            })
        return result


# ---------------------------------------------------------------------------
# Model tree
# ---------------------------------------------------------------------------
def _model_tree_data(
    model: Any,
    *,
    on_probe_error: Callable[[Exception, str], None] | None = None,
) -> dict[str, Any]:
    from comsol_mcp._state import _safe_model_label, _safe_model_path
    java = model.java
    components = [str(tag) for tag in java.component().tags()]
    component_details = []
    for component in components:
        comp = java.component(component)
        component_details.append(
            {
                "tag": component,
                "geometries": [str(tag) for tag in comp.geom().tags()],
                "meshes": [str(tag) for tag in comp.mesh().tags()],
                "physics": [str(tag) for tag in comp.physics().tags()],
                "materials": [str(tag) for tag in comp.material().tags()],
            }
        )
    label = (
        _safe_model_label(model)
        if on_probe_error is None
        else _safe_model_label(model, on_probe_error=on_probe_error)
    )
    file_path = (
        _safe_model_path(model)
        if on_probe_error is None
        else _safe_model_path(model, on_probe_error=on_probe_error)
    )
    return {
        "label": label,
        "file_path": file_path,
        "components": components,
        "component_details": component_details,
        "parameters": [str(name) for name in java.param().varnames()],
        "studies": [str(tag) for tag in java.study().tags()],
        "solutions": [str(tag) for tag in java.sol().tags()],
        "datasets": [str(tag) for tag in java.result().dataset().tags()],
        "results": [str(tag) for tag in java.result().tags()],
    }


# ---------------------------------------------------------------------------
# Geometry feature helpers
# ---------------------------------------------------------------------------
def _normalize_properties(properties_json: str) -> list[tuple[str, list[str]]]:
    raw = str(properties_json or "").strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    items: list[dict[str, Any]]
    if isinstance(parsed, dict):
        items = []
        for name, value in parsed.items():
            if isinstance(value, list):
                items.append({"name": name, "values": [str(item) for item in value]})
            else:
                items.append({"name": name, "value": str(value)})
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("properties_json must be a JSON object or array.")

    normalized: list[tuple[str, list[str]]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each properties_json entry must be an object.")
        name = str(item.get("name", "")).strip()
        if not name:
            raise ValueError("Property name is required.")
        if "values" in item:
            values = item.get("values")
            if not isinstance(values, list):
                raise ValueError(f'Property "{name}" values must be an array.')
            normalized.append((name, [str(value) for value in values]))
        elif "value" in item:
            normalized.append((name, [str(item.get("value", ""))]))
        else:
            raise ValueError(f'Property "{name}" must include value or values.')
    return normalized


def _ensure_component_java(model: Any, component: str, dimension: int) -> dict[str, Any]:
    java = model.java
    if component not in list(java.component().tags()):
        java.component().create(component, True)
    return {"component": component, "dimension": dimension}


def _ensure_geometry_java(model: Any, component: str, geometry: str, dimension: int) -> dict[str, Any]:
    java = model.java
    if component not in list(java.component().tags()):
        java.component().create(component, True)
    if dimension <= 0:
        dimension = 2
    if geometry not in list(java.component(component).geom().tags()):
        java.component(component).geom().create(geometry, dimension)
    return {"component": component, "geometry": geometry, "dimension": dimension}


def _ensure_mesh_java(model: Any, component: str, mesh: str) -> dict[str, Any]:
    java = model.java
    if component not in list(java.component().tags()):
        java.component().create(component, True)
    if mesh not in list(java.component(component).mesh().tags()):
        java.component(component).mesh().create(mesh)
    return {"component": component, "mesh": mesh}


def _apply_feature_properties(feature: Any, properties: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    """Apply prevalidated properties without claiming setter failures are atomic."""
    from comsol_mcp._state import ToolExecutionError

    applied: list[dict[str, Any]] = []
    for index, (name, values) in enumerate(properties):
        entry = {"name": name, "value": values[0] if values else ""} if len(values) <= 1 else {"name": name, "values": values}
        try:
            feature.set(name, (values[0] if values else "") if len(values) <= 1 else values)
        except Exception as exc:
            raise ToolExecutionError(
                "Property batch was partially applied; the failing setter may have changed engine state.",
                data={
                    "applied": applied,
                    "failed": {**entry, "error": str(exc)},
                    "not_executed": [
                        {"name": later_name, "value": later_values[0] if len(later_values) <= 1 and later_values else ""}
                        if len(later_values) <= 1 else {"name": later_name, "values": later_values}
                        for later_name, later_values in properties[index + 1 :]
                    ],
                    "partial_change": bool(applied),
                    "failed_item_may_have_changed": True,
                    "safe_retry": False,
                },
            ) from exc
        applied.append(entry)
    return applied


def _assert_existing_feature_type(feature: Any, requested_type: str, *, kind: str = "feature") -> None:
    """Allow idempotent same-type creation, never silently reuse another type."""
    try:
        actual_type = str(feature.getType())
    except Exception as exc:
        raise RuntimeError(f"Cannot verify existing {kind} type before reuse: {exc}") from exc
    if actual_type != str(requested_type):
        raise ValueError(
            f'Existing {kind} type conflict: requested "{requested_type}", found "{actual_type}".'
        )
