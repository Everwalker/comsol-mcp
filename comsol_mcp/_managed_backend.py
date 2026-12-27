"""Bound legacy services running exclusively inside the serialized daemon."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any, Mapping
from uuid import uuid4

from ._execution_contract import (
    ExecutionContractError,
    LEGACY_TOOL_EFFECTS,
    PreWriteRefusal,
    SessionLedger,
    model_ref_from_mapping,
    canonical_project_path,
    permission_for_legacy_tool,
)
from ._execution_service import ExecutionService
from ._runtime_state import runtime_state_snapshot, save_runtime_state, restore_runtime_state
from ._g2_docs import OfflineDocsIndex
from ._g2_registry import CONTROL_IMPLEMENTED_OPERATIONS, IMPLEMENTED_OPERATIONS, LEGACY_FALLBACK_NAMES, is_implemented, validate_call
from ._g2_contract import NodePath
from ._g2_engine import (
    children_node, create_checkpoint, execute_transaction, find_nodes, inspect_node,
    property_entry_set, property_get, property_index_set, property_schema, property_set,
)
from ._g2_code import compile_result, execution_result
from ._g2_transactions import TransactionStore, preview_transaction, validate_invariants
from ._g2_isolation import configured_receipt, verify_owned_server
from ._platform_paths import default_comsol_help_roots
from ._platform_win_fs import private_mkdir
from ._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionEndpointIdentity,
    SessionRuntimeConfig,
    SessionRuntimeContext,
    active_session_context,
    session_state_directory,
)


@dataclass(frozen=True)
class _ArtifactLocalStage:
    """An in-process registration receipt, never a Worker wire event."""
    stage: str
    facts: dict[str, Any]


_T18_WORKER_FAILURE_CODES = frozenset({
    "COMPILE_ERROR", "COMPILE_UNAVAILABLE", "TRUSTED_CODE_REJECTED",
    "SOURCE_HASH_REQUIRED", "SOURCE_HASH_MISMATCH", "SOURCE_SNAPSHOT_REQUIRED",
    "SOURCE_SNAPSHOT_INVALID", "WORKER_SOURCE_BINDING_MISMATCH",
    "WORKER_SOURCE_BINDING_UNAVAILABLE", "WORKER_RESPONSE_UNCORRELATED",
    "WORKER_RESPONSE_ID_MISMATCH", "WORKER_RESPONSE_ID_MISSING",
    "WORKER_REQUEST_SERIALIZATION_FAILED",
    "ENGINE_CALL_FAILED", "ENGINE_UNRESPONSIVE", "ENTRYPOINT_REJECTED",
    "PROTOCOL_ERROR", "UNKNOWN",
})
_T18_SOURCE_BINDING_FAILURE_CODES = frozenset({
    "SOURCE_HASH_REQUIRED", "SOURCE_HASH_MISMATCH", "SOURCE_SNAPSHOT_REQUIRED",
    "SOURCE_SNAPSHOT_INVALID", "WORKER_SOURCE_BINDING_MISMATCH",
})
_T18_TRUSTED_CODE_POLICY = "javac_ast_resolved_ModelUtil_owner_and_static_initializer"
_T18_WORKER_STATUSES = frozenset({"QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"})
_T18_TRANSPORT_STAGES = frozenset({
    "connect", "authentication", "source_binding_probe_write",
    "source_binding_probe_reply", "request_serialization", "request_write", "reply_read",
})
_T18_DIAGNOSTIC_KINDS = frozenset({"ERROR", "WARNING", "MANDATORY_WARNING", "NOTE", "OTHER"})


def _t18_safe_request_id(value: Any) -> str | None:
    if type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", value):
        return value
    return None


def _t18_safe_failure_code(value: Any) -> str | None:
    if type(value) is str and value in _T18_WORKER_FAILURE_CODES:
        return value
    return "WORKER_FAILURE" if value is not None else None


def _t18_safe_diagnostics(value: Any) -> list[dict[str, Any]]:
    """Keep only bounded coordinates and kinds supplied by sourceDiagnostics."""
    if not isinstance(value, list):
        return []
    rows: list[dict[str, Any]] = []
    for row in value[:32]:
        if not isinstance(row, Mapping):
            continue
        safe: dict[str, Any] = {}
        for key in ("line", "column", "start", "end"):
            number = row.get(key)
            if type(number) is int and 0 <= number <= 1_000_000:
                safe[key] = number
        kind = row.get("kind")
        if type(kind) is str and kind.upper() in _T18_DIAGNOSTIC_KINDS:
            safe["kind"] = kind.upper()
        rows.append(safe)
    return rows


def _t18_safe_snapshot(value: Any, model_tag: str, worker_identity: Any = None) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    safe: dict[str, Any] = {}
    if value.get("model_tag") == model_tag:
        safe["model_tag"] = model_tag
    fingerprint = value.get("fingerprint")
    if type(fingerprint) is str and re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", fingerprint):
        safe["fingerprint"] = fingerprint
    counter = value.get("external_event_counter")
    if type(counter) is int and counter >= 0:
        safe["external_event_counter"] = counter
    # Publish an epoch only if the Worker snapshot agrees with the backend's
    # independently established connection identity.  Its raw endpoint stays
    # private; the public server id is the connection-derived hash, never a
    # value copied from the caller's ModelRef.
    if isinstance(worker_identity, Mapping) and value.get("model_tag") == model_tag:
        instance = value.get("instance_id")
        generation = value.get("generation")
        endpoint = value.get("server_instance_id")
        server_id = worker_identity.get("server_instance_id")
        if (type(instance) is str and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", instance)
                and type(generation) is int and generation > 0
                and value.get("worker_instance_id", instance) == instance
                and worker_identity.get("worker_instance_id") == instance
                and worker_identity.get("connection_epoch") == generation
                and isinstance(endpoint, str) and endpoint
                and worker_identity.get("endpoint") == endpoint
                and type(server_id) is str and re.fullmatch(r"[0-9a-f]{64}", server_id)):
            peer = worker_identity.get("observed_peer")
            if isinstance(peer, Mapping):
                address, port = peer.get("address"), peer.get("port")
                version = worker_identity.get("remote_engine_version")
                if isinstance(address, str) and type(port) is int and isinstance(version, str) and version:
                    material = "\0".join((address, str(port), instance, str(generation), version))
                    expected = hashlib.sha256(material.encode("utf-8")).hexdigest()
                else:
                    expected = None
            else:
                expected = hashlib.sha256(f"{endpoint}:{instance}:{generation}".encode()).hexdigest()
            if expected == server_id:
                safe.update(instance_id=instance, worker_instance_id=instance,
                            generation=generation, server_instance_id=server_id)
    return safe


def _t18_optional_identity_matches(record: Mapping[str, Any], nested: Mapping[str, Any],
                                   description: Mapping[str, Any], model_tag: str) -> bool:
    """Validate identity fields wherever an otherwise valid receipt includes them."""
    expected = {
        "source_sha256": description.get("source_sha256"),
        "entrypoint": description.get("entrypoint"),
        "model_tag": model_tag,
    }
    for name, value in expected.items():
        for identity in (record, nested):
            if name in identity and (type(identity.get(name)) is not str
                                     or identity.get(name) != value):
                return False
    return True


def _t18_bound_not_executed_rejection(reply: Any, description: Mapping[str, Any],
                                     worker_request_id: str, model_tag: str) -> str | None:
    """Classify only normal, correlated Worker failures with protocol evidence.

    JavaWorker's source-binding handshake and request-id validator run before a
    normal reply reaches this caller. Compiler and policy failures carry the
    source hash, entrypoint and diagnostics produced by the Worker. Its normal
    sourceBindingFailure response instead proves that the source operation was
    not dispatched and that execution state is known. Exceptions and malformed
    or contradictory mappings do not carry equivalent evidence.
    """
    if not isinstance(reply, Mapping):
        return None
    failure = reply.get("failure")
    if not isinstance(failure, Mapping):
        return None
    code = failure.get("code")
    if not (
        reply.get("ok") is False and reply.get("status") == "FAILED"
        and type(worker_request_id) is str
        and type(reply.get("request_id")) is str
        and reply.get("request_id") == worker_request_id
        and type(reply.get("type")) is str
        and reply.get("type") == "code_execute"
        and type(code) is str
        and ("code" not in reply or reply.get("code") == code)
        and "success" not in reply
        and "_source_binding_verified" not in reply
        and reply.get("result") is None
    ):
        return None
    if not _t18_optional_identity_matches(reply, failure, description, model_tag):
        return None
    for record in (reply, failure):
        for name in ("execution_state_unknown", "partial_change", "source_operation_dispatched"):
            value = record.get(name)
            if name in record and type(value) is not bool:
                return None
            if value is True:
                return None

    if code in {"COMPILE_ERROR", "COMPILE_UNAVAILABLE", "TRUSTED_CODE_REJECTED"}:
        if (type(failure.get("source_sha256")) is str
                and failure.get("source_sha256") == description.get("source_sha256")
                and type(failure.get("entrypoint")) is str
                and failure.get("entrypoint") == description.get("entrypoint")
                and isinstance(failure.get("diagnostics"), list)):
            if (code == "TRUSTED_CODE_REJECTED"
                    and failure.get("policy") != _T18_TRUSTED_CODE_POLICY):
                return None
            return "compiler"
        return None

    if code in _T18_SOURCE_BINDING_FAILURE_CODES:
        if (reply.get("code") != code
                or reply.get("source_operation_dispatched") is not False
                or failure.get("source_operation_dispatched") is not False
                or reply.get("execution_state_unknown") is not False
                or failure.get("execution_state_unknown") is not False
                or reply.get("safe_retry") is not False
                or failure.get("safe_retry") is not False):
            return None
        return "source_binding"
    return None

def _t18_safe_worker_reply(reply: Any, description: Mapping[str, Any],
                           worker_request_id: str, *, force_unknown: bool = False,
                           exception: BaseException | None = None,
                           transport_stage: str | None = None,
                           expected_model_tag: str | None = None) -> dict[str, Any]:
    raw = reply if isinstance(reply, Mapping) else {}
    status = raw.get("status")
    safe: dict[str, Any] = {
        "request_id": _t18_safe_request_id(worker_request_id) or "<redacted>",
        "type": "code_execute",
        "status": "UNKNOWN" if force_unknown else (
            status if type(status) is str and status in _T18_WORKER_STATUSES else "UNKNOWN"
        ),
    }
    if force_unknown and type(status) is str and status in _T18_WORKER_STATUSES:
        safe["observed_status"] = status
    observed_id = raw.get("request_id")
    if observed_id != worker_request_id:
        safe_id = _t18_safe_request_id(observed_id)
        if safe_id is not None:
            safe["observed_request_id"] = safe_id
    if not force_unknown and type(raw.get("ok")) is bool:
        safe["ok"] = raw["ok"]
    if type(expected_model_tag) is str and raw.get("model_tag") == expected_model_tag:
        safe["model_tag"] = expected_model_tag
    if raw.get("source_sha256") == description.get("source_sha256"):
        safe["source_sha256"] = description["source_sha256"]
    if raw.get("entrypoint") == description.get("entrypoint"):
        safe["entrypoint"] = description["entrypoint"]
    code = _t18_safe_failure_code(raw.get("code"))
    if code:
        safe["code"] = code
    if force_unknown:
        safe["execution_state_unknown"] = True
        safe["partial_change"] = True
        safe["safe_retry"] = False
    else:
        for name in ("execution_state_unknown", "partial_change", "source_operation_dispatched", "safe_retry"):
            if type(raw.get(name)) is bool:
                safe[name] = raw[name]
    stage = transport_stage or raw.get("transport_stage")
    if type(stage) is str and stage in _T18_TRANSPORT_STAGES | {"post_snapshot", "receipt_validation"}:
        safe["transport_stage"] = stage
    reason = raw.get("reason")
    if type(reason) is str and reason in {
        "rpc_timeout", "transport_error", "protocol_error", "authentication_rejected",
        "worker_response_request_id_mismatch", "worker_response_request_id_missing",
        "request_serialization_failed", "request_serialization_after_callback_failed",
    }:
        safe["reason"] = reason
    errno = raw.get("errno")
    if type(errno) is int:
        safe["errno"] = errno
    raw_result = raw.get("result")
    if isinstance(raw_result, Mapping):
        result_summary = {
            name: raw_result[name]
            for name in ("executed", "execution_state_unknown", "partial_change")
            if type(raw_result.get(name)) is bool
        }
        if result_summary:
            safe["observed_result"] = result_summary
    if exception is not None:
        name = type(exception).__name__
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", name):
            safe["exception_type"] = name
    cause_type = raw.get("cause_type")
    if type(cause_type) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", cause_type):
        safe["cause_type"] = cause_type

    raw_failure = raw.get("failure")
    if isinstance(raw_failure, Mapping):
        failure: dict[str, Any] = {}
        failure_code = _t18_safe_failure_code(raw_failure.get("code"))
        if failure_code:
            failure["code"] = failure_code
        if raw_failure.get("source_sha256") == description.get("source_sha256"):
            failure["source_sha256"] = description["source_sha256"]
        if raw_failure.get("entrypoint") == description.get("entrypoint"):
            failure["entrypoint"] = description["entrypoint"]
        if type(expected_model_tag) is str and raw_failure.get("model_tag") == expected_model_tag:
            failure["model_tag"] = expected_model_tag
        if raw_failure.get("policy") == _T18_TRUSTED_CODE_POLICY:
            failure["policy"] = raw_failure["policy"]
        if (type(raw_failure.get("cause_type")) is str
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", raw_failure["cause_type"])):
            failure["cause_type"] = raw_failure["cause_type"]
        failure_reason = raw_failure.get("reason")
        if type(failure_reason) is str and failure_reason in {
            "request_serialization_failed", "request_serialization_after_callback_failed",
        }:
            failure["reason"] = failure_reason
        failure_stage = raw_failure.get("transport_stage")
        if type(failure_stage) is str and failure_stage in _T18_TRANSPORT_STAGES:
            failure["transport_stage"] = failure_stage
        diagnostics = raw_failure.get("diagnostics", raw.get("diagnostics"))
        if isinstance(diagnostics, list):
            failure["diagnostics"] = _t18_safe_diagnostics(diagnostics)
        if force_unknown:
            failure["execution_state_unknown"] = True
            failure["partial_change"] = True
            failure["safe_retry"] = False
        else:
            for name in ("execution_state_unknown", "partial_change", "source_operation_dispatched", "safe_retry"):
                if type(raw_failure.get(name)) is bool:
                    failure[name] = raw_failure[name]
        chain = raw_failure.get("cause_chain")
        if isinstance(chain, list):
            cause_types = []
            for item in chain[:16]:
                name = item.get("type") if isinstance(item, Mapping) else None
                if type(name) is str and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$.]{0,159}", name):
                    cause_types.append(name)
            if cause_types:
                failure["cause_types"] = cause_types
        if failure:
            safe["failure"] = failure
    return safe


def _t18_observed_failure(worker, project_id, root, operation_id, model_tag, description,
                          before, reply, unknown):
    """Only correlate a normal return with this dispatch. Never infer completion."""
    from ._artifact_store import _ARTIFACT_PROJECT_SCOPE
    from ._domain_outcome import current_witness
    from ._java_worker import JavaWorkerError, _SOURCE_BINDING_WORKER_BUILD_ID

    witness = current_witness()
    scope = _ARTIFACT_PROJECT_SCOPE.get()
    if (not scope or type(project_id) is not str or not project_id or scope[0] != project_id or scope[1] is not root
            or root is None or not witness or witness.active_worker_requests
            or witness.unknown_worker_replies != 1 or not witness.mutation_issued
            or not _t18_safe_request_id(operation_id) or type(reply) is not dict):
        return None
    first = witness._first_worker_unknown
    context = getattr(getattr(worker, "_operation_context", None), "value", None)
    if (type(first) is not JavaWorkerError or not context or context[0] != operation_id
            or context[2]["first_unknown"] is not first or not callable(context[1])
            or not witness.dispatches or witness.dispatches[-1].get("command") != "code_execute"
            or witness.dispatches[-1].get("method") != description["entrypoint"]):
        return None
    # The request cache and the first-error latch retain the same decoded failure
    # object. A timeout, a later status read or an exception-attached reply cannot
    # substitute for the observed return from this invocation.
    sent = getattr(worker, "_source_request_bindings", {}).get(operation_id)
    cached = getattr(worker, "_known_requests", {}).get(operation_id)
    failure = reply.get("failure")
    fields = {"ok", "request_id", "type", "status", "queued_at_ms", "started_at_ms",
              "completed_at_ms", "failure", "execution_state_unknown", "safe_retry"}
    if (type(failure) is not dict or type(cached) is not dict or type(before) is not dict
            or not before.get("instance_id") or before.get("model_tag") != model_tag
            or not re.fullmatch(r"[0-9a-f]{64}", description["source_sha256"])
            or set(failure) - {"ok", "code", "message", "execution_state_unknown", "cause_chain", "diagnostics"}
            or failure.get("ok", False) is not False
            or sent != dict(request_id=operation_id, type="code_execute", tag=model_tag,
                            entrypoint=description["entrypoint"], expected_source_sha256=description["source_sha256"],
                            expected_worker_build_id=_SOURCE_BINDING_WORKER_BUILD_ID,
                            expected_worker_instance_id=before["instance_id"])
            or cached.get("failure") is not failure or first.reply.get("failure") is not failure
            or any(r.get("request_id") != operation_id or r.get("type") != "code_execute"
                   or r.get("ok") is not False or r.get("status") != "FAILED"
                   or set(r) - fields or r.get("execution_state_unknown", True) is not True
                   or r.get("safe_retry", False) is not False
                   for r in (cached, reply, first.reply))
            or failure.get("code") != "ENGINE_CALL_FAILED" or failure.get("execution_state_unknown") is not True
            or reply.get("execution_state_unknown") is not True or reply.get("safe_retry") is not False):
        return None
    safe = unknown["data"]["worker"]["failure"]
    return {"phase": "execute", "observed_status": "FAILED", "code": safe["code"],
            "source_sha256": description["source_sha256"], "source_binding_verified": False,
            "cause_types": safe.get("cause_types", []), "diagnostics": safe.get("diagnostics", []),
            "partial_change": True, "execution_state_unknown": True, "safe_retry": False}


def _t18_unknown_java_result(description: Mapping[str, Any], before: Mapping[str, Any],
                             model_tag: str, worker_request_id: str, reply: Any, *,
                             exception: BaseException | None = None,
                             transport_stage: str | None = None,
                             source_binding_verified: bool = False) -> dict[str, Any]:
    safe_reply = _t18_safe_worker_reply(
        reply, description, worker_request_id, force_unknown=True,
        exception=exception, transport_stage=transport_stage,
    )
    partial_change = True  # Dispatched execution may have changed model state.
    return {
        "success": False,
        "data": {
            "source_sha256": description["source_sha256"],
            "entrypoint": description["entrypoint"],
            "worker": safe_reply,
            "before": _t18_safe_snapshot(before, model_tag),
            "after": {},
            "worker_source_sha256": description["source_sha256"] if source_binding_verified else None,
            "worker_entrypoint": description["entrypoint"] if source_binding_verified else None,
            "source_binding_verified": source_binding_verified,
            "readback": {},
            "partial_change": partial_change,
            "execution_state_unknown": True,
        },
        "error": {
            "code": "EXECUTION_STATE_UNKNOWN",
            "phase": "execute",
            "message": "Java execution state is unknown; inspect the original request",
            "partial_changes": partial_change,
            "safe_retry": False,
            "engine_state": "UNKNOWN",
        },
        "execution_success": False,
        "execution_state_unknown": True,
        "partial_change": partial_change,
    }


class SessionConnectFailure(RuntimeError):
    """A scoped attach attempt with an explicit retry/uncertainty boundary."""

    def __init__(self, code: str, message: str, *, safe_retry: bool, uncertain: bool,
                 dispatched: bool, worker=None, reply=None, runtime_metadata=None):
        super().__init__(message)
        self.code = code
        self.safe_retry = bool(safe_retry)
        self.uncertain = bool(uncertain)
        self.dispatched = bool(dispatched)
        self.worker = worker
        self.reply = dict(reply) if isinstance(reply, Mapping) else None
        self.runtime_metadata = dict(runtime_metadata) if isinstance(runtime_metadata, Mapping) else None


_EXTERNAL_EXECUTING_LEGACY_OPERATIONS = frozenset({
    "evaluate_expressions", "get_core_metrics", "run_feature", "run_study",
    "run_study_async", "run_visible_main_iteration", "runtime_poc_v64",
})
_EXTERNAL_EXECUTING_G3_OPERATIONS = frozenset({"metric.evaluate", "model.rebuild_target"})
_EXTERNAL_EXECUTION_FUNCTION_TYPES = frozenset({"External", "MATLAB"})
_EXTERNAL_EVALUATOR_METHODS = frozenset({"evaluate", "evaluateComplex", "evaluateUnit"})
_EXTERNAL_G3_READBACK_EVALUATORS = frozenset({
    "parameter.list", "parameter.get", "parameter.set", "variable.list", "variable.get",
})
_EXTERNAL_SAFE_GEOMETRY_EVALUATIONS = frozenset({
    "selection.measure", "selection.query_spatial", "selection.validate",
})
_EXTERNAL_G3_OPERATION_DOMAINS = frozenset({
    "dataset", "definition", "experiment", "export", "function", "geometry", "material",
    "mesh", "optimization", "parameter", "physics", "plot", "result", "selection",
    "solver", "stage", "study", "validate", "variable",
})


@dataclass(frozen=True)
class _RuntimeObservationBinding:
    """Original attach context; never populated from an operation argument."""

    worker: Any
    service: Any
    installation_runtime_id: str
    runtime_id: str
    worker_instance_id: str
    connection_epoch: int
    server_instance_id: str
    endpoint: str
    legacy: bool
    comsol_version: str | None
    configured_version: str | None
    worker_process: Any
    worker_process_pid: int | None
    worker_process_start_epoch_ms: int | None
    worker_process_argv_sha256: str | None
    worker_state_dir: str | None
    worker_native_owner: Any | None = None

    def identity(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in (
            "runtime_id", "worker_instance_id", "connection_epoch", "server_instance_id", "endpoint")}

#: G3 (W13-W16) catalogue effect -> write-ticket effect classification.  The
#: catalogue remains the single source of truth (``_g3_ops.EFFECTS``); this
#: table only translates its effect names. An unrecognised effect fails closed
#: instead of defaulting to an inspect permission. ``DYNAMIC`` defaults to the
#: write class; the G3 action resolver marks verified inspect branches as READ.
_G3_EFFECT_MAP: dict[str, str] = {
    "READ": "inspect",
    "WRITE": "project_write",
    "STATE_WRITE": "state_write",
    "FILE_WRITE": "file_write",
    "EVALUATE": "evaluate",
    "COMPUTE": "compute",
    "TRUSTED_CODE": "trusted_code",
    "HOST_CONTROL": "host_control",
    "DYNAMIC": "project_write",
}


#: Operations whose subject is the live runtime, not a model.  They are routed
#: without a model_ref and without an expected_revision (C05).
RUNTIME_STATIC_OPERATIONS = frozenset({
    "runtime.discover", "runtime.inspect", "runtime.doctor", "runtime.compatibility_report",
})
RUNTIME_SCOPED_OPERATIONS = frozenset({
    *RUNTIME_STATIC_OPERATIONS,
    "runtime.capabilities", "runtime.license_inspect",
    "runtime.license_checkout", "runtime.render_probe",
})


def _g3_operations() -> frozenset[str]:
    """G3 operation ids published by the domain modules (empty when absent)."""
    try:
        from ._g3_ops import IMPLEMENTED_OPERATIONS as g3_operations
    except Exception:
        return frozenset()
    return g3_operations


def _refusal_envelope(operation: str, exc: ExecutionContractError, witness: Any, *, effect: str) -> dict[str, Any]:
    """Envelope for a refusal that provably happened before any mutation.

    ``exc.stage`` is the explicit stage the raise site declared; the witness
    proves no mutation-class engine method was issued during the callback.  Both
    facts are published so a later reader never has to trust the exception class
    name: the evidence is in the envelope.

    A raise carrying the explicit ``EXECUTION_STATE_UNKNOWN`` code is not a
    definite refusal: the validation stage plus a no-mutation witness proves no
    mutation-class dispatch happened, not that no read was dispatched or that
    the Worker has stopped.  For exactly that code the envelope publishes the
    classifier's existing top-level UNKNOWN signal key and pins the retry
    declaration to False at the outer error and data-refusal positions; the
    code, message, stage, witness and the caller's exception/details stay
    exactly as declared, and definite refusals keep their own retry facts.
    """
    from ._domain_outcome import STAGE_VALIDATION, domain_envelope
    unknown_state = exc.code in {"EXECUTION_STATE_UNKNOWN", "UNKNOWN"}
    refusal = {
        "code": exc.code,
        "message": str(exc),
        "safe_retry": False if unknown_state else exc.safe_retry,
        "stage": exc.stage or STAGE_VALIDATION,
    }
    if exc.details:
        refusal["details"] = dict(exc.details)
    data = {
        "status": "REFUSED",
        "refused": True,
        "operation": operation,
        "refusal": refusal,
        "dispatch_stage": exc.stage or STAGE_VALIDATION,
        "witness": witness.as_dict(),
    }
    if unknown_state:
        data["execution_state_unknown"] = True
    envelope = domain_envelope(operation, data, dispatch_stage=STAGE_VALIDATION, witness=witness)
    envelope["error"] = refusal
    envelope["effect"] = effect
    return envelope


# This is deliberately capability metadata rather than a promise of engine CAS.
# The only live external mutation probe so far changed a scalar parameter.  The
# documented ModelChangedHandler callback was registered, but did not advance
# during that probe; property-tree edits therefore remain outside verified
# detection coverage.  Keep this scope visible to callers instead of silently
# treating a stable fingerprint as proof that a whole model is unchanged.
EXTERNAL_CHANGE_DETECTION_CAPABILITY = {
    "coverage": "validated V1: tag+label+file_path+time_modified+parameters; otherwise UNKNOWN",
    "status": "SCOPED_EVIDENCE_ONLY",
    "event_notifications": "UNVERIFIED",
    "full_model_property_coverage": "UNVERIFIED",
    "cas_guarantee": "NONE",
    "evidence_source": "evidence/phase2/followup/20260918T142300Z-external-api",
    "evidence_environment": "macOS arm64; COMSOL 6.4.0.293",
    "other_platforms_or_versions": "UNVERIFIED",
}


def _external_change_detection_metadata() -> dict[str, str]:
    """Return a fresh, scope-limited external-change capability declaration."""
    return dict(EXTERNAL_CHANGE_DETECTION_CAPABILITY)


class ProcessLock:
    """Fail closed when another local process owns the same execution scope."""
    def __init__(self, path: Path):
        private_mkdir(path.parent, parents=True, exist_ok=True)
        if path.is_symlink() or path.parent.is_symlink():
            raise ExecutionContractError("PERMISSION_DENIED", "lock path must not be a symlink")
        self.handle = path.open("a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                if not self.handle.read(1):
                    self.handle.write("0"); self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError) as exc:
            self.handle.close()
            raise ExecutionContractError("ENGINE_BUSY", "execution scope is already owned or cannot be locked") from exc

    def close(self):
        self.handle.close()


def collect_legacy_registry():
    from . import _tools_connection, _tools_workflow, _tools_model, _tools_params, _tools_geometry, _tools_snapshot, _tools_physics, _tools_solver, _tools_phase1, _g2_tools
    class Collector:
        def __init__(self): self.functions = {}
        def add_tool(self, fn, **_): self.functions[fn.__name__] = fn
    collector = Collector()
    for module in (_tools_connection, _tools_workflow, _tools_model, _tools_params, _tools_geometry, _tools_snapshot, _tools_physics, _tools_solver, _tools_phase1, _g2_tools):
        module.register(collector)
    return {name: (lambda args, fn=fn: fn(**args)) for name, fn in collector.functions.items()}


def _environment_host_permission_ceiling():
    """Capture the ordinary host grants before adding any trusted SCM grants."""
    permissions = {"inspect", "project_write", "compute"}
    if os.environ.get("COMSOL_MCP_TRUSTED_CODE", "").strip().lower() in {"1", "true", "yes"}:
        permissions.add("trusted_code")
    if os.environ.get("COMSOL_MCP_HOST_CONTROL", "").strip().lower() in {"1", "true", "yes"}:
        permissions.add("host_control")
    return permissions


def _check_code_identity(operation, arguments, execution):
    if not isinstance(operation, str) or not operation.startswith(("code.", "code_")):
        return
    for field in ("project_id", "session_id", "idempotency_key"):
        if field in arguments and field in execution and arguments[field] != execution[field]:
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} {field} conflicts with the execution envelope")


class ManagedBackend:
    def __init__(self, home, store, *, service=None, registry=None, worker=None, project_root=None,
                 session_worker_factory=None, session_peer_observer=None,
                 host_permission_ceiling=None, host_control_config=None):
        allowed_host_control_configs = {
            "COMSOL_MCP_HOST_CONTROL",
            "--host-provider-config + --windows-scm-bootstrap-request",
            "COMSOL_MCP_HOST_PROVIDER_CONFIG + --windows-scm-bootstrap-request",
            "explicit deployment ceiling",
        }
        if (host_control_config is not None
                and (not isinstance(host_control_config, str)
                     or host_control_config not in allowed_host_control_configs)):
            raise ValueError("host_control_config must be a recognized deployment setting")
        self.home, self.store = Path(home), store
        private_mkdir(self.home, parents=True, exist_ok=True)
        self.package_resource_root = Path(__file__).resolve().parent
        self.private_control_root = self.home

        if project_root is not None:
            self.project_root = Path(project_root).resolve()
            self.project_root_explicit = True
        else:
            env_project = os.environ.get("COMSOL_PROJECT_ROOT")
            if env_project:
                self.project_root = Path(env_project).resolve()
                self.project_root_explicit = True
            else:
                fallback = Path(__file__).resolve().parents[1]
                if any(p in fallback.parts for p in ("site-packages", "dist-packages")):
                    raise ExecutionContractError(
                        "RUNTIME_CONFIGURATION_REQUIRED",
                        "COMSOL_PROJECT_ROOT or explicit project_root is required when running from site-packages; site-packages is not an authorized project root",
                    )
                self.project_root = fallback
                self.project_root_explicit = False

        # Deployment grants are captured once, before the first COMSOL
        # connection. A later Worker/session can narrow these grants but the
        # environment or persisted session cannot expand the startup ceiling.
        if host_permission_ceiling is None:
            self.host_permission_ceiling = _environment_host_permission_ceiling()
        else:
            allowed = {"inspect", "project_write", "compute", "trusted_code", "host_control"}
            if not isinstance(host_permission_ceiling, (set, frozenset)) or not set(host_permission_ceiling) <= allowed:
                raise ValueError("host_permission_ceiling must be a trusted permission set")
            self.host_permission_ceiling = set(host_permission_ceiling)
        # Record which deployment setting governs host control so cached
        # connection status names the deployment setting that produced the
        # grant. Capture it along with the startup ceiling.
        env_host_control = (os.environ.get("COMSOL_MCP_HOST_CONTROL", "").strip().lower()
                            in {"1", "true", "yes"})
        self.host_control_config = (
            "COMSOL_MCP_HOST_CONTROL" if env_host_control or "host_control" not in self.host_permission_ceiling
            else host_control_config or "explicit deployment ceiling"
        )
        self._project_root_context = ContextVar(f"comsol_project_root_{id(self)}", default=None)
        self._project_root_binding_context = ContextVar(f"comsol_project_root_binding_{id(self)}", default=None)
        # Strict field/integral modes are available only to the backend-owned
        # W21 output reader. They are kept in a context variable instead of a
        # request flag, so public result.evaluate callers cannot enable them.
        self._stage_output_mode_context = ContextVar(f"comsol_w21_output_mode_{id(self)}", default=None)
        # Initial-stage admission/output metadata can only be requested by
        # backend-owned readers. This context never comes from an operation
        # argument and preserves the public G3 schemas.
        self._stage_native_context = ContextVar(f"comsol_w21_initial_stage_{id(self)}", default=None)
        # Full current-mesh snapshots are similarly restricted to the
        # backend-owned stage evidence reader. The public mesh.inspect schema
        # remains unchanged and cannot select this branch.
        self._stage_mesh_snapshot_context = ContextVar(f"comsol_w21_mesh_snapshot_{id(self)}", default=None)
        self._model_project_bindings: dict[str, str | None] = {}

        help_roots = default_comsol_help_roots(self.project_root)
        self.docs_index = OfflineDocsIndex(self.home / "docs_index.sqlite3", allowed_roots=help_roots)
        self.transactions = TransactionStore(self.home / "transactions.json")
        self.service, self.worker = service, worker
        # Set by ControlDaemon after its project authority is initialized. This
        # trusted callable lets one admitted recipe pre-authorize every inner
        # step at the project boundary before its first model mutation.
        self.project_authorizer = None
        # ControlDaemon may install a trusted host provider object exposing
        # exact-scope authorization and registered destination resolution.
        # This stays backend-owned; request data cannot populate it.
        self.scoped_host_provider = None
        self.session_worker_factory = session_worker_factory
        self.session_peer_observer = session_peer_observer
        self.registry = dict(registry) if registry is not None else collect_legacy_registry()
        self.server_lock = None
        self.worker_identity = None
        self._runtime_observation_binding = None
        self.endpoint_key = None
        self.cached = {"connected": False, "server_ownership": "shared",
                       "external_change_detection": _external_change_detection_metadata()}
        if service is not None:
            self.cached.update(connected=True, session_id=service.ledger.session_id)

    def close(self):
        if hasattr(self, "docs_index") and hasattr(self.docs_index, "close"):
            try:
                self.docs_index.close()
            except Exception:
                pass

    @property
    def project_root(self):
        scoped = self._project_root_context.get(None)
        return scoped if scoped is not None else self._base_project_root

    @project_root.setter
    def project_root(self, value):
        self._base_project_root = Path(value).resolve()

    @property
    def project_root_binding(self):
        context = getattr(self, "_project_root_binding_context", None)
        return context.get(None) if context is not None else None

    def stage_native_admission(self, *, binding, plan, stage, event_callback=None,
                               authorize_callback=None):
        """Return the current fail-closed native admission state for one stage.

        A caller declaration cannot populate these facts.  This build has no
        verified target field/unit/frame identity reader, so the backend does
        not authorize a stage solve.  Keeping the response here makes the
        missing native capability explicit at the dispatch boundary.
        """
        from ._w21_stage_backend import ADMISSION_CONTRACT, is_registered_initial_state_stage

        if is_registered_initial_state_stage(plan, stage):
            from ._w21_initial_stage import produce_initial_stage_preflight
            return produce_initial_stage_preflight(
                self, binding=binding, plan=plan, stage=stage,
                event_callback=event_callback, authorize_callback=authorize_callback,
            )
        return {
            "contract": ADMISSION_CONTRACT,
            "producer": "managed-backend-unverified",
            "binding": dict(binding),
            "facts": {
                "source_attempt_binding": "UNVERIFIED",
                "target_field_identity": "UNVERIFIED",
                "source_target_units": "UNVERIFIED",
                "source_target_mesh": "UNVERIFIED",
                "frame_identity": "UNVERIFIED",
                "history_identity": "UNVERIFIED",
            },
            "evidence_refs": [],
            "status": "UNVERIFIED",
        }

    def stage_output_readback(self, *, binding, stage, plan, stage_run_operation_id,
                              model_revision, solve_result, event_callback=None,
                              authorize_callback=None):
        """Read stage outputs through managed G3 result operations.

        The producer uses ordinary service tickets and the current Worker. Its
        private strict modes are scoped to this call and cannot be requested in
        an MCP argument or execution envelope.
        """
        from ._w21_native_output import produce_stage_output_readback

        return produce_stage_output_readback(
            self, binding=binding, stage=stage, plan=plan,
            stage_run_operation_id=stage_run_operation_id,
            model_revision=model_revision, solve_result=solve_result,
            event_callback=event_callback, authorize_callback=authorize_callback,
        )

    def stage_mesh_snapshot_readback(self, *, project_id, model_ref, attempt_id, phase,
                                     model_revision, component, mesh, geometry,
                                     event_callback=None):
        """Read and persist a bounded current mesh snapshot for one exact attempt."""
        from ._w21_mesh_readback import produce_stage_mesh_snapshot_readback

        return produce_stage_mesh_snapshot_readback(
            self, project_id=project_id, model_ref=model_ref, attempt_id=attempt_id,
            phase=phase, model_revision=model_revision, component=component,
            mesh=mesh, geometry=geometry, event_callback=event_callback,
        )

    @contextmanager
    def project_root_scope(self, root, *, project_id=None):
        """Carry the authorized project identity and open root through dispatch."""
        from ._project_root import (ProjectRootBinding, close_binding_releasing,
                                    open_project_root_binding)
        binding = open_project_root_binding(root) if not isinstance(root, ProjectRootBinding) else root
        candidate = binding.path
        token = self._project_root_context.set(candidate)
        binding_token = self._project_root_binding_context.set(binding)
        service = self.service
        service_scope = getattr(service, "project_root_scope", None)
        primary_error: BaseException | None = None
        try:
            from contextlib import nullcontext
            from ._artifact_store import authorized_artifact_project_scope
            from ._state import project_workflow_state_scope

            artifact_scope = (authorized_artifact_project_scope(project_id, binding)
                              if project_id is not None else nullcontext())
            with artifact_scope:
                with project_workflow_state_scope(candidate):
                    if callable(service_scope):
                        with service_scope(binding):
                            yield candidate
                    else:
                        yield candidate
        except BaseException as exc:
            # Local capture (never sys.exc_info); the release below belongs to
            # this scope by the documented delegation contract (the daemon
            # opens the workspace binding and never releases it itself), so a
            # failed release annotates the primary instead of replacing it.
            primary_error = exc
            raise
        finally:
            self._project_root_binding_context.reset(binding_token)
            self._project_root_context.reset(token)
            receipt = getattr(binding, "_artifact_local_stage_receipt", None)
            interrupted = primary_error is not None and not isinstance(primary_error, Exception)
            try:
                close_error = close_binding_releasing(binding, primary_error)
            except BaseException as exc:
                if receipt is not None:
                    receipt("ROOT_RELEASE_UNCONFIRMED")
                if interrupted:
                    raise primary_error from exc
                if receipt is None or not isinstance(exc, Exception):
                    raise
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "artifact registration project-root release is unconfirmed",
                    details={"engine_dispatched": False, "cleanup_status": "UNCONFIRMED"},
                    stage="post_dispatch",
                ) from exc
            if receipt is not None:
                released = close_error is None and getattr(binding, "_release_error", None) is None
                receipt("ROOT_RELEASE_CONFIRMED" if released else "ROOT_RELEASE_UNCONFIRMED")
                if not released and not interrupted:
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN", "artifact registration project-root release is unconfirmed",
                        details={"engine_dispatched": False, "cleanup_status": "UNCONFIRMED"},
                        stage="post_dispatch",
                    ) from primary_error

    @staticmethod
    def _model_project_key(model_ref):
        from ._execution_contract import model_ref_from_mapping
        ref = model_ref_from_mapping(dict(model_ref)).as_dict()
        return json.dumps(ref, sort_keys=True, separators=(",", ":"))

    def model_project_binding(self, model_ref):
        """Return a persisted exact-ref project binding or UNATTRIBUTED."""
        key = self._model_project_key(model_ref)
        metadata = self.store.get_metadata("revisions", key)
        if not isinstance(metadata, Mapping) or not isinstance(metadata.get("project_id"), str):
            return {"attribution": "UNATTRIBUTED", "project_id": None}
        return {"attribution": "PROJECT_BOUND", "project_id": metadata["project_id"]}

    def _model_digest_adjudication(self, project_id, filename):
        """Decide whether this process may digest a model-referenced file.

        Returns ``(None, canonical_path)`` when a bounded project-local read
        is admissible, otherwise ``(withheld_status, None)``.  The decision
        uses path semantics only; no file is opened here.  The approved root
        is the durable project record's workspace, re-verified by the project
        authority on every call — the daemon container default is never
        treated as a project root, and a relative model name (which the
        control process would resolve against its own CWD, while the engine
        resolves against the engine host) is undecidable and never hashed.
        Any adjudication failure closes to an explicit ``not_reported_*``
        status instead of falling through to the adapter-side digest.
        """
        def withheld(status, note):
            return {"status": status, "value": None, "size": None, "note": note}, None

        try:
            if not isinstance(project_id, str) or not project_id or not callable(self.project_authorizer):
                return withheld(
                    "not_reported_project_scope_unavailable",
                    "no approved project identity is bound to this operation, so no control-side digest is computed (T20)")
            try:
                record = self.project_authorizer(project_id, "project_write")
            except Exception:
                return withheld(
                    "not_reported_project_scope_unavailable",
                    "the approved project record could not be re-verified for this digest (T20)")
            workspace = record.get("workspace") if isinstance(record, Mapping) else None
            if not isinstance(workspace, str) or not workspace or not os.path.isabs(workspace):
                return withheld(
                    "not_reported_project_scope_unavailable",
                    "the project record does not carry an absolute approved workspace root (T20)")
            root = Path(workspace)
            scoped = self._project_root_context.get(None)
            if scoped is not None and Path(scoped) != root:
                return withheld(
                    "not_reported_project_scope_unavailable",
                    "the dispatch project scope does not match the durable project record (T20)")
            if not isinstance(filename, str) or not filename or "\x00" in filename:
                return withheld(
                    "not_reported_path_unresolvable",
                    "the model's filename property is not a usable path name; no control-side digest is computed (T20)")
            if not os.path.isabs(filename):
                return withheld(
                    "not_reported_relative_path_identity",
                    "a relative model filename is resolved by the engine host against its own working directory, "
                    "not the managed project; the control process cannot identify the file it would hash, so no "
                    "digest is computed or published (T20)")
            lexical = Path(os.path.abspath(filename))
            if os.path.commonpath([str(lexical), str(root)]) != str(root):
                return withheld(
                    "not_reported_outside_project_boundary",
                    "the model's filename property points outside the managed project root; the control-side "
                    "digest of that path is withheld without reading it (T20)")
            return None, lexical
        except Exception:
            # Fail closed: an undecidable adjudication must never publish a
            # digest of an unproven path (the T20 reload fail-open).
            return withheld(
                "not_reported_path_unresolvable",
                "the model file path could not be adjudicated against the project boundary; no control-side "
                "digest is computed or published (T20)")

    def _project_model_file_digest_provider(self, project_id):
        """Request-private digest capability for ``function.data_reload``.

        The adapter must not open or hash the model's filename directly.  It
        calls this gate instead: paths adjudicated inside the approved
        project record are read relative to the pinned dispatch project root,
        with no-follow component opens and same-file stability checks;
        everything else yields an explicit ``not_reported_*`` status with no
        value and no read.  The engine
        refresh itself is untouched — model content remains a separate
        authorization boundary (recorded residual, T36).
        """
        def digest_model_file(filename):
            withheld, canonical = self._model_digest_adjudication(project_id, filename)
            if withheld is not None:
                return withheld
            from ._project_root import ProjectRootBinding
            binding = self.project_root_binding
            if not isinstance(binding, ProjectRootBinding):
                return {"status": "not_reported_project_scope_unavailable", "value": None, "size": None,
                        "note": "the pinned project root is unavailable; no control-side digest is computed (T20)"}
            try:
                relative = canonical.relative_to(binding.path)
                digest, size = binding.hash_file(relative.parts)
            except ValueError:
                return {"status": "not_reported_project_scope_unavailable", "value": None, "size": None,
                        "note": "the digest target does not belong to the pinned project root (T20)"}
            except ExecutionContractError as exc:
                if exc.code == "ACCESS_VIOLATION":
                    status = "not_reported_path_component_refused"
                    note = ("the model filename path contains a symlink or otherwise unsafe component; "
                            "the control-side digest is withheld and no content was read (T20)")
                elif exc.code == "ARTIFACT_CHANGED":
                    status = "not_reported_path_changed_during_read"
                    note = "the project file changed during the bounded control-side read; no digest is published (T20)"
                else:
                    status = "not_reported_path_unreadable"
                    note = "the project-referenced file could not be opened as a pinned regular file (T20)"
                return {"status": status, "value": None, "size": None, "note": note}
            except OSError:
                return {"status": "not_reported_path_unreadable", "value": None, "size": None,
                        "note": "the project-referenced file could not be read safely by the control process (T20)"}
            return {"status": "verified", "value": digest, "size": size}

        return digest_model_file

    def _host_provider_verify_scope(self, project_id, action, scope, authorization_ref):
        provider = self.scoped_host_provider
        verifier = getattr(provider, "verify_scope", None)
        if not callable(verifier):
            raise ExecutionContractError("AUTHORIZATION_STATE_UNKNOWN", "trusted scoped host verifier is unavailable")
        return verifier(project_id, action, scope, authorization_ref)

    def _verify_model_close_scope(self, project_id, action, model_ref, revision, destination_ref, authorization_ref):
        if action != "model.close" or destination_ref is not None:
            return False
        return self._host_provider_verify_scope(
            project_id, action,
            {"model_ref": dict(model_ref), "expected_revision": revision,
                "destination_ref": None}, authorization_ref,
        )

    def _host_provider_resolve_destination(self, project_id, destination_ref):
        provider = self.scoped_host_provider
        resolver = getattr(provider, "resolve_destination", None)
        if not callable(resolver):
            raise ExecutionContractError("PUBLISH_UNAVAILABLE", "trusted registered destination resolver is unavailable")
        return resolver(project_id, destination_ref)

    def _host_permission_check(self, project_id, permission):
        if permission != "host_control" or not callable(self.project_authorizer):
            return False
        self.project_authorizer(project_id, "host_control")
        return True

    def _invoke_project_artifact_publish(self, arguments, execution, operation_id):
        """Dispatch project-scoped artifact.publish with daemon-installed capabilities."""
        from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
        from ._g3_exports import artifact_publish

        project_id = execution.get("project_id")
        request_id = execution.get("request_id")
        idempotency_key = execution.get("idempotency_key")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "artifact.publish requires project_id")
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "artifact.publish requires request_id")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ExecutionContractError("INVALID_REQUEST", "artifact.publish requires idempotency_key")
        if execution.get("model_ref") is not None or execution.get("session_id") is not None or execution.get("expected_revision") is not None:
            raise ExecutionContractError("INVALID_REQUEST", "artifact.publish cannot be bound to a model or session")
        provider = self.scoped_host_provider
        try:
            engine_host_identity = local_engine_host_identity(self.endpoint_key)
        except ExecutionContractError:
            # Project-scope publish may be available while no engine is
            # attached. Missing/non-loopback engine identity stays explicit
            # and schema-v2 resolution will fail closed if a provider exists;
            # a missing provider still returns the more direct unavailable
            # capability before touching artifacts.
            engine_host_identity = None
        context = {
            "project_root": str(self.project_root), "project_root_binding": self.project_root_binding,
            "project_id": project_id,
            "operation_id": str(operation_id), "request_id": request_id,
            "idempotency_key": idempotency_key,
            "host_identity": local_artifact_host_identity(),
            "engine_host_identity": engine_host_identity,
            "operation_store": self.store, "backend": self,
            "host_permission_check": self._host_permission_check,
            "host_publish_destination_resolver": (
                self._host_provider_resolve_destination
                if callable(getattr(provider, "resolve_destination", None)) else None
            ),
            "host_authorization_scope_verifier": (
                self._host_provider_verify_scope
                if callable(getattr(provider, "verify_scope", None)) else None
            ),
        }
        data = artifact_publish(None, "", {**dict(arguments), "_managed_context": context})
        return {"success": True, "data": data,
                "execution": {"operation_id": operation_id, "request_id": request_id,
                              "idempotency_key": idempotency_key, "project_id": project_id}}
    def _bind_model_project(self, model_ref, project_id):
        key = self._model_project_key(model_ref)
        existing = self.store.get_metadata("revisions", key)
        existing_project = existing.get("project_id") if isinstance(existing, Mapping) else None
        if existing_project is not None and existing_project != project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "ModelRef is already bound to a different project")
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise ExecutionContractError("INVALID_REQUEST", "execution.project_id must be a nonempty string")
        if project_id is not None:
            self._model_project_bindings[key] = project_id
        elif existing_project is not None:
            self._model_project_bindings[key] = existing_project
        else:
            self._model_project_bindings[key] = None

    def context(self, operation_id, callback):
        if self.worker is not None:
            return self.worker.operation_context(operation_id, on_request_event=callback)
        return nullcontext()

    def _bind_confirmed_worker_endpoint(self, endpoint, port, canonical_host):
        """Bind only after Worker health reports the exact connected endpoint.

        This also handles a Worker injected by the owning application. Its
        being connected is not itself proof that it is connected to the
        endpoint named by a new control session.
        """
        if self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "a persistent Worker is required")
        health = self.worker.health()
        if not isinstance(health, dict):
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "Worker health did not return endpoint identity")
        if health.get("connected") is True:
            if health.get("server") != endpoint:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "worker is connected to a different endpoint")
        else:
            self.worker.client().connect(port, canonical_host)
        verified = self.worker.health()
        if not isinstance(verified, dict):
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "Worker health did not confirm endpoint identity")
        if verified.get("connected") is not True or verified.get("server") != endpoint:
            raise ExecutionContractError(
                "MODEL_IDENTITY_MISMATCH",
                "Worker health did not confirm the exact connected COMSOL endpoint",
            )
        self.endpoint_key = endpoint
        return verified

    @staticmethod
    def _parse_socket_endpoint(value: Any) -> tuple[str, int] | None:
        if not isinstance(value, str) or not value:
            return None
        text = value.strip()
        if text.startswith("[") and "]" in text:
            end = text.find("]")
            host, suffix = text[1:end], text[end + 1:]
            if not suffix.startswith(":"):
                return None
            port_text = suffix[1:]
        else:
            if ":" not in text:
                return None
            host, port_text = text.rsplit(":", 1)
        try:
            address = ipaddress.ip_address(host.strip("[]")).compressed
            port = int(port_text)
        except (TypeError, ValueError):
            return None
        if not 1 <= port <= 65535:
            return None
        return address, port

    @classmethod
    def _observe_session_peer(cls, worker, port: int, runtime_metadata: Mapping[str, Any]) -> CanonicalSocket | None:
        """Return one OS-observed remote peer for this exact Worker process."""
        pid = runtime_metadata.get("pid")
        if type(pid) is not int or pid <= 1:
            return None
        try:
            from ._g2_isolation import _row_connection, _socket_rows
            rows = _socket_rows(port)
        except Exception:
            return None
        peers: set[CanonicalSocket] = set()
        for row in rows:
            if not isinstance(row, Mapping) or row.get("pid") != pid or row.get("state") != "ESTABLISHED":
                continue
            _local, remote = _row_connection(row)
            parsed = cls._parse_socket_endpoint(remote)
            if parsed is not None and parsed[1] == port:
                peers.add(CanonicalSocket(*parsed))
        return next(iter(peers)) if len(peers) == 1 else None

    @staticmethod
    def _session_server_instance_id(peer: CanonicalSocket, reply: Mapping[str, Any]) -> str:
        material = "\0".join((peer.address, str(peer.port), str(reply["instance_id"]),
                              str(reply["generation"]), str(reply["engine_version"])))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def connect_session(self, *, runtime: SessionRuntimeConfig, project_id: str, session_id: str,
                        host: str, port: int, operation_id: str, request_id: str,
                        event_callback, credentials: Mapping[str, Any] | None = None,
                        rpc_timeout_s: float = 30.0, project_permissions=None,
                        existing_worker=None, server_ownership: str = "shared",
                        owned_process: OwnedServerProcessIdentity | None = None,
                        owned_server_handle: Any | None = None,
                        worker_process_factory: Any | None = None):
        """Attach one private Worker to an already-listening endpoint.

        This route never touches ``_server`` globals, mutates process
        environment, or assumes ownership of the COMSOL server.
        """
        from ._java_worker import (JavaWorkerError, JavaWorkerPaths, JavaWorkerTimeout,
                                   PersistentJavaWorker, _structured_worker_unknown)

        if not isinstance(runtime, SessionRuntimeConfig):
            raise SessionConnectFailure("RUNTIME_CONFIGURATION_REQUIRED", "local runtime configuration is unavailable",
                                        safe_retry=True, uncertain=False, dispatched=False)
        if server_ownership not in {"shared", "mcp_managed", "user_owned"}:
            raise SessionConnectFailure("SERVER_OWNERSHIP_UNKNOWN", "Server ownership classification is invalid",
                                        safe_retry=False, uncertain=False, dispatched=False)
        if owned_process is not None and not isinstance(owned_process, OwnedServerProcessIdentity):
            raise SessionConnectFailure("SERVER_OWNERSHIP_UNKNOWN", "Server process identity is malformed",
                                        safe_retry=False, uncertain=False, dispatched=False)
        if (server_ownership == "mcp_managed") != (owned_process is not None):
            raise SessionConnectFailure("SERVER_OWNERSHIP_UNKNOWN", "MCP-managed Server requires its exact live process identity",
                                        safe_retry=False, uncertain=False, dispatched=False)
        try:
            runtime_for_worker = runtime
            lan_pin = None
            if server_ownership == "shared" and os.environ.get("COMSOL_LAN_PROFILE"):
                from ._lan_host import shared_binding
                lan_pin = shared_binding(host, port)
                runtime_for_worker = replace(runtime, preferences_dir=lan_pin[0])
                if existing_worker is not None and existing_worker.paths.private_prefs != lan_pin[0]:
                    raise ValueError("Shared Server preferences changed")
            session_home = session_state_directory(runtime.session_state_root, project_id, session_id)
            private_mkdir(session_home, parents=True, exist_ok=True)
            if session_home.is_symlink() or not session_home.resolve().is_relative_to(runtime.session_state_root.resolve()):
                raise ValueError("session state directory is not private")
            worker_state = session_home / "worker"
            if server_ownership == "mcp_managed":
                backend_home = self.home.resolve(strict=True)
                session_home_real = session_home.resolve(strict=True)
                if self.home.is_symlink() or backend_home.parent != session_home_real:
                    raise ValueError("managed Worker backend is not bound to this session")
                from ._session_server import owned_server_preferences_directory

                preferences = owned_server_preferences_directory(
                    runtime, project_id, session_id, owned_process,
                    server_handle=owned_server_handle, process_factory=worker_process_factory,
                )
                runtime_for_worker = replace(runtime, preferences_dir=preferences)
            else:
                preferences = runtime_for_worker.preferences_dir
            if preferences.is_symlink():
                raise ValueError("COMSOL preferences directory cannot be a symlink")
            if server_ownership == "mcp_managed":
                if not preferences.is_dir():
                    raise ValueError("owned Server preferences directory is unavailable")
            else:
                private_mkdir(preferences, parents=True, exist_ok=True)
            if not isinstance(host, str) or not host.strip() or type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("endpoint is invalid")
            if existing_worker is not None:
                # Lifecycle reconnect must use the exact retained Worker and
                # prove it is already alive before issuing another connect.
                # Never call start() here: it may create a replacement child
                # after the original handle has become unreachable.
                worker = existing_worker
            elif self.session_worker_factory is not None and worker_process_factory is None:
                # This injection is reserved for deterministic tests/host
                # adapters. The default production path below always validates
                # the inspected installation, JDK and exact classpath.
                worker = self.session_worker_factory(runtime_for_worker, worker_state)
            else:
                paths = JavaWorkerPaths(
                    runtime_for_worker.installation_root,
                    runtime_for_worker.java_executable.parent.parent,
                    runtime_for_worker.preferences_dir,
                    project_root=self.project_root,
                )
                paths.validate()
                classpath, _manifest_hash, _jar_count, _jar_hash = paths.classpath()
                observed_classpath = tuple(Path(item) for item in classpath.split(paths.classpath_separator) if item)
                if observed_classpath != runtime.classpath:
                    raise ValueError("runtime classpath changed after trusted inspection")
                worker = PersistentJavaWorker(paths, state_dir=worker_state,
                                              process_factory=worker_process_factory)
        except Exception as exc:
            raise SessionConnectFailure(
                "RUNTIME_CONFIGURATION_REQUIRED", "local Worker runtime configuration failed validation",
                safe_retry=True, uncertain=False, dispatched=False,
            ) from exc

        runtime_metadata = None
        reply = None
        dispatched = False
        worker_started = False

        def checked_metadata():
            operation_context = getattr(worker, "operation_context", None)
            scope = operation_context(operation_id, on_request_event=event_callback) if callable(operation_context) else nullcontext()
            with scope:
                metadata = worker.runtime_metadata()
                if _structured_worker_unknown(metadata):
                    error = JavaWorkerError("Worker health is unresolved", reply=metadata)
                    latch = getattr(worker, "_latch_operation_unknown", None)
                    if callable(latch):
                        latch(error)
                    raise error
                return metadata

        try:
            if existing_worker is None:
                worker.start()
                worker_started = True
            else:
                # The handle is known to have existed already.  A health
                # failure leaves its process/request state unknown and must
                # not trigger a Worker replacement.
                worker_started = True
            runtime_metadata = checked_metadata()
            if not isinstance(runtime_metadata, Mapping):
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "Worker identity is unavailable",
                                            safe_retry=False, uncertain=True, dispatched=False, worker=worker)
            if runtime_metadata.get("connected") is True:
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "private Worker already has a server binding",
                                            safe_retry=False, uncertain=True, dispatched=False, worker=worker,
                                            runtime_metadata=runtime_metadata)
            resolved = dict(credentials or {})
            user, password = resolved.get("user", ""), resolved.get("password", "")
            if not isinstance(user, str) or not isinstance(password, str):
                raise SessionConnectFailure("AUTHORIZATION_REQUIRED", "resolved connection credentials are malformed",
                                            safe_retry=True, uncertain=False, dispatched=False, worker=worker,
                                            runtime_metadata=runtime_metadata)
            operation_context = getattr(worker, "operation_context", None)
            scope = operation_context(operation_id, on_request_event=event_callback) if callable(operation_context) else nullcontext()
            with scope:
                if lan_pin and shared_binding(host, port) != lan_pin:
                    raise ValueError("Shared Server changed before attach")
                dispatched = True
                reply = worker.client().connect(
                    port, host, request_id=request_id, rpc_timeout_s=rpc_timeout_s,
                    user=user, password=password,
                )
                if _structured_worker_unknown(reply):
                    error = JavaWorkerError("Worker connect result is unresolved", reply=reply)
                    latch = getattr(worker, "_latch_operation_unknown", None)
                    if callable(latch):
                        latch(error)
                    raise error
            if not isinstance(reply, Mapping):
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "Worker connect reply is malformed",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            reply = dict(reply)
            generation, instance = reply.get("generation"), reply.get("instance_id")
            if (reply.get("connected") is not True or not isinstance(reply.get("server"), str)
                    or type(generation) is not int or generation < 1
                    or not isinstance(instance, str) or not instance
                    or not isinstance(reply.get("engine_version"), str) or not reply["engine_version"]):
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "Worker did not return an exact remote connect identity",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            if reply["server"] != f"{host}:{port}":
                raise SessionConnectFailure("MODEL_IDENTITY_MISMATCH", "remote connect reply differs from the requested endpoint",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            try:
                runtime_metadata = checked_metadata()
            except Exception as exc:
                if getattr(exc, "execution_state_unknown", False) is True:
                    raise
            if (not isinstance(runtime_metadata, Mapping)
                    or runtime_metadata.get("instance_id") != instance
                    or runtime_metadata.get("generation") != generation
                    or runtime_metadata.get("connected") is not True
                    or runtime_metadata.get("server") != reply["server"]):
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "Worker health does not agree with its connect reply",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            observer = self.session_peer_observer or self._observe_session_peer
            try:
                peer = observer(worker, port, runtime_metadata)
            except Exception:
                peer = None
            if not isinstance(peer, CanonicalSocket) or peer.port != port:
                raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "connected remote peer could not be independently observed",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            if lan_pin and (peer.address != host or shared_binding(host, port) != lan_pin):
                raise SessionConnectFailure("SERVER_OWNERSHIP_UNKNOWN", "shared Server binding changed",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
            if owned_process is not None and not owned_process.attests_peer(peer):
                raise SessionConnectFailure("SERVER_OWNERSHIP_UNKNOWN", "observed remote peer is not attested by the retained Server listener",
                                            safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                                            reply=reply, runtime_metadata=runtime_metadata)
        except SessionConnectFailure:
            raise
        except JavaWorkerTimeout as exc:
            message = ("Worker connect timed out; preserve the original Worker handle" if dispatched
                       else "Worker startup timed out; preserve the original Worker handle")
            raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", message,
                                        safe_retry=False, uncertain=True, dispatched=dispatched, worker=worker,
                                        reply=exc.reply, runtime_metadata=runtime_metadata) from exc
        except JavaWorkerError as exc:
            if not exc.execution_state_unknown:
                try:
                    runtime_metadata = checked_metadata()
                except Exception as metadata_error:
                    if getattr(metadata_error, "execution_state_unknown", False) is True:
                        exc = metadata_error
            detail = str(exc).casefold()
            unsafe_start = not worker_started and any(token in detail for token in (
                "alive but unreachable", "do not start a replacement", "identity cannot be verified",
                "manual reconciliation is required",
            ))
            unknown = bool(getattr(exc, "execution_state_unknown", False)) or unsafe_start
            raise SessionConnectFailure(
                "EXECUTION_STATE_UNKNOWN" if unknown else "ENGINE_UNRESPONSIVE",
                "Worker connect failed; inspect the original Worker before retrying" if unknown else "Worker refused the connection before an uncertain remote state",
                safe_retry=not unknown, uncertain=unknown, dispatched=dispatched, worker=worker,
                reply=getattr(exc, "reply", None), runtime_metadata=runtime_metadata,
            ) from exc
        except Exception as exc:
            raise SessionConnectFailure("EXECUTION_STATE_UNKNOWN", "Worker connect ended without a verified result",
                                        safe_retry=False, uncertain=dispatched or worker_started, dispatched=dispatched,
                                        worker=worker, reply=reply, runtime_metadata=runtime_metadata) from exc

        # Once the Worker has attached, even local ledger/service/cache writes
        # are part of the uncertain lifecycle.  A disk or constructor failure
        # here must return the exact live handle to the daemon for UNKNOWN
        # reconciliation; it must never look like a pre-dispatch refusal.
        reply_with_peer = {**reply, "observed_peer": {"address": peer.address, "port": peer.port}}
        try:
            server_id = self._session_server_instance_id(peer, reply)
            remote_build = reply.get("engine_build")
            if not isinstance(remote_build, str) or not remote_build.strip():
                remote_build = None
            worker_identity = {
                "runtime_id": runtime.runtime_id,
                "worker_instance_id": instance,
                "connection_epoch": generation,
                "server_instance_id": server_id,
                "server_ownership": server_ownership,
                "endpoint": reply["server"],
                "observed_peer": {"address": peer.address, "port": peer.port},
                "remote_engine_version": reply["engine_version"],
                "remote_engine_build": remote_build,
                "remote_engine_build_source": "remote-connect-reply" if remote_build is not None else "NOT_REPORTED",
            }
            permissions = set(project_permissions or ()) & self.host_permission_ceiling
            ledger = SessionLedger(session_id, server_id, server_ownership=server_ownership, permissions=permissions)
            self.worker = worker
            self.worker_identity = worker_identity
            backend = self

            class Adapter:
                def model_snapshot(self, tag):
                    raw = backend.worker.backend_snapshot(tag)
                    if (raw.get("generation") != generation or raw.get("instance_id") != instance
                            or raw.get("server_instance_id") != reply["server"]):
                        raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "Worker connection epoch changed")
                    return {**raw, "server_instance_id": server_id}

            self.service = ExecutionService(ledger, Adapter(), project_root=self.project_root,
                                            on_state_change=lambda event: self.persist())
            self.endpoint_key = reply["server"]
            self._bind_runtime_observation_context(
                installation_root=runtime.installation_root, runtime_id=runtime.runtime_id,
                worker_instance_id=instance, connection_epoch=generation,
                server_instance_id=server_id, endpoint=reply["server"], legacy=False,
                configured_version=runtime.comsol_version)
            self.cached = {
                "connected": True,
                "session_id": session_id,
                "runtime_id": runtime.runtime_id,
                "server_ownership": server_ownership,
                "endpoint": reply["server"],
                "observed_peer": {"address": peer.address, "port": peer.port},
                "worker": {k: v for k, v in runtime_metadata.items() if k != "token"},
                "remote_engine_version": reply["engine_version"],
                "remote_engine_build": worker_identity["remote_engine_build"],
                "remote_engine_build_source": worker_identity["remote_engine_build_source"],
            }
            self.persist()
            return {"worker": worker, "reply": reply_with_peer, "runtime_metadata": dict(runtime_metadata),
                    "peer": peer, "worker_identity": dict(worker_identity), "server_instance_id": server_id,
                    "server_ownership": server_ownership, "owned_process": owned_process}
        except SessionConnectFailure:
            raise
        except Exception as exc:
            self.worker = worker
            raise SessionConnectFailure(
                "EXECUTION_STATE_UNKNOWN",
                "Worker attached, but managed session initialization or durable persistence failed",
                safe_retry=False, uncertain=True, dispatched=True, worker=worker,
                reply=reply_with_peer, runtime_metadata=runtime_metadata,
            ) from exc

    def connect(self, arguments, operation_id, event_callback, *, project_id=None):
        from ._java_worker import PersistentJavaWorker, JavaWorkerPaths
        import comsol_mcp._server as srv
        host = str(arguments.get("host") or "localhost")
        if os.environ.get("COMSOL_LAN_PROFILE") and host not in ("127.0.0.1", "localhost"):
            raise ExecutionContractError("PERMISSION_DENIED", "A LAN profile only attaches to Windows loopback")
        port = arguments.get("port", srv.DEFAULT_PORT)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ExecutionContractError("INVALID_REQUEST", "server port must be an integer in range")
        try:
            canonical_host = socket.gethostbyname(host)
        except OSError as exc:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "server hostname could not be resolved") from exc
        key = f"{canonical_host}:{port}"
        if self.endpoint_key and key != self.endpoint_key:
            raise ExecutionContractError("PERMISSION_DENIED", "a control service is bound to one server endpoint")
        if self.worker is None:
            root = os.environ.get("COMSOL_ROOT")
            java = os.environ.get("COMSOL_JAVA_HOME") or os.environ.get("JAVA_HOME")
            if not root or not java:
                raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "COMSOL_ROOT and COMSOL_JAVA_HOME must be configured")
            digest = hashlib.sha256(key.encode()).hexdigest()
            from ._lock_coordination import check_legacy_lock, lock_root, prepare_lock_root
            root_dir = lock_root()
            prepare_lock_root(root_dir)
            self.server_lock = ProcessLock(root_dir / f"server-{digest}.lock")
            try:
                check_legacy_lock(key, worker=False)
            except Exception:
                self.server_lock.close()
                self.server_lock = None
                raise
            prefs = os.environ.get("COMSOL_PREFS_DIR")
            paths = JavaWorkerPaths(Path(root), Path(java), Path(prefs) if prefs else None,
                                    project_root=self.project_root)
            self.worker = PersistentJavaWorker(paths, state_dir=self.home / "worker")
        # Explicit reconnect can replace a confirmed-dead Worker. start() refuses
        # an alive but unreachable endpoint and never replays an engine request.
        self.worker.start()
        with self.context(operation_id, event_callback):
            self._bind_confirmed_worker_endpoint(key, port, canonical_host)
            runtime = self.worker.runtime_metadata()
            instance = runtime.get("instance_id")
            generation = runtime.get("generation")
            if not instance or type(generation) is not int:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker connection identity unavailable")
            # ``server_instance_id`` is a compatibility wire field for the
            # bound execution epoch, not a durable OS-process identity.  It
            # deliberately changes when the Worker reconnects so old handles
            # fail closed; evidence must retain the separately verified server
            # PID/endpoint when it needs to identify the persistent server.
            server_id = hashlib.sha256(f"{key}:{instance}:{generation}".encode()).hexdigest()
            session_id = "session-" + hashlib.sha256(key.encode()).hexdigest()[:24]
            identity = {"runtime_id": "runtime-" + instance, "worker_instance_id": instance,
                        "connection_epoch": generation, "server_instance_id": server_id, "endpoint": key}
            if self.service is None or self.worker_identity != identity:
                saved = self.store.get_metadata("sessions", session_id)
                if saved:
                    ledger, unknown = restore_runtime_state(self.store, session_id, identity)
                else:
                    ledger = SessionLedger(session_id, server_id)
                # Trusted Java is an explicit deployment capability.  It is
                # never implied by a successful connection and is not an OS
                # sandbox; operators must opt in before the daemon starts.
                ledger.permissions.discard("trusted_code")
                if "trusted_code" in self.host_permission_ceiling:
                    ledger.permissions.add("trusted_code")
                backend = self
                class Adapter:
                    def model_snapshot(self, tag):
                        raw = backend.worker.backend_snapshot(tag)
                        if raw.get("server_instance_id") != key or raw.get("generation") != generation or raw.get("instance_id") != instance:
                            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "worker connection epoch changed")
                        return {**raw, "server_instance_id": server_id}
                self.worker_identity = identity
                self.service = ExecutionService(ledger, Adapter(), project_root=self.project_root,
                                                on_state_change=lambda event: self.persist())
            # Host-level actions are a separate opt-in. In particular, a
            # successful Worker connection never grants license checkout.
            # Reapply only the deployment ceiling captured when this backend
            # was constructed. This strips stale persisted grants when a new
            # backend starts with the capability disabled, while environment
            # changes during this backend's lifetime cannot expand or revoke
            # its startup ceiling; restart the backend to apply a deployment
            # configuration change.
            ledger = self.service.ledger
            ledger.permissions.discard("host_control")
            ledger.permissions.discard("trusted_code")
            if "trusted_code" in self.host_permission_ceiling:
                ledger.permissions.add("trusted_code")
            if "host_control" in self.host_permission_ceiling:
                ledger.permissions.add("host_control")
            srv._remote_client_factory = self.worker.client
            srv._client = self.worker.client()
            srv._client_connected = True
            srv._connected_host, srv._connected_port = canonical_host, port
            srv._server_started_by_mcp = False
            self._bind_runtime_observation_context(
                installation_root=getattr(getattr(self.worker, "paths", None), "comsol_root", None),
                runtime_id="runtime-" + instance, worker_instance_id=instance,
                connection_epoch=generation, server_instance_id=server_id, endpoint=key, legacy=True)
            self.cached = {"connected": True, "server_ownership": "shared", "endpoint": key,
                           "session_id": session_id, "server_instance_id": server_id,
                           "external_change_detection": _external_change_detection_metadata(),
                           "trusted_code": {"enabled": "trusted_code" in self.service.ledger.permissions,
                                            "os_sandbox": False, "config": "COMSOL_MCP_TRUSTED_CODE"},
                           "host_control": {"enabled": "host_control" in self.service.ledger.permissions,
                                             "scope": "current managed session",
                                             "config": self.host_control_config},
                           "worker": {k: v for k, v in runtime.items() if k != "token"}}
            try:
                self.persist()
            except Exception as exc:
                # The Worker is already connected.  A durable-state failure
                # must retain that handle and prevent a normal retry.
                details = {"cause_type": type(exc).__name__}
                if isinstance(exc, ExecutionContractError):
                    details["cause_code"] = exc.code
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "Worker connected, but managed runtime persistence failed",
                    safe_retry=False,
                    details=details,
                ) from exc
            model_name = str(arguments.get("model_name") or "").strip()
            if model_name:
                found = [m for m in srv._client.models() if m.name() == model_name or str(m.java.tag()) == model_name]
                if len(found) != 1:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model_name is not unique on this server")
                return self.adopt(str(found[0].java.tag()), project_id=project_id)
            return {"success": True, "data": dict(self.cached),
                    "execution": {"session_id": session_id, "model_ref": None, "revision": None}}

    def persist(self):
        if self.service is None or self.worker_identity is None:
            return
        ledger = self.service.ledger
        if callable(getattr(self.store, "persist_runtime_snapshot", None)):
            snapshot = runtime_state_snapshot(ledger, self.worker_identity)
            lineage = getattr(ledger, "_legacy_project_lineage", {})
            self.store.persist_runtime_snapshot(snapshot, self._model_project_bindings,
                                                lineage, self.project_authorizer)
            ledger._legacy_project_lineage = {}
            return
        save_runtime_state(self.store, ledger, self.worker_identity)
        for state in ledger._models.values():
            key = self._model_project_key(state.ref.as_dict())
            previous = self.store.get_metadata("revisions", key) or {}
            project_id = self._model_project_bindings.get(key, previous.get("project_id"))
            metadata = {
                "model_ref": state.ref.as_dict(), "revision": state.revision, "dirty": state.dirty,
                "fingerprint": state.fingerprint, "active_operation_id": state.active_operation_id,
                "attribution": "PROJECT_BOUND" if isinstance(project_id, str) else "UNATTRIBUTED",
            }
            if isinstance(project_id, str):
                metadata["project_id"] = project_id
            self.store.put_metadata("revisions", key, metadata)

    def adopt(self, tag, *, project_id=None):
        from ._server import session_server as srv
        from ._model import _set_current_model
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "connect to a server first")
        if "project_write" not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", "model adoption requires project_write")
        model = self.worker.client().model(tag)
        _set_current_model(model, origin="adopted-by-tag")
        metadata = self.service.bind_model(tag, ownership="mcp_owned" if tag in srv._mcp_owned_model_tags else "user_owned")
        ref = metadata.get("execution", {}).get("model_ref")
        if isinstance(ref, Mapping):
            self._bind_model_project(ref, project_id)
        try:
            self.persist()
        except ExecutionContractError as exc:
            if exc.code != "PROJECT_IDENTITY_MISMATCH":
                raise
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "Worker model adoption succeeded but its identity snapshot could not be persisted",
                safe_retry=False,
                details={"cause": exc.as_dict(), "safe_retry": False},
                stage="post_dispatch",
            ) from exc
        return {"success": True, "data": {"model_tag": tag}, **metadata}

    def invoke(self, operation, arguments, execution, operation_id, event_callback):
        _check_code_identity(operation, arguments, execution)
        from ._g2_registry import NODE_ACTIONS
        from ._java_worker import PersistentJavaWorker, handle_lease
        unit_a = NODE_ACTIONS | {"api.describe", "api.invoke", "checkpoint.branch", "api.probe", "checkpoint.diff", "model.compare"}
        aliases = {name.replace(".", "_"): name for name in unit_a}
        operation = aliases.get(operation, operation)
        if operation == "artifact.publish":
            return self._invoke_project_artifact_publish(arguments, execution, operation_id)
        if operation in {"registry_call", "operation_call"} and arguments.get("operation_id") == "api.invoke":
            from ._g2_public_api import routed_arguments
            routed_arguments(operation, arguments)
        if operation == "server_connect":
            return self.connect(arguments, operation_id, event_callback, project_id=execution.get("project_id"))
        if operation == "artifact.register":
            return self._register_project_artifact(arguments, execution, operation_id, event_callback)
        if operation == "job.resume":
            raise ExecutionContractError(
                "CONTROL_PLANE_ROUTE_REQUIRED",
                "job.resume must be admitted and queued by ControlDaemon",
            )
        if operation in CONTROL_IMPLEMENTED_OPERATIONS:
            raise ExecutionContractError(
                "CONTROL_PLANE_ROUTE_REQUIRED",
                f"{operation} must be dispatched by ControlDaemon to the cached operation store",
            )
        local_operations = {"check_server_port", "workflow_info", "mcp_tool_audit", "configure_single_main_workflow"}
        if self.service is None and operation in local_operations:
            if execution.get("model_ref") or execution.get("session_id") or execution.get("expected_revision") is not None:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "no model session is connected")
            args = dict(arguments)
            for field in ("current_main_model_path", "snapshot_dir"):
                if args.get(field):
                    args[field] = str(canonical_project_path(self.project_root, args[field]))
            return ExecutionService._decode_callback(self.registry[operation](args))
        # Registry fallback calls are revalidated against the server-side
        # catalog before nested dispatch.  The nested operation then follows
        # the same service/Worker route as a directly published action.
        if operation in {"registry_call", "operation_call"}:
            inner = arguments.get("operation_id")
            supplied_args = arguments.get("arguments", {})
            if not isinstance(supplied_args, Mapping):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            _check_code_identity(inner, supplied_args, execution)
            if inner in {"code.inspect_run", "code_inspect_run"}:
                project_id = execution.get("project_id")
                if not isinstance(project_id, str) or not project_id.strip():
                    raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "code.inspect_run requires execution.project_id")
            if inner in {"metric.define", "metric.list", "metric.evaluate", "metric.remove", "metric.compare"}:
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(supplied_args))
                if present:
                    raise ExecutionContractError(
                        "INVALID_REQUEST",
                        f"{inner} identity belongs in the outer execution envelope: {', '.join(present)}",
                    )
            if inner in {"model.adopt", "model.inspect"}:
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(supplied_args))
                if present:
                    raise ExecutionContractError(
                        "INVALID_REQUEST",
                        f"{inner} identity belongs in the outer execution envelope: {', '.join(present)}",
                    )
            if inner in {"model.dependencies", "model.package", "model.rebuild_target"}:
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision",
                                   "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(supplied_args))
                if present:
                    raise ExecutionContractError(
                        "INVALID_REQUEST",
                        f"{inner} identity belongs in the outer execution envelope: {', '.join(present)}",
                    )
            if inner == "study.run":
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(supplied_args))
                if present:
                    raise ExecutionContractError(
                        "INVALID_REQUEST",
                        f"study.run identity belongs in the outer execution envelope: {', '.join(present)}",
                    )
            # The public fallback keeps the outer execution envelope separate
            # from the logical operation body.  Materialise its identity in a
            # detached copy before strict catalog validation; this preserves
            # one idempotency/revision gate across both dispatch layers.
            inner_args = dict(supplied_args)
            for name in ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"):
                if name not in inner_args and name in execution:
                    inner_args[name] = execution[name]
            entry = validate_call(inner, inner_args)
            nested_execution = dict(execution)
            for name in ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key"):
                if name not in nested_execution and name in inner_args:
                    nested_execution[name] = inner_args[name]
            if entry.operation_id.startswith("registry."):
                from . import _g2_registry
                if entry.operation_id == "registry.list":
                    data = _g2_registry.registry_list(domain=inner_args.get("domain"), cursor=inner_args.get("cursor"), limit=inner_args.get("limit", 100))
                elif entry.operation_id == "registry.describe":
                    data = _g2_registry.registry_describe(inner_args.get("operation_id", ""))
                elif entry.operation_id == "registry.search":
                    data = _g2_registry.registry_search(inner_args.get("query", ""), domain=inner_args.get("domain"))
                elif entry.operation_id == "registry.manifest":
                    data = _g2_registry.registry_manifest(inner_args.get("profile"))
                else:
                    data = {"operation_id": entry.operation_id}
                return {"success": True, "data": data, "execution": {"operation_id": operation_id}}
            call_args = dict(inner_args)
            if entry.operation_id in LEGACY_FALLBACK_NAMES:
                # Legacy Python callables retain their historical signatures;
                # the envelope identity belongs to the service ticket and
                # must not be injected into ``fn(**args)``.
                call_args = self._g2_body(call_args, entry.operation_id)
            return self.invoke(entry.operation_id, call_args, nested_execution, operation_id, event_callback)
        if operation in {"docs_index", "docs.index", "docs.search", "docs.get", "docs.examples", "docs.error_search",
                         "code_describe_java", "code.describe_java", "code_compile_java", "code.compile_java",
                         "code.inspect_run", "code_inspect_run",
                         "transaction_preview", "transaction.preview", "checkpoint.list", "checkpoint.inspect"}:
            return self._invoke_g2_control(operation, arguments, execution, operation_id)
        if operation in RUNTIME_SCOPED_OPERATIONS:
            # C05: a runtime capability/licence question is a property of the
            # runtime, not of a model.  It is routed without a model_ref and
            # without an expected_revision (an unbound call must succeed), and a
            # model_ref that *is* supplied is used for the inventory read only.
            return self._invoke_runtime_scoped(operation, arguments, execution, operation_id, event_callback)
        if is_implemented(operation) and operation not in {"registry.list", "registry.describe", "registry.search", "registry.manifest", "registry.call"}:
            # G2 actions may be reached directly or through the public
            # operation_call/registry_call fallback.  Bind the persistent
            # Worker's request-event context around both routes so the
            # daemon's original job records submitted and observed request
            # IDs for later reconciliation.  Keep this scope local to the
            # current operation and let operation_context restore any outer
            # context on every exit, including exceptions.
            with self.context(operation_id, event_callback):
                return self._invoke_g2_model(operation, arguments, execution, operation_id, event_callback)
        starter = operation in {"start_visible_main_workflow", "start_visible_main_workflow_async"}
        selections = {"model_create", "model_load", "load_visible_main_model", "load_current_main_model"}
        if (starter or operation in selections) and execution.get("model_ref"):
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model selection requires an unbound request; use its returned model_ref")
        managed_connection = None
        if starter:
            # Keep lifecycle changes inside the managed connection path. Calling
            # legacy server_connect here would disconnect the persistent Worker
            # and invalidate its epoch behind the execution service's back.
            if arguments.get("path"):
                canonical_project_path(self.project_root, arguments["path"])
            managed_connection = self.connect(arguments, operation_id, event_callback)
        if self.service is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "connect to a server first")
        session = execution.get("session_id")
        if session is not None and session != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        ref = model_ref_from_mapping(execution["model_ref"]) if execution.get("model_ref") else None
        if ref:
            self.service.ledger._state_for(ref)  # reject stale refs before any engine call
        stage_marker = execution.get("_w21_stage_marker")
        stage_save_target = None
        if stage_marker is not None:
            expected_phase = {"run_study": "solve", "save_model": "save"}.get(operation)
            if (not isinstance(stage_marker, Mapping) or expected_phase is None
                    or stage_marker.get("phase") != expected_phase
                    or not isinstance(stage_marker.get("attempt_id"), str)
                    or not stage_marker.get("attempt_id")
                    or stage_marker.get("project_id") != execution.get("project_id")
                    or ref is None
                    or stage_marker.get("model_ref") != ref.as_dict()
                    or stage_marker.get("expected_revision") != execution.get("expected_revision")
                    or stage_marker.get("request_id") != execution.get("request_id")
                    or stage_marker.get("operation_id") != operation_id
                    or not isinstance(stage_marker.get("binding_sha256"), str)
                    or len(stage_marker.get("binding_sha256", "")) != 64):
                raise ExecutionContractError(
                    "MODEL_IDENTITY_MISMATCH",
                    "private W21 stage dispatch marker does not match its exact operation identity",
                )
            if expected_phase == "solve":
                if (not isinstance(arguments.get("study_tag"), str)
                        or not arguments.get("study_tag")
                        or stage_marker.get("study_tag") != arguments.get("study_tag")):
                    raise ExecutionContractError(
                        "MODEL_IDENTITY_MISMATCH",
                        "private W21 solve marker does not match the requested study tag",
                    )
            else:
                relative_path = arguments.get("path")
                active_project_root = self._project_root_context.get() or self.project_root
                if (not isinstance(relative_path, str) or not relative_path
                        or stage_marker.get("save_path") != relative_path):
                    raise ExecutionContractError(
                        "PROJECT_IDENTITY_MISMATCH",
                        "private W21 save marker does not match the requested stage output path",
                    )
                stage_save_target = canonical_project_path(active_project_root, relative_path)
                if stage_marker.get("save_target_path") != str(stage_save_target):
                    raise ExecutionContractError(
                        "PROJECT_IDENTITY_MISMATCH",
                        "private W21 save marker does not match its canonical project output path",
                    )
            marker_binding = self.model_project_binding(ref.as_dict())
            if (marker_binding.get("attribution") != "PROJECT_BOUND"
                    or marker_binding.get("project_id") != execution.get("project_id")):
                raise ExecutionContractError(
                    "PROJECT_IDENTITY_MISMATCH",
                    "private W21 stage dispatch has no exact registered project/ModelRef binding",
                )
        callback_target = [event_callback]

        def dynamic_worker_event(event):
            callback = callback_target[0]
            if callable(callback):
                callback(event)

        with self.context(operation_id, dynamic_worker_event):
            if operation == "model_adopt":
                return self.adopt(arguments["model_tag"], project_id=execution.get("project_id"))
            if operation == "model_inspect":
                refresh = self._validate_model_inspect_refresh(arguments, execution)
                if ref is None:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model_ref is required")
                if refresh:
                    reconciled = self.service.reconcile(ref)
                    coverage = reconciled["model_snapshot"]["coverage"]
                    return {"success": True, "data": {
                        "model_snapshot": reconciled.get("model_snapshot"),
                        "scope": f"{coverage}; CAS_NONE; not full-model certification",
                    }, **reconciled}
                return {"success": True, "data": {}, **self.service.inspect(ref)}
            if operation in {"server_start", "server_disconnect", "prune_loaded_models"}:
                raise ExecutionContractError("PERMISSION_DENIED", "shared-server lifecycle changes are not enabled by this backend")
            from ._server import session_server as srv
            from ._model import _set_current_model
            bound_model = None
            if stage_marker is not None:
                if (ref is None or self.worker is None or not callable(event_callback)):
                    raise ExecutionContractError(
                        "WORKER_IDENTITY_UNAVAILABLE",
                        "W21 stage dispatch requires a bound ModelRef, Worker, and event callback",
                    )
                backend_binding = {
                    "phase": stage_marker["phase"],
                    "model_tag": ref.model_tag,
                    "model_handle": None,
                    "worker_generation": getattr(self.worker, "generation", None),
                    "save_target_path": str(stage_save_target) if stage_save_target is not None else None,
                    "model_ref": ref.as_dict(),
                    "project_id": execution.get("project_id"),
                    "attempt_id": stage_marker["attempt_id"],
                    "expected_revision": stage_marker["expected_revision"],
                    "request_id": stage_marker["request_id"],
                    "operation_id": operation_id,
                    "binding_sha256": stage_marker["binding_sha256"],
                }
                if (type(backend_binding["worker_generation"]) is not int
                        or backend_binding["worker_generation"] < 1):
                    raise ExecutionContractError(
                        "WORKER_IDENTITY_UNAVAILABLE",
                        "W21 stage dispatch has no current Worker generation",
                    )
                original_event_callback = event_callback

                def bound_stage_event(event):
                    enriched = dict(event) if isinstance(event, Mapping) else {"event": event}
                    enriched["w21_backend_binding"] = dict(backend_binding)
                    original_event_callback(enriched)

                # Model resolution and _set_current_model can perform genuine
                # Worker reads (including getFilePath) before the solve/save
                # callback is entered. Bind those requests to the stage before
                # issuing them; the first model command has no handle yet, so
                # its exact tag/ModelRef/attempt binding deliberately carries
                # model_handle=None until the returned RemoteModel is known.
                callback_target[0] = bound_stage_event
                bound_model = self.worker.client().model(ref.model_tag)
                if (not isinstance(getattr(bound_model, "_handle", None), str)
                        or not bound_model._handle
                        or type(getattr(bound_model, "_generation", None)) is not int
                        or bound_model._generation != backend_binding["worker_generation"]):
                    raise ExecutionContractError(
                        "WORKER_IDENTITY_UNAVAILABLE",
                        "W21 stage model resolution returned a different Worker handle or generation",
                    )
                backend_binding["model_handle"] = bound_model._handle
                _set_current_model(bound_model, origin="bound-request")
            elif ref and self.worker is not None:
                bound_model = self.worker.client().model(ref.model_tag)
                _set_current_model(bound_model, origin="bound-request")
            actual = {"run_study_async": "run_study", "start_visible_main_workflow_async": "start_visible_main_workflow"}.get(operation, operation)
            # The stage queue is serialized throughout this preflight and the
            # following dispatch.  Keep the actual Worker events and bind the
            # inventory protocol to the already resolved Model handle/epoch.
            if stage_marker is not None:
                backend_binding["inventory_read"] = True
            leased_legacy_evaluation = actual in {"evaluate_expressions", "get_core_metrics"}
            try:
                if leased_legacy_evaluation and type(self.worker) is PersistentJavaWorker:
                    with handle_lease(self.worker):
                        self._require_external_execution_authority(
                            actual, arguments, model_tag=ref.model_tag if ref is not None else None,
                            project_id=execution.get("project_id"), bound_model=bound_model,
                        )
                else:
                    self._require_external_execution_authority(
                        actual, arguments, model_tag=ref.model_tag if ref is not None else None,
                        project_id=execution.get("project_id"),
                        bound_model=bound_model if stage_marker is not None or leased_legacy_evaluation else None,
                    )
            finally:
                if stage_marker is not None:
                    backend_binding.pop("inventory_read", None)
            # Validate configured paths too, not only paths present in this request.
            # A pathless model_create does not consume either workflow path.
            if self.worker is not None and actual != "model_create":
                from ._state import _read_workflow_state
                workflow = _read_workflow_state()
                for field in ("current_main_model_path", "snapshot_dir"):
                    if workflow.get(field):
                        canonical_project_path(self.project_root, workflow[field])
            callback = self.registry.get(actual)
            if starter:
                from ._tools_workflow import _start_visible_main_workflow_payload
                callback = lambda args: {"success": True, "data": _start_visible_main_workflow_payload(
                    **args, action=actual, managed_connection=managed_connection)}
            if callback is None:
                raise ExecutionContractError("UNSUPPORTED_OPERATION", "operation has no managed implementation")
            # T37: a managed public save_model either runs the real G3 model.save
            # route (private staging, hashed registration preflight, durable
            # saved_model row) or is refused before any side effect.  An
            # unprovable shape gets no raw-save fallback and there is no
            # dispatch-wide authority token that the raw save helpers honour.
            # The private W21 stage save keeps its marker-bound baseline route;
            # this round changes only the save_model difference, leaving the
            # snapshot/commit entries on their baseline restrictions with no new
            # bypass and no unconditional block.
            commit_admission = None
            # The publisher reports the exact digest it published, so the legacy artifact
            # harvest below leaves that one content-addressed key to the authoritative
            # schema-v2 registration the publication already wrote, while every other path
            # this operation touched (the snapshot copy, for example) is harvested as before.
            commit_publications = {"digests": set()}
            if actual == "commit_current_main_model" and stage_marker is None:
                commit_admission = self._managed_commit_target_evidence(execution, ref)
            publisher_token = None
            if commit_admission is not None:
                from ._tools_snapshot import reset_managed_main_publisher, set_managed_main_publisher
                publisher_token = set_managed_main_publisher(self._managed_main_commit_publisher(
                    commit_admission, execution, ref, operation_id, session, commit_publications))
            bridge_produced = False
            try:
                if actual == "save_model" and stage_marker is None:
                    result = self._managed_save_model_route(
                        arguments, execution, ref, operation_id, session, bound_model)
                    bridge_produced = True
                else:
                    result = self.service.execute_legacy(actual, callback, arguments, model_ref=ref,
                        expected_revision=execution.get("expected_revision"), request_id=execution.get("request_id"),
                        session_id=session, path_parameters=("path", "current_main_model_path", "snapshot_dir"))
            finally:
                if publisher_token is not None:
                    reset_managed_main_publisher(publisher_token)
            if (actual in {"run_study", "save_model"} and result.get("success") is True
                    and ref is not None and stage_marker is not None):
                requested_project = execution.get("project_id")
                project_binding = self.model_project_binding(ref.as_dict())
                reply_execution = result.get("execution")
                if (not isinstance(requested_project, str) or not requested_project
                        or not isinstance(reply_execution, Mapping)
                        or project_binding.get("attribution") != "PROJECT_BOUND"
                        or project_binding.get("project_id") != requested_project):
                    raise ExecutionContractError(
                        "PROJECT_IDENTITY_MISMATCH",
                        f"{actual} reply cannot be bound to the exact registered project and ModelRef",
                    )
                result["execution"] = {**reply_execution, "project_id": requested_project}
            if not ref and (actual in selections or starter) and result.get("success") and self.worker is not None:
                tag = str(srv._current_model.java.tag())
                bound = self.service.bind_model(tag, ownership="mcp_owned" if tag in srv._mcp_owned_model_tags else "user_owned")
                ref_mapping = bound.get("execution", {}).get("model_ref")
                if isinstance(ref_mapping, Mapping):
                    self._bind_model_project(ref_mapping, execution.get("project_id"))
                result["execution"] = bound["execution"]
                result["data"]["model_tag"] = tag
            if (not ref and (actual in selections or starter) and result.get("success") is True
                    and self.worker is not None):
                try:
                    self.persist()
                except ExecutionContractError as exc:
                    if exc.code != "PROJECT_IDENTITY_MISMATCH":
                        raise
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        "Worker model selection succeeded but its identity snapshot could not be persisted",
                        safe_retry=False,
                        details={"cause": exc.as_dict(), "safe_retry": False},
                        stage="post_dispatch",
                    ) from exc
            else:
                self.persist()
            # A bridged save already wrote its durable schema-v2 saved_model row;
            # the legacy thin row shares the same digest key and would replace it.
            if (result.get("success") and not bridge_produced
                    and actual in {"save_model", "save_main_model_snapshot", "commit_current_main_model"}):
                self._artifacts(result, actual, already_registered=commit_publications["digests"])
            return result

    @staticmethod
    def _g2_alias(operation: str) -> str:
        return operation.replace(".", "_")

    def _managed_commit_target_evidence(self, execution, ref) -> None:
        """Refuse a raw commit overwrite unless this ModelRef proves it owns the target.

        commit_current_main_model copies a snapshot, relabels the live model and then
        issues a raw in-place save on the persisted current_main_model_path.  A new
        destination and an ordinary project file keep that authorized lane.  What must
        not happen is replacing bytes a managed public save published at that
        destination while the requesting ModelRef cannot show it may replace them.

        Every read below is a keyed seek inside the scope this request was admitted
        for, and the decision is taken from the target itself, never from its content.
        The digest, device and inode are read through this request's own admitted root
        binding, and the three save records are keyed by that target identity: the
        admitted scope plus the destination, the admitted scope plus the physical
        object, or the physical object plus its bytes with no owner fields at all.  No
        other project's record, root, path or identity is read, and a refusal carries
        only the side-effect counters.  A store read error, a malformed or conflicting
        record, a changed physical object or a missing terminal receipt stays a
        refusal; none of them is ever downgraded to the ordinary-file lane.

        A record is only a pointer.  _save_target_receipt_proven re-reads the durable
        public save operation and requires SUCCEEDED plus a result binding this
        project, this ModelRef and these bytes, so a save that failed, was fenced
        UNKNOWN or whose ledger write was rolled back grants nothing even when a row
        survives.  A different ModelRef may stand for the publisher only through the
        accepted durable model.load reopen proof, and only after that registration is
        matched to this destination and this object.  Before an authorization is
        returned the same target is re-read through the same binding, so a target that
        changed during the check keeps the write refused.

        Like the accepted save bridge, the refusal precedes the commit callback's copy
        snapshot, both raw saves, the model label write and the workflow advance; it is
        not a claim that no Worker read happened, because model resolution already read
        the bound model.
        """
        from ._artifact_store import (_capture_project_artifact_identity, _hash_regular_artifact,
                                      _pinned_record_identity, local_artifact_host_identity,
                                      local_engine_host_identity)
        from ._g3_managed_models import (MODEL_SAVE_ROLE, _assert_registered_target_lineage,
                                         _bound_project_root_identity, _durable_load_lineage_matches,
                                         _model_ref_lineage_matches, _registered_save_target_matches,
                                         _save_object_key, _save_object_row_ok, _save_publish_key,
                                         _save_publish_marker_ok, _save_target_evidence_row_ok,
                                         _save_target_key, _save_target_receipt_proven)
        from ._state import _read_workflow_state
        from pathlib import PurePosixPath

        closed = {"engine_save_calls": 0, "snapshot_saved": False, "model_saved": False,
                  "target_evidence_proven": False}

        def refuse(code: str, message: str, exc: BaseException | None = None):
            error = ExecutionContractError(code, message, stage="pre_dispatch", safe_retry=False,
                                           details=dict(closed))
            if exc is None:
                raise error
            raise error from exc

        if ref is None:
            return
        workflow = _read_workflow_state()
        current_main = str(workflow.get("current_main_model_path", "") or "").strip()
        if not current_main:
            return
        binding = self.project_root_binding
        active_root = Path(self._project_root_context.get() or self.project_root)
        try:
            target = canonical_project_path(active_root, current_main)
            relative = target.relative_to(active_root)
        except ExecutionContractError as exc:
            refuse("PERMISSION_DENIED",
                   "managed commit_current_main_model cannot resolve its persisted main-model target "
                   "inside the admitted project root, so no destination evidence can be proven", exc)
        if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            refuse("INVALID_REQUEST",
                   "managed commit_current_main_model target must name one project-local file")
        relative_posix = relative.as_posix()
        parts = PurePosixPath(relative_posix).parts
        # What this check admitted is what the publication below must use: the same
        # project-local target and, once read, the same file object and bytes.  A refusal
        # never returns one; the caller then keeps the baseline callback untouched.
        admission = {"target": target, "relative": relative_posix}
        # Whether the name already existed is part of what this check admitted.  The
        # publication lane re-checks that answer instead of re-deciding it, so a target
        # that appeared or disappeared during the commit cannot be published under the
        # other lane's guarantees.
        admission["existed"] = target.is_file()
        # The admitted root identity belongs to the admission, not to the decision about
        # this particular target.  A destination that does not exist yet still publishes
        # through the bound route; a dispatch with no admitted root at all keeps the
        # baseline lane, exactly as before this check existed.
        try:
            root_identity = (None if binding is None else
                             _bound_project_root_identity({"project_root": str(self.project_root)},
                                                          binding))
        except (ExecutionContractError, OSError) as exc:
            refuse("PROJECT_IDENTITY_MISMATCH",
                   "the admitted project root binding does not match the root this dispatch uses, "
                   "so no destination evidence is admissible", exc)
        if root_identity is None:
            # With no admitted root there is no bound object identity and no scoped
            # registration, so nothing about this destination can be proven and no
            # publication is installed.  That is the pre-existing lane for a backend
            # without a project binding: nothing is recorded and no foreign scope is read.
            return
        admission["root_identity"] = root_identity
        def read_target() -> tuple[str, Mapping]:
            """One bound read of this exact target: digest plus object identity."""
            if binding is None:
                digest, identity = _hash_regular_artifact(target)
                return digest, identity
            pinned, digest = _capture_project_artifact_identity(binding, parts)
            return digest, _pinned_record_identity(binding, pinned)

        if target.is_file():
            try:
                digest, identity = read_target()
            except (ExecutionContractError, OSError) as exc:
                refuse("OVERWRITE_UNSAFE",
                       "the current commit target cannot be read exactly through the admitted project "
                       "root, so its destination evidence stays unproven and the raw overwrite is refused",
                       exc)
            current_object = (int(identity["device"]), int(identity["inode"]))
            current_size = int(identity["size"])
            admission.update({"digest": digest, "object": current_object, "size": current_size})

        envelope_project = execution.get("project_id")
        if not isinstance(envelope_project, str) or not envelope_project:
            envelope_project = None
        attribution = self.model_project_binding(ref.as_dict())
        bound_project = (attribution.get("project_id")
                         if attribution.get("attribution") == "PROJECT_BOUND" else None)
        if (envelope_project is not None and bound_project is not None
                and envelope_project != bound_project):
            refuse("PROJECT_IDENTITY_MISMATCH",
                   "managed commit_current_main_model project identity disagrees with this "
                   "ModelRef's durable attribution, so no destination evidence is admissible")
        project_id = envelope_project or bound_project
        if project_id is None:
            refuse("PROJECT_IDENTITY_REQUIRED",
                   "managed commit_current_main_model has no project identity in its envelope and no "
                   "durable attribution for this ModelRef, so no destination evidence is admissible")
        admission["project_id"] = str(project_id)
        if not target.is_file():
            # A destination that does not exist yet was never published, so no ownership
            # question arises here; the admitted route still creates the name, and it will
            # not clobber anything that appears in the meantime.
            return admission
        host_identity = local_artifact_host_identity()
        engine_host_identity = local_engine_host_identity(self.endpoint_key)
        context = {
            "project_root": str(self.project_root), "project_root_binding": binding,
            "project_id": str(project_id), "model_ref": ref.as_dict(),
            "operation_store": self.store, "backend": self,
            "host_identity": host_identity, "engine_host_identity": engine_host_identity,
        }

        def get_evidence_rows() -> tuple:
            try:
                return (
                    self.store.get_metadata("save_targets", _save_target_key(
                        project_id=project_id, project_root_identity=root_identity,
                        relative_path=relative_posix, sha256=digest)),
                    self.store.get_metadata("save_targets", _save_object_key(
                        project_id=project_id, project_root_identity=root_identity,
                        device=current_object[0], inode=current_object[1], sha256=digest)),
                    self.store.get_metadata("save_targets", _save_publish_key(
                        device=current_object[0], inode=current_object[1], sha256=digest)),
                )
            except Exception as exc:
                refuse("SAVE_EVIDENCE_UNAVAILABLE",
                       "the save-target evidence could not be read, so this destination stays "
                       "unproven and the raw overwrite is refused", exc)

        try:
            scoped = self.store.get_project_artifact_metadata(
                digest, project_id=str(project_id), project_root_identity=root_identity,
                host_identity=host_identity, engine_host_identity=engine_host_identity)
        except Exception as exc:
            refuse("SAVE_EVIDENCE_UNAVAILABLE",
                   "this project's own saved_model registration could not be read, so this "
                   "destination stays unproven and the raw overwrite is refused", exc)
        if scoped is not None and not isinstance(scoped, Mapping):
            refuse("EVIDENCE_CONFLICT",
                   "this project's saved_model record for the current bytes is unreadable, so the "
                   "raw overwrite stays refused")

        def scoped_matches() -> bool:
            if scoped is None:
                return False
            return _registered_save_target_matches(context, scoped, relative_path=relative_posix,
                                                   sha256=digest, size=current_size)

        def reopen_proven() -> bool:
            """The accepted public model.load proof, for this registration and target."""
            if not scoped_matches():
                return False
            try:
                return bool(_durable_load_lineage_matches(context, scoped))
            except Exception as exc:
                refuse("SAVE_EVIDENCE_UNAVAILABLE",
                       "the public model.load receipt chain for this destination could not be read, "
                       "so the raw overwrite is refused", exc)

        def receipt_proven(operation_id: str, model_ref_in_record: Any, *, proven_path: str) -> bool:
            """Whether the durable public receipt proves this publication, at its own path.

            The path travels with the claim: a destination record is only answered by the
            receipt of the entry that published at that destination, so bytes this model
            saved somewhere else cannot authorize an overwrite here, and a record whose
            receipt names a different path is treated as inconsistent rather than reused.
            """
            try:
                return _save_target_receipt_proven(self.store, operation_id=operation_id,
                                                   project_id=project_id, sha256=digest,
                                                   model_ref=model_ref_in_record,
                                                   relative_path=proven_path)
            except Exception as exc:
                refuse("SAVE_EVIDENCE_UNAVAILABLE",
                       "the durable save receipt behind this destination record could not be read, "
                       "so the raw overwrite is refused", exc)

        def authorize_by(model_ref_in_record: Any) -> None:
            """Same live model, or a proven public reopen, then re-read this same target."""
            if not (_model_ref_lineage_matches(model_ref_in_record, ref.as_dict()) or reopen_proven()):
                refuse("OVERWRITE_MODEL_LINEAGE_UNPROVEN",
                       "this ModelRef holds neither the managed save of these exact bytes at this "
                       "destination nor a public successful model.load receipt that binds it to them, "
                       "so the raw overwrite is refused")
            authorize_after_recheck()

        def authorize_after_recheck() -> None:
            try:
                again_digest, again_identity = read_target()
            except (ExecutionContractError, OSError) as exc:
                refuse("TARGET_CHANGED_AFTER_CHECK",
                       "the persisted main-model target could not be re-read through the admitted root "
                       "before this authorization was returned", exc)
            if (again_digest != digest
                    or (int(again_identity["device"]), int(again_identity["inode"])) != current_object):
                refuse("TARGET_CHANGED_AFTER_CHECK",
                       "the persisted main-model target changed while its destination evidence was "
                       "being checked, so this authorization does not carry over to the write")
            return

        def _object_alias_still_this_target(recorded_path: Any) -> bool:
            """Whether a same-object record still names this object through its own path.

            One admitted file can legitimately be reached under more than one project-local
            name.  That is only a same-object alias when the recorded path is a canonical
            project-local path in this admitted root and still resolves to the exact object
            this request read; anything else is a stale claim about another file.
            """
            if not isinstance(recorded_path, str) or not recorded_path:
                return False
            try:
                alias = canonical_project_path(active_root, recorded_path)
                alias.relative_to(active_root)
                identity = alias.lstat()
            except (ExecutionContractError, OSError, ValueError):
                return False
            import stat as _stat
            return bool(_stat.S_ISREG(identity.st_mode)) and (identity.st_dev, identity.st_ino) == current_object

        target_row, object_row, publish_row = get_evidence_rows()
        if target_row is not None:
            if not _save_target_evidence_row_ok(
                    target_row, project_id=project_id, project_root_identity=root_identity,
                    relative_path=relative_posix, sha256=digest,
                    device=current_object[0], inode=current_object[1]):
                refuse("EVIDENCE_CONFLICT",
                       "the destination record for the bytes currently at the persisted main-model "
                       "target is incomplete or inconsistent, so the raw overwrite stays refused")
            if (int(target_row["device"]), int(target_row["inode"])) != current_object:
                refuse("TARGET_OBJECT_CHANGED",
                       "the file now at the persisted main-model target is not the physical object "
                       "that published these bytes, so the destination record cannot authorize this "
                       "write")
            if not receipt_proven(str(target_row["operation_id"]), target_row["model_ref"],
                                  proven_path=relative_posix):
                refuse("SAVE_RECEIPT_UNPROVEN",
                       "the save record for these bytes has no durable successful public save "
                       "receipt binding this project, this model and these bytes, so it authorizes "
                       "nothing")
            authorize_by(target_row["model_ref"])
            # Authorized: this dispatch publishes through the admission below, whose
            # recorded object identity the publication re-verifies.  The raw lane is not
            # used for a target this route can prove.
            return admission
        if object_row is not None:
            if not _save_object_row_ok(object_row, project_id=project_id,
                                       project_root_identity=root_identity,
                                       device=current_object[0], inode=current_object[1],
                                       sha256=digest):
                refuse("EVIDENCE_CONFLICT",
                       "the same-object record for the bytes currently at the persisted main-model "
                       "target is incomplete or inconsistent, so the raw overwrite stays refused")
            if not _object_alias_still_this_target(object_row.get("relative_path")):
                refuse("EVIDENCE_CONFLICT",
                       "the same-object record names a path that no longer resolves to the file object at "
                       "the persisted main-model target, so it cannot authorize this write")
            if not receipt_proven(str(object_row["operation_id"]), object_row["model_ref"],
                                  proven_path=str(object_row["relative_path"])):
                refuse("SAVE_RECEIPT_UNPROVEN",
                       "the save record for these bytes on this file object has no durable "
                       "successful public save receipt, so it authorizes nothing")
            authorize_by(object_row["model_ref"])
            return admission
        if publish_row is not None:
            if not _save_publish_marker_ok(publish_row, device=current_object[0],
                                           inode=current_object[1], sha256=digest):
                refuse("EVIDENCE_CONFLICT",
                       "the publication marker for the current target object is malformed, so the "
                       "raw overwrite stays refused")
            refuse("OVERWRITE_UNSAFE",
                   "these bytes were published by a managed save on this exact file object in a "
                   "scope this request cannot show covers it, so the raw overwrite stays refused")
        if scoped is not None:
            if (type(scoped.get("schema_version")) is int and scoped.get("schema_version") == 2
                    and scoped.get("role") == MODEL_SAVE_ROLE and not scoped_matches()):
                # A saved_model registration exists for these bytes in this scope, but it
                # names another destination or another object.  It is not authority here, and
                # nothing was published at this target either, so the ordinary-file lane
                # keeps its pre-existing behavior.
                return admission
            if scoped_matches():
                try:
                    _assert_registered_target_lineage(context, scoped)
                except PreWriteRefusal as exc:
                    refuse(exc.code,
                           "managed commit_current_main_model cannot prove it owns the saved_model "
                           "bytes currently at its target: " + str(exc), exc)
                authorize_after_recheck()
                return admission
        return admission

    def _managed_main_commit_publisher(self, admission, execution, ref, operation_id, session,
                                       published=None):
        """Build the one publication a managed commit may use for its main file.

        The publisher exists only for the duration of this commit dispatch and only for the
        target this request's own pre-publication check admitted through the open project
        root binding.  It carries that file object identity, so the real publication refuses
        a target that became a different object, or a different path, after the check instead
        of replacing whatever the name resolves to at publish time.  It reuses the accepted
        G3 model.save publication: private staging, hashed registration preflight, an atomic
        exchange conditioned on the previous object with those bytes retained, the durable
        saved_model registration with its own lineage, one atomic destination record set, and
        a verified rollback when any of that fails.  It widens nothing: the destination is the
        persisted workflow target this dispatch already resolved, never a request argument.
        """
        from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
        from ._g3_managed_models import _SHA256, save_model as _g3_save_model

        def publish(resolved_path: str) -> dict:
            if Path(str(resolved_path)) != admission["target"]:
                raise ExecutionContractError(
                    "TARGET_CHANGED_AFTER_CHECK",
                    "the managed commit resolved a different main-model target after its pre-publication "
                    "check, so nothing is staged or published",
                    stage="post_dispatch", safe_retry=False,
                    details={"main_publication": "not_attempted", "engine_save_calls": 0})
            binding = self.project_root_binding
            if binding is None or admission.get("root_identity") is None:
                raise ExecutionContractError(
                    "PROJECT_IDENTITY_REQUIRED",
                    "the admitted project root binding closed before the managed commit could publish, so "
                    "no bound target identity can be proven",
                    stage="post_dispatch", safe_retry=False,
                    details={"main_publication": "not_attempted", "engine_save_calls": 0})
            context = {
                "project_root": str(self.project_root),
                "project_root_binding": binding,
                "project_id": admission["project_id"],
                "operation_id": str(operation_id),
                "request_id": str(execution.get("request_id") or operation_id),
                "model_ref": ref.as_dict(),
                "source_revision": self.service.ledger.revision(ref),
                "host_identity": local_artifact_host_identity(),
                "engine_host_identity": local_engine_host_identity(self.endpoint_key),
                "operation_store": self.store,
                "execution_service": self.service,
                "_execution_service": self.service,
                "backend": self,
                "project_authorizer": self.project_authorizer,
                "managed_main_commit": True,
                # The publication lane re-reads the target and refuses unless it is still
                # this exact object and these exact bytes; a target that appeared only
                # after the check carries no observed identity and therefore publishes nothing.
                "managed_main_admission": {
                    "relative": admission["relative"],
                    "sha256": admission.get("digest"),
                    "size_bytes": admission.get("size"),
                    "device": (admission["object"][0] if "object" in admission else None),
                    "inode": (admission["object"][1] if "object" in admission else None),
                    "existed": admission.get("existed") is True,
                },
                "entry_operation": "commit_current_main_model",
            }
            payload = _g3_save_model(self.worker, ref.model_tag, {
                "destination": admission["relative"], "overwrite": True,
                "include_solution": True, "_managed_context": context})
            if not isinstance(payload, Mapping) or payload.get("status") != "SAVED":
                raise ExecutionContractError(
                    "MAIN_PUBLICATION_UNPROVEN",
                    "the managed commit publication returned no SAVED publication payload, so the workflow "
                    "state is not advanced",
                    stage="post_dispatch", safe_retry=False,
                    details={"main_publication": (dict(payload) if isinstance(payload, Mapping) else None),
                             "engine_save_calls": 1})
            evidence_state = payload.get("save_target_evidence")
            published_sha = payload.get("sha256")
            if (evidence_state != "WRITTEN" or payload.get("destination") != admission["relative"]
                    or not isinstance(published_sha, str)
                    or _SHA256.fullmatch(published_sha) is None):
                # A bound publication is only evidence when it names this destination, these
                # bytes and its own destination record.  A payload claiming success without
                # all three cannot advance the workflow, and what the route really did stays
                # in the payload this refusal reports rather than being rewritten as success.
                raise ExecutionContractError(
                    "MAIN_PUBLICATION_UNPROVEN",
                    "the managed commit publication carries no matching destination record, so the "
                    "workflow state is not advanced",
                    stage="post_dispatch", safe_retry=False,
                    details={"main_publication": dict(payload),
                             "save_target_evidence": str(evidence_state),
                             "destination_side_effect": "published_unverified",
                             "partial_change": True, "engine_save_calls": 1})
            if published is not None and isinstance(payload.get("sha256"), str):
                # Reported so the caller's legacy artifact harvest does not try to write a
                # second, thinner row under the key this publication just registered.
                published["digests"].add(str(payload["sha256"]))
            return dict(payload)

        return publish

    def _managed_save_model_route(self, arguments, execution, ref, operation_id, session, bound_model):
        """Run one managed public save_model on the real G3 model.save route.

        Every identity used for the write comes from server-side state: the
        ledger ModelRef, the persisted project attribution and the open admitted
        project root.  A shape those cannot prove is refused at the
        pre_dispatch stage before any engine call, file write or registration,
        and the baseline legacy raw save route is never used as a fallback.  A
        G3 refusal or failure envelope is returned unmodified so the original
        failure stays visible.
        """
        from ._model import (
            _block_if_visible_main_locked, _set_current_model, _visible_main_identity,
            _visible_main_lock_enabled, _visible_main_mismatch,
        )
        from ._state import (
            _append_operation, _read_workflow_state, _safe_model_label, _safe_model_path,
        )
        if self.service is None or self.worker is None:
            raise ExecutionContractError(
                "ENGINE_UNRESPONSIVE",
                "managed save_model needs a connected persistent Worker",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        if ref is None:
            raise ExecutionContractError(
                "MODEL_IDENTITY_REQUIRED",
                "managed save_model requires one exact bound ModelRef; an unbound save cannot "
                "prove which live model its bytes came from",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        envelope_project = execution.get("project_id")
        if not isinstance(envelope_project, str) or not envelope_project:
            envelope_project = None
        attribution = self.model_project_binding(ref.as_dict())
        bound_project = (attribution.get("project_id")
                         if attribution.get("attribution") == "PROJECT_BOUND" else None)
        if (envelope_project is not None and bound_project is not None
                and envelope_project != bound_project):
            raise ExecutionContractError(
                "PROJECT_IDENTITY_MISMATCH",
                "managed save_model project identity disagrees with this ModelRef's durable attribution",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False,
                         "envelope_project_present": True, "attribution_project_present": True},
            )
        project_id = envelope_project or bound_project
        if project_id is None:
            raise ExecutionContractError(
                "PROJECT_IDENTITY_REQUIRED",
                "managed save_model has no project identity in its envelope and no durable "
                "attribution for this ModelRef",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        admitted = self.project_root_binding
        active_root = Path(self._project_root_context.get() or self.project_root).resolve()
        if admitted is None:
            raise ExecutionContractError(
                "PROJECT_IDENTITY_REQUIRED",
                "managed save_model has no open admitted project root, so a project-local "
                "destination cannot be proven",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        if Path(admitted.path).resolve() != active_root:
            raise ExecutionContractError(
                "PROJECT_IDENTITY_MISMATCH",
                "managed save_model admitted root is not the project root this dispatch uses",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        unexpected = sorted(str(key) for key in arguments if str(key) != "path")
        if unexpected:
            raise ExecutionContractError(
                "INVALID_REQUEST", "managed save_model accepts only the path argument",
                stage="pre_dispatch", safe_retry=False,
                details={"unexpected_arguments": unexpected, "engine_save_calls": 0, "model_saved": False},
            )
        path_value = arguments.get("path")
        explicit_path = False
        if path_value is None or path_value == "":
            # The public tool signature is save_model(path="").  Only an omitted
            # argument or that exact empty string is the agreed no-path spelling,
            # meaning "write where this live model already is".  That authorized
            # lane stays open, and nothing else is allowed to fold into it.
            path_value = None
        elif isinstance(path_value, str):
            normalized = path_value.strip()
            if not normalized:
                # A non-empty string that is entirely whitespace is not that
                # spelling.  Folding it into the no-path lane would retarget an
                # explicit argument onto the live model file and skip the
                # explicit-destination rules, so it is refused before any engine
                # call, file write or registration.
                raise ExecutionContractError(
                    "INVALID_REQUEST",
                    "managed save_model received a whitespace-only path; it is not the agreed "
                    "empty-string no-path spelling and is never rewritten into one",
                    stage="pre_dispatch", safe_retry=False,
                    details={"path_kind": "whitespace_only", "path_characters": len(path_value),
                             "engine_save_calls": 0, "model_saved": False},
                )
            if not normalized.strip("/." + chr(92)):
                # An explicit non-blank argument whose only content is separators
                # and dots (".", "..", "/", " . ") names no project-local file.
                # It is refused directly instead of becoming some other
                # destination, so the requested target and the locked live path
                # both keep their original meaning.
                raise ExecutionContractError(
                    "INVALID_REQUEST",
                    "managed save_model path normalizes to no path component",
                    stage="pre_dispatch", safe_retry=False,
                    details={"path_kind": "normalizes_to_empty",
                             "path_characters": len(path_value),
                             "engine_save_calls": 0, "model_saved": False},
                )
            explicit_path = True
        else:
            # A non-string path is an invalid argument.  It is not a request to
            # drop the path and overwrite the live model file, so it is refused
            # before any engine call, file write or registration.
            raise ExecutionContractError(
                "INVALID_REQUEST",
                "managed save_model path must be a string or omitted",
                stage="pre_dispatch", safe_retry=False,
                details={"path_type": type(path_value).__name__,
                         "engine_save_calls": 0, "model_saved": False},
            )
        # The two visible-main rules of the old save_model callback stay in
        # front of every destination decision: the current server model must
        # still match the locked visible main model, and an explicit destination
        # is blocked while visible_main_locked=true and guard_level=strict.  The
        # same production helpers are used, but they are bound to the model this
        # dispatch already resolved from its ModelRef instead of the legacy
        # connection global, so an unlocked managed save gains no new
        # dependency and no model is ever adopted as a side effect.  A lock
        # refusal becomes a structured pre_dispatch refusal, which the public
        # control plane publishes as FAILED rather than UNKNOWN, and the baseline
        # visible_main_guard_blocked audit event is still written.
        workflow = _read_workflow_state()
        if _visible_main_lock_enabled(workflow):
            mismatches = _visible_main_mismatch(bound_model, workflow)
            if mismatches:
                _append_operation({
                    "event": "visible_main_guard_blocked",
                    "tool": "save_model",
                    "mismatches": mismatches,
                    "current": _visible_main_identity(bound_model),
                    "workflow": workflow,
                })
                raise ExecutionContractError(
                    "MODEL_IDENTITY_MISMATCH",
                    "managed save_model is blocked by the visible main model lock; the current "
                    "server model no longer matches the locked main model: " + "; ".join(mismatches),
                    stage="pre_dispatch", safe_retry=False,
                    details={"visible_main_guard": "strict", "mismatches": mismatches,
                             "engine_save_calls": 0, "model_saved": False},
                )
            if explicit_path:
                try:
                    _block_if_visible_main_locked("save_model(path)")
                except RuntimeError as exc:
                    raise ExecutionContractError(
                        "PERMISSION_DENIED",
                        "managed save_model with an explicit path is restricted while the visible "
                        "main model is locked: " + str(exc),
                        stage="pre_dispatch", safe_retry=False,
                        details={"visible_main_guard": "strict",
                                 "engine_save_calls": 0, "model_saved": False},
                    ) from exc
        if explicit_path:
            target = canonical_project_path(active_root, path_value)
        else:
            live_path = _safe_model_path(bound_model)
            if not live_path:
                raise ExecutionContractError(
                    "MODEL_IDENTITY_MISMATCH",
                    "pathless managed save_model cannot read the bound model's current filepath",
                    stage="pre_dispatch", safe_retry=False,
                    details={"engine_save_calls": 0, "model_saved": False},
                )
            try:
                target = canonical_project_path(active_root, live_path)
            except ExecutionContractError as exc:
                # In the baseline lane this shape either wrote the live model
                # file before failing in the artifact tail (see the recorded
                # earlier-round red log) or was stopped by an unstaged path
                # screen.  Here the refusal is always explicit and happens
                # before any engine call, so no side effect is possible.
                raise ExecutionContractError(
                    "PERMISSION_DENIED",
                    "pathless managed save_model would overwrite a live model path outside the "
                    "admitted project root; refused before any engine save",
                    stage="pre_dispatch", safe_retry=False,
                    details={"engine_save_calls": 0, "model_saved": False,
                             "destination_outside_admitted_root": True},
                ) from exc
        try:
            relative = target.relative_to(active_root)
        except ValueError as exc:
            raise ExecutionContractError(
                "PERMISSION_DENIED", "managed save_model destination is not project-local",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            ) from exc
        if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ExecutionContractError(
                "INVALID_REQUEST", "managed save_model destination must name a project-local file",
                stage="pre_dispatch", safe_retry=False,
                details={"engine_save_calls": 0, "model_saved": False},
            )
        body = {"destination": relative.as_posix(), "overwrite": target.is_file(),
                "include_solution": True}
        routed_execution = dict(execution)
        routed_execution["project_id"] = project_id
        result = self._invoke_g3_model("model.save", ref, body, routed_execution, operation_id, session)
        if not isinstance(result, Mapping) or result.get("success") is not True:
            # Preserve the route's own failure envelope; never annotate a failed
            # save with a destination or a legacy success field.
            return result
        data = dict(result["data"]) if isinstance(result.get("data"), Mapping) else {}
        from ._server import session_server as srv
        data["saved_path"] = str(target)
        data.setdefault("label", _safe_model_label(srv._current_model))
        data["managed_save_route"] = "model.save"
        # Keep the baseline state cache honest: the old route finished with
        # _set_current_model(..., requested_path=str(target)), so a bridged save
        # moves the reported current model path to the published destination
        # while the engine's own live filepath stays untouched.
        _set_current_model(bound_model, origin=srv._current_model_origin or "saved",
                           requested_path=str(target))
        result = dict(result)
        result["data"] = data
        # The public bridge may omit the outer session. Only attest a missing
        # project for this exact ModelRef and its durable server-side binding.
        reply = result.get("execution")
        if (bound_project and envelope_project == bound_project
                and execution.get("model_ref") == ref.as_dict()
                and execution.get("session_id", ref.session_id) == ref.session_id
                and isinstance(reply, Mapping) and "project_id" not in reply
                and reply.get("session_id") == ref.session_id and reply.get("model_ref") == ref.as_dict()):
            result["execution"] = {**reply, "project_id": bound_project}
        return result

    def _invoke_g3_session_model(self, operation, arguments, execution, operation_id):
        """Run model list/create/load on the current Worker without selecting a hidden model."""
        from ._g3_ops import DISPATCH
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "a connected persistent Worker is required")
        if operation not in {"model.list", "model.create", "model.load"}:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"not a session-scoped model operation: {operation}")
        if execution.get("model_ref") is not None or execution.get("expected_revision") is not None:
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} is an unbound session operation")
        project_id = execution.get("project_id")
        session_id = execution.get("session_id")
        request_id = execution.get("request_id")
        idempotency_key = execution.get("idempotency_key")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", f"{operation} requires outer project_id")
        if session_id != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires outer request_id")
        if operation in {"model.create", "model.load"} and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires outer idempotency_key")
        selected = active_session_context()
        if selected is not None and (selected.project_id != project_id or selected.session_id != session_id
                                     or selected.backend is not self or selected.worker is not self.worker
                                     or selected.service is not self.service):
            raise ExecutionContractError("WORKER_BINDING_MISMATCH", "active SessionRuntimeContext does not match this exact backend binding")
        from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
        function = DISPATCH.get(operation)
        if function is None:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"G3 operation is not executable: {operation}")
        body = self._g2_body(arguments, operation)
        context = {
            "project_root": str(self.project_root), "project_root_binding": self.project_root_binding,
            "project_id": project_id,
            "operation_id": str(operation_id), "request_id": request_id,
            "idempotency_key": idempotency_key, "host_identity": local_artifact_host_identity(),
            "engine_host_identity": local_engine_host_identity(self.endpoint_key),
            "operation_store": self.store, "backend": self, "execution_service": self.service,
            "session_context": selected, "project_authorizer": self.project_authorizer,
        }

        def callback(_args):
            data = function(self.worker, "", {**body, "_managed_context": context})
            return {"success": True, "data": data}

        result = self.service.execute_legacy(
            self._g2_alias(operation), callback, body, model_ref=None,
            request_id=request_id, session_id=session_id,
        )
        result.setdefault("execution", {}).update({
            "project_id": project_id, "request_id": request_id, "operation_id": operation_id,
            "idempotency_key": idempotency_key,
        })
        data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
        created_ref = data.get("model_ref")
        if result.get("success") is True and operation in {"model.create", "model.load"}:
            if not isinstance(created_ref, Mapping):
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"{operation} did not return its new ModelRef",
                                             stage="post_dispatch", details={"safe_retry": False})
            bound = model_ref_from_mapping(dict(created_ref))
            state = self.service.ledger._state_for(bound)
            result["execution"].update({"model_ref": bound.as_dict(), "revision": state.revision,
                                        "dirty": state.dirty, "model_ownership": "mcp_owned"})
        self.persist()
        return result

    @staticmethod
    def _g2_nested_permission(effect: str) -> str:
        permissions = {
            "READ": "inspect", "WRITE": "project_write", "STATE_WRITE": "project_write",
            "FILE_WRITE": "project_write", "COMPUTE": "compute", "EVALUATE": "project_write",
            "TRUSTED_CODE": "trusted_code", "HOST_CONTROL": "host_control",
        }
        try:
            return permissions[str(effect).upper()]
        except KeyError as exc:
            raise ExecutionContractError("PERMISSION_DENIED", f"unclassified nested G2 effect: {effect!r}") from exc

    @staticmethod
    def _external_execution_required(operation: str, arguments: Mapping[str, Any],
                                     *, resolved_effect: str | None = None) -> bool:
        """Whether this route can ask COMSOL to evaluate an expression or solve.

        Model loading, function path setters, and ordinary function/node
        creation are outside this route-level gate. Their native initialization
        behavior is not established by the available evidence.
        """
        if operation in _EXTERNAL_EXECUTING_LEGACY_OPERATIONS:
            return True
        if operation in _EXTERNAL_EXECUTING_G3_OPERATIONS:
            return True
        if operation == "api.invoke":
            method = arguments.get("method")
            return (isinstance(method, str) and method in _EXTERNAL_EVALUATOR_METHODS) or (
                str(resolved_effect or "").casefold() == "compute"
            )
        if operation in {"plot.render", "result.field_export"}:
            return True
        if operation in _EXTERNAL_G3_READBACK_EVALUATORS:
            return True
        if operation == "result.numerical_manage":
            return arguments.get("action") in {"run", "evaluate"}
        if operation.split(".", 1)[0] not in _EXTERNAL_G3_OPERATION_DOMAINS:
            return False
        from ._g3_ops import EFFECTS
        effect = str(EFFECTS.get(operation, "")).upper()
        return effect in {"EVALUATE", "COMPUTE"} and operation not in _EXTERNAL_SAFE_GEOMETRY_EVALUATIONS

    def _external_function_present(self, model_tag: str, *, bound_model: Any = None) -> bool:
        """Inventory model functions that can execute code in an external process."""
        from ._g2_engine import _call
        from ._g3_common import bound_model as bound_model_fn, collection_spec, tag_list

        model = bound_model if bound_model is not None else bound_model_fn(self.worker, model_tag)
        model = getattr(model, "java", model)
        function_spec = collection_spec("func")
        scopes = [(model, _call(model, "func"))]
        component_list = _call(model, "component")
        component_tags = _call(component_list, "tags")
        if (not isinstance(component_tags, (list, tuple))
                or any(not isinstance(tag, str) or not tag for tag in component_tags)):
            raise ExecutionContractError("EXTERNAL_INVENTORY_UNKNOWN",
                                         "component tags are unavailable or malformed")
        for component_tag in component_tags:
            component = _call(model, "component", component_tag)
            scopes.append((component, _call(component, "func")))

        for parent, functions in scopes:
            for function_tag in tag_list(functions, function_spec):
                function_node = _call(parent, "func", function_tag)
                type_id = _call(function_node, "getType")
                if type_id is None or not str(type_id):
                    raise ExecutionContractError("EXTERNAL_INVENTORY_UNKNOWN",
                                                 "a function type could not be read")
                if str(type_id) in _EXTERNAL_EXECUTION_FUNCTION_TYPES:
                    return True
        return False

    @staticmethod
    def _external_inventory_unknown_error(operation: str,
                                          exc: BaseException) -> ExecutionContractError | None:
        """Normalize only a structured UNKNOWN from this explicit cause chain."""
        from ._g2_engine import _worker_failure_unknown

        if not _worker_failure_unknown(exc):
            return None

        chain: list[BaseException] = []
        seen: set[int] = set()
        cause: BaseException | None = exc
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            chain.append(cause)
            cause = cause.__cause__

        def structured_sources(candidate: BaseException) -> list[Mapping[str, Any]]:
            sources: list[Mapping[str, Any]] = []
            for name in ("reply", "failure", "details"):
                value = getattr(candidate, name, None)
                if isinstance(value, Mapping):
                    sources.append(value)
                    nested_failure = value.get("failure")
                    if isinstance(nested_failure, Mapping):
                        sources.append(nested_failure)
            return sources

        def signals_unknown(candidate: BaseException) -> bool:
            if (getattr(candidate, "code", None) == "EXECUTION_STATE_UNKNOWN"
                    or getattr(candidate, "execution_state_unknown", None) is True):
                return True
            return any(
                source.get("execution_state_unknown") is True
                or source.get("engine_state_unknown") is True
                or source.get("code") == "EXECUTION_STATE_UNKNOWN"
                for source in structured_sources(candidate)
            )

        # Prefer the deepest explicit structured signal. Outer wrappers may
        # carry unrelated request-like details; only the signal owner can
        # supply Worker identity and transport metadata.
        owner = next((candidate for candidate in reversed(chain)
                      if signals_unknown(candidate)), exc)
        sources = structured_sources(owner)
        details: dict[str, Any] = {
            "operation_id": operation,
            "external_inventory": "UNKNOWN",
            "cause_type": type(exc).__name__,
        }
        cause_code = getattr(exc, "code", None)
        if isinstance(cause_code, str):
            details["cause_code"] = cause_code
        for source in sources:
            for key in ("request_id", "transport_stage", "errno"):
                if key in details or key not in source:
                    continue
                value = source[key]
                if key in {"request_id", "transport_stage"}:
                    if isinstance(value, str) and value:
                        details[key] = value
                elif type(value) in (int, str):
                    details[key] = value
        owner_errno = getattr(owner, "errno", None)
        if "errno" not in details and type(owner_errno) in (int, str):
            details["errno"] = owner_errno

        stage = getattr(owner, "stage", None)
        if not isinstance(stage, str) or not stage:
            stage = next((value for source in sources
                          for key in ("stage", "execution_stage", "dispatch_stage")
                          if isinstance((value := source.get(key)), str) and value), None)
        if not isinstance(stage, str) or not stage:
            stage = "post_dispatch"
        return ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            "External function inventory Worker request is UNKNOWN; target operation was not dispatched",
            safe_retry=False, details=details, stage=stage,
        )

    def _require_external_execution_authority(self, operation: str,
                                              arguments: Mapping[str, Any], *,
                                              model_tag: str | None,
                                              project_id: Any,
                                              resolved_effect: str | None = None,
                                              bound_model: Any = None) -> None:
        """Require project trusted_code when the bound model has external-code functions."""
        if not self._external_execution_required(
                operation, arguments, resolved_effect=resolved_effect):
            return

        ledger = getattr(getattr(self, "service", None), "ledger", None)
        permissions = getattr(ledger, "permissions", ())
        authorizer = getattr(self, "project_authorizer", None)
        if (isinstance(permissions, (set, frozenset)) and "trusted_code" in permissions
                and isinstance(project_id, str) and project_id
                and callable(authorizer)):
            try:
                authorizer(project_id, "trusted_code")
                return
            except ExecutionContractError as exc:
                if exc.code != "PERMISSION_DENIED":
                    raise
            except Exception as exc:
                raise ExecutionContractError(
                    "PERMISSION_STATE_UNKNOWN",
                    "project trusted_code authority could not be checked",
                    stage="validation",
                    details={"operation_id": operation, "cause_type": type(exc).__name__},
                ) from exc

        if not isinstance(model_tag, str) or not model_tag:
            try:
                from ._server import session_server as srv
                current = getattr(srv, "_current_model", None)
                for receiver in (current, getattr(current, "java", None)):
                    if receiver is None:
                        continue
                    tag_value = getattr(receiver, "tag", None)
                    if callable(tag_value):
                        tag_value = tag_value()
                    if isinstance(tag_value, str) and tag_value:
                        model_tag = tag_value
                        break
            except Exception as exc:
                unknown = self._external_inventory_unknown_error(operation, exc)
                if unknown is not None:
                    raise unknown from None
                raise ExecutionContractError(
                    "PERMISSION_DENIED",
                    "External function inventory is unavailable; trusted_code is required before dispatch",
                    stage="validation",
                    details={"operation_id": operation, "external_inventory": "UNKNOWN",
                             "cause_type": type(exc).__name__},
                ) from exc
        if not isinstance(model_tag, str) or not model_tag:
            raise ExecutionContractError(
                "PERMISSION_DENIED",
                "External function inventory is unavailable; trusted_code is required before dispatch",
                stage="validation",
                details={"operation_id": operation, "external_inventory": "UNKNOWN"},
            )
        try:
            external_present = (self._external_function_present(model_tag, bound_model=bound_model)
                                if bound_model is not None else self._external_function_present(model_tag))
        except Exception as exc:
            unknown = self._external_inventory_unknown_error(operation, exc)
            if unknown is not None:
                raise unknown from None
            cause_code = getattr(exc, "code", None)
            raise ExecutionContractError(
                "PERMISSION_DENIED",
                "External function inventory is incomplete; trusted_code is required before expression or solve dispatch",
                stage="validation",
                details={"operation_id": operation, "external_inventory": "UNKNOWN",
                         "cause_type": type(exc).__name__,
                         **({"cause_code": cause_code} if isinstance(cause_code, str) else {})},
            ) from exc
        if external_present:
            raise ExecutionContractError(
                "PERMISSION_DENIED",
                "the model contains an External or MATLAB function; this operation requires current project trusted_code authority",
                stage="validation",
                details={"operation_id": operation, "external_inventory": "EXTERNAL_PRESENT",
                         "required_permission": "trusted_code"},
            )

    def _bind_popen_worker_observation(self, process, *, platform_name):
        """Capture optional exact Popen metadata without disrupting the attach."""
        try:
            pid, args = process.pid, process.args
            if (type(pid) is not int or pid <= 1 or type(args) not in (list, tuple)
                    or not args or any(type(arg) is not str or "\x00" in arg for arg in args)
                    or process.poll() is not None):
                return None, None, None, None
            from ._platform_process import process_identity
            observed = process_identity(pid, platform_name=platform_name)
            if (not isinstance(observed, Mapping) or observed.get("alive") is not True
                    or type(observed.get("start_epoch_ms")) is not int
                    or observed["start_epoch_ms"] <= 0):
                return None, None, None, None
            digest = hashlib.sha256(json.dumps(
                list(args), ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            state_dir = getattr(self.worker, "state_dir", None)
            state = (str(Path(state_dir).resolve(strict=True))
                     if isinstance(state_dir, (str, os.PathLike)) and not Path(state_dir).is_symlink()
                     else None)
            return pid, observed["start_epoch_ms"], digest, state
        except Exception:
            # The attach remains live, but incomplete evidence must refuse G2.
            return None, None, None, None

    def _bind_runtime_observation_context(self, *, installation_root, runtime_id,
                                          worker_instance_id, connection_epoch,
                                          server_instance_id, endpoint, legacy, configured_version=None):
        # Missing installation data must not undo an otherwise completed attach.
        # It leaves future runtime evidence UNVERIFIED, preserving the live owner.
        self._runtime_observation_binding = None
        if installation_root is None:
            return
        try:
            from ._runtime_installation import runtime_id_for_root, inspect_installation
            installation_id = runtime_id_for_root(installation_root)
        except Exception:
            return
        version = None
        try:
            installed = inspect_installation(installation_id)
            release = installed["installation"]["version"]
            build = installed["installation"]["build"]
            if (installed.get("status") == "OBSERVED" and release.get("status") == "OBSERVED"
                    and build.get("status") == "OBSERVED" and type(build.get("value")) is int):
                from ._g3_model_delivery import _pad_product_version
                family = _pad_product_version(tuple(int(part) for part in release["value"].split(".")))
                version = ".".join(str(part) for part in (*family, build["value"]))
        except Exception:
            pass # Preserve the original live attach; unavailable build stays UNVERIFIED.
        worker_process = getattr(self.worker, "_process", None)
        worker_process_pid = None
        worker_process_start_epoch_ms = None
        worker_process_argv_sha256 = None
        worker_state_dir = None
        worker_native_owner = None
        if sys.platform == "darwin" and os.name != "nt" and type(worker_process) is subprocess.Popen:
            (worker_process_pid, worker_process_start_epoch_ms,
             worker_process_argv_sha256, worker_state_dir) = ManagedBackend._bind_popen_worker_observation(
                 self, worker_process, platform_name="darwin")
        elif (sys.platform == "win32" or os.name == "nt"):
            try:
                from ._windows_t037 import _native_g2_session_launch_owner
                from ._platform_process import process_identity
                owner = _native_g2_session_launch_owner(worker_process)
                if owner is not None and owner.role == "worker":
                    birth, exited = owner.api.process_times(owner.process_handle)
                    start_epoch_ms = birth // 10000 - 11644473600000
                    process_pid = owner.pid
                    observed = process_identity(process_pid, platform_name="nt")
                    args = owner.argv
                    if (exited is None and birth == owner.birth_filetime_100ns
                            and worker_process.poll() is None
                            and isinstance(observed, Mapping) and observed.get("alive") is True
                            and observed.get("start_epoch_ms") == start_epoch_ms
                            and type(start_epoch_ms) is int and start_epoch_ms > 0
                            and tuple(getattr(worker_process, "args", ())) == args):
                        state_dir = getattr(self.worker, "state_dir", None)
                        if (isinstance(state_dir, (str, os.PathLike))
                                and not Path(state_dir).is_symlink()):
                            worker_process_pid = process_pid
                            worker_process_start_epoch_ms = start_epoch_ms
                            worker_process_argv_sha256 = owner.argv_sha256
                            worker_state_dir = str(Path(state_dir).resolve(strict=True))
                            worker_native_owner = owner
                elif owner is None and type(worker_process) is subprocess.Popen:
                    (worker_process_pid, worker_process_start_epoch_ms,
                     worker_process_argv_sha256, worker_state_dir) = ManagedBackend._bind_popen_worker_observation(
                         self, worker_process, platform_name="nt")
            except Exception:
                # Keep attach ownership authoritative; G2 remains closed unless
                # this exact HANDLE, birth, argv and private state are bound.
                worker_process_pid = None
                worker_process_start_epoch_ms = None
                worker_process_argv_sha256 = None
                worker_state_dir = None
                worker_native_owner = None
        self._runtime_observation_binding = _RuntimeObservationBinding(
            self.worker, self.service, installation_id, runtime_id, worker_instance_id,
            connection_epoch, server_instance_id, endpoint, legacy, version, configured_version,
            worker_process, worker_process_pid, worker_process_start_epoch_ms,
            worker_process_argv_sha256, worker_state_dir, worker_native_owner)

    def _bound_runtime_observation_identity(self, binding) -> dict[str, Any]:
        from ._runtime_installation import runtime_id_for_root

        if (type(binding) is not _RuntimeObservationBinding or binding.worker is not self.worker
                or binding.service is not self.service or self.service is None):
            raise PreWriteRefusal("RUNTIME_BINDING_UNAVAILABLE", "original attach context is unavailable")
        health = self.worker.runtime_metadata()
        original = binding.identity()
        identity = self.worker_identity
        mismatches = []
        root = getattr(getattr(self.worker, "paths", None), "comsol_root", None)
        if root is None or runtime_id_for_root(root) != binding.installation_runtime_id:
            mismatches.append("installation_runtime_id")
        if not isinstance(identity, Mapping):
            mismatches.extend(original)
        else:
            mismatches.extend(name for name, value in original.items()
                              if identity.get(name) != value or type(identity.get(name)) is not type(value))
        if not isinstance(health, Mapping):
            mismatches.append("worker_health")
        else:
            for observed, expected in (("instance_id", "worker_instance_id"), ("generation", "connection_epoch"), ("server", "endpoint")):
                if health.get(observed) != original[expected] or type(health.get(observed)) is not type(original[expected]):
                    mismatches.append(expected)
            if health.get("connected") is not True:
                mismatches.append("connected")
            if binding.legacy and "runtime-" + str(health.get("instance_id")) != binding.runtime_id:
                mismatches.append("runtime_id")
        if self.service.ledger.server_instance_id != binding.server_instance_id:
            mismatches.append("server_instance_id")
        if self.endpoint_key != binding.endpoint:
            mismatches.append("endpoint")
        if (type(binding.connection_epoch) is not int or binding.connection_epoch < 1
                or not all(isinstance(original[name], str) and original[name]
                           for name in ("runtime_id", "worker_instance_id", "server_instance_id", "endpoint"))):
            mismatches.append("original_identity")
        if mismatches:
            raise PreWriteRefusal("RUNTIME_IDENTITY_UNVERIFIED", "live Worker differs from original attach context",
                                  details={"mismatched_fields": sorted(set(mismatches))})
        return original

    def _code_execution_runtime_observation(self) -> dict[str, Any]:
        """Mint a host-side runtime observation for durable code execution.

        This producer is deliberately separate from the Java return value:
        release/build comes from the existing exact model-delivery helper and
        Worker/server identity is compared with the live backend binding.
        Failure leaves a durable UNVERIFIED marker and does not rewrite the
        terminal outcome of the already-completed code execution.
        """
        observation: dict[str, Any] = {
            "schema": "comsol-worker-runtime-observation/v1",
            "status": "UNVERIFIED",
        }
        try:
            from ._g3_model_delivery import _current_version
            binding = self._runtime_observation_binding
            required = self._bound_runtime_observation_identity(binding)
            if binding.comsol_version is None:
                raise PreWriteRefusal("RUNTIME_VERSION_UNAVAILABLE", "original installation build was not observed at attach")
            if binding.configured_version is not None:
                from ._g3_model_delivery import _version_parts, _explicit_build, _pad_product_version
                parts = _version_parts(binding.configured_version)
                actual = tuple(int(part) for part in binding.comsol_version.split("."))
                if (parts is None or _pad_product_version(parts[:3]) != actual[:3]
                        or (_explicit_build(binding.configured_version) is not None
                            and _explicit_build(binding.configured_version) != actual[3])):
                    raise PreWriteRefusal("RUNTIME_VERSION_MISMATCH", "configured runtime differs from original installation build")
            version = _current_version(binding.worker)
            if version != binding.comsol_version:
                raise PreWriteRefusal("RUNTIME_VERSION_MISMATCH", "runtime build differs from original attach installation")
            self._bound_runtime_observation_identity(binding)
            observation.update({"status": "OBSERVED", "comsol_version": version,
                                "runtime_identity": required,
                                "installation_runtime_id": binding.installation_runtime_id})
        except Exception as exc:
            observation.update({"reason_code": getattr(exc, "code", None) or "RUNTIME_IDENTITY_UNVERIFIED",
                                "cause_type": type(exc).__name__})
            details = getattr(exc, "details", None)
            if isinstance(details, Mapping) and "mismatched_fields" in details:
                observation["mismatched_fields"] = details["mismatched_fields"]
        return observation

    @staticmethod
    def _validate_java_mode(operation: str, arguments: Mapping[str, Any]) -> None:
        """Reject an untrusted Java mode before any write/copy ticket."""
        if operation == "code.execute_java" and arguments.get("mode") not in {"trusted", "execute"}:
            raise ExecutionContractError("PERMISSION_DENIED", "code execution requires mode=trusted or mode=execute")

    def _preflight_nested_actions(self, actions: Any) -> list[tuple[str, dict[str, Any], str]]:
        """Validate every nested action before a transaction checkpoint/copy.

        The outer service ticket gates the transaction as a whole, but it must
        not be possible for a later nested action to discover a missing
        ``trusted_code`` permission after an earlier checkpoint or copy was
        already created.  Only operations implemented by the transaction
        runner are accepted here; legacy fallback names never become a second
        engine route.
        """
        if not isinstance(actions, list):
            raise ExecutionContractError("INVALID_REQUEST", "actions must be an array")
        supported = {
            "node.inspect", "node.children", "node.find", "node.property_schema", "node.property_get",
            "node.property_set", "node.property_index_set", "node.property_entry_set", "code.execute_java",
        }
        rows: list[tuple[str, dict[str, Any], str]] = []
        for index, action in enumerate(actions):
            if not isinstance(action, Mapping):
                raise ExecutionContractError("INVALID_REQUEST", f"action {index} must be an object")
            operation = action.get("operation_id", action.get("operation"))
            arguments = action.get("arguments", {})
            if not isinstance(operation, str) or not operation:
                raise ExecutionContractError("INVALID_REQUEST", f"action {index} requires operation_id")
            if not isinstance(arguments, Mapping):
                raise ExecutionContractError("INVALID_REQUEST", f"action {index} arguments must be an object")
            if operation not in supported:
                raise ExecutionContractError("UNSUPPORTED_OPERATION", f"nested transaction operation is not supported: {operation}")
            self._validate_java_mode(operation, arguments)
            entry = validate_call(operation, arguments, allow_unbound_identity=True)
            permission = self._g2_nested_permission(entry.effect)
            if permission not in self.service.ledger.permissions:
                raise ExecutionContractError("PERMISSION_DENIED", f"permission required: {permission}")
            rows.append((operation, dict(arguments), permission))
        return rows

    def _freeze_g2_model(self, ref, reason: str) -> None:
        """Freeze a bound model after an unproven copy/cleanup outcome."""
        try:
            state = self.service.ledger._state_for(ref)
            state.dirty = True
            state.fingerprint = None
            state.active_operation_id = None
            self.persist()
        except Exception:
            # The caller is already returning UNKNOWN.  Preserve that result
            # rather than replacing it with a secondary bookkeeping error.
            pass

    @staticmethod
    def _trial_scope_plan(actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        """Build the bounded main-model before/after readback scope."""
        requests: list[dict[str, Any]] = []
        limitations: list[str] = []
        for action in actions:
            operation = action.get("operation_id", action.get("operation"))
            args = action.get("arguments", {})
            if operation == "node.property_set":
                names = [item.get("name") for item in args.get("properties", []) if isinstance(item, Mapping)]
                requests.append({"operation": operation, "path": args.get("path", {}), "names": names})
            elif operation == "node.property_index_set":
                requests.append({"operation": operation, "path": args.get("path", {}), "names": [args.get("name")]})
            elif operation == "node.property_entry_set":
                limitations.append("property_entry_set keyed readback is not covered")
            elif operation == "code.execute_java":
                limitations.append("trusted Java may touch arbitrary model state")
        return requests, limitations

    def _capture_trial_scope(self, model_tag: str, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        captured: list[dict[str, Any]] = []
        for request in requests:
            names = [name for name in request.get("names", []) if isinstance(name, str) and name]
            if not names:
                continue
            captured.append({"operation": request["operation"], "path": request["path"],
                             "properties": property_get(self.worker, model_tag, request["path"], names)["properties"]})
        return captured

    @staticmethod
    def _g2_body(arguments: dict[str, Any], operation: str | None = None) -> dict[str, Any]:
        body = {key: value for key, value in arguments.items() if key not in {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}}
        if operation == "stage.state_transfer":
            # FastMCP materializes omitted optionals. Keep real mapping values
            # for conflict detection and let the handler reject a partial pair.
            for key in ("arguments", "coordinate_mapping", "target_initial"):
                if body.get(key) is None:
                    body.pop(key, None)
        is_w20 = operation is not None and (operation.startswith("validate.") or operation.startswith("validate_")
                    or operation in {"parameter.case_manage", "study.sweep_manage", "experiment.design",
                                     "experiment.run", "optimization.bounded_run", "solver.solution_transfer",
                                     "stage.state_transfer", "stage.checkpoint_create"})
        if is_w20 and "arguments" in body and isinstance(body["arguments"], Mapping):
            inner = dict(body.pop("arguments"))
            for k, v in inner.items():
                if k in body and body[k] is not None and body[k] != v:
                    raise ExecutionContractError("INVALID_REQUEST", f"Conflicting values for argument '{k}'")
                if k not in body or body[k] is None:
                    body[k] = v
        return body

    def _invoke_g2_control(self, operation, arguments, execution, operation_id):
        if operation in {"docs_index", "docs.index"}:
            body = self._g2_body(arguments, operation)
            result = self.docs_index.index(runtime_id=body.get("runtime_id", ""), sources=body.get("sources", []), version=body.get("version"), product=body.get("product", "COMSOL"))
            return {"success": True, "data": result, "execution": {"operation_id": operation_id}}
        if operation in {"docs.search", "docs.get", "docs.examples", "docs.error_search"}:
            body = self._g2_body(arguments, operation)
            if operation in {"docs.search", "docs.examples", "docs.error_search"}:
                # The declared input schemas decide the dimensions:
                # docs.search carries ``product``, docs.error_search carries
                # ``node_type`` (a node/feature type filter, never a product),
                # and docs.examples carries neither - so a node_type is never
                # aliased onto the product dimension here.
                if operation == "docs.error_search":
                    query, product, node_type = body.get("error", ""), None, body.get("node_type")
                elif operation == "docs.examples":
                    query = (body.get("query", "") + " example tutorial").strip()
                    product = node_type = None
                else:
                    query, product, node_type = body.get("query", ""), body.get("product"), body.get("node_type")
                result = self.docs_index.search(query=query, version=body.get("version", ""),
                                                product=product, node_type=node_type,
                                                limit=body.get("limit", 10))
            else:
                result = self.docs_index.get(document_ref=body.get("document_ref", ""), section=body.get("section"), offset=body.get("offset", 0), length=body.get("length", 6000))
            return {"success": True, "data": result, "execution": {"operation_id": operation_id}}
        if operation in {"code_describe_java", "code.describe_java"}:
            from ._g2_code import describe_snapshot, read_source_snapshot
            snapshot = read_source_snapshot(self.project_root_binding or self.project_root,
                                            arguments.get("source_artifact", ""))
            description = describe_snapshot(snapshot, arguments.get("entrypoint", ""))
            return {"success": True, "data": description, "execution": {"operation_id": operation_id}}
        if operation in {"code_compile_java", "code.compile_java"}:
            from ._g2_code import describe_snapshot, read_source_snapshot
            snapshot = read_source_snapshot(self.project_root_binding or self.project_root,
                                            arguments.get("source_artifact", ""))
            description = describe_snapshot(snapshot, arguments.get("entrypoint", ""))
            self._ensure_compile_worker()
            try:
                reply = self.worker.compile_java(snapshot.path.name, description["entrypoint"],
                                                 source_bytes=snapshot.raw_bytes,
                                                 expected_source_sha256=snapshot.sha256,
                                                 request_id=operation_id)
                return compile_result(description=description, worker_reply=reply)
            except Exception as exc:
                preserved = getattr(exc, "reply", None)
                failure = preserved.get("failure") if isinstance(preserved, dict) else None
                reply = dict(failure) if isinstance(failure, dict) else {}
                reply.update({"ok": False, "code": reply.get("code", "COMPILE_ERROR"), "message": str(exc)})
                return compile_result(description=description, worker_reply=reply)
        if operation in {"code.inspect_run", "code_inspect_run"}:
            import sqlite3
            from ._operation_store import JOB_LOG_RESPONSE_MAX_BYTES, _sqlite_byte_length_expr

            project_id = execution.get("project_id")
            if not isinstance(project_id, str) or not project_id.strip():
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "code.inspect_run requires execution.project_id")
            job_id = self._g2_body(arguments).get("job_id", "")
            if not isinstance(job_id, str) or not job_id:
                return {"success": False, "data": {}, "error": {"code": "NODE_NOT_FOUND", "message": "code run job not found", "safe_retry": False}}
            try:
                with self.store.job_log_read_snapshot(
                    job_id, project_id, max_binding_bytes=JOB_LOG_RESPONSE_MAX_BYTES,
                ) as authorized:
                    if not authorized:
                        return {"success": False, "data": {}, "error": {"code": "NODE_NOT_FOUND", "message": "code run job not found", "safe_retry": False}}
                    max_row_bytes = JOB_LOG_RESPONSE_MAX_BYTES
                    if sqlite3.sqlite_version_info < (3, 43, 0):
                        # job_for_status_wait's row guard requires octet_length.
                        # Keep the same row budget using the legacy CAST probe
                        # within this snapshot before reading the job instead.
                        size_terms = []
                        for table, alias in (("jobs", "j"), ("operations", "o")):
                            for column in self.store.db.execute(f"PRAGMA table_info({table})"):
                                name = column["name"]
                                if table == "operations" and name == "result":
                                    continue
                                quoted = '"' + name.replace('"', '""') + '"'
                                length = _sqlite_byte_length_expr(f"{alias}.{quoted}")
                                size_terms.append(f"COALESCE({length},0)")
                        probe = self.store.db.execute(
                            "SELECT " + "+".join(size_terms) + " AS row_bytes "
                            "FROM jobs j JOIN operations o ON o.operation_id=j.operation_id "
                            "WHERE j.job_id=?", (job_id,),
                        ).fetchone()
                        if probe is None or probe["row_bytes"] > max_row_bytes:
                            raise ValueError("job and operation row exceed the bounded read budget")
                        max_row_bytes = None
                    job = self.store.job_for_status_wait(
                        job_id, max_inline_result_bytes=JOB_LOG_RESPONSE_MAX_BYTES // 16,
                        max_row_bytes=max_row_bytes,
                    )
                    if job is None:
                        raise ValueError("authorized job disappeared")
                    events = self.store.job_log_page_bounded(
                        job_id, 0, 100, max_response_bytes=JOB_LOG_RESPONSE_MAX_BYTES,
                    )
                    # The legacy result contained the first 100 events and has
                    # no continuation field. Refuse a byte-budgeted prefix.
                    if len(events) < 100 and self.store.job_log_page_bounded(
                        job_id, len(events), 1, max_response_bytes=JOB_LOG_RESPONSE_MAX_BYTES,
                    ):
                        raise ValueError("code run event page exceeded its byte budget")
                return {"success": True, "data": {"job": job, "events": events}, "execution": {"operation_id": operation_id}}
            except Exception:
                return {"success": False, "data": {}, "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "code run inspection could not be read safely", "safe_retry": False}}
        if operation in {"transaction_preview", "transaction.preview"}:
            data = preview_transaction(arguments.get("actions", []), arguments.get("invariants"), model_ref=execution.get("model_ref"))
            return {"success": True, "data": data, "execution": {"operation_id": operation_id}}
        if operation in {"checkpoint.list", "checkpoint.inspect"}:
            rows = self.store.list_metadata("checkpoints")
            if operation == "checkpoint.list":
                return {"success": True, "data": {"status": "SUCCEEDED", "checkpoints": rows}, "execution": {"operation_id": operation_id}}
            if operation == "checkpoint.inspect":
                checkpoint_id = arguments.get("checkpoint_id", "")
                row = next((item for item in rows if item.get("checkpoint_id") == checkpoint_id or item.get("sha256") == checkpoint_id), None)
                if row is None:
                    return {"success": False, "data": {}, "error": {"code": "NODE_NOT_FOUND", "message": "checkpoint not found", "safe_retry": False}}
                path = Path(row.get("path", ""))
                verified = path.is_file() and (not row.get("sha256") or hashlib.sha256(path.read_bytes()).hexdigest() == row.get("sha256"))
                return {"success": True, "data": {"status": "SUCCEEDED" if verified else "FAILED", "checkpoint": row, "hash_verified": verified}, "execution": {"operation_id": operation_id}}
        raise ExecutionContractError("UNSUPPORTED_OPERATION", f"unsupported G2 control operation {operation}")

    def _ensure_compile_worker(self) -> None:
        """Start only the private Java Worker when compilation has no server.

        The worker JVM owns javac/classpath resolution but stays disconnected
        from COMSOL.  This keeps source diagnostics available when model
        isolation is unavailable and never implies a bound Model identity.
        """
        if self.worker is not None:
            return
        from ._java_worker import JavaWorkerPaths, PersistentJavaWorker
        root = os.environ.get("COMSOL_ROOT")
        java = os.environ.get("COMSOL_JAVA_HOME") or os.environ.get("JAVA_HOME")
        if not root or not java:
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "COMSOL_ROOT and COMSOL_JAVA_HOME must be configured for Java compilation")
        prefs = os.environ.get("COMSOL_PREFS_DIR")
        self.worker = PersistentJavaWorker(JavaWorkerPaths(Path(root), Path(java), Path(prefs) if prefs else None,
                                                           project_root=self.project_root),
                                           state_dir=self.home / "worker")
        self.worker.start()

    def _require_g2_isolation(self) -> dict[str, Any]:
        selected = active_session_context()
        if selected is not None:
            # An active managed session is the authority for this route.  The
            # session verifier selects the supported macOS or Windows owner
            # adapter and must fail closed; never downgrade a failed session
            # proof to a process-global legacy receipt.
            from ._g2_isolation import verify_session_owned_server
            return verify_session_owned_server(
                selected, backend=self, worker=self.worker, service=self.service,
            )

        # Sessionless legacy integrations remain receipt-gated on the two
        # supported host families.  Other platforms have no verified owner
        # adapter and must not be accepted through a generic receipt.
        if not (sys.platform == "darwin" or (sys.platform == "win32" and os.name == "nt")):
            raise ExecutionContractError(
                "UNSUPPORTED_PLATFORM",
                "G2 isolation verification is unavailable on this platform",
                stage="validation",
                details={"target_operation_dispatched": False,
                         "worker_operation_dispatched": False,
                         "platform": sys.platform},
            )
        receipt = configured_receipt()
        if receipt is None:
            raise ExecutionContractError(
                "ISOLATION_PROOF_REQUIRED",
                "this G2 model mutation requires an active owned session or an explicit legacy isolation receipt",
                stage="validation",
                details={"target_operation_dispatched": False,
                         "worker_operation_dispatched": False,
                         "legacy_receipt_required": True},
            )
        if not self.endpoint_key:
            raise ExecutionContractError(
                "ISOLATION_PROOF_REQUIRED", "current COMSOL endpoint is not bound",
                stage="validation", details={"target_operation_dispatched": False,
                                               "worker_operation_dispatched": False},
            )
        owner = getattr(self.worker, "_coupled_admission_owner", None) if self.worker is not None else None
        if owner is not None:
            from tools.w24_coupled_admission import require_admission_owner
            owner = require_admission_owner(owner)
            if owner.server.worker is not self.worker:
                raise ExecutionContractError("ISOLATION_PROOF_REQUIRED", "coupled G2 backend Worker receiver changed")
            owner.before_effect("managed_G2_runtime_metadata", 10.0)
        runtime = self.worker.runtime_metadata() if self.worker is not None else {}
        return verify_owned_server(receipt, endpoint=self.endpoint_key, worker_pid=runtime.get("pid"),
            **({"admission_owner": owner} if owner is not None else {}))

    def _invoke_runtime_scoped(self, operation, arguments, execution, operation_id, event_callback=None):
        """Route a runtime-scoped G3 operation without a model or a revision (C05).

        ``runtime.capabilities`` and ``runtime.license_inspect`` answer a question
        about the live runtime, so requiring a bound model (and a revision for it)
        would refuse a request the product can serve: an unbound call must reach
        the probe.  When the caller *does* bind a model, the model feeds the
        inventory read only - the licence answer never depends on it, and no write
        ticket, revision or dirty flag is involved because the catalogue effect of
        both operations is a read.
        """
        from ._g3_ops import DISPATCH, EFFECTS

        function = DISPATCH.get(operation)
        if function is None:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"G3 operation is not executable: {operation}")
        if operation in RUNTIME_STATIC_OPERATIONS:
            return self._invoke_runtime_static(operation, function, arguments, execution, operation_id)
        if operation in {"runtime.license_checkout", "runtime.render_probe"}:
            return self._invoke_runtime_control(
                operation, function, arguments, execution, operation_id,
                catalog_effect=str(EFFECTS.get(operation, "")).upper(),
                event_callback=event_callback,
            )

        if self.service is None or self.worker is None:
            raise ExecutionContractError(
                "ENGINE_UNRESPONSIVE", "a connected persistent Worker is required for a runtime probe"
            )
        effect = str(EFFECTS.get(operation, "")).upper()
        if effect not in {"READ", ""}:
            raise ExecutionContractError(
                "PERMISSION_DENIED",
                f"{operation} is published as a {effect or 'unknown'} effect and is not runtime-scoped",
            )
        session = execution.get("session_id") or arguments.get("session_id")
        if session is not None and session != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        if execution.get("expected_revision") is not None or arguments.get("expected_revision") is not None:
            # A runtime probe must not participate in the model revision protocol:
            # accepting a revision here would imply the answer depends on it.
            raise ExecutionContractError(
                "INVALID_REQUEST", "a runtime-scoped operation must not carry expected_revision"
            )
        ref = None
        ref_mapping = execution.get("model_ref") or arguments.get("model_ref")
        if isinstance(ref_mapping, Mapping):
            ref = model_ref_from_mapping(dict(ref_mapping))
            self.service.ledger._state_for(ref)  # reject a stale ref before any engine call
        body = self._g2_body(arguments)
        if ref is not None:
            body["model_ref"] = ref.as_dict()
        model_tag = ref.model_tag if ref is not None else ""
        callback = lambda _args: self._dispatch_with_witness(
            operation, lambda: function(self.worker, model_tag, dict(body)), effect="inspect",
        )
        result = self.service.execute_legacy(
            self._g2_alias(operation), callback, body, model_ref=ref,
            request_id=execution.get("request_id"), session_id=session, effect="inspect",
        )
        result.setdefault("data", {})["model_binding"] = {
            "bound": ref is not None,
            "model_tag": model_tag or None,
            "revision_required": False,
            "reason": "a runtime capability answer does not depend on a model revision",
        }
        self.persist()
        return result

    def _invoke_runtime_static(self, operation, function, arguments, execution, operation_id):
        """Serve install metadata reads without requiring or starting COMSOL."""
        if execution.get("model_ref") is not None or arguments.get("model_ref") is not None:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "runtime metadata reads cannot carry model_ref")
        if execution.get("expected_revision") is not None or arguments.get("expected_revision") is not None:
            raise ExecutionContractError("INVALID_REQUEST", "runtime metadata reads cannot carry expected_revision")
        session = execution.get("session_id") or arguments.get("session_id")
        if self.service is None:
            if session is not None:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "no connected session matches the request")
            body = self._g2_body(arguments)
            data = function(None, "", body)
            return {"success": True, "data": data,
                    "execution": {"operation_id": operation_id, "session_id": None,
                                  "model_ref": None, "revision": None}}
        if session is not None and session != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        body = self._g2_body(arguments)
        callback = lambda _args: {"success": True, "data": function(None, "", dict(body))}
        result = self.service.execute_legacy(
            self._g2_alias(operation), callback, body, model_ref=None,
            request_id=execution.get("request_id"), session_id=session, effect="inspect",
        )
        result.setdefault("execution", {}).update({
            "operation_id": operation_id,
            "model_ref": None,
            "revision": None,
        })
        return result

    def _invoke_runtime_control(self, operation, function, arguments, execution, operation_id, *, catalog_effect,
                                event_callback=None):
        """Seat-affecting and render operations use distinct permission/budget gates."""
        # Control operations cannot be nested in a model revision. The runtime
        # itself is the subject and a real bounded execution budget is required
        # in the outer daemon envelope before any Worker action is considered.
        if execution.get("model_ref") is not None or arguments.get("model_ref") is not None:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "runtime controls cannot carry model_ref")
        if execution.get("expected_revision") is not None or arguments.get("expected_revision") is not None:
            raise ExecutionContractError("INVALID_REQUEST", "runtime controls cannot carry expected_revision")
        from ._control_daemon import ControlDaemon
        timeouts = ControlDaemon._timeouts(execution)
        required_timeout_fields = ("queue_timeout_s", "execution_timeout_s", "rpc_timeout_s")
        if any(name not in execution for name in required_timeout_fields):
            raise ExecutionContractError(
                "INVALID_REQUEST", "runtime controls require explicit queue, execution and RPC deadlines"
            )
        queue_duration = timeouts.get("queue_timeout_s")
        duration = timeouts.get("execution_timeout_s")
        rpc_duration = timeouts.get("rpc_timeout_s")
        if (queue_duration is None or queue_duration <= 0 or queue_duration > 60
                or duration is None or duration <= 0 or duration > 300
                or rpc_duration is None or rpc_duration < queue_duration + duration
                or rpc_duration > 360):
            raise ExecutionContractError(
                "INVALID_REQUEST", "runtime control deadlines must satisfy queue (0,60], execution (0,300], and RPC >= their sum"
            )
        if self.service is None or self.worker is None:
            raise ExecutionContractError("NOT_CONNECTED", "runtime controls require a connected managed Worker")
        session = execution.get("session_id") or arguments.get("session_id")
        if session is not None and session != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        effect = catalog_effect
        required_permission = {"HOST_CONTROL": "host_control", "COMPUTE": "compute"}.get(effect)
        if required_permission is None:
            raise ExecutionContractError("PERMISSION_DENIED", f"unsupported runtime-control effect: {effect or 'unknown'}")
        if required_permission not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", f"permission required: {required_permission}")
        body = dict(arguments)
        if operation == "runtime.license_checkout" and execution.get("authorization_ref") is not None:
            raise ExecutionContractError(
                "INVALID_REQUEST", "license checkout authorization_ref must be supplied in arguments"
            )
        if operation == "runtime.render_probe" and body.get("authorization_ref") is not None:
            raise ExecutionContractError(
                "INVALID_REQUEST", "render authorization_ref must be supplied in the outer execution envelope"
            )
        if not isinstance(body.get("idempotency_key"), str) or not body["idempotency_key"]:
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires arguments.idempotency_key")
        if body["idempotency_key"] != execution.get("idempotency_key"):
            raise ExecutionContractError("IDEMPOTENCY_CONFLICT", f"{operation} idempotency key differs from the outer execution envelope")
        body_request_id = body.get("request_id")
        if body_request_id is not None and body_request_id != execution.get("request_id"):
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} request_id differs from the outer execution envelope")
        if operation == "runtime.license_checkout":
            authorization_ref = body.get("authorization_ref")
        else:
            authorization_ref = execution.get("authorization_ref")
        if not isinstance(authorization_ref, str) or not authorization_ref.strip() or len(authorization_ref) > 512:
            raise ExecutionContractError("PERMISSION_DENIED", f"{operation} requires a nonempty authorization reference")
        if any(ord(char) < 32 for char in authorization_ref):
            raise ExecutionContractError("INVALID_REQUEST", "authorization reference contains control characters")
        isolation_proof = self._require_g2_isolation() if effect == "COMPUTE" else None
        # Keep the raw reference in memory only. It is not passed to a Worker
        # command or emitted to the request-event callback.
        authorization_sha256 = hashlib.sha256(authorization_ref.encode("utf-8")).hexdigest()
        body.pop("authorization_ref", None)
        body["authorization_ref_sha256"] = authorization_sha256

        def invoke_control(_args):
            operation_context = {
                "execution": dict(execution), "backend": self,
                "event_callback": event_callback,
            }
            if isolation_proof is not None:
                operation_context["isolation_proof"] = isolation_proof
            data = function(self.worker, "", dict(arguments), **operation_context)
            return {"success": True, "data": data}

        with self.context(operation_id, event_callback):
            result = self.service.execute_legacy(
                self._g2_alias(operation), invoke_control, body, model_ref=None,
                request_id=execution.get("request_id"), session_id=session,
                effect="host_control" if effect == "HOST_CONTROL" else "compute",
            )
        result.setdefault("execution", {}).update({
            "operation_id": operation_id,
            "model_ref": None,
            "revision": None,
        })
        self.persist()
        return result

    def _register_project_artifact(self, arguments, execution, operation_id, event_callback=None):
        """Register a project-local file in the existing durable artifact table."""
        from ._g2_registry import validate_call
        from ._artifact_store import (
            _RegisteredDirectoryFailure,
            local_artifact_host_identity,
            local_engine_host_identity,
            register_project_artifact,
        )

        if not isinstance(arguments, Mapping):
            raise ExecutionContractError("INVALID_REQUEST", "artifact.register arguments must be an object")
        validate_call("artifact.register", arguments)
        supplied_project = arguments.get("project_id")
        current_project = execution.get("project_id")
        if not isinstance(current_project, str) or not current_project:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "artifact.register requires execution.project_id")
        if supplied_project != current_project:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "artifact.register project_id differs from its execution envelope")
        body_key = arguments.get("idempotency_key")
        if not isinstance(body_key, str) or not body_key or body_key != execution.get("idempotency_key"):
            raise ExecutionContractError("INVALID_REQUEST", "artifact.register idempotency_key must match the outer execution envelope")
        request_id = execution.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "artifact.register requires execution.request_id")
        if self.service is None:
            raise ExecutionContractError(
                "ENGINE_UNRESPONSIVE",
                "connect to the managed local COMSOL runtime before registering project artifacts",
                safe_retry=True,
                stage="validation",
            )
        if "project_write" not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", "artifact.register requires project_write permission")
        host_identity = local_artifact_host_identity()
        engine_host_identity = local_engine_host_identity(self.endpoint_key)
        project_root_binding = self.project_root_binding
        expected_project_identity = getattr(project_root_binding, "identity", None)
        facts = {"worker_dispatch": "NO_WORKER_DISPATCH", "directory_creation": "NOT_STARTED",
                 "publication": "NOT_STARTED", "metadata_commit": "NOT_STARTED",
                 "directory_handles": "NOT_ACQUIRED", "project_root_release": "PENDING"}
        phase = "LOCAL_START"

        def receipt(stage, **updates):
            nonlocal phase
            phase = stage
            facts.update(updates)
            if stage == "DIRECTORY_START":
                facts.update(directory_creation="IN_PROGRESS", directory_handles="UNCONFIRMED")
            elif stage == "DIRECTORY_COMPLETE":
                facts.update(directory_creation="COMPLETE", directory_handles="RELEASED")
            elif stage == "PUBLICATION_START":
                facts["publication"] = "IN_PROGRESS"
            elif stage == "PUBLICATION_COMPLETE":
                facts["publication"] = "COMPLETE"
            elif stage == "METADATA_START":
                facts["metadata_commit"] = "IN_PROGRESS"
            elif stage == "METADATA_COMPLETE":
                facts["metadata_commit"] = "COMPLETE"
            elif stage.startswith("ROOT_RELEASE_"):
                facts["project_root_release"] = stage.removeprefix("ROOT_RELEASE_")
            if callable(event_callback):
                event_callback(_ArtifactLocalStage(stage, dict(facts)))

        if project_root_binding is not None:
            project_root_binding._artifact_local_stage_receipt = receipt
        receipt("LOCAL_START")
        try:
            record = register_project_artifact(
                self.project_root,
                self.store,
                arguments.get("path"),
                project_id=current_project,
                role=arguments.get("role"),
                classification=arguments.get("classification"),
                host_identity=host_identity,
                engine_host_identity=engine_host_identity,
                request_id=request_id,
                registering_operation_id=operation_id,
                artifact_type=arguments.get("artifact_type"),
                format_version=arguments.get("format_version"),
                project_root_binding=project_root_binding,
                expected_project_identity=expected_project_identity,
                _stage_callback=receipt,
                _attest_saved_source=(project_root_binding is not None and arguments.get("role") == "saved_model"),
            )
        except _RegisteredDirectoryFailure as exc:
            partial = "MAY_REMAIN" if exc.create_attempted or exc.created else "NONE_CREATED"
            receipt("DIRECTORY_FAILED", directory_creation=partial,
                    directory_handles="RELEASED", directories_created=exc.created)
            return {"success": False,
                    "data": {"engine_dispatched": False, "directory_creation": partial,
                             "directory_handles": "RELEASED", "directories_created": exc.created},
                    "error": {"code": "ARTIFACT_DIRECTORY_ERROR",
                              "message": "registered artifact directory could not be opened or created",
                              "safe_retry": False, "stage": "pre_publication",
                              "details": {"cause_type": type(exc.cause).__name__}}}
        except Exception as exc:
            if (facts["publication"] != "NOT_STARTED" or facts["metadata_commit"] != "NOT_STARTED"
                    or (isinstance(exc, ExecutionContractError)
                        and exc.details.get("cleanup_status") == "UNCONFIRMED")):
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "artifact registration publication, metadata, or cleanup is unconfirmed",
                    safe_retry=False, stage="post_dispatch",
                    details={"engine_dispatched": False, "local_stage": phase,
                             "cause_type": type(exc).__name__},
                ) from exc
            raise
        return {
            "success": True,
            "data": {
                "artifact_id": record["artifact_id"],
                **{key: record[key] for key in ("artifact_type", "format_version") if key in record},
                "sha256": record["sha256"],
                "path": record["path"],
                "size": record["size"],
                "role": record["role"],
                "classification": record["classification"],
                "provenance": record["provenance"],
                "reused": record.get("reused", False),
                "host_scope": "local_loopback_engine_and_current_project",
            },
            "execution": {
                "operation_id": operation_id,
                "project_id": current_project,
                "request_id": request_id,
                "idempotency_key": body_key,
            },
        }

    def _validate_model_inspect_refresh(self, arguments, execution):
        """Require refresh to use the exact active managed session and revision."""
        refresh = arguments.get("refresh", False)
        if type(refresh) is not bool:
            raise ExecutionContractError("INVALID_REQUEST", "model.inspect refresh must be a boolean")
        if not refresh:
            return False
        project_id = execution.get("project_id")
        session_id = execution.get("session_id")
        raw_ref = execution.get("model_ref")
        revision = execution.get("expected_revision")
        if (not isinstance(project_id, str) or not project_id
                or not isinstance(session_id, str) or not session_id
                or not isinstance(raw_ref, Mapping)):
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "model.inspect refresh requires outer project/session/ModelRef identity")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ExecutionContractError("REVISION_CONFLICT", "model.inspect refresh requires a non-negative expected_revision")
        from ._execution_contract import model_ref_from_mapping
        ref = model_ref_from_mapping(dict(raw_ref))
        if ref.session_id != session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model.inspect refresh ModelRef session differs from execution.session_id")
        selected = active_session_context()
        if (selected is None or selected.backend is not self or selected.worker is not self.worker
                or selected.service is not self.service or selected.project_id != project_id
                or selected.session_id != session_id
                or selected.worker_epoch != selected.endpoint.worker_epoch
                or selected.client_connected is not True or selected.client_retired is not False):
            raise ExecutionContractError("WORKER_BINDING_MISMATCH", "model.inspect refresh is not bound to the current registered Worker epoch")
        state = self.service.ledger._state_for(ref)
        if state.revision != revision:
            raise ExecutionContractError("REVISION_CONFLICT", "model.inspect refresh expected_revision is stale")
        binding = self.model_project_binding(ref.as_dict())
        if binding.get("attribution") != "PROJECT_BOUND" or binding.get("project_id") != project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "model.inspect refresh ModelRef is not bound to execution.project_id")
        if "project_write" not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", "permission required: project_write")
        return True

    def _invoke_g2_model(self, operation, arguments, execution, operation_id, event_callback):
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "a connected persistent Worker is required")
        refresh_model_inspection = (
            self._validate_model_inspect_refresh(arguments, execution)
            if operation == "model.inspect" else False
        )
        if operation in {"model.list", "model.create", "model.load"}:
            return self._invoke_g3_session_model(operation, arguments, execution, operation_id)
        if operation in {"model.tree", "model.save", "model.clone", "model.close",
                         "code.recipe_register", "code.recipe_run"}:
            if not isinstance(execution.get("model_ref"), Mapping):
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{operation} requires an exact outer ModelRef")
            if not isinstance(execution.get("project_id"), str) or not execution.get("project_id"):
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", f"{operation} requires outer project_id")
            if execution.get("session_id") != self.service.ledger.session_id:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        if operation == "model.compare":
            from ._g2_model_compare import invoke_compare
            return invoke_compare(self, arguments, execution, operation_id)
        if operation == "checkpoint.diff":
            from ._g2_checkpoint_diff import invoke_diff
            return invoke_diff(self, arguments, execution, operation_id)
        if operation in {"checkpoint.branch", "api.probe"}:
            from ._g2_checkpoint_ops import invoke_owned
            return invoke_owned(self, operation, arguments, execution, operation_id)
        if operation == "geometry.import":
            # The design-catalog body may carry these identity fields for
            # compatibility, but the managed envelope is authoritative. Never
            # let a nested/direct body silently select a different project,
            # session, revision or ModelRef.
            required = ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key")
            missing = [name for name in required if execution.get(name) is None]
            if missing:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "geometry.import requires outer execution identity: " + ", ".join(missing))
            if not isinstance(execution.get("project_id"), str) or not execution["project_id"]:
                raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "geometry.import requires execution.project_id")
            if not isinstance(execution.get("session_id"), str) or not execution["session_id"]:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "geometry.import requires execution.session_id")
            if not isinstance(execution.get("model_ref"), dict):
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "geometry.import requires an outer execution.model_ref object")
            revision = execution.get("expected_revision")
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                raise ExecutionContractError("REVISION_CONFLICT", "geometry.import requires a non-negative execution.expected_revision")
            if not isinstance(execution.get("idempotency_key"), str) or not execution["idempotency_key"]:
                raise ExecutionContractError("INVALID_REQUEST", "geometry.import requires execution.idempotency_key")
            for field in ("project_id", "session_id", "expected_revision", "idempotency_key", "request_id"):
                if field in arguments and field in execution and arguments[field] != execution[field]:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"geometry.import {field} differs from the execution envelope")
            supplied_ref = arguments.get("model_ref")
            if supplied_ref is not None:
                outer_ref = execution["model_ref"]
                matches = (dict(supplied_ref) == outer_ref if isinstance(supplied_ref, Mapping)
                           else supplied_ref == outer_ref.get("model_tag") if isinstance(supplied_ref, str)
                           else False)
                if not matches:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "geometry.import model_ref differs from the execution envelope")
        from ._g2_registry import NODE_ACTIONS
        unit_a = operation in NODE_ACTIONS or operation in {"api.describe", "api.invoke"}
        if unit_a:
            # These new capabilities never select a hidden current model or
            # replace the managed identity from a nested/direct body.
            for field in ("project_id", "session_id", "model_ref"):
                if execution.get(field) is None:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{operation} requires outer {field}")
            if not isinstance(execution["model_ref"], dict):
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "outer model_ref must be an object")
            for field in ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"):
                if field in arguments and arguments[field] != execution.get(field):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{field} differs from the execution envelope")
        session = execution.get("session_id") or arguments.get("session_id")
        if session is not None and session != self.service.ledger.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "session mismatch")
        if operation == "model.adopt":
            # The design-catalog spelling is intentionally adapted at this
            # boundary; the legacy adoption function continues to receive its
            # historical ``model_tag`` name and keeps its project_write gate.
            tag = arguments.get("server_model_tag")
            if not isinstance(tag, str) or not tag.strip():
                raise ExecutionContractError("INVALID_REQUEST", "server_model_tag must be a non-empty string")
            return self.adopt(tag, project_id=execution.get("project_id"))
        if operation in {"checkpoint.create", "checkpoint.restore", "transaction.recover"}:
            if not isinstance(execution.get("model_ref"), dict):
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "checkpoint requires an outer ModelRef")
            for key in ("project_id", "session_id", "model_ref", "expected_revision"):
                if key in arguments and arguments[key] != execution.get(key):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"conflicting checkpoint {key}")
        ref_mapping = execution.get("model_ref") or arguments.get("model_ref")
        if refresh_model_inspection:
            # Refresh cannot select the legacy current model. The exact outer
            # ModelRef was validated against this registered session's epoch.
            ref_mapping = execution["model_ref"]
        if not isinstance(ref_mapping, dict):
            from ._server import session_server as srv
            cur = getattr(srv, "_current_model", None)
            cur_tag = None
            if cur is not None:
                tag_attr = getattr(cur, "tag", None)
                if isinstance(tag_attr, str):
                    cur_tag = tag_attr
                elif callable(tag_attr):
                    try:
                        cur_tag = tag_attr()
                    except Exception:
                        pass
                if not cur_tag and hasattr(cur, "java"):
                    j_tag = getattr(cur.java, "tag", None)
                    if isinstance(j_tag, str):
                        cur_tag = j_tag
                    elif callable(j_tag):
                        try:
                            cur_tag = j_tag()
                        except Exception:
                            pass

            active_models = [m for m in self.service.ledger._models.values() if not m.retired]
            client_models = []
            if self.worker is not None and hasattr(self.worker, "client"):
                try:
                    client_models = self.worker.client().models()
                except Exception:
                    client_models = []

            # 1. Check cur_tag first! If cur_tag is a valid string corresponding to an active model, use it.
            if isinstance(cur_tag, str) and cur_tag:
                if cur_tag not in self.service.ledger._models:
                    self.service.ledger.bind_model(cur_tag)
                ref_mapping = self.service.ledger._models[cur_tag].ref.as_dict()
            # 2. validate.report does not strictly require a model tag. Allow it to execute with ref_mapping=None.
            elif operation in {"validate.report", "validate_report"}:
                if len(active_models) == 1:
                    ref_mapping = active_models[0].ref.as_dict()
                elif len(client_models) == 1:
                    tag = str(client_models[0].tag()) if callable(getattr(client_models[0], "tag", None)) else str(getattr(client_models[0], "name", lambda: "m1")())
                    if tag not in self.service.ledger._models:
                        self.service.ledger.bind_model(tag)
                    ref_mapping = self.service.ledger._models[tag].ref.as_dict()
                else:
                    ref_mapping = None
            # 3. Multiple models without binding or unambiguous cur_tag must fail with AMBIGUOUS_TARGET
            elif len(active_models) > 1 or len(client_models) > 1:
                raise ExecutionContractError(
                    "AMBIGUOUS_TARGET",
                    "Multiple models loaded on server without explicit model_ref; target is ambiguous"
                )
            # 4. Single model fallbacks
            elif len(active_models) == 1:
                ref_mapping = active_models[0].ref.as_dict()
            elif len(client_models) == 1:
                tag = str(client_models[0].tag()) if callable(getattr(client_models[0], "tag", None)) else str(getattr(client_models[0], "name", lambda: "m1")())
                if tag not in self.service.ledger._models:
                    self.service.ledger.bind_model(tag)
                ref_mapping = self.service.ledger._models[tag].ref.as_dict()
            else:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model_ref is required for this operation")
        ref = model_ref_from_mapping(ref_mapping) if isinstance(ref_mapping, dict) else None
        bound_revision = self.service.ledger._state_for(ref).revision if ref is not None else None
        body = self._g2_body(arguments, operation)
        alias = self._g2_alias(operation)
        prepared_a = None
        resolved_a_effect = None
        if unit_a:
            from ._execution_contract import permission_for_effect
            from ._g2_public_api import legacy_effect, provisional_effect, prepare_invoke
            from ._g2_engine import prepare_node_action
            resolved_a_effect = (legacy_effect(provisional_effect(body)) if operation == "api.invoke"
                                 else "inspect" if operation in {"api.describe", "node.selection_get"} else "project_write")
            required_permission = permission_for_effect(resolved_a_effect)
            if required_permission not in self.service.ledger.permissions:
                raise ExecutionContractError("PERMISSION_DENIED", f"permission required: {required_permission}")
            revision = execution.get("expected_revision")
            if revision is not None and (type(revision) is not int or revision != bound_revision):
                raise ExecutionContractError("REVISION_CONFLICT", "Unit A expected_revision differs from the bound source")
            if resolved_a_effect != "inspect" and (revision is None or not isinstance(execution.get("idempotency_key"), str) or not execution["idempotency_key"]):
                raise ExecutionContractError("INVALID_REQUEST", "Unit A write requires revision and idempotency key")
            if resolved_a_effect != "inspect" and self.service.ledger._state_for(ref).dirty:
                # A retained owned-copy UNKNOWN epoch is evidence, not a
                # writable capability. Refuse before receiver/Worker access.
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "bound model is dirty; write requires verified reconciliation")
            if operation == "api.invoke":
                prepared_a = prepare_invoke(self.worker, ref.model_tag, body)
                prepared_a["model_ref"] = ref.as_dict()
                if prepared_a["effect"] != resolved_a_effect:
                    raise ExecutionContractError("PERMISSION_DENIED", "actual capability effect differs from provisional policy")
            elif operation in NODE_ACTIONS:
                prepared_a = prepare_node_action(self.worker, ref.model_tag, operation, body, model_revision=bound_revision)

        if operation == "api.invoke":
            self._require_external_execution_authority(
                operation, body, model_tag=ref.model_tag if ref is not None else None,
                project_id=execution.get("project_id"),
                resolved_effect=prepared_a.get("effect") if isinstance(prepared_a, Mapping) else None,
            )

        if operation == "model.inspect":
            required_permission = "project_write" if refresh_model_inspection else "inspect"
            if required_permission not in self.service.ledger.permissions:
                raise ExecutionContractError("PERMISSION_DENIED", f"permission required: {required_permission}")
            supplied_revision = execution.get("expected_revision")
            if ((refresh_model_inspection and supplied_revision != bound_revision)
                    or (supplied_revision is not None and supplied_revision != bound_revision)):
                raise ExecutionContractError("REVISION_CONFLICT", "model.inspect expected_revision does not match the bound model")
            identity = self.service.reconcile(ref) if refresh_model_inspection else self.service.inspect(ref)
            model = self.worker.client().model(ref.model_tag)
            java = model.java
            detail = arguments.get("detail", "summary")
            from ._model_ops import _model_tree_data
            try:
                tree = _model_tree_data(model)
            except Exception as exc:
                from ._java_worker import JavaWorkerError, JavaWorkerTimeout
                if isinstance(exc, JavaWorkerError) and (
                        isinstance(exc, JavaWorkerTimeout) or exc.execution_state_unknown
                        or exc.reply.get("status") == "UNKNOWN"):
                    details = {"cause_type": type(exc).__name__}
                    for key in ("request_id", "transport_stage", "errno"):
                        if key in exc.reply:
                            details[key] = exc.reply[key]
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN", "COMSOL model structure request state is unknown",
                        safe_retry=False, details=details, stage="post_dispatch",
                    ) from exc
                raise ExecutionContractError(
                    "MODEL_INSPECTION_UNAVAILABLE",
                    "COMSOL model structure readback failed",
                    safe_retry=True,
                    details={"cause_type": type(exc).__name__},
                ) from exc
            structure = {
                "components": tree.get("components", []),
                "component_details": tree.get("component_details", []),
                "parameters": tree.get("parameters", []),
                "studies": tree.get("studies", []),
                "solutions": tree.get("solutions", []),
                "datasets": tree.get("datasets", []),
                "results": tree.get("results", []),
            }
            dependency_inventory = {"status": "UNAVAILABLE", "file_resource_count": None, "file_resource_tags": [],
                                    "external_dependencies": "NOT_EXHAUSTIVELY_ENUMERATED"}
            try:
                file_tags = [str(tag) for tag in java.getFileResourceTags()]
                dependency_inventory = {
                    "status": "SCOPED_PUBLIC_API_INVENTORY",
                    "file_resource_count": len(file_tags),
                    "file_resource_tags": file_tags,
                    "scope": "Model.FileResourceList entries referenced by model features; COMSOL documents these file resources as stored in the MPH archive.",
                    "external_dependencies": "NOT_EXHAUSTIVELY_ENUMERATED",
                    "limitations": ["linked runtime libraries, external services and dependency paths outside Model.FileResourceList were not enumerated by this action"],
                }
            except Exception as exc:
                dependency_inventory = {"status": "UNAVAILABLE", "file_resource_count": None, "file_resource_tags": [],
                                        "external_dependencies": "NOT_EXHAUSTIVELY_ENUMERATED",
                                        "error_type": type(exc).__name__}
            try:
                version = str(java.getComsolVersion())
            except Exception:
                version = None
            computation = {}
            for key, method_name in (("last_computation_time", "getLastComputationTime"),
                                     ("last_computation_date", "getLastComputationDate"),
                                     ("last_computation_version", "getLastComputationVersion")):
                try:
                    value = getattr(java, method_name)()
                    computation[key] = None if value is None else str(value)
                except Exception:
                    computation[key] = None
            data = {
                "model_identity": identity.get("execution", {}).get("model_ref", ref.as_dict()),
                "revision": identity.get("execution", {}).get("revision", bound_revision),
                "dirty": identity.get("execution", {}).get("dirty", False),
                "structure": structure if detail in {"summary", "structure"} else None,
                "dependency_inventory": dependency_inventory if detail in {"summary", "dependencies"} else None,
                "comsol_version": version,
                "last_computation": computation,
                "detail": detail,
                "file_path": "OMITTED",
            }
            if refresh_model_inspection:
                data["model_snapshot"] = identity.get("model_snapshot")
            if detail == "summary":
                data["structure_counts"] = {name: len(structure[name]) for name in
                                             ("components", "parameters", "studies", "solutions", "datasets", "results")}
            return {"success": True, "data": data, "execution": identity.get("execution", {})}

        if operation not in _g3_operations():
            permission = permission_for_effect(resolved_a_effect) if unit_a else permission_for_legacy_tool(alias)
            if permission != "inspect" and ref is not None:
                supplied_rev = execution.get("expected_revision")
                if supplied_rev is None:
                    supplied_rev = execution.get("revision")
                if supplied_rev is None:
                    supplied_rev = arguments.get("expected_revision")
                if supplied_rev is None:
                    supplied_rev = arguments.get("revision")
                if supplied_rev is not None and supplied_rev != bound_revision:
                    raise ExecutionContractError(
                        "REVISION_CONFLICT",
                        f"requested revision {supplied_rev} does not match managed revision {bound_revision}"
                    )
        # Reject an untrusted Java mode before entering the write-ticket
        # service.  If this check were left inside the engine callback,
        # ExecutionService would conservatively classify the callback
        # exception as UNKNOWN after dispatch, even though no Java request or
        # model mutation was authorized.
        self._validate_java_mode(operation, body)

        if operation in _g3_operations():
            # G3 (W13-W16) domain operations use the same bound-model,
            # revision and write-ticket path as the G2 model surface; the
            # catalogue effect decides permission and isolation inside.
            result = self._invoke_g3_model(operation, ref, body, execution, operation_id, session)
            mesh_snapshot_mode = self._stage_mesh_snapshot_context.get(None)
            if (operation == "mesh.inspect" and isinstance(mesh_snapshot_mode, dict)
                    and isinstance(result, Mapping) and result.get("success") is True):
                # The legacy inspect path intentionally has no write ticket or
                # ticket request hash.  Bind the private producer's exact
                # request/operation correlation to the actual outer request
                # after that same request ID has been passed through
                # ExecutionService.execute_legacy.  Never synthesize a hash.
                execution_result = result.get("execution") if isinstance(result, Mapping) else None
                request_id = execution.get("request_id")
                if (not isinstance(execution_result, Mapping)
                        or not isinstance(request_id, str) or not request_id
                        or execution_result.get("model_ref") != ref.as_dict()
                        or execution_result.get("session_id") != session
                        or execution_result.get("revision") != execution.get("expected_revision")
                        or execution_result.get("dirty") is not False
                        or execution_result.get("project_id") not in (None, execution.get("project_id"))
                        or execution_result.get("request_id") not in (None, request_id)
                        or execution_result.get("operation_id") not in (None, operation_id)
                        or "request_hash" in execution_result):
                    raise ExecutionContractError(
                        "MODEL_IDENTITY_MISMATCH",
                        "private mesh READ response does not preserve its exact managed identity",
                        stage="post_dispatch",
                    )
                enriched = dict(execution_result)
                enriched.update({
                    "project_id": execution.get("project_id"),
                    "request_id": request_id,
                    "operation_id": operation_id,
                    "request_hash_status": "NOT_APPLICABLE_READ_NO_WRITE_TICKET",
                })
                result = {**dict(result), "execution": enriched}
            return result
        if (unit_a and resolved_a_effect != "inspect") or operation in {"node.property_set", "node.property_index_set", "node.property_entry_set",
                         "code.execute_java", "checkpoint.create", "checkpoint.restore",
                         "transaction.trial", "transaction.apply", "transaction.recover"}:
            isolation = self._require_g2_isolation()
        else:
            isolation = None
        # Static trial deliberately does not touch the main model or its
        # revision.  It first observes the bound model through the same gate,
        # then creates and removes a private copy in the Worker queue.
        if operation == "transaction.trial":
            result = self._run_trial(ref, body, operation_id, execution)
            if isolation is not None:
                result.setdefault("data", {})["isolation_proof"] = isolation
            return result
        if operation == "transaction.recover":
            record = self.transactions.get(body.get("transaction_id", ""))
            if not record or not record.get("checkpoint_id"):
                raise ExecutionContractError("CHECKPOINT_RESTORE_REQUIRES_REBIND", "transaction has no restorable checkpoint")
            restore_args = {"checkpoint_id": record["checkpoint_id"], "authorization_ref": body.get("authorization_ref")}
            return self._invoke_g2_model("checkpoint.restore", {**arguments, **restore_args}, execution, operation_id, event_callback)
        if operation == "checkpoint.restore":
            result = self._restore_checkpoint(ref, body, operation_id, event_callback, execution)
            result.setdefault("data", {})["isolation_proof"] = isolation
            return result
        if operation == "checkpoint.create":
            result = self._checkpoint_via_service(ref, body, alias, operation_id, execution)
            if isolation is not None:
                result.setdefault("data", {})["isolation_proof"] = isolation
            return result
        if operation == "transaction.apply":
            result = self._transaction_via_service(ref, body, alias, operation_id, execution)
            if isolation is not None:
                result.setdefault("data", {})["isolation_proof"] = isolation
            return result
        if operation == "transaction.verify":
            # R04: the durable record is only accepted for the model the caller
            # is bound to; cross-model verification is refused.
            callback = lambda _args: self._verify_transaction_record(body.get("transaction_id", ""), body.get("checks", []), requested_ref=ref.as_dict())
            return self.service.execute_legacy(alias, callback, body, model_ref=ref,
                expected_revision=execution.get("expected_revision", arguments.get("expected_revision")),
                request_id=execution.get("request_id"), session_id=session, effect="evaluate")
        unit_a_path_screen: Any | None = None
        if (unit_a and operation == "node.create" and prepared_a is not None
                and prepared_a["body"].get("properties")):
            # T20 independent-review B1 (2026-11-09): node.create dispatches its
            # initial properties through execute_node_action's internal
            # property_set call, which carries no screen of its own, so unsafe
            # path-shaped initial values used to reach the engine unscreened.
            # Screen the exact validated values that WILL be dispatched here —
            # before ExecutionService takes the write ticket and before the
            # create mutation — so an unsafe initial property is refused
            # all-or-nothing with zero ticket and zero node created.  The
            # screen is backend-injected from the durable project record and
            # the loopback endpoint proof; no request-body field can supply or
            # replace it, and permission/revision/dirty/isolation ordering is
            # untouched (this runs after all of those gates).
            unit_a_path_screen = self._g2_property_path_screen(execution.get("project_id"))
            from ._g2_property_path_guard import require_known_file_path
            create_body = prepared_a["body"]
            for item in create_body["properties"]:
                # This is the structural type argument used by create(), not
                # caller-supplied semantic metadata; dispatch later verifies
                # that the created node reports the same getType().
                require_known_file_path(create_body["type_id"], item["name"], item["value"])
            self._screen_property_values(
                unit_a_path_screen, prepared_a["body"]["properties"], "initial properties",
                stage="before the node is created, before the write ticket is taken and before any engine setter")
        if unit_a:
            from ._g2_public_api import execute_prepared, describe_api
            from ._g2_engine import execute_node_action
            def callback(_args):
                if operation == "api.invoke":
                    call = lambda: execute_prepared(self.worker, prepared_a)
                elif operation == "api.describe":
                    call = lambda: describe_api(self.worker, ref.model_tag, body)
                else:
                    # The path_guard threaded here is the dispatch-boundary
                    # re-check of the SAME validated initial values already
                    # screened above; inside execute_node_action it can only
                    # refuse before the create call, keeping the dispatch
                    # witness mutation-free.
                    call = lambda: execute_node_action(self.worker, ref.model_tag, operation, prepared_a,
                                                       model_ref=ref.as_dict(), path_guard=unit_a_path_screen)
                return self._dispatch_with_witness(operation, call, effect=resolved_a_effect)
        else:
            callback = self._g2_callback(operation, ref, body, operation_id, bound_revision,
                                         execution.get("project_id"))
        result = self.service.execute_legacy(alias, callback, body, model_ref=ref,
                expected_revision=execution.get("expected_revision", arguments.get("expected_revision")),
                request_id=execution.get("request_id"), session_id=session, effect=resolved_a_effect if unit_a else {
                    "node.property_set": "project_write", "node.property_index_set": "project_write", "node.property_entry_set": "project_write",
                    "node.property_schema": "inspect", "node.property_get": "inspect", "node.inspect": "inspect", "node.children": "inspect", "node.find": "inspect",
                    "code.execute_java": "trusted_code",
                }.get(operation, "compute" if operation.startswith("transaction.") else "inspect"))
        if operation == "code.execute_java" and isinstance(result, Mapping) and isinstance(result.get("data"), Mapping):
            execution_data = result["data"]
            worker_reply = execution_data.get("worker")
            worker_result = worker_reply.get("result") if isinstance(worker_reply, Mapping) else None
            before = execution_data.get("before")
            after = execution_data.get("after")
            source_sha256 = execution_data.get("source_sha256")
            entrypoint = execution_data.get("entrypoint")
            observed_success = bool(
                ref is not None and result.get("success") is True
                and isinstance(worker_reply, Mapping) and worker_reply.get("ok") is True
                and isinstance(worker_result, Mapping)
                and execution_data.get("readback") == worker_result
                and worker_result.get("executed") is True
                and worker_result.get("model_tag") == ref.model_tag
                and worker_result.get("source_sha256") == source_sha256
                and worker_result.get("entrypoint") == entrypoint
                and isinstance(source_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", source_sha256)
                and isinstance(entrypoint, str) and bool(entrypoint)
                and isinstance(before, Mapping) and before.get("model_tag") == ref.model_tag
                and isinstance(before.get("fingerprint"), str) and bool(before.get("fingerprint"))
                and type(before.get("external_event_counter")) is int
                and isinstance(after, Mapping) and after.get("model_tag") == ref.model_tag
                and isinstance(after.get("fingerprint"), str) and bool(after.get("fingerprint"))
                and type(after.get("external_event_counter")) is int
            )
            if observed_success:
                # This flag is minted by the host only after the actual Worker
                # wrapper, exact source identity, ModelRef and before/after
                # readbacks agree.  Java source cannot set it by returning a
                # self-authored PASS field.
                execution_data["execution_success"] = True
                result.setdefault("execution", {})["runtime_observation"] = self._code_execution_runtime_observation()
        if isolation is not None:
            result.setdefault("data", {})["isolation_proof"] = isolation
        return result

    def _g2_callback(self, operation: str, ref, body: dict[str, Any], operation_id: str, bound_revision: int, project_id: Any = None):
        """Wrap one G2 action so a *proven* pre-write refusal keeps its own code.

        The property/index/entry setters raise ``PreWriteRefusal`` only before
        their first engine mutation; they convert every post-dispatch failure
        into their own result data.  Reporting that refusal with its published
        code is what keeps a correct rejection from being flattened into
        ``EXECUTION_STATE_UNKNOWN`` — an unknown job poisons the control gate for
        every later operation.

        The proof is never the exception class name alone: the refusal must
        declare the explicit ``validation`` stage, and the dispatch witness must
        have seen no mutation-class method or unresolved Worker reply.  Any
        other exception keeps the conservative fail-closed classification.
        """

        def callback(_args: dict[str, Any]) -> dict[str, Any]:
            return self._dispatch_with_witness(
                operation,
                lambda: self._run_g2_action(operation, ref.model_tag, body, operation_id,
                                            model_revision=bound_revision, project_id=project_id),
                effect=LEGACY_TOOL_EFFECTS.get(operation, "project_write"),
            )

        return callback

    @staticmethod
    def _dispatch_with_witness(operation: str, call, *, effect: str) -> dict[str, Any]:
        """Run one domain/G2 action inside the dispatch witness and classify it.

        A domain function either returns its ``data`` mapping (success or a
        post-dispatch outcome the mapping itself declares) or raises.  The raise
        is only treated as a pre-write refusal when all proofs hold:

        * the raise declared the explicit validation stage
          (``ExecutionContractError.stage == "validation"``), and
        * the witness saw no mutation-class engine call during the callback; and
        * every observed Worker reply was terminal and unambiguous.

        Everything else is re-raised so the shared write-ticket path records the
        fail-closed ``EXECUTION_STATE_UNKNOWN`` (the callback may have changed the
        engine before it died).
        """
        from ._domain_outcome import (
            _envelope_witness,
            _envelope_witness_candidates,
            _merge_witness_provenance,
            classify_envelope,
            domain_envelope,
            is_mutation_call,
            witness_scope,
        )
        with witness_scope() as witness:
            try:
                data = call()
            except (PreWriteRefusal, ExecutionContractError) as exc:
                if (operation in {"result.evaluate", "result.at_points"}
                        and witness.mutation_issued
                        and witness.unknown_worker_replies == 0
                        and not witness.active_worker_requests):
                    # Only the result adapter can mint this sealed, one-use
                    # proof after its actual upstream identity comparison and
                    # verified transient cleanup. The public code/details are
                    # deliberately insufficient to enter this branch.
                    from ._g3_results import _consume_result_binding_drift_proof

                    if _consume_result_binding_drift_proof(exc, operation=operation, witness=witness):
                        data = {
                            "status": {
                                "ok": False,
                                "status": "PARTIAL_FAILURE",
                                "partial_change": True,
                            },
                            "success": False,
                            "execution_state_unknown": False,
                            "partial_change": True,
                            "dispatch_stage": "post_dispatch",
                            "error": exc.as_dict(),
                            "witness": witness.as_dict(),
                        }
                        envelope = domain_envelope(
                            operation, data, dispatch_stage="post_dispatch", witness=witness,
                        )
                        envelope["effect"] = effect
                        return envelope
                if (exc.code == "API_UNSUPPORTED" and exc.stage == "post_dispatch"
                        and exc.details.get("non_finite_property_read") is True
                        and exc.details.get("execution_state_unknown") is False
                        and exc.details.get("post_dispatch") is True
                        and not witness.mutation_issued and not witness.unknown_worker_replies
                        and not witness.active_worker_requests):
                    failure = exc.as_dict()
                    data = {
                        "status": "FAILED", "success": False,
                        "execution_state_unknown": False, "partial_change": False,
                        "dispatch_stage": "post_dispatch", "error": failure,
                        "witness": witness.as_dict(),
                    }
                    envelope = domain_envelope(
                        operation, data, dispatch_stage="post_dispatch", witness=witness,
                    )
                    envelope["effect"] = effect
                    return envelope
                if (exc.stage == "validation"
                        and not witness.mutation_issued and not witness.unknown_worker_replies
                        and not witness.active_worker_requests):
                    # The validation stage and dispatch witness agree.  A definite
                    # refusal keeps its own code and retry fact; an explicit
                    # EXECUTION_STATE_UNKNOWN is projected as an unresolved state
                    # with the retry declaration pinned to False, never as a
                    # definite refusal and never with a suppressed fail-closed
                    # UNKNOWN.
                    return _refusal_envelope(operation, exc, witness, effect=effect)
                # A raise that cannot prove "nothing was dispatched" must keep
                # the fail-closed state, with the cause preserved for evidence.
                unproven = exc.stage == "validation"
                details = {
                    **exc.details,
                    "dispatch_stage": "post_dispatch",
                    "witness": witness.as_dict(),
                    "unproven_pre_dispatch": unproven,
                    "cause_code": exc.code,
                    "cause_message": str(exc),
                }
                if exc.code == "EXECUTION_STATE_UNKNOWN":
                    exc.details = details
                    raise
                reason = ("the callback declared the validation stage but had an unresolved Worker reply"
                          if unproven and (witness.unknown_worker_replies or witness.active_worker_requests) else
                          "the callback declared the validation stage but had already issued an "
                          "engine mutation" if unproven else "the callback did not declare a "
                          "pre-dispatch stage")
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"{operation} failed with {exc.code} ({exc}); {reason}, so the engine state "
                    "cannot be shown to be unchanged",
                    stage="post_dispatch", details=details,
                ) from exc
            if witness.unknown_worker_replies or witness.active_worker_requests:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"{operation} returned after an unresolved Worker reply",
                    stage="post_dispatch", details={"witness": witness.as_dict()},
                )
            if not isinstance(data, Mapping):
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"{operation} returned {type(data).__name__} instead of a data mapping",
                    stage="post_dispatch",
                )
            if isinstance(data.get("success"), bool):
                # The G2 property/transaction actions own their own envelope
                # (a boolean ``success`` is the wire contract of that layer), so
                # it is classified and normalised, never re-wrapped. Preserve
                # its witness while monotonically merging mutation evidence from
                # this scope; an owned ``False`` must not mask a mutation the
                # active scope actually saw.
                envelope = dict(data)
                raw_detail = envelope.get("data")
                detail = raw_detail if isinstance(raw_detail, Mapping) else {}
                invalid_owned_data = "data" in envelope and not isinstance(raw_detail, Mapping)
                malformed_owned_witness = False
                for container in (detail, envelope):
                    if "witness" in container and not isinstance(container["witness"], Mapping):
                        malformed_owned_witness = True
                    domain_outcome = container.get("domain_outcome")
                    if (isinstance(domain_outcome, Mapping)
                            and "witness" in domain_outcome
                            and not isinstance(domain_outcome["witness"], Mapping)):
                        malformed_owned_witness = True
                    error = container.get("error")
                    error_details = error.get("details") if isinstance(error, Mapping) else None
                    if (isinstance(error_details, Mapping)
                            and "witness" in error_details
                            and not isinstance(error_details["witness"], Mapping)):
                        malformed_owned_witness = True
                owned_candidates = [item for item in _envelope_witness_candidates(envelope, detail)
                                    if isinstance(item, Mapping)]
                owned_witness = _merge_witness_provenance(*owned_candidates)
                active_witness = witness.as_dict()
                merged_witness = _merge_witness_provenance(
                    *owned_candidates, active_witness,
                ) or active_witness
                ambiguous_witness = (
                    malformed_owned_witness
                    or (owned_witness is not None
                        and "mutation_issued" in owned_witness
                        and owned_witness["mutation_issued"] is None
                        and not active_witness["mutation_issued"])
                )
                active_mutation_proven = active_witness["mutation_issued"] is True
                owned_provenance_ambiguous = False

                def _row_mutation_semantics(row: Mapping[str, Any]) -> bool | None:
                    command = row.get("command")
                    method = row.get("method")
                    args_count = row.get("args_count")
                    receiver = row.get("receiver")
                    if (not isinstance(command, str) or not command
                            or not isinstance(method, str) or not method
                            or type(args_count) is not int or args_count < 0 or args_count > 128
                            or (receiver is not None and not isinstance(receiver, str))):
                        return None
                    # Owned envelopes retain argument counts, not argument
                    # values. These overloads can be read-only for one type
                    # and mutating for another, so a None placeholder cannot
                    # certify the owned claim as a read.
                    if ((command == "call" and method == "geom" and args_count == 1)
                            or (command == "progress_log" and method == "showProgress")):
                        return None
                    try:
                        return is_mutation_call(
                            method, args=(None,) * args_count, command=command, receiver=receiver,
                        )
                    except Exception:
                        return None

                def _method_may_mutate(method: Any) -> bool:
                    if not isinstance(method, str) or not method:
                        return False
                    try:
                        return is_mutation_call(method, args=(), command="call")
                    except Exception:
                        return True

                owned_mutation_proven = any(
                    row.get("is_mutation") is True and _method_may_mutate(row.get("method"))
                    for source in owned_candidates
                    for row in (source.get("dispatches") if isinstance(source.get("dispatches"), list) else [])
                    if isinstance(row, Mapping)
                )

                # Owned witness fields are callback claims too. Their structure
                # and dispatches must support a clean classification. Worker
                # uncertainty remains UNKNOWN even when the active scope has
                # independently recorded a mutation.
                for source in owned_candidates:
                    mutation_claim = source.get("mutation_issued")
                    if type(mutation_claim) is not bool:
                        owned_provenance_ambiguous = True
                    if mutation_claim is False:
                        source_methods = source.get("methods")
                        source_dispatches = source.get("dispatches")
                        source_calls = source.get("engine_calls")
                        if (not isinstance(source_methods, list)
                                or not isinstance(source_dispatches, list)
                                or type(source_calls) is not int or source_calls < 0):
                            owned_provenance_ambiguous = True
                        elif (any(not isinstance(method, str) or not method for method in source_methods)
                              or any(not isinstance(row, Mapping)
                                     or not isinstance(row.get("method"), str) or not row.get("method")
                                     for row in source_dispatches)
                              or set(source_methods) != {row["method"] for row in source_dispatches}):
                            owned_provenance_ambiguous = True
                    if "unknown_worker_replies" in source:
                        replies = source["unknown_worker_replies"]
                        if type(replies) is not int or replies < 0 or replies > 0:
                            ambiguous_witness = True
                    if "active_worker_requests" in source:
                        requests = source["active_worker_requests"]
                        if (not isinstance(requests, list)
                                or any(not isinstance(item, str) or not item for item in requests)
                                or bool(requests)):
                            ambiguous_witness = True

                    if "methods" in source:
                        source_methods = source["methods"]
                        if (not isinstance(source_methods, list)
                                or any(not isinstance(method, str) or not method
                                       for method in source_methods)):
                            owned_provenance_ambiguous = True
                        elif source.get("mutation_issued") is False:
                            source_dispatches = source.get("dispatches")
                            positive_methods = set()
                            if isinstance(source_dispatches, list):
                                positive_methods = {
                                    row.get("method") for row in source_dispatches
                                    if (isinstance(row, Mapping)
                                        and row.get("is_mutation") is True
                                        and _method_may_mutate(row.get("method")))
                                }
                            if any(_method_may_mutate(method) and method not in positive_methods
                                   for method in source_methods):
                                owned_provenance_ambiguous = True

                # The active scope records the original arguments and has
                # already classified its dispatches. Do not reconstruct those
                # calls with placeholders; only carry through its actual
                # unresolved Worker state.
                if "unknown_worker_replies" in active_witness:
                    replies = active_witness["unknown_worker_replies"]
                    if type(replies) is not int or replies < 0 or replies > 0:
                        ambiguous_witness = True
                if "active_worker_requests" in active_witness:
                    requests = active_witness["active_worker_requests"]
                    if (not isinstance(requests, list)
                            or any(not isinstance(item, str) or not item for item in requests)
                            or bool(requests)):
                        ambiguous_witness = True
                if (owned_provenance_ambiguous and not active_mutation_proven
                        and not owned_mutation_proven):
                    ambiguous_witness = True

                # Records from nested scopes may overlap. Keep their distinct
                # dispatch groups, but do not sum the reported call counts.
                calls = 0
                methods: list[Any] = []
                dispatches: list[Any] = []
                dispatch_groups: list[list[Any]] = []
                mutation_method = None
                for source, owned_source in (
                    *((item, True) for item in owned_candidates),
                    (active_witness, False),
                ):
                    if "engine_calls" in source:
                        value = source["engine_calls"]
                        if type(value) is int and value >= 0:
                            calls = max(calls, value)
                        else:
                            ambiguous_witness = True
                    value = source.get("mutation_method")
                    if value is not None:
                        if isinstance(value, str) and value:
                            mutation_method = mutation_method or value
                            merged_witness["mutation_issued"] = True
                        else:
                            ambiguous_witness = True
                    if "methods" in source:
                        value = source["methods"]
                        if isinstance(value, list):
                            methods.extend(method for method in value if method not in methods)
                        else:
                            ambiguous_witness = True
                    if "dispatches" in source:
                        value = source["dispatches"]
                        if not isinstance(value, list):
                            ambiguous_witness = True
                            continue
                        if value and value not in dispatch_groups:
                            dispatch_groups.append(value)
                            dispatches.extend(value)
                        for row in value:
                            if (isinstance(row, Mapping) and isinstance(row.get("method"), str)
                                    and row["method"] not in methods):
                                methods.append(row["method"])
                            if not isinstance(row, Mapping) or type(row.get("is_mutation")) is not bool:
                                if owned_source:
                                    owned_provenance_ambiguous = True
                                continue
                            method = row.get("method")
                            semantics = _row_mutation_semantics(row) if owned_source else row["is_mutation"]
                            positively_identified_mutation = (
                                row["is_mutation"] is True and _method_may_mutate(method)
                            )
                            if semantics is None and not positively_identified_mutation:
                                if owned_source:
                                    owned_provenance_ambiguous = True
                            elif semantics is not None and semantics is not row["is_mutation"]:
                                if owned_source:
                                    owned_provenance_ambiguous = True
                            if row["is_mutation"]:
                                merged_witness["mutation_issued"] = True
                                if mutation_method is None and isinstance(method, str):
                                    mutation_method = method
                merged_witness.update(engine_calls=calls, mutation_method=mutation_method,
                                      methods=methods, dispatches=dispatches)
                if calls != len(dispatches):
                    ambiguous_witness = True
                if (owned_provenance_ambiguous and not active_mutation_proven
                        and not owned_mutation_proven):
                    ambiguous_witness = True
                if ambiguous_witness or invalid_owned_data:
                    envelope["execution_state_unknown"] = True

                envelope["witness"] = merged_witness
                if _envelope_witness({}, detail) is not None:
                    envelope["data"] = {**detail, "witness": merged_witness}
                if envelope.get("domain_state") == "failed":
                    # A stale owned FAILED label cannot erase stronger evidence
                    # already present in the callback body or merged witness.
                    without_declared_state = dict(envelope)
                    without_declared_state.pop("domain_state", None)
                    prior_outcome = classify_envelope(without_declared_state)
                    if prior_outcome.state in {"partial", "unknown"}:
                        envelope["domain_state"] = prior_outcome.state
                outcome = classify_envelope(envelope)
                envelope.update(outcome.envelope_fields())
                if outcome.state == "unknown":
                    envelope["error"] = outcome.error_envelope()
                envelope.setdefault("data", {})
                envelope["operation"] = operation
                envelope["effect"] = effect
                envelope["domain_outcome"] = outcome.as_dict()
                return envelope
            envelope = domain_envelope(operation, data, witness=witness)
            envelope["effect"] = effect
            return envelope

        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "the dispatch witness scope did not close")

    @staticmethod
    def _resume_model_readback(model: Any) -> dict[str, Any]:
        """Read the stable, public model subset used to verify a saved restart.

        This is deliberately not described as a complete COMSOL model hash:
        it binds the structural tags and global parameter expressions which
        the offline API adapter can reliably enumerate, plus solution and
        file-resource inventories which gate the initial allowlist.
        """
        from ._model_ops import _model_tree_data, _parameter_rows

        try:
            tree = _model_tree_data(model)
            java = model.java
            file_tags = [str(tag) for tag in java.getFileResourceTags()]
            parameters = sorted(_parameter_rows(model), key=lambda row: row["name"])
        except Exception as exc:
            raise ExecutionContractError(
                "RESUME_READBACK_UNAVAILABLE",
                "COMSOL could not read the structural, parameter, solution and file-resource state needed for restart",
                safe_retry=True,
                details={"cause_type": type(exc).__name__},
            ) from exc

        component_details = []
        for component in tree.get("component_details", []):
            normalized = {"tag": str(component.get("tag", ""))}
            for field in ("geometries", "meshes", "physics", "materials"):
                normalized[field] = sorted(str(item) for item in component.get(field, []))
            component_details.append(normalized)
        component_details.sort(key=lambda row: row["tag"])
        stable = {
            "components": sorted(str(item) for item in tree.get("components", [])),
            "component_details": component_details,
            "parameters": parameters,
            "studies": sorted(str(item) for item in tree.get("studies", [])),
            "solutions": sorted(str(item) for item in tree.get("solutions", [])),
            "datasets": sorted(str(item) for item in tree.get("datasets", [])),
            "results": sorted(str(item) for item in tree.get("results", [])),
            "file_resource_tags": sorted(file_tags),
        }
        signature = hashlib.sha256(
            json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {"signature": signature, "scope": "structure+global_parameters+solutions+Model.FileResourceList",
                "state": stable}

    def _preflight_study_resume(self, ref, body, execution, operation_id):
        """Freeze a trustworthy source contract before the opted-in study runs."""
        if ref is None or body.get("recovery_policy") != {"mode": "restart_from_checkpoint"}:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "restart policy requires a bound study.run request")
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "a connected persistent Worker is required")
        if not {"compute", "project_write"}.issubset(self.service.ledger.permissions):
            raise ExecutionContractError("PERMISSION_DENIED", "restart snapshots require compute and project_write")
        supplied_revision = execution.get("expected_revision")
        state = self.service.ledger._state_for(ref)
        if isinstance(supplied_revision, bool) or supplied_revision != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "study.run recovery policy requires the current managed revision")

        # Observe through the existing fingerprint/event adapter before taking
        # the save.  A dirty or externally changed source has no unambiguous
        # pre-run boundary for this first allowlist entry.
        self.service.inspect(ref)
        state = self.service.ledger._state_for(ref)
        if state.dirty or state.external_event_counter != state.observed_external_event_counter:
            raise ExecutionContractError("REVISION_CONFLICT", "study.run restart snapshot requires a clean, reconciled source model")
        source_readback = self._resume_model_readback(self.worker.client().model(ref.model_tag))
        model_state = source_readback["state"]
        if model_state["solutions"]:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "restart allowlist excludes models with pre-existing solution tags")
        if model_state["file_resource_tags"]:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "restart allowlist excludes Model.FileResourceList dependencies")

        operation = self.store.get_operation(operation_id)
        job = self.store.operation_job(operation_id)
        if not operation or not job:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "study.run durable operation/job binding is unavailable")
        outer_arguments = operation.get("metadata", {}).get("arguments")
        if operation.get("operation") in {"registry_call", "operation_call"}:
            if (not isinstance(outer_arguments, dict) or outer_arguments.get("operation_id") != "study.run"
                    or not isinstance(outer_arguments.get("arguments"), dict)):
                raise ExecutionContractError("RESUME_NOT_SUPPORTED", "only canonical study.run fallback requests can be restarted")
            original_arguments = dict(outer_arguments["arguments"])
        elif operation.get("operation") == "study.run" and isinstance(outer_arguments, dict):
            original_arguments = dict(outer_arguments)
        else:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "only direct or canonical registry study.run requests can be restarted")
        if original_arguments != body:
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "durable study.run arguments differ from dispatched arguments")

        return {
            "schema_version": 1,
            "source_job_id": job["job_id"],
            "source_operation_id": operation_id,
            "source_outer_operation": operation["operation"],
            "source_outer_request_hash": operation["request_hash"],
            "source_model_ref": ref.as_dict(),
            "source_revision": state.revision,
            "source_fingerprint": state.fingerprint,
            "source_external_event_counter": state.external_event_counter,
            "source_model_readback": source_readback,
            "source_solution_tags": [],
            "file_resource_tags": [],
            "original_arguments": original_arguments,
            "run_arguments": {name: value for name, value in original_arguments.items() if name != "recovery_policy"},
        }

    def _commit_study_resume_snapshot(self, ref, body, operation_id, preflight):
        """Save and durably bind the opt-in pre-run checkpoint before Compute."""
        from ._g2_engine import create_checkpoint

        source_job_id = preflight["source_job_id"]
        root = self.project_root / "g2_artifacts" / "checkpoints"
        destination = root / f"resume-before-study-{source_job_id}.mph"
        checkpoint = create_checkpoint(
            self.worker, ref.model_tag, destination,
            f"resume-before-study-{source_job_id}", include_solution=False,
        )
        # The save must not have changed the state subset that will later be
        # read back from a separately loaded native model.
        saved_readback = self._resume_model_readback(self.worker.client().model(ref.model_tag))
        if saved_readback["signature"] != preflight["source_model_readback"]["signature"]:
            raise ExecutionContractError("RESUME_SNAPSHOT_CHANGED_SOURCE", "pre-run checkpoint save changed the allowlisted model readback")

        state = self.service.ledger._state_for(ref)
        checkpoint = self._bind_checkpoint_metadata(ref, checkpoint, state=state)
        checkpoint.update({
            "resume_source_job_id": source_job_id,
            "resume_source_operation_id": operation_id,
            "resume_source_readback_signature": preflight["source_model_readback"]["signature"],
            "resume_source_readback_scope": preflight["source_model_readback"]["scope"],
            "resume_restart_mode": "restart_from_checkpoint",
        })
        self.store.persist_checkpoint(checkpoint["checkpoint_id"], checkpoint)
        contract = {
            **preflight,
            "checkpoint_id": checkpoint["checkpoint_id"],
            "checkpoint_sha256": checkpoint["sha256"],
            "checkpoint_path": checkpoint["path"],
            "checkpoint_restore_scope": checkpoint["restore_scope"],
        }
        self.store.update_job(source_job_id, "RUNNING", {"resume_contract": contract})
        self.store.add_event(source_job_id, "ResumeCheckpointCreated", {
            "checkpoint_id": checkpoint["checkpoint_id"],
            "sha256": checkpoint["sha256"],
            "path": checkpoint["path"],
            "source_readback_signature": preflight["source_model_readback"]["signature"],
            "source_readback_scope": preflight["source_model_readback"]["scope"],
            "restart_mode": "restart_from_checkpoint",
        })
        return checkpoint

    def resume_study_run(self, context, arguments, execution, operation_id, event_callback):
        """Load a bound pre-run snapshot into a fresh tag, then rerun study.run.

        The original ModelRef, current model pointer and source failure record
        stay intact.  This path restarts the full study operation from the
        snapshot; COMSOL solver-internal iteration continuation is unsupported.
        """
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "connect to the existing Worker before resume")
        contract = context.get("resume_contract") if isinstance(context, Mapping) else None
        if not isinstance(contract, Mapping):
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "durable resume contract is unavailable")
        source_ref = model_ref_from_mapping(dict(contract["source_model_ref"]))
        if execution.get("model_ref") != source_ref.as_dict():
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "resume source ModelRef changed after admission")
        if execution.get("session_id") != source_ref.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "resume session changed after admission")
        with self.context(operation_id, event_callback):
            self.service.inspect(source_ref)
        source_state = self.service.ledger._state_for(source_ref)
        requested_revision = execution.get("expected_revision")
        if isinstance(requested_revision, bool) or requested_revision != source_state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "source model revision changed while resume was queued")
        if (source_state.dirty or source_state.external_event_counter != source_state.observed_external_event_counter) and not context.get("authorization_ref_present"):
            raise ExecutionContractError("REVISION_CONFLICT", "dirty source state requires the admitted explicit authorization_ref")

        checkpoint_id = contract.get("checkpoint_id")
        expected_readback = contract.get("source_model_readback")
        if (not isinstance(expected_readback, Mapping) or not isinstance(expected_readback.get("signature"), str)
                or len(expected_readback["signature"]) != 64):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "source snapshot readback signature is malformed")
        checkpoint = next((row for row in self.store.list_metadata("checkpoints")
                           if row.get("checkpoint_id") == checkpoint_id), None)
        binding = checkpoint.get("source_binding") if isinstance(checkpoint, Mapping) else None
        if (not isinstance(checkpoint, Mapping) or not isinstance(binding, Mapping)
                or checkpoint.get("sha256") != contract.get("checkpoint_sha256")
                or checkpoint.get("path") != contract.get("checkpoint_path")
                or checkpoint.get("resume_source_job_id") != context.get("source_job_id")
                or checkpoint.get("resume_source_operation_id") != contract.get("source_operation_id")
                or checkpoint.get("resume_source_readback_signature") != expected_readback.get("signature")
                or binding.get("model_ref") != source_ref.as_dict()
                or binding.get("revision") != contract.get("source_revision")
                or binding.get("fingerprint") != contract.get("source_fingerprint")
                or binding.get("external_event_counter") != contract.get("source_external_event_counter")
                or checkpoint.get("restore_scope") != contract.get("checkpoint_restore_scope")):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "durable restart checkpoint changed after admission")
        path = canonical_project_path(self.project_root, checkpoint.get("path", ""))
        if not path.is_file():
            raise ExecutionContractError("ARTIFACT_MISSING", "restart checkpoint file is unavailable")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != contract.get("checkpoint_sha256"):
            raise ExecutionContractError("ARTIFACT_MISSING", "restart checkpoint SHA-256 changed before load")

        isolation = self._require_g2_isolation()
        client = self.worker.client()
        new_tag = "mcp_resume_" + uuid4().hex[:20]
        try:
            existing_tags = {str(tag) for tag in client.tags()}
        except Exception as exc:
            raise ExecutionContractError("RESUME_READBACK_UNAVAILABLE", "COMSOL could not verify a fresh target model tag",
                                         safe_retry=True, details={"cause_type": type(exc).__name__}) from exc
        if new_tag in existing_tags:
            raise ExecutionContractError("ENGINE_BUSY", "fresh resume model tag collided; no model was loaded")
        try:
            self.store.add_event(context.get("source_job_id", ""), "ResumeSnapshotLoadStarted", {
                "continuation_operation_id": operation_id, "checkpoint_id": checkpoint_id,
                "target_tag": new_tag,
            })
            with self.context(operation_id, event_callback):
                loaded = client.load(path, tag=new_tag)
                readback = self._resume_model_readback(loaded)
            if (not isinstance(expected_readback, Mapping)
                    or readback.get("signature") != expected_readback.get("signature")
                    or readback.get("state", {}).get("solutions") != []
                    or readback.get("state", {}).get("file_resource_tags") != []):
                raise ExecutionContractError("RESUME_SNAPSHOT_READBACK_MISMATCH", "loaded checkpoint did not reproduce the pre-run allowlisted model state")
            with self.context(operation_id, event_callback):
                binding = self.service.bind_model(new_tag, ownership="mcp_owned")
            new_ref = model_ref_from_mapping(binding["execution"]["model_ref"])
        except Exception as exc:
            cleanup_error = None
            try:
                with self.context(operation_id, event_callback):
                    if new_tag in {str(tag) for tag in client.tags()}:
                        client.remove(new_tag)
            except Exception as cleanup_exc:  # preserve the original failure and flag uncertain cleanup
                cleanup_error = cleanup_exc
            if cleanup_error is not None:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "restart snapshot load failed and the owned fresh model could not be removed",
                    details={"load_cause_type": type(exc).__name__, "cleanup_cause_type": type(cleanup_error).__name__,
                             "target_tag": new_tag},
                ) from exc
            if isinstance(exc, ExecutionContractError):
                raise
            raise ExecutionContractError("RESUME_SNAPSHOT_LOAD_FAILED", "COMSOL could not load and verify the restart snapshot",
                                        safe_retry=True, details={"cause_type": type(exc).__name__}) from exc

        new_execution = dict(execution)
        new_execution.update({"model_ref": new_ref.as_dict(), "expected_revision": 0,
                              "session_id": new_ref.session_id})
        child_job = self.store.operation_job(operation_id)
        if child_job:
            self.store.update_job(child_job["job_id"], child_job["status"], {
                "source_model_ref": source_ref.as_dict(),
                "resume_target_model_ref": new_ref.as_dict(),
                "resume_snapshot_readback_signature": readback["signature"],
                "resume_snapshot_readback_scope": readback["scope"],
            })
        self.store.add_event(context.get("source_job_id", ""), "ResumeSnapshotLoaded", {
            "continuation_operation_id": operation_id,
            "checkpoint_id": checkpoint_id,
            "target_model_ref": new_ref.as_dict(),
            "readback_signature": readback["signature"],
            "readback_scope": readback["scope"],
            "solution_continuation": False,
        })
        # Keep the resumed Study operation's Worker requests on the durable
        # continuation job.  The snapshot load/readback above use the same
        # context; omitting it here loses run() submit/observe events and makes
        # a later UNKNOWN continuation impossible to reconcile safely.
        with self.context(operation_id, event_callback):
            result = self._invoke_g3_model("study.run", new_ref, dict(arguments), new_execution,
                                           operation_id, new_ref.session_id)
        result.setdefault("data", {}).update({
            "resume": {
                "source_job_id": context.get("source_job_id"),
                "checkpoint_id": checkpoint_id,
                "old_model_ref": source_ref.as_dict(),
                "new_model_ref": new_ref.as_dict(),
                "new_model_selected": False,
                "restart_mode": "restart_from_checkpoint",
                "solution_continuation": False,
                "snapshot_readback": {"status": "VERIFIED", "signature": readback["signature"],
                                      "scope": readback["scope"]},
            },
            "isolation_proof": isolation,
        })
        return result

    def _invoke_g3_model(self, operation, ref, body, execution, operation_id, session):
        """Dispatch a G3 (W13-W16) domain operation through the shared write-ticket service.

        The catalogue effect recorded in ``_g3_ops`` — never the request body —
        decides the permission and whether the isolated (owned-server) path is
        required, mirroring the G2 mutation gate.  A G3 operation raises
        ``ExecutionContractError`` only *before* its first engine mutation;
        post-dispatch outcomes are reported as data (``status``/
        ``partial_change``/``execution_state_unknown``).  A raise is therefore
        mapped back to its own error code here instead of being flattened into
        ``EXECUTION_STATE_UNKNOWN`` by the conservative legacy-callback path.
        """
        from ._g3_ops import DISPATCH, EFFECTS, REQUIRES_ISOLATION, execution_effect
        from ._java_worker import PersistentJavaWorker, handle_lease
        if self.service is None or self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "a connected persistent Worker is required")
        function = DISPATCH.get(operation)
        if function is None:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"G3 operation is not executable: {operation}")
        delivery_action = operation in {"model.dependencies", "model.package", "model.rebuild_target"}
        runtime_identity = None
        if delivery_action:
            # These production routes are always bound to the actual outer
            # project/session/ModelRef and an explicit observed model revision.
            missing = [name for name in ("project_id", "session_id", "model_ref", "request_id", "expected_revision")
                       if execution.get(name) is None]
            if missing:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH",
                                             "model delivery requires outer managed identity: " + ", ".join(missing),
                                             stage="validation")
            if ref is None or not isinstance(execution.get("project_id"), str) or not execution["project_id"]:
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "model delivery requires a bound project ModelRef",
                                             stage="validation")
            revision = execution.get("expected_revision")
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                raise ExecutionContractError("REVISION_CONFLICT", "model delivery requires a non-negative expected_revision",
                                             stage="validation")
            if operation in {"model.package", "model.rebuild_target"} and not (
                    isinstance(execution.get("idempotency_key"), str) and execution.get("idempotency_key")):
                raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires outer idempotency_key",
                                             stage="validation")
            if operation == "model.rebuild_target":
                target_runtime_id = body.get("target_runtime_id")
                if not isinstance(target_runtime_id, str) or not target_runtime_id:
                    raise ExecutionContractError("INVALID_REQUEST", "target_runtime_id must be a nonempty exact runtime id",
                                                 stage="validation")
                from ._runtime_control import _validate_bound_runtime
                runtime_identity = _validate_bound_runtime(self.worker, self, target_runtime_id)
        native_ticket_context = self._stage_native_context.get(None)
        catalog_effect = str(EFFECTS.get(operation, "")).upper()
        resolved_catalog_effect = execution_effect(operation, body) or catalog_effect
        private_xmesh_ticket = False
        if (isinstance(native_ticket_context, Mapping)
                and native_ticket_context.get("variables_xmesh_ticket") is True):
            exact_path = native_ticket_context.get("variables_feature_path")
            if (operation != "solver.inspect"
                    or native_ticket_context.get("purpose") != "initial_stage_output"
                    or native_ticket_context.get("readphase") != "initial-stage-active-variables-xmesh"
                    or not isinstance(exact_path, Mapping)
                    or body.get("path") != exact_path
                    or execution.get("expected_revision") != native_ticket_context.get("expected_revision")
                    or execution.get("expected_revision") != native_ticket_context.get("solve_revision")):
                raise ExecutionContractError(
                    "PERMISSION_DENIED",
                    "private Variables.xmeshInfo ticket requires its exact path and current solve revision",
                    stage="pre_dispatch",
                )
            # This is the server-owned initial-stage ephemeral xmesh lifecycle.
            # It reuses the registered solver.inspect implementation while
            # requiring project_write authority and a real EVALUATE ticket.
            resolved_catalog_effect = "EVALUATE"
            private_xmesh_ticket = True
        effect = _G3_EFFECT_MAP.get(resolved_catalog_effect)
        if effect is None:
            raise ExecutionContractError("PERMISSION_DENIED", f"unclassified G3 effect for operation {operation}")
        leased_result_operation = operation in {
            "result.evaluate", "result.at_points", "result.numerical_manage",
        }
        if leased_result_operation and type(self.worker) is PersistentJavaWorker:
            with handle_lease(self.worker):
                self._require_external_execution_authority(
                    operation, body, model_tag=ref.model_tag if ref is not None else None,
                    project_id=execution.get("project_id"),
                )
        else:
            self._require_external_execution_authority(
                operation, body, model_tag=ref.model_tag if ref is not None else None,
                project_id=execution.get("project_id"),
            )
        isolation = (
            self._require_g2_isolation()
            if ((operation in REQUIRES_ISOLATION
                 and effect in {"evaluate", "project_write", "compute", "state_write", "trusted_code", "file_write"})
                # include_solution=false temporarily changes the bound Model's
                # documented excludeComputedDataInMph option and verifies its
                # restoration around saveCopy. Keep every package call inside
                # the owned-server isolation gate because the precheck cannot
                # prove whether the getter already matches before dispatch.
                or operation == "model.package")
            else None
        )
        alias = ("w21_initial_variables_xmesh" if private_xmesh_ticket
                 else self._g2_alias(operation))

        registered_import = None
        import_body = body
        if operation == "geometry.import":
            from ._artifact_store import (
                local_artifact_host_identity,
                local_engine_host_identity,
                resolve_registered_artifact,
            )

            host_identity = local_artifact_host_identity()
            engine_host_identity = local_engine_host_identity(self.endpoint_key)
            registered_import = resolve_registered_artifact(
                self.project_root,
                self.store,
                body.get("artifact_id"),
                project_id=execution.get("project_id"),
                current_host_identity=host_identity,
                current_engine_host_identity=engine_host_identity,
                current_server_instance_id=ref.server_instance_id if ref is not None else "",
            )
            if registered_import.get("role") not in {"geometry_source", "cad_geometry"}:
                raise ExecutionContractError(
                    "ARTIFACT_ROLE_MISMATCH",
                    "geometry.import requires a registered geometry_source or cad_geometry artifact",
                )
            import_body = dict(body)
            options = import_body.get("options") or {}
            if not isinstance(options, Mapping):
                raise ExecutionContractError("INVALID_REQUEST", "geometry.import options must be an object")
            import_options = dict(options)
            # A caller-supplied local_path must never turn this adapter into an
            # arbitrary path probe.  The only engine filename and local probe
            # are the digest-verified project-managed copy.
            import_options["path_check"] = "local"
            import_options["local_path"] = str(registered_import["path"])
            import_body["artifact_id"] = str(registered_import["path"])
            import_body["options"] = import_options

        resume_preflight = None
        if operation == "study.run" and "recovery_policy" in body:
            resume_preflight = self._preflight_study_resume(ref, body, execution, operation_id)

        model_tag = ref.model_tag if ref is not None else ""

        def close_bound_model(*, worker, model_tag, model_ref, expected_revision, discard_changes):
            """Remove exactly one model and prove terminal tag readback in this Worker lane."""
            state = self.service.ledger._state_for(ref)
            ticket_id = state.active_operation_id
            if (ref is None or model_tag != ref.model_tag or model_ref != ref.as_dict()
                    or state.revision != expected_revision or not isinstance(ticket_id, str) or not ticket_id):
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "close finalizer does not match the active model ticket",
                                             stage="validation")
            active_elsewhere = [item.ref.model_tag for item in self.service.ledger._models.values()
                                if not item.retired and item.active_operation_id is not None
                                and item.ref.model_tag != model_tag]
            if active_elsewhere:
                raise ExecutionContractError("ENGINE_BUSY", "another managed model has an active operation",
                                             stage="validation", details={"active_model_tags": sorted(active_elsewhere)})
            client = worker.client()
            before = {str(tag) for tag in client.tags()}
            if model_tag not in before:
                raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "exact model tag is absent before close dispatch",
                                             stage="validation")
            other_before = before - {model_tag}
            shared_probe = getattr(client, "modelsUsedByOtherClients", None)
            if not callable(shared_probe):
                raise ExecutionContractError("MODEL_SHARED_STATE_UNKNOWN",
                                             "Worker cannot verify whether another COMSOL client uses this model",
                                             stage="validation")
            try:
                shared_tags = shared_probe()
            except Exception as exc:
                if getattr(exc, "execution_state_unknown", False) is True:
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        "cross-client model-use Worker read is UNKNOWN; close was not dispatched",
                        stage="validation",
                        details={"cause_type": type(exc).__name__, "safe_retry": False},
                    ) from exc
                raise ExecutionContractError("MODEL_SHARED_STATE_UNKNOWN",
                                             "cross-client model-use readback failed before close dispatch",
                                             stage="validation", details={"cause_type": type(exc).__name__}) from exc
            if (not isinstance(shared_tags, (list, tuple, set, frozenset))
                    or any(not isinstance(tag, str) or not tag for tag in shared_tags)):
                raise ExecutionContractError("MODEL_SHARED_STATE_UNKNOWN",
                                             "cross-client model-use readback had an invalid shape",
                                             stage="validation")
            if model_tag in shared_tags:
                raise ExecutionContractError("MODEL_SHARED_WITH_OTHER_CLIENT",
                                             "another COMSOL client is using the exact model tag",
                                             stage="validation", details={"model_tag": model_tag})
            try:
                client.remove(model_tag)
            except Exception as exc:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "ModelUtil.remove was dispatched; close state is unknown",
                                             stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                              "safe_retry": False}) from exc
            try:
                after = {str(tag) for tag in client.tags()}
            except Exception as exc:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model was removed but terminal tag readback failed",
                                             stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                              "safe_retry": False}) from exc
            absent = model_tag not in after
            others_preserved = after == other_before
            if not absent or not others_preserved:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "ModelUtil.remove did not prove exact single-tag removal",
                                             stage="post_dispatch", details={"model_tag_absent": absent,
                                                                              "other_tags_preserved": others_preserved,
                                                                              "safe_retry": False})
            return {"status": "CLOSED", "model_ref": ref.as_dict(), "model_tag": model_tag,
                    "discard_changes": discard_changes, "model_tag_absent": True,
                    "other_model_tags_preserved": True, "terminal_close_verified": True}

        def callback(_args: dict[str, Any]) -> dict[str, Any]:
            from ._observation_store import observation_context, register_observation
            def invoke_domain():
                domain_body = dict(body)
                checkpoint_info = None
                # ``function.data_import`` publishes a required ``artifact_id`` in its
                # catalog schema, so the engine-visible data file must be the
                # digest-verified, project-scoped registered copy — never a caller-named
                # layout path.  This mirrors the geometry.import admission:
                # resolve_registered_artifact binds the project identity, artifact host,
                # loopback engine host, and current Worker epoch, and re-hashes the
                # managed bytes.  No role vocabulary is established for interpolation
                # data (registration roles are free-form), so the authorization is the
                # registration itself; inventing a role gate here would fabricate a
                # contract instead of reusing one.  The caller's file keys are removed
                # and the single trusted path is injected, so a self-declared
                # layout.file_path/resolved_path/local_path can never override the
                # verified source.  The admission raises inside the dispatch witness
                # scope: the refusal envelope then carries both the explicit validation
                # stage and the witness proof that no mutation-class engine call was
                # issued, and every non-provable raise keeps the fail-closed
                # EXECUTION_STATE_UNKNOWN classification.
                function_import_resolution = None
                if operation == "function.data_import":
                    from ._artifact_store import (
                        local_artifact_host_identity,
                        local_engine_host_identity,
                        resolve_registered_artifact,
                    )
                    from ._g3_w13 import _LAYOUT_FILE_KEYS

                    project_id = execution.get("project_id")
                    if not isinstance(project_id, str) or not project_id:
                        raise ExecutionContractError(
                            "PROJECT_IDENTITY_MISMATCH",
                            "function.data_import requires an outer managed project identity",
                            stage="validation",
                        )
                    resolved_data = resolve_registered_artifact(
                        self.project_root,
                        self.store,
                        body.get("artifact_id"),
                        project_id=project_id,
                        current_host_identity=local_artifact_host_identity(),
                        current_engine_host_identity=local_engine_host_identity(self.endpoint_key),
                        current_server_instance_id=ref.server_instance_id if ref is not None else "",
                    )
                    if resolved_data.get("record_schema_version") != 2:
                        raise ExecutionContractError(
                            "ARTIFACT_ROLE_MISMATCH",
                            "function.data_import requires a schema-v2 project-registered data artifact",
                            stage="validation",
                        )
                    layout = body.get("layout")
                    if not isinstance(layout, Mapping):
                        raise ExecutionContractError("INVALID_REQUEST", "function.data_import layout must be an object",
                                                     stage="validation")
                    function_import_resolution = resolved_data
                    trusted_layout = {key: value for key, value in layout.items() if key not in _LAYOUT_FILE_KEYS}
                    trusted_layout["file_path"] = str(resolved_data["path"])
                    domain_body["layout"] = trusted_layout

                # ``filename`` is the engine-visible data-file property of Interpolation
                # functions.  The recipe route already refuses it as a file-backed vector
                # ("file-backed feature requires registered artifact resolution"); the
                # direct domain routes must not be weaker: setting it through a plain
                # definition would let function.data_reload/refresh read whatever path
                # the caller chose.  The only public domain writer of this property is
                # function.data_import through the registered-artifact binding above.
                if operation in {"function.create", "function.update"}:
                    definition = body.get("definition")
                    if isinstance(definition, Mapping):
                        blocked = {"filename"} & set(definition)
                        nested_properties = definition.get("properties")
                        if isinstance(nested_properties, Mapping):
                            blocked |= {"filename"} & set(nested_properties)
                        if blocked:
                            raise ExecutionContractError(
                                "PERMISSION_DENIED",
                                "function definitions cannot set the engine-visible data-file property "
                                "'filename' directly; bind interpolation data through function.data_import "
                                "with a registered artifact_id",
                                stage="validation",
                            )
                # ``function.data_reload`` consumes model state: the control process
                # must never open or hash the model's filename unadjudicated (the old
                # adapter hashed whatever the model said, relative to the daemon CWD
                # for relative names).  Inject a request-private digest capability
                # that only reads paths proven inside the approved project record's
                # workspace; a caller-supplied value for this key is always stripped.
                # Both public routes (registry_call and direct canonical action)
                # share this single dispatch point.
                if operation == "function.data_reload":
                    from ._g3_w13 import _RELOAD_DIGEST_PROVIDER_KEY
                    domain_body.pop(_RELOAD_DIGEST_PROVIDER_KEY, None)
                    domain_body[_RELOAD_DIGEST_PROVIDER_KEY] = self._project_model_file_digest_provider(
                        execution.get("project_id"))
                managed_context_action = delivery_action or operation in {
                    "model.tree", "model.save", "model.clone", "model.close",
                    "code.recipe_register", "code.recipe_run",
                    "export.report", "export.evidence_bundle",
                    "geometry.export", "geometry.repair", "material.import",
                    "physics.pde_manage", "mesh.import", "mesh.export",
                    "mesh.convergence_study",
                }
                if managed_context_action:
                    from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
                    project_id = execution.get("project_id")
                    selected_context = active_session_context()
                    if (selected_context is not None
                            and (selected_context.project_id != project_id
                                 or selected_context.session_id != session
                                 or selected_context.backend is not self
                                 or selected_context.worker is not self.worker
                                 or selected_context.service is not self.service)):
                        raise ExecutionContractError("WORKER_BINDING_MISMATCH", "active SessionRuntimeContext does not match this exact model operation")
                    managed_context = {
                        "project_root": str(self.project_root),
                        "project_root_binding": self.project_root_binding,
                        "project_id": project_id,
                        "operation_id": str(operation_id),
                        "request_id": str(execution.get("request_id") or operation_id),
                        "idempotency_key": execution.get("idempotency_key"),
                        "model_ref": ref.as_dict(),
                        "source_revision": expected_rev,
                        "host_identity": local_artifact_host_identity(),
                        "engine_host_identity": local_engine_host_identity(self.endpoint_key),
                        "operation_store": self.store,
                        "_model_ref_object": ref,
                        "execution_service": self.service,
                        "_execution_service": self.service,
                        "backend": self,
                        "project_authorizer": self.project_authorizer,
                        "session_context": selected_context,
                    }
                    if operation == "model.close":
                        active_state = self.service.ledger._state_for(ref)
                        managed_context["close_lifecycle_ticket"] = active_state.active_operation_id
                        managed_context["close_bound_model"] = close_bound_model
                        provider = self.scoped_host_provider
                        managed_context["authorization_scope_verifier"] = (
                            self._verify_model_close_scope
                            if callable(getattr(provider, "verify_scope", None)) else None
                        )
                    if runtime_identity is not None:
                        managed_context["runtime_identity"] = runtime_identity
                        managed_context["target_runtime_id"] = body.get("target_runtime_id")
                    if operation == "mesh.convergence_study":
                        # These request-private capabilities are installed only
                        # after the outer project/model COMPUTE ticket is
                        # admitted. They reuse this Worker and serial lane; the
                        # domain adapter cannot accept a caller-supplied runner.
                        from ._g3_mesh_convergence_executor import build_mesh_convergence_callbacks
                        convergence = build_mesh_convergence_callbacks(
                            self, self.worker, ref, expected_rev, execution, str(operation_id))
                        managed_context["_mesh_convergence_preflight"] = convergence.preflight
                        managed_context["_mesh_convergence_case_executor"] = convergence.execute_case
                        managed_context["_mesh_convergence_budget_status"] = convergence.status
                    # Always replace a private field; callers never supply or
                    # inherit capabilities from an earlier request.
                    domain_body["_managed_context"] = managed_context
                if operation in {"parameter.import", "parameter.export"}:
                    from ._artifact_store import (
                        local_artifact_host_identity,
                        local_engine_host_identity,
                        resolve_registered_artifact,
                    )
                    project_id = execution.get("project_id")
                    parameter_session = active_session_context()
                    if (parameter_session is not None
                            and (parameter_session.backend is not self
                                 or parameter_session.worker is not self.worker
                                 or parameter_session.service is not self.service)):
                        raise ExecutionContractError("WORKER_BINDING_MISMATCH", "parameter I/O session receiver changed",
                                                     stage="pre_dispatch")
                    if not isinstance(project_id, str) or not project_id:
                        raise ExecutionContractError(
                            "PROJECT_IDENTITY_MISMATCH",
                            "parameter I/O requires an outer managed project identity",
                            stage="pre_dispatch",
                        )
                    try:
                        parameter_context = {
                            "project_root": str(self.project_root),
                            "project_root_binding": self.project_root_binding,
                            "project_id": project_id,
                            "operation_id": str(operation_id),
                            "request_id": str(execution.get("request_id") or operation_id),
                            "model_ref": ref.as_dict(),
                            "source_revision": expected_rev,
                            "host_identity": local_artifact_host_identity(),
                            "engine_host_identity": local_engine_host_identity(self.endpoint_key),
                            "operation_store": self.store,
                            "job_id": str(operation_id),
                            "_model_ref_object": ref,
                            "_execution_service": self.service,
                            "_source_worker": self.worker,
                            "_source_worker_epoch": (
                                parameter_session.worker_epoch if parameter_session is not None else
                                self._runtime_observation_binding.connection_epoch
                                if self._runtime_observation_binding is not None else
                                (self.worker_identity or {}).get("connection_epoch")
                            ),
                        }
                    except ExecutionContractError as exc:
                        raise ExecutionContractError(
                            exc.code, str(exc), stage="validation", details=exc.details,
                        ) from exc
                    domain_body["_managed_context"] = parameter_context
                    if operation == "parameter.import":
                        source_record = self.store.get_metadata("artifacts", body.get("artifact_id"))
                        if (isinstance(source_record, Mapping)
                                and (source_record.get("schema_version") != 2
                                     or source_record.get("role") not in {"parameter_source", "parameter_table"})):
                            raise ExecutionContractError(
                                "ARTIFACT_ROLE_MISMATCH",
                                "parameter.import requires a schema-v2 parameter_source or parameter_table registration",
                                stage="validation",
                            )
                        try:
                            resolved_source = resolve_registered_artifact(
                                self.project_root,
                                self.store,
                                body.get("artifact_id"),
                                project_id=project_id,
                                current_host_identity=parameter_context["host_identity"],
                                current_engine_host_identity=parameter_context["engine_host_identity"],
                                current_server_instance_id=ref.server_instance_id,
                                max_size_bytes=8 * 1024 * 1024,
                            )
                        except ExecutionContractError as exc:
                            raise ExecutionContractError(
                                exc.code, str(exc), stage="validation", details=exc.details,
                            ) from exc
                        domain_body["_registered_artifact"] = resolved_source
                if resume_preflight is not None:
                    checkpoint_info = self._commit_study_resume_snapshot(
                        ref, domain_body, operation_id, resume_preflight,
                    )
                    domain_body.pop("recovery_policy", None)
                if registered_import is not None:
                    domain_body = dict(import_body)
                output_mode = self._stage_output_mode_context.get(None)
                native_context = self._stage_native_context.get(None)
                mesh_snapshot_mode = self._stage_mesh_snapshot_context.get(None)
                def dispatch_domain():
                    if operation == "validate.report":
                        from ._g3_report_publish import publish_project_report
                        selected = active_session_context()
                        project_id = execution.get("project_id")
                        if (selected is not None and
                                (selected.project_id != project_id or selected.session_id != session
                                 or selected.backend is not self or selected.worker is not self.worker
                                 or selected.service is not self.service)):
                            raise ExecutionContractError("WORKER_BINDING_MISMATCH", "active session does not match report publication")

                        def publish(destination, overwrite, report_json, report_md):
                            return publish_project_report(
                                self.project_root_binding, self.project_authorizer, project_id,
                                destination, overwrite, report_json, report_md,
                            )

                        return function(self.worker, model_tag, domain_body, _report_publisher=publish)
                    if operation == "result.evaluate" and output_mode == "strict_field_readback":
                        if (isinstance(native_context, Mapping)
                                and native_context.get("purpose") == "initial_stage_output"):
                            return function(
                                self.worker, model_tag, domain_body,
                                strict_field_readback=True,
                                _w21_initial_output_context=dict(native_context),
                            )
                        return function(self.worker, model_tag, domain_body, strict_field_readback=True)
                    if operation == "result.evaluate" and output_mode == "strict_metric_evidence":
                        return function(self.worker, model_tag, domain_body, strict_metric_evidence=True)
                    if (operation in {"study.inspect", "solver.inspect"}
                            and isinstance(native_context, Mapping)
                            and native_context.get("purpose") in {
                                "initial_stage_admission", "initial_stage_output"}):
                        return function(
                            self.worker, model_tag, domain_body,
                            _w21_initial_stage_context=dict(native_context),
                        )
                    if (operation == "dataset.solution_indices"
                            and isinstance(native_context, Mapping)
                            and native_context.get("purpose") == "initial_stage_output"):
                        return function(
                            self.worker, model_tag, domain_body,
                            _w21_initial_stage_context=dict(native_context),
                        )
                    if operation == "mesh.inspect" and isinstance(mesh_snapshot_mode, dict):
                        return function(self.worker, model_tag, domain_body,
                                        _strict_snapshot_mode=mesh_snapshot_mode)
                    if operation in {
                        "geometry.feature_create", "geometry.feature_update",
                        "geometry.workplane_edit", "geometry.import",
                    }:
                        # The W14 wrappers have a direct property adapter in
                        # addition to the G2 setter routes. Install the same
                        # managed project-root screen here; the request body
                        # cannot supply or replace this capability.
                        return function(
                            self.worker, model_tag, domain_body,
                            path_guard=self._g2_property_path_screen(execution.get("project_id")),
                        )
                    return function(self.worker, model_tag, domain_body)

                if operation in {"study.run", "mesh.convergence_study"}:
                    # This capture is request-private and stays inside the
                    # already admitted serialized callback.  The job binding
                    # comes only from durable host metadata; the caller cannot
                    # supply a job id or log path.
                    from ._comsol_progress_capture import ComsolProgressCapture
                    progress_capture = ComsolProgressCapture(
                        self.worker, self.store, self.project_root,
                        operation_id=str(operation_id), operation=operation,
                        execution=execution, model_ref=ref.as_dict(),
                        model_revision=expected_rev,
                    )
                    with progress_capture:
                        data = dispatch_domain()
                else:
                    data = dispatch_domain()
                if registered_import is not None and isinstance(data, dict):
                    # The public identity remains the registered digest.  Do
                    # not return the absolute Worker-visible filename from the
                    # legacy geometry callback.
                    data["artifact_id"] = registered_import["artifact_id"]
                    data["artifact_path_verbatim"] = False
                    data["artifact_registration"] = {
                        "sha256": registered_import["sha256"],
                        "path": registered_import["relative_path"],
                        "size": registered_import["size"],
                        "role": registered_import["role"],
                        "classification": registered_import["classification"],
                        "record_schema_version": registered_import["record_schema_version"],
                        "engine_host_scope": "verified_local_loopback",
                    }
                    if isinstance(data.get("local_probe"), Mapping):
                        data["local_probe"] = {"is_file": bool(data["local_probe"].get("is_file")),
                                                "registered_artifact": True}
                if function_import_resolution is not None and isinstance(data, dict):
                    # The published identity stays the registered project artifact; the
                    # absolute managed path chosen by the server must not appear in the
                    # ActionResult even though the adapter echoes its engine filename and
                    # a local digest into its own readback.
                    data["artifact"] = {
                        "artifact_id": function_import_resolution["artifact_id"],
                        "sha256": function_import_resolution["sha256"],
                        "size": function_import_resolution["size"],
                        "path": function_import_resolution["relative_path"],
                        "role": function_import_resolution["role"],
                        "classification": function_import_resolution["classification"],
                        "record_schema_version": function_import_resolution["record_schema_version"],
                        "verify_status": "registered_artifact_bound",
                        "engine_path_verbatim": False,
                    }
                    # Redaction never overwrites an observation: a bound filename that
                    # the engine really returned as the managed path is published as the
                    # project-relative registration path (same file identity), while a
                    # readback that differs from the binding is reported as an explicit
                    # mismatch with its raw value redacted.  Read errors stay untouched.
                    managed_abs = str(function_import_resolution["path"])
                    registered_rel = function_import_resolution["relative_path"]

                    def publish_bound_filename(observed):
                        """Return (published_value, matches_binding, raw_redacted)."""
                        if observed == managed_abs:
                            return registered_rel, True, False
                        if isinstance(observed, str) and observed:
                            return None, False, True
                        return observed, False, False

                    readback = data.get("readback")
                    if isinstance(readback, dict) and isinstance(readback.get("filename"), dict):
                        row = readback["filename"]
                        published, matches, redacted = publish_bound_filename(row.get("value"))
                        row["value"] = published
                        row["matches_registered_binding"] = matches
                        if redacted:
                            row["value_redacted"] = True
                            row["note"] = ("the engine read back a filename other than the registered managed "
                                           "copy; the raw engine value is not published")
                        elif matches:
                            row["note"] = ("the bound filename is published as the project-relative path of the "
                                           "registered managed copy")
                    # The _property_write journal echoes the requested and read-back
                    # typed values.  The requested value is the server-injected managed
                    # path (identity-preserving relative swap); the readback is the
                    # engine observation and is only swapped when it really equals the
                    # managed path, otherwise it is redacted with an explicit binding
                    # flag instead of being rewritten to the expected value.
                    for journal_key in ("applied", "failed", "not_executed"):
                        journal_rows = data.get(journal_key)
                        if not isinstance(journal_rows, list):
                            continue
                        for row in journal_rows:
                            if not (isinstance(row, dict) and row.get("name") == "filename"):
                                continue
                            binding = {}
                            for field in ("value", "readback"):
                                typed = row.get(field)
                                if not (isinstance(typed, dict) and "data" in typed):
                                    continue
                                published, matches, redacted = publish_bound_filename(typed.get("data"))
                                updated = dict(typed)
                                updated["data"] = published
                                if redacted:
                                    updated["data_redacted"] = True
                                row[field] = updated
                                binding[field] = matches
                            if binding:
                                row["path_binding_to_registered_artifact"] = binding
                if operation == "function.data_reload" and isinstance(data, dict):
                    # Defense in depth for the model-state digest.  function.data_reload
                    # consumes model state: the filename is a property of the loaded
                    # model, not a caller-named path (the public domain writers of that
                    # property are closed above), and the engine refresh itself still
                    # follows model state (recorded residual: the engine host reads the
                    # referenced file; the pre-existing-model cleanup belongs to T36).
                    # The adapter digests through the injected project-bound capability,
                    # which never opens an unadjudicated path; if any adapter path still
                    # carries a digest value for a filename this process cannot prove
                    # inside the approved project record, withhold it here too instead
                    # of publishing it.  Undecidable adjudication fails closed.
                    sha256_row = data.get("sha256")
                    if isinstance(sha256_row, dict) and sha256_row.get("value") is not None:
                        withheld, _ = self._model_digest_adjudication(
                            execution.get("project_id"), data.get("filename"))
                        if withheld is not None:
                            data["sha256"] = withheld
                if checkpoint_info is not None and isinstance(data, dict):
                    data["resume_checkpoint"] = {
                        "checkpoint_id": checkpoint_info["checkpoint_id"],
                        "sha256": checkpoint_info["sha256"],
                        "restart_mode": "restart_from_checkpoint",
                        "solution_continuation": False,
                    }
                if operation in {"result.at_points", "result.evaluate"} and data.get("field_array"):
                    data["observation_ref"] = register_observation(self.worker, model_tag, data)
                return data
            # EVALUATE calls do not advance the model revision; mutations do.
            revision = self.service.ledger._state_for(ref).revision if ref else None
            with observation_context(self.store, ref.as_dict() if ref else None,
                                     revision, operation_id, project_id=execution.get("project_id")):
                if leased_result_operation and type(self.worker) is PersistentJavaWorker:
                    with handle_lease(self.worker):
                        return self._dispatch_with_witness(operation, invoke_domain, effect=effect)
                return self._dispatch_with_witness(operation, invoke_domain, effect=effect)

        supplied_rev = execution.get("expected_revision")
        if supplied_rev is None:
            supplied_rev = execution.get("revision")
        if supplied_rev is None:
            supplied_rev = body.get("expected_revision")
        if supplied_rev is None:
            supplied_rev = body.get("revision")

        if ref is not None:
            current_rev = self.service.ledger._state_for(ref).revision
            if supplied_rev is not None:
                if supplied_rev != current_rev:
                    raise ExecutionContractError(
                        "REVISION_CONFLICT",
                        f"requested revision {supplied_rev} does not match managed revision {current_rev}"
                    )
                expected_rev = supplied_rev
            else:
                if effect == "inspect":
                    expected_rev = None
                else:
                    state = self.service.ledger._state_for(ref)
                    if state.dirty or state.external_event_counter != state.observed_external_event_counter:
                        raise ExecutionContractError("REVISION_CONFLICT", "model has external changes or is dirty; reconcile before evaluating")
                expected_rev = current_rev
        else:
            if supplied_rev is not None:
                raise ExecutionContractError("INVALID_REQUEST", "unbound operation cannot carry expected_revision")
            expected_rev = None
        if delivery_action and (expected_rev is None or expected_rev != current_rev):
            raise ExecutionContractError("REVISION_CONFLICT", "model delivery expected_revision must exactly match the bound model",
                                         stage="validation")
        from ._ephemeral_result_ticket import new_binding
        ephemeral_binding = new_binding(self, callback, function, ref) if operation == "result.at_points" else None
        result = self.service.execute_legacy(alias, callback, body, model_ref=ref,
                _ephemeral_binding=ephemeral_binding, expected_revision=expected_rev,
                request_id=execution.get("request_id") or str(operation_id), session_id=session, effect=effect,
                terminal_model_close=(operation == "model.close"),
                force_changed_on_success=(operation == "plot.render"))
        if result.get("success") and ref is not None and operation != "model.close":
            # Bind observations minted inside this serial operation to its
            # final revision, after the service has accounted for mutations.
            final_revision = self.service.ledger._state_for(ref).revision
            for record in self.store.list_metadata("artifacts"):
                if (record.get("kind") == "w17_observation"
                        and record.get("producer") == operation_id
                        # A single outer mesh-convergence operation can mint
                        # observations on several durable owned branches. Only
                        # observations on the outer source model inherit its
                        # terminal revision; branch observations keep the exact
                        # revision used by their native metric readback.
                        and record.get("model_ref") == ref.as_dict()):
                    record["sample_revision"] = record["revision"]
                    record["revision"] = final_revision
                    self.store.persist_artifact(record["observation_id"], record)
        if delivery_action and ref is not None:
            data = result.get("data") if isinstance(result, Mapping) else None
            if isinstance(data, dict):
                data.setdefault("source_revision", expected_rev)
                data["final_revision"] = self.service.ledger._state_for(ref).revision
        if isolation is not None:
            result.setdefault("data", {})["isolation_proof"] = isolation
        return result

    def _g2_property_path_screen(self, project_id: Any):
        """Build the request-private T20 path-shape screen for one write route.

        This is an explicitly disclosed PARTIAL mitigation, not a project
        file sandbox: it only refuses typed-value string leaves whose
        lexical path shape cannot be proven project-local on a proven
        loopback engine host (external absolutes, Windows drive/UNC shapes,
        relative ``..`` traversal, NUL bytes, in-project absolute values with
        a symlink component or a multiple-link existing target).  Plain
        text, expressions, line-format payloads and proven in-project
        absolute values are untouched; bare relative names stay undecided
        (the open file/non-file classification problem, see
        T20-generic-property-parent-adjudication-20261108.md).  The approved
        root is re-read from the durable project record via the project
        authority on every use — never the daemon container, never the
        caller — and the engine host must be a literal loopback endpoint
        (the ``function.data_import`` ARTIFACT_HOST_UNVERIFIED precedent);
        when that relationship cannot be established the screen refuses
        path-shaped values.  The screen is installed only through
        backend-side keyword arguments; no request-body field can supply a
        root, provider or screen.  Since the 2026-11-09 B1 fix it is also
        installed for the ``node.create`` route: the exact validated initial
        property values are screened **before** ExecutionService takes the
        write ticket and before the create mutation, and the same screen
        instance is re-checked at the ``execute_node_action`` dispatch
        boundary (a refusal there is still mutation-free for the witness).
        The POSIX control-side scan is rooted in the pinned project directory,
        so replacing a traversed pathname does not redirect its FD-relative
        metadata lookups. A name can still be replaced during the scan after
        its check, and the original path can resolve outside by return. This
        screen does not settle bare-relative semantics or constrain later
        engine-side re-resolution; check-then-use TOCTOU remains open.
        """
        from ._g2_property_path_guard import (adjudicate_path_leaf, classify_string_leaf,
                                              typed_value_string_leaves)
        resolved: dict[str, Any] = {}

        def resolve_root() -> str | None:
            if "root" not in resolved:
                root: str | None = None
                if isinstance(project_id, str) and project_id and callable(self.project_authorizer):
                    try:
                        record = self.project_authorizer(project_id, "project_write")
                    except Exception:
                        record = None
                    workspace = record.get("workspace") if isinstance(record, Mapping) else None
                    if isinstance(workspace, str) and workspace and os.path.isabs(workspace):
                        root_path = Path(workspace)
                        scoped = self._project_root_context.get(None)
                        if scoped is None or Path(scoped) == root_path:
                            root = str(root_path)
                resolved["root"] = root
            return resolved["root"]

        def resolve_host() -> bool:
            if "host" not in resolved:
                from ._artifact_store import local_engine_host_identity
                try:
                    resolved["host"] = local_engine_host_identity(self.endpoint_key) is not None
                except ExecutionContractError:
                    resolved["host"] = False
            return resolved["host"]

        def screen(typed_value: Any, *, where: str,
                   stage: str = "before any engine setter") -> None:
            findings: list[dict[str, Any]] = []
            for leaf_where, leaf in typed_value_string_leaves(typed_value):
                shape = classify_string_leaf(leaf)
                if shape is None:
                    continue
                allowed, reason = adjudicate_path_leaf(
                    leaf, shape, project_root=resolve_root(), engine_host_proven=resolve_host(),
                    project_root_binding=self.project_root_binding)
                if not allowed:
                    findings.append({"where": f"{where}.{leaf_where}", "shape": shape, "reason": reason,
                                     "leaf_sha256": hashlib.sha256(
                                         leaf.encode("utf-8", "surrogatepass")).hexdigest()[:16]})
            if findings:
                raise PreWriteRefusal(
                    "ACCESS_VIOLATION",
                    "a typed property value carries a path shape that cannot be proven inside the "
                    f"approved project root on the proven engine host, so the write is refused {stage} "
                    "(T20 partial path-shape mitigation; plain strings and "
                    "project-proven values are unaffected)",
                    details={"mitigation": "t20-property-path-shape-partial",
                             "findings": findings,
                             "scope_limits": "lexical path-shape screen only; file/non-file semantics "
                                             "and bare relative names remain undecided; the "
                                             "control-side walk uses the pinned project directory, "
                                             "but names can change during the scan and before "
                                             "engine use; path containment is not established"})

        return screen

    def _screen_property_values(self, screen, properties: list[Any], label: str, *, stage: str) -> None:
        """Screen already-validated initial property values with a backend-built screen."""
        for item in properties:
            if isinstance(item, Mapping):
                screen(item.get("value"), where=f"{label}[{item.get('name')!r}]", stage=stage)

    def _screen_nested_property_actions(self, actions: list[dict[str, Any]], project_id: Any) -> None:
        """Refuse path-crossing nested property actions before any checkpoint/copy.

        Every supported nested action is screened before the transaction
        runner dispatches the first one, so a later crossing action can never
        be discovered only after an earlier action already mutated the
        engine (all-or-nothing at the preflight boundary).
        """
        screen = None
        for index, action in enumerate(actions):
            operation = action.get("operation_id", action.get("operation"))
            arguments = action.get("arguments", {})
            if operation not in {"node.property_set", "node.property_index_set", "node.property_entry_set"}:
                continue
            if screen is None:
                screen = self._g2_property_path_screen(project_id)
            if operation == "node.property_set":
                for item in arguments.get("properties", []):
                    if isinstance(item, Mapping):
                        screen(item.get("value"), where=f"action {index}.properties[{item.get('name')!r}]")
            else:
                screen(arguments.get("value"), where=f"action {index}.value")

    def _run_g2_action(self, operation: str, model_tag: str, body: dict[str, Any], operation_id: str, *, model_revision: int | None = None, project_id: Any = None) -> dict[str, Any]:
        if operation == "node.inspect": data = inspect_node(
            self.worker, model_tag, body.get("path", {}),
            include_values=body.get("include_values", False),
            include_properties=body.get("include_properties", True))
        elif operation == "node.children": data = children_node(self.worker, model_tag, body.get("path", {}), cursor=body.get("cursor"), limit=body.get("limit", 100), model_revision=model_revision, collection=body.get("collection"))
        elif operation == "node.find": data = find_nodes(self.worker, model_tag, body.get("query", {}), root=body.get("root"), limit=body.get("limit", 100), cursor=body.get("cursor"), model_revision=model_revision, budget=body.get("budget"))
        elif operation == "node.property_schema": data = property_schema(self.worker, model_tag, body.get("path", {}), body.get("name"))
        elif operation == "node.property_get": data = property_get(self.worker, model_tag, body.get("path", {}), body.get("names", []))
        elif operation == "node.property_set": data = property_set(self.worker, model_tag, body.get("path", {}), body.get("properties", []), path_guard=self._g2_property_path_screen(project_id))
        elif operation == "node.property_index_set": data = property_index_set(self.worker, model_tag, body.get("path", {}), body.get("name", ""), body.get("indices", []), body.get("value", {}), path_guard=self._g2_property_path_screen(project_id))
        elif operation == "node.property_entry_set": data = property_entry_set(self.worker, model_tag, body.get("path", {}), body.get("name", ""), body.get("key", ""), body.get("value", {}), path_guard=self._g2_property_path_screen(project_id))
        elif operation == "code.execute_java":
            from ._g2_code import describe_snapshot, read_source_snapshot
            from ._java_worker import (
                PersistentJavaWorker, _new_local_predispatch_context,
                _validated_local_predispatch_refusal_reply,
            )
            snapshot = read_source_snapshot(self.project_root_binding or self.project_root,
                                            body.get("source_artifact", ""))
            description = describe_snapshot(snapshot, body.get("entrypoint", ""))
            if body.get("mode") not in {"trusted", "execute"}:
                raise ExecutionContractError("PERMISSION_DENIED", "code execution requires mode=trusted or mode=execute")
            before = self.worker.backend_snapshot(model_tag)
            safe_before = _t18_safe_snapshot(before, model_tag, getattr(self, "worker_identity", None))
            predispatch_context = (
                _new_local_predispatch_context(
                    worker=self.worker, request_id=operation_id, source_snapshot=snapshot,
                    model_tag=model_tag, source_sha256=description["source_sha256"],
                    entrypoint=description["entrypoint"],
                )
                if isinstance(self.worker, PersistentJavaWorker) else None
            )
            try:
                worker_kwargs = {
                    "source_bytes": snapshot.raw_bytes,
                    "expected_source_sha256": snapshot.sha256,
                    "request_id": operation_id,
                }
                if predispatch_context is not None:
                    worker_kwargs["_predispatch_context"] = predispatch_context
                reply = self.worker.execute_java(
                    model_tag, snapshot.path.name, description["entrypoint"], body.get("arguments", {}),
                    **worker_kwargs,
                )
            except Exception as exc:
                local_reply = None
                if predispatch_context is not None:
                    local_reply = _validated_local_predispatch_refusal_reply(
                        exc, worker=self.worker, request_id=operation_id,
                        operation_type="code_execute", context=predispatch_context,
                        model_tag=model_tag, source_sha256=description["source_sha256"],
                        entrypoint=description["entrypoint"], source_snapshot=snapshot,
                    )
                if local_reply is None:
                    # An attached reply cannot establish a local transport witness.
                    return _t18_unknown_java_result(
                        description, before, model_tag, operation_id,
                        getattr(exc, "reply", None), exception=exc,
                    )
                reply = local_reply
                rejection = ("request_serialization"
                             if local_reply.get("transport_stage") == "request_serialization"
                             else "source_binding")
            else:
                rejection = _t18_bound_not_executed_rejection(
                    reply, description, operation_id, model_tag,
                )
            if rejection is not None:
                safe_reply = _t18_safe_worker_reply(
                    reply, description, operation_id, expected_model_tag=model_tag,
                )
                data = execution_result(
                    description=description, worker_reply=safe_reply,
                    before=safe_before, expected_model_tag=model_tag,
                )
                failure_code = reply["failure"]["code"]
                if rejection == "request_serialization":
                    data["error"].update({
                        "code": "WORKER_REQUEST_SERIALIZATION_FAILED",
                        "phase": "request_serialization",
                        "message": "Java request serialization failed before dispatch",
                        "safe_retry": False,
                    })
                elif rejection == "source_binding":
                    data["error"]["code"] = failure_code
                    data["error"]["message"] = "Java source binding was refused before model dispatch"
                    data["error"]["safe_retry"] = False
                elif failure_code == "TRUSTED_CODE_REJECTED":
                    data["error"]["message"] = "Java trusted-code policy rejected source before model dispatch"
                    data["error"]["safe_retry"] = False
                else:
                    data["error"]["message"] = "Java compilation failed before model dispatch"
                    data["error"]["safe_retry"] = True
                return data

            # A success receipt is accepted only when the real Worker protocol
            # has bound it to this exact request, source, entrypoint and model,
            # with no contradictory UNKNOWN or failure signal.
            result = reply.get("result") if isinstance(reply, Mapping) else None
            failure = reply.get("failure") if isinstance(reply, Mapping) else None
            valid_success = (
                isinstance(reply, Mapping)
                and reply.get("ok") is True and reply.get("status") == "SUCCEEDED"
                and reply.get("type") == "code_execute"
                and reply.get("request_id") == operation_id
                and reply.get("_source_binding_verified") is True
                and isinstance(result, Mapping) and result.get("executed") is True
                and result.get("source_sha256") == description.get("source_sha256")
                and result.get("entrypoint") == description.get("entrypoint")
                and result.get("model_tag") == model_tag
                and _t18_optional_identity_matches(reply, result, description, model_tag)
                and result.get("execution_state_unknown") is not True
                and result.get("partial_change") is not True
                and not (isinstance(result.get("failure"), Mapping) and result["failure"])
                and reply.get("execution_state_unknown") is not True
                and reply.get("partial_change") is not True
                and not (isinstance(failure, Mapping) and failure)
                and ("success" not in reply or reply.get("success") is True)
            )
            if not valid_success:
                unknown = _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                )
                if predispatch_context is not None:
                    diagnostic = _t18_observed_failure(
                        self.worker, project_id, self.project_root_binding, operation_id, model_tag,
                        description, before, reply, unknown,
                    )
                    if diagnostic is not None:
                        raise ExecutionContractError(
                            "EXECUTION_STATE_UNKNOWN", "code.execute_java returned after an unresolved Worker reply",
                            stage="post_dispatch", safe_retry=False, details={"java_diagnostic": diagnostic},
                        )
                return unknown
            try:
                data = execution_result(
                    description=description, worker_reply=reply,
                    before=safe_before, expected_model_tag=model_tag,
                )
            except Exception as exc:
                return _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                    exception=exc, transport_stage="receipt_validation",
                    source_binding_verified=True,
                )
            if data.get("success") is not True:
                return _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                    source_binding_verified=True,
                )
            try:
                after = self.worker.backend_snapshot(model_tag)
            except Exception as exc:
                return _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                    exception=exc, transport_stage="post_snapshot",
                    source_binding_verified=True,
                )
            try:
                data = execution_result(
                    description=description, worker_reply=reply,
                    before=safe_before,
                    after=_t18_safe_snapshot(after, model_tag, getattr(self, "worker_identity", None)), expected_model_tag=model_tag,
                )
            except Exception as exc:
                return _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                    exception=exc, transport_stage="receipt_validation",
                    source_binding_verified=True,
                )
            if data.get("success") is not True:
                return _t18_unknown_java_result(
                    description, before, model_tag, operation_id, reply,
                    source_binding_verified=True,
                )
            # The model's own readback remains in data.readback. Keep the
            # duplicate worker envelope limited to the identity proof.
            data["data"]["worker"] = {
                "ok": True, "request_id": operation_id,
                "type": "code_execute", "status": "SUCCEEDED",
                "result": {
                    "executed": True,
                    "source_sha256": description["source_sha256"],
                    "entrypoint": description["entrypoint"],
                    "model_tag": model_tag,
                    "worker_build_id": result.get("worker_build_id"),
                    "worker_instance_id": result.get("worker_instance_id"),
                    "readback": result.get("readback"),
                },
            }
        elif operation == "transaction.verify":
            # A nested/legacy verify has no bound model identity, so it cannot
            # confirm that the durable record belongs to this model.  Refuse
            # instead of reporting another model's verification as this one's.
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH",
                                         "transaction.verify requires the bound managed model_ref")
        else:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"G2 model operation is not implemented: {operation}")
        if isinstance(data, dict) and "success" in data:
            return data
        return {"success": True, "data": data}

    def _verify_transaction_record(self, transaction_id: str, checks: Any, *, requested_ref: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Evaluate the small durable-record check vocabulary explicitly.

        R04 scope annotation: every check below re-reads the *durable
        transaction record*, so its scope is ``durable_record``.  Live model
        state is not re-read here - that evidence belongs to the apply-time
        ``invariant_results``, which are bound to the model_ref/revision of the
        observation they were evaluated against and are reported alongside.
        A check that cannot be evaluated from the durable record is NOT_RUN; it
        never becomes a passing boolean by echoing the request or the
        transaction's terminal status.

        When the caller supplies the requested model binding (the public
        transaction.verify path always does), a record bound to a different
        model - or to no model at all - is refused instead of being reported as
        this model's verification.
        """
        record = self.transactions.get(transaction_id)
        if not record:
            return {"success": False, "data": {"transaction_id": transaction_id, "status": "NOT_FOUND", "verified": False},
                    "error": {"code": "NODE_NOT_FOUND", "message": "transaction not found", "safe_retry": False}}
        if not isinstance(checks, list):
            raise ExecutionContractError("INVALID_REQUEST", "checks must be an array")
        record_ref = record.get("model_ref")
        if not isinstance(record_ref, Mapping):
            metadata = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
            record_ref = metadata.get("source_model_ref") or (metadata.get("source_binding") or {}).get("model_ref")
        if requested_ref is not None:
            if not isinstance(record_ref, Mapping) or dict(record_ref) != dict(requested_ref):
                raise ExecutionContractError(
                    "MODEL_IDENTITY_MISMATCH",
                    "durable transaction record is not bound to the requested model",
                )
        rows: list[dict[str, Any]] = []
        unsupported = False
        failed = False

        def lookup(value: Any, path: Any) -> tuple[bool, Any]:
            parts = path.split(".") if isinstance(path, str) else path if isinstance(path, list) else None
            if not parts:
                return False, None
            current = value
            for part in parts:
                if isinstance(current, Mapping) and part in current:
                    current = current[part]
                elif isinstance(current, list) and isinstance(part, int) and 0 <= part < len(current):
                    current = current[part]
                else:
                    return False, None
            return True, current

        for index, check in enumerate(checks):
            if not isinstance(check, Mapping):
                unsupported = True; rows.append({"index": index, "scope": "durable_record",
                                                 "status": "NOT_RUN", "reason": "check is not an object"}); continue
            field = check.get("field", check.get("path"))
            expected_present = "equals" in check or "expected" in check
            expected = check.get("equals", check.get("expected"))
            if not isinstance(field, (str, list)) or not expected_present:
                unsupported = True
                rows.append({"index": index, "scope": "durable_record", "status": "NOT_RUN",
                             "reason": "supported checks require field/path and equals/expected"}); continue
            present, actual = lookup(record, field)
            if not present:
                failed = True
                rows.append({"index": index, "scope": "durable_record", "status": "FAILED",
                             "field": field, "reason": "field unavailable"}); continue
            passed = actual == expected
            failed |= not passed
            rows.append({"index": index, "scope": "durable_record", "status": "PASSED" if passed else "FAILED",
                         "field": field, "actual": actual, "expected": expected})
        status = "NOT_RUN" if unsupported or not checks else ("FAILED" if failed else "VERIFIED")
        raw_invariants = record.get("invariant_results")
        invariant_results = dict(raw_invariants) if isinstance(raw_invariants, Mapping) else {}
        data = {"transaction_id": transaction_id, "transaction": record, "checks": rows,
                "status": status, "verified": status == "VERIFIED",
                "scope": "durable_record",
                "model_ref": dict(record_ref) if isinstance(record_ref, Mapping) else None,
                "revision": record.get("revision"),
                "execution_status": record.get("execution_status", record.get("status")),
                "verification_status": record.get("verification_status", "NOT_RUN"),
                "invariant_results": invariant_results,
                "live_model_state": {
                    "scope": "model_state",
                    "source": "transaction.apply invariant_results",
                    "status": invariant_results.get("status", "NOT_RUN"),
                    "model_ref": invariant_results.get("model_ref"),
                    "revision": invariant_results.get("revision"),
                    "checks": invariant_results.get("checks", []),
                    "note": ("Apply-time evidence bound to the recorded model_ref/revision; this call re-reads the durable record only and is not a live re-read of the current model."),
                }}
        return {"success": True, "data": data, "error": None}

    @staticmethod
    def _checkpoint_ref_matches(value, exact):
        # Python equality alone aliases True and 1 (and 1.0).
        return (isinstance(value, Mapping) and value == exact
                and all(type(value[k]) is type(v) for k, v in exact.items()))

    def _checkpoint_project(self, ref, execution, *, transaction=False):
        # The durable exact-ref row, never caller fields or save output, owns attribution.
        exact = ref.as_dict()
        key = self._model_project_key(exact)
        row = self.store.get_metadata("revisions", key) or {}
        project = row.get("project_id")
        selected = active_session_context()
        # Sessionless transactions may still retain their own recovery evidence.
        # This does not authorize a project checkpoint or a restore.
        if (transaction and selected is None and execution.get("project_id") is None
                and project is None and self._model_project_bindings.get(key) is None
                and row.get("attribution") in (None, "UNATTRIBUTED")):
            return None
        if (row.get("attribution") != "PROJECT_BOUND" or not isinstance(project, str)
                or not project.strip() or project != execution.get("project_id")
                or self._model_project_bindings.get(key, project) != project
                or (selected is not None and (selected.project_id != project
                    or selected.session_id != ref.session_id or selected.backend is not self))):
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "checkpoint requires the bound project")
        if (execution.get("session_id") != ref.session_id
                or not self._checkpoint_ref_matches(execution.get("model_ref"), exact)
                or not self._checkpoint_ref_matches(row.get("model_ref"), exact)):
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "checkpoint requires the bound ModelRef")
        return project

    def _publish_checkpoint(self, ref, execution, metadata, *, transaction=False):
        # Serialize the digest check and the store's upsert across SQLite connections.
        with self.store.lock:
            self.store.db.execute("BEGIN IMMEDIATE")
            try:
                project = self._checkpoint_project(ref, execution, transaction=transaction)
                if metadata.get("project_id", project) != project:
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "checkpoint project changed")
                if project is not None:
                    metadata["project_id"] = project
                digest = metadata["sha256"]
                existing = self.store.get_metadata("checkpoints", digest)
                if existing is not None and existing != metadata:
                    raise ExecutionContractError("CHECKPOINT_CONFLICT", "checkpoint digest already registered",
                                                 stage="post_dispatch", safe_retry=False)
                self.store.persist_checkpoint(digest, metadata)
                self.store.db.execute("COMMIT")
            except BaseException:
                if self.store.db.in_transaction:
                    self.store.db.execute("ROLLBACK")
                raise

    def _checkpoint_via_service(self, ref, body, alias, operation_id, execution):
        self._checkpoint_project(ref, execution)
        label = str(body.get("label") or "checkpoint")
        destination = body.get("destination")
        if destination:
            destination = canonical_project_path(self.project_root, destination)
        else:
            destination = self.project_root / "g2_artifacts" / "checkpoints" / (label.replace("/", "_").replace("\\", "_") + ".mph")
        callback = lambda _args: {"success": True, "data": create_checkpoint(self.worker, ref.model_tag, Path(destination), label, include_solution=bool(body.get("include_solution", False)))}
        result = self.service.execute_legacy(alias, callback, body, model_ref=ref, expected_revision=execution.get("expected_revision", body.get("expected_revision")), request_id=execution.get("request_id"), session_id=execution.get("session_id"), effect="project_write")
        if result.get("success"):
            info = result.get("data", {}).get("checkpoint_id")
            metadata = result.get("data", {})
            state = self.service.ledger._state_for(ref)
            metadata = self._bind_checkpoint_metadata(ref, metadata, state=state)
            self._publish_checkpoint(ref, execution, metadata)
            result["data"].update(metadata)
            self.transactions.put({"transaction_id": info or "checkpoint-" + metadata.get("sha256", "")[:12], "checkpoint_id": info, "status": "CHECKPOINT", "metadata": metadata})
        return result

    @staticmethod
    def _bind_checkpoint_metadata(ref, metadata: Mapping[str, Any], *, state) -> dict[str, Any]:
        """Bind a published checkpoint to the exact managed model observation.

        The binding is created by the backend after the ticketed save has
        completed.  A caller can provide the checkpoint id and artifact hash,
        but cannot choose the model epoch, revision, or fingerprint used by a
        later isolated trial.
        """
        value = dict(metadata)
        if not isinstance(value.get("checkpoint_id"), str) or not value["checkpoint_id"]:
            raise ExecutionContractError("ARTIFACT_MISSING", "checkpoint save returned no checkpoint_id")
        if not isinstance(value.get("sha256"), str) or len(value["sha256"]) != 64:
            raise ExecutionContractError("ARTIFACT_MISSING", "checkpoint save returned no complete sha256")
        source_revision = state.revision
        source_fingerprint = state.fingerprint
        source_external_event_counter = state.external_event_counter
        if not isinstance(source_fingerprint, str) or not source_fingerprint:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "checkpoint source fingerprint is unavailable")
        binding = {
            "model_ref": ref.as_dict(),
            "revision": source_revision,
            "fingerprint": source_fingerprint,
            "external_event_counter": source_external_event_counter,
        }
        value["source_binding"] = binding
        value["source_model_ref"] = ref.as_dict()
        value["source_revision"] = source_revision
        value["source_fingerprint"] = source_fingerprint
        value["source_external_event_counter"] = source_external_event_counter
        value["source_sha256"] = value["sha256"]
        return value

    def _trial_checkpoint(self, ref, checkpoint_id: Any, state, expected_revision: Any) -> tuple[dict[str, Any], Path]:
        """Validate an immutable checkpoint before any trial copy/load side effect."""
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            raise ExecutionContractError("CHECKPOINT_REQUIRED", "transaction.trial requires an explicit checkpoint_id")
        rows = self.store.list_metadata("checkpoints")
        metadata = next((row for row in rows if row.get("checkpoint_id") == checkpoint_id), None)
        if not isinstance(metadata, Mapping):
            raise ExecutionContractError("NODE_NOT_FOUND", "trial checkpoint was not found")
        binding = metadata.get("source_binding")
        if not isinstance(binding, Mapping):
            raise ExecutionContractError("CHECKPOINT_REQUIRED", "checkpoint is not bound to a managed model observation")
        source_ref = binding.get("model_ref")
        if not isinstance(source_ref, Mapping) or dict(source_ref) != ref.as_dict():
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "trial checkpoint belongs to another model generation")
        if binding.get("revision") != state.revision or metadata.get("source_revision") != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "trial checkpoint revision is stale")
        if expected_revision != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "trial checkpoint requires the current expected_revision")
        current_fingerprint = state.fingerprint
        if binding.get("fingerprint") != current_fingerprint or metadata.get("source_fingerprint") != current_fingerprint:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "trial checkpoint fingerprint is stale")
        if binding.get("external_event_counter") != state.external_event_counter or metadata.get("source_external_event_counter") != state.external_event_counter:
            raise ExecutionContractError("REVISION_CONFLICT", "trial checkpoint external event counter is stale")
        recorded_sha = metadata.get("sha256")
        if not isinstance(recorded_sha, str) or len(recorded_sha) != 64 or metadata.get("source_sha256", recorded_sha) != recorded_sha:
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint has no authoritative sha256")
        raw_path = metadata.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint has no artifact path")
        path = canonical_project_path(self.project_root, raw_path)
        if path.suffix.lower() != ".mph" or not path.is_file():
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint artifact is unavailable")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != recorded_sha:
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint hash does not match durable metadata")
        return dict(metadata), path

    @staticmethod
    def _copy_trial_checkpoint(source: Path, destination: Path, expected_sha256: str) -> dict[str, Any]:
        """Copy a verified checkpoint without overwriting an existing artifact."""
        started_ns = time.monotonic_ns()
        copied = 0
        source_digest = hashlib.sha256()
        created = False

        def cleanup_owned() -> None:
            if not created:
                return
            try:
                destination.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"owned trial checkpoint cleanup failed: {destination}",
                ) from cleanup_exc
            if destination.exists():
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"owned trial checkpoint remained after cleanup: {destination}",
                )

        try:
            with source.open("rb") as reader, destination.open("xb") as writer:
                created = True
                while True:
                    block = reader.read(1024 * 1024)
                    if not block:
                        break
                    source_digest.update(block)
                    writer.write(block)
                    copied += len(block)
                writer.flush()
                os.fsync(writer.fileno())
        except Exception as exc:
            cleanup_owned()
            if isinstance(exc, ExecutionContractError):
                raise
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint copy failed") from exc
        source_sha = source_digest.hexdigest()
        copied_digest = hashlib.sha256()
        try:
            with destination.open("rb") as reader:
                for block in iter(lambda: reader.read(1024 * 1024), b""):
                    copied_digest.update(block)
        except OSError as exc:
            cleanup_owned()
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint copy readback failed") from exc
        copied_sha = copied_digest.hexdigest()
        if source_sha != expected_sha256 or copied_sha != expected_sha256:
            cleanup_owned()
            raise ExecutionContractError("ARTIFACT_MISSING", "trial checkpoint copy hash verification failed")
        return {
            "path": str(destination),
            "bytes": copied,
            "sha256": copied_sha,
            "source_sha256": source_sha,
            "copy_elapsed_ms": round((time.monotonic_ns() - started_ns) / 1_000_000, 3),
            "verified": True,
        }

    def _transaction_via_service(self, ref, body, alias, operation_id, execution):
        actions = body.get("actions", [])
        # Validate all nested schemas/effects before the ticket callback can
        # create its before-checkpoint.  The callback repeats the permission
        # check as defense in depth for any future runner change.
        self._preflight_nested_actions(actions)
        # T20 partial path-shape mitigation: refuse nested property writes
        # whose typed values carry an unprovable path shape before this
        # ticket callback can create its before-checkpoint and before the
        # runner dispatches any action.
        self._screen_nested_property_actions(actions, execution.get("project_id"))
        # R04: reject an unsupported/malformed required invariant here, before
        # the checkpoint file and before any action is dispatched.
        invariants = body.get("invariants")
        validate_invariants(invariants)
        checkpoint_id_holder: dict[str, str | None] = {"value": None}
        metadata_holder: dict[str, dict[str, Any]] = {}
        def runner(operation, args, _index):
            entry = validate_call(operation, args, allow_unbound_identity=True)
            permission = self._g2_nested_permission(entry.effect)
            if permission not in self.service.ledger.permissions:
                return {"success": False, "error": {"code": "PERMISSION_DENIED", "message": f"permission required: {permission}", "safe_retry": False}}
            # Each nested Worker request needs its own deterministic request
            # identity.  The outer operation_id remains the durable job and
            # operation-context key; reusing it for two Java actions would
            # make PersistentJavaWorker treat the second body as an
            # idempotency conflict (or replay the first body).
            step_operation_id = f"{operation_id}:step:{_index}"
            return self._run_g2_action(operation, ref.model_tag, args, step_operation_id,
                                       project_id=execution.get("project_id"))
        needs_checkpoint = body.get("checkpoint_policy", "on_failure") in {"always", "on_failure", "before"}
        if needs_checkpoint:
            self._checkpoint_project(ref, execution, transaction=True)

        def callback(_args):
            # The checkpoint is part of the ticketed callback.  Permission,
            # current revision, and external-change checks therefore happen
            # before any file or model side effect.
            if needs_checkpoint:
                checkpoint_root = self.project_root / "g2_artifacts" / "checkpoints"
                metadata = create_checkpoint(self.worker, ref.model_tag, checkpoint_root / ("txn-" + operation_id + ".mph"), "transaction-before")
                # This checkpoint protects recovery of a partial transaction;
                # unlike checkpoint.create, it is intentionally not a trial
                # source because its exact pre-action revision is not a
                # committed post-save ledger observation.
                metadata.update(recovery_only=True, source_model_ref=ref.as_dict())
                self._publish_checkpoint(ref, execution, metadata, transaction=True)
                checkpoint_id_holder["value"] = metadata["checkpoint_id"]
                metadata_holder.update(metadata)
            # The record is bound to the exact managed model observation: the
            # pre-apply revision is recorded here and the post-apply revision is
            # bound below, once the ticketed callback has finished.
            return execute_transaction(self.worker, ref.model_tag, actions, runner=runner,
                                       invariants=invariants, checkpoint_id=checkpoint_id_holder["value"],
                                       model_ref=ref.as_dict(),
                                       pre_revision=self.service.ledger._state_for(ref).revision)
        result = self.service.execute_legacy(alias, callback, body, model_ref=ref, expected_revision=execution.get("expected_revision", body.get("expected_revision")), request_id=execution.get("request_id"), session_id=execution.get("session_id"), effect="project_write")
        txn = result.get("data", {})
        if metadata_holder:
            txn["checkpoint_id"] = checkpoint_id_holder["value"]
            txn["checkpoint_metadata"] = dict(metadata_holder)
        if txn.get("transaction_id"):
            # Bind the durable record to the model identity and to the revision
            # the transaction left behind, so a later verify can refuse a record
            # that belongs to another model generation.
            state = self.service.ledger._state_for(ref)
            txn["model_ref"] = ref.as_dict()
            txn["revision"] = state.revision
            invariant_results = txn.get("invariant_results")
            if isinstance(invariant_results, dict):
                invariant_results["model_ref"] = ref.as_dict()
                invariant_results["revision"] = state.revision
            self.transactions.put(txn)
        return result

    def _run_trial(self, ref, body, operation_id, execution):
        # Trial is a compute action on an isolated copy.  It still observes
        # the selected main model through the ordinary ledger gate so an
        # externally changed/dirty main model cannot be copied accidentally.
        if "compute" not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", "permission required: compute")
        self.service.inspect(ref)
        state = self.service.ledger._state_for(ref)
        expected_revision = execution.get("expected_revision", body.get("expected_revision"))
        if expected_revision is None or expected_revision != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "trial requires the current expected_revision")
        if state.dirty or state.external_event_counter != state.observed_external_event_counter:
            raise ExecutionContractError("REVISION_CONFLICT", "external model change requires reconciliation before trial")
        actions = body.get("actions", [])
        self._preflight_nested_actions(actions)
        # T20 partial path-shape mitigation: refuse crossing nested property
        # values before the trial checkpoint copy and the trial model load,
        # not merely in the post-check scoped readback.
        self._screen_nested_property_actions(actions, execution.get("project_id"))
        checkpoint_metadata, checkpoint_path = self._trial_checkpoint(ref, body.get("checkpoint_id"), state, expected_revision)
        scope_requests, scope_limitations = self._trial_scope_plan(actions)
        before_main = self.worker.backend_snapshot(ref.model_tag)
        trial_tag = "mcp_trial_" + operation_id.replace("-", "")[:16]
        trial_path = canonical_project_path(self.project_root, self.project_root / "g2_artifacts" / "trials" / (trial_tag + ".mph"))
        if trial_tag in {str(tag) for tag in self.worker.client().tags()}:
            raise ExecutionContractError("ENGINE_BUSY", "trial model tag is already present; refusing to reuse it")
        scope_before: list[dict[str, Any]] = []
        if scope_requests:
            scope_before = self._capture_trial_scope(ref.model_tag, scope_requests)
        private_mkdir(trial_path.parent, parents=True, exist_ok=True)
        copy_info = self._copy_trial_checkpoint(source=checkpoint_path, destination=trial_path, expected_sha256=checkpoint_metadata["sha256"])
        trial = None
        result = None
        cleanup_errors: list[str] = []
        cleanup = {"model_removed": False, "artifact_deleted": False, "errors": cleanup_errors}
        try:
            trial = self.worker.client().load(trial_path, tag=trial_tag)

            def runner(operation, args, _index):
                # The outer trial owns the model identity and permission gate;
                # nested actions remain shape-validated without inventing a
                # second identity or idempotency scope.
                entry = validate_call(operation, args, allow_unbound_identity=True)
                permission = self._g2_nested_permission(entry.effect)
                if permission not in self.service.ledger.permissions:
                    return {"success": False, "error": {"code": "PERMISSION_DENIED", "message": f"permission required: {permission or entry.effect}", "safe_retry": False}}
                step_operation_id = f"{operation_id}:step:{_index}"
                return self._run_g2_action(operation, trial_tag, args, step_operation_id,
                                           project_id=execution.get("project_id"))
            result = execute_transaction(self.worker, trial_tag, actions, runner=runner, invariants=body.get("invariants"))
        except Exception as exc:
            result = {"success": False, "data": {"status": "UNKNOWN"},
                      "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": str(exc), "safe_retry": False},
                      "execution_state_unknown": True}
        finally:
            try:
                if trial is not None or trial_tag in {str(tag) for tag in self.worker.client().tags()}:
                    self.worker.client().remove(trial_tag)
                cleanup["model_removed"] = trial_tag not in {str(tag) for tag in self.worker.client().tags()}
            except Exception as exc:
                cleanup_errors.append(f"remove_trial_model {trial_tag}: {type(exc).__name__}: {exc}")
            try:
                trial_path.unlink(missing_ok=True)
                cleanup["artifact_deleted"] = not trial_path.exists()
                if not cleanup["artifact_deleted"]:
                    cleanup_errors.append("remove_trial_artifact: file remained after unlink")
            except OSError as exc:
                cleanup_errors.append(f"remove_trial_artifact {trial_path}: {type(exc).__name__}: {exc}")
        try:
            after_main = self.worker.backend_snapshot(ref.model_tag)
        except Exception as exc:
            self._freeze_g2_model(ref, "main model post-trial observation failed")
            data = (result or {}).setdefault("data", {})
            data.update({"isolated_trial": True, "trial_model_tag": trial_tag,
                         "main_model_untouched": None,
                         "main_model_fingerprint_scope": "unavailable",
                         "main_before": before_main, "main_after": None,
                         "source_checkpoint_id": checkpoint_metadata.get("checkpoint_id"),
                         "source_checkpoint": checkpoint_metadata,
                         "trial_copy": copy_info, "cleanup": cleanup})
            (result or {}).update({"success": False, "execution_state_unknown": True,
                                   "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": f"main model post-trial observation failed: {type(exc).__name__}", "safe_retry": False}})
            return result or {"success": False, "data": data,
                              "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "main model post-trial observation failed", "safe_retry": False},
                              "execution_state_unknown": True}
        observed_unchanged = (before_main.get("fingerprint") == after_main.get("fingerprint") and
                              before_main.get("external_event_counter") == after_main.get("external_event_counter"))
        scope_after: list[dict[str, Any]] = []
        scope_error: str | None = None
        if scope_requests:
            try:
                scope_after = self._capture_trial_scope(ref.model_tag, scope_requests)
            except Exception as exc:
                scope_error = f"scoped main-model readback failed: {type(exc).__name__}"
        scope_equal = (scope_before == scope_after) if scope_requests else not scope_limitations
        scope_verified = scope_error is None and not scope_limitations and scope_equal
        if result is None:
            result = {"success": False, "data": {"status": "UNKNOWN"},
                      "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "trial execution did not return a result", "safe_retry": False},
                      "execution_state_unknown": True}
        data = result.setdefault("data", {})
        # The Worker snapshot covers only the declared shallow scope; equality
        # cannot prove that an arbitrary COMSOL property was untouched.  Keep
        # the claim explicitly unknown and freeze the bound model until a
        # caller performs a reconciliation.
        data.update({"isolated_trial": True, "trial_model_tag": trial_tag,
                     "main_model_untouched": None,
                     "main_model_unchanged_within_scope": scope_equal if scope_error is None else None,
                     "main_model_change_observation": "NO_CHANGE_WITHIN_SCOPED_FINGERPRINT" if observed_unchanged else "CHANGED_WITHIN_SCOPED_FINGERPRINT",
                     "main_model_fingerprint_scope": before_main.get("fingerprint_scope", "UNKNOWN; full property coverage unverified"),
                     "main_before": before_main,
                     "main_after": after_main,
                     "main_external_event_counter_before": before_main.get("external_event_counter"),
                     "main_external_event_counter_after": after_main.get("external_event_counter"),
                     "source_checkpoint_id": checkpoint_metadata.get("checkpoint_id"),
                     "source_checkpoint": checkpoint_metadata,
                     "trial_copy": copy_info,
                     "cleanup": cleanup,
                     "main_model_scope": {"status": "VERIFIED" if scope_verified else "UNKNOWN",
                                          "operations": [row.get("operation") for row in scope_requests],
                                          "requests": scope_requests,
                                          "before": scope_before,
                                          "after": scope_after,
                                          "limitations": scope_limitations + ([scope_error] if scope_error else [])}})
        unknown_reason = None
        if result.get("execution_state_unknown") or result.get("cleanup_failed"):
            unknown_reason = "nested trial execution returned an unknown state"
        elif not observed_unchanged:
            unknown_reason = "main model fingerprint changed during isolated trial"
        elif not scope_verified:
            unknown_reason = scope_error or "; ".join(scope_limitations) or "main model writable scope was not observed"
        if unknown_reason:
            self._freeze_g2_model(ref, unknown_reason)
            result.update({"success": False, "execution_state_unknown": True,
                           "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": unknown_reason, "safe_retry": False}})
        if cleanup_errors:
            data["cleanup_errors"] = cleanup_errors
            self._freeze_g2_model(ref, "isolated trial cleanup failed")
            result.update({"success": False, "cleanup_failed": True, "execution_state_unknown": True,
                           "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "isolated trial cleanup failed", "safe_retry": False}})
        return result

    def _restore_checkpoint(self, ref, body, operation_id, event_callback, execution):
        if "project_write" not in self.service.ledger.permissions:
            raise ExecutionContractError("PERMISSION_DENIED", "permission required: project_write")
        trusted_project = self._checkpoint_project(ref, execution)
        self.service.inspect(ref)
        state = self.service.ledger._state_for(ref)
        expected_revision = execution.get("expected_revision")
        if type(expected_revision) is not int or expected_revision != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "checkpoint restore requires the current expected_revision")
        dirty_override = state.dirty or state.external_event_counter != state.observed_external_event_counter
        if dirty_override and (not isinstance(body.get("authorization_ref"), str) or not body.get("authorization_ref").strip()):
            raise ExecutionContractError("REVISION_CONFLICT", "dirty restore requires an explicit authorization_ref")
        checkpoint_id = body.get("checkpoint_id")
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            raise ExecutionContractError("CHECKPOINT_REQUIRED", "checkpoint identifier required")
        rows = [row for row in self.store.list_metadata("checkpoints")
                if checkpoint_id in (row.get("checkpoint_id"), row.get("sha256"))]
        if len(rows) > 1:
            raise ExecutionContractError("CHECKPOINT_CONFLICT", "ambiguous checkpoint selector")
        if not rows or not rows[0].get("path"):
            raise ExecutionContractError("NODE_NOT_FOUND", "checkpoint not found")
        metadata = rows[0]
        if metadata.get("project_id") != trusted_project:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "checkpoint belongs to no matching project")
        # Transaction recovery has no committed post-save revision. It still
        # needs an exact source ref, and must not become a diff/trial source.
        binding = metadata.get("source_binding")
        recovery_only = metadata.get("recovery_only") is True and binding is None
        if recovery_only:
            binding = {"model_ref": metadata.get("source_model_ref")}
        exact = ref.as_dict()
        if (not isinstance(binding, Mapping)
                or not self._checkpoint_ref_matches(binding.get("model_ref"), exact)
                or not self._checkpoint_ref_matches(metadata.get("source_model_ref", exact), exact)
                or (not recovery_only and (type(binding.get("revision")) is not int or binding["revision"] < 0))
                or metadata.get("source_revision", binding.get("revision")) != binding.get("revision")
                or metadata.get("source_fingerprint", binding.get("fingerprint")) != binding.get("fingerprint")):
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "checkpoint source ModelRef or revision mismatch")
        path = canonical_project_path(self.project_root, metadata["path"])
        if not path.is_file():
            raise ExecutionContractError("ARTIFACT_MISSING", "checkpoint file is unavailable")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if metadata.get("sha256") != digest or metadata.get("source_sha256", digest) != digest:
            raise ExecutionContractError("ARTIFACT_MISSING", "checkpoint hash does not match durable metadata")
        old_tag = ref.model_tag
        new_tag = "mcp_restore_" + str(metadata.get("sha256", operation_id))[:16]
        if new_tag in {str(tag) for tag in self.worker.client().tags()}:
            raise ExecutionContractError("ENGINE_BUSY", "restore target tag is already present; refusing to replace it")
        try:
            new_model = self.worker.client().load(path, tag=new_tag)
            import comsol_mcp._server as srv
            from ._model import _set_current_model
            _set_current_model(new_model, origin="checkpoint-restore", requested_path=str(path))
            old_ref = ref.as_dict()
            bound = self.service.bind_model(new_tag, ownership="mcp_owned")
        except Exception as exc:
            newly_bound = self.service.ledger._models.get(new_tag)
            if newly_bound is not None:
                # bind_model may already own the new exact ref when its state
                # persistence callback fails. Keep it; do not remove/adopt it.
                state.dirty = True
                newly_bound.dirty = True
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "checkpoint restore binding failed after load",
                    stage="post_dispatch", details={"cause_type": type(exc).__name__, "old_model_ref": ref.as_dict(),
                        "model_ref": newly_bound.ref.as_dict(), "safe_retry": False}) from exc
            try:
                self.worker.client().remove(new_tag)
            except Exception as cleanup_exc:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "restore target cleanup failed after checkpoint bind failure") from cleanup_exc
            raise
        try:
            if trusted_project is not None:
                self._bind_model_project(bound["execution"]["model_ref"], trusted_project)
            self.service.ledger.retire_model(ref)
            self.persist()
        except Exception as exc:
            # The original SDK load/bind already happened. Preserve both
            # objects and dirty the actual states; never claim a safe retry.
            for tag in (old_tag, new_tag):
                state = self.service.ledger._models.get(tag)
                if state is not None:
                    state.dirty = True
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "checkpoint restore project binding persistence failed after load",
                stage="post_dispatch", details={"cause_type": type(exc).__name__, "old_model_ref": old_ref,
                    "model_ref": bound["execution"]["model_ref"], "safe_retry": False}) from exc
        return {"success": True, "data": {"checkpoint_id": checkpoint_id, "restored_path": str(path), "old_model_ref": old_ref, "model_ref": bound["execution"]["model_ref"], "generation_advanced": True,
            "dirty_override": dirty_override,
            "restore_scope": metadata.get("restore_scope", {"model_settings": True, "solution": False, "external_dependencies": False, "gui_state": "unknown"})}, "execution": bound["execution"]}

    def _artifacts(self, result, operation, *, already_registered=frozenset()):
        data = result.get("data", {})
        for key in ("path", "saved_path", "snapshot_path", "file_path", "current_main_model_path"):
            value = data.get(key)
            if not value:
                continue
            path = canonical_project_path(self.project_root, value)
            if path.is_file() and path.suffix.lower() == ".mph":
                hasher = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
                digest = hasher.hexdigest()
                artifact = {"path": str(path), "sha256": digest, "size": path.stat().st_size,
                            "model_ref": result.get("execution", {}).get("model_ref")}
                if digest not in already_registered:
                    self.store.persist_artifact(digest, artifact)
                if operation != "save_model":
                    # A thin snapshot must not replace an authoritative checkpoint.
                    with self.store.lock:
                        self.store.db.execute(
                            "INSERT INTO checkpoints(checkpoint_id,metadata) VALUES(?,?) "
                            "ON CONFLICT(checkpoint_id) DO NOTHING",
                            (digest, json.dumps(artifact, sort_keys=True)),
                        )
