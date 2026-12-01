"""Private persistent-Java Worker client used by the W06 execution backend.

This module deliberately contains no MPh or JPype import.  It starts a Java 11
child that owns its COMSOL connection and speaks a token-authenticated,
loopback-only NDJSON protocol.  It is not an MCP tool and must be called only
through the execution service's per-server queue.
"""
from __future__ import annotations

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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Callable, Iterator, Mapping

from ._platform_process import process_identity
from ._lock_coordination import check_legacy_lock, lock_root, prepare_lock_root
from ._execution_contract import ExecutionContractError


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
    )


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
    )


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
        temporary_directory.mkdir(mode=0o700, exist_ok=False)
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

    @property
    def is_windows(self) -> bool:
        return (self.platform_name or os.name) == "nt"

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
                 process_factory: Callable[..., Any] | None = None) -> None:
        from ._windows_t037 import T037SessionProcessFactory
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

    @property
    def generation(self) -> int:
        if self._generation is None:
            raise JavaWorkerError("worker is not started")
        return self._generation

    @property
    def endpoint(self) -> tuple[str, int]:
        if getattr(self, "_startup_unknown", None) is not None:
            raise self._startup_unknown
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
            if intent is not None:
                expected = T037SessionProcessFactory.network_endpoint(self._process_factory, "worker")
                self._network_intent = intent
                self._expected_endpoint = (expected.address, expected.port)
            if self._process is not None and self._process.poll() is None:
                if intent is not None and (self._port is None or self._generation is None):
                    raise self._retain_startup_unknown()
                return self.health(timeout_s=1.0)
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
            launch_inputs = None
            if prepared_manifest is not None:
                from ._windows_t037_launch_inputs import build_worker_inputs, verify_role_cwd
                self.state_dir.mkdir(parents=True, exist_ok=True)
                try: os.chmod(self.state_dir, 0o700)
                except OSError: pass
                temp_dir = self.state_dir / "tmp"
                if temp_dir.is_symlink() or (temp_dir.exists() and not temp_dir.is_dir()):
                    raise JavaWorkerError("T037 Worker temporary leaf is not an ordinary directory")
                temp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                try: os.chmod(temp_dir, 0o700)
                except OSError: pass
                log = (self.state_dir / "worker.stderr.log").open("a", encoding="utf-8")
                expected = ("127.0.0.1", intent.worker_listen_port)
                launch_inputs = build_worker_inputs(self._process_factory, self.paths,
                    state_dir=self.state_dir, temp_dir=temp_dir, preferences=self.paths.private_prefs,
                    endpoint=expected, server_lock_root=self.paths.resolved_global_lock_root,
                    generation=self._next_generation, token=self._token, classpath=classpath_entries,
                    stdio=(subprocess.DEVNULL, subprocess.DEVNULL, log))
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
                if intent is not None:
                    self._validate_fixed_ready(ready)
                self._port, self._generation, self._token = int(ready["port"]), int(ready["generation"]), str(ready["token"])
                self._write_endpoint({**ready, "classpath_sha256": classpath_hash, "jar_count": jar_count,
                                      "server_lock_root": str(self.paths.resolved_global_lock_root),
                                      "worker_source_sha256": source_sha256, "state": "STARTED"})
                return self.health(timeout_s=(1.0 if admission_owner is None else admission_owner.before_effect("Worker_ready_health", 1.0)))
            except Exception as exc:
                if intent is not None:
                    raise self._retain_startup_unknown() from exc
                raise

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
            conn = socket.create_connection(("127.0.0.1", self._port), timeout=5.0 if timeout_s is None else timeout_s)
            transport_stage = "connection_setup"
            with conn:
                conn.settimeout(timeout_s)
                stream = conn.makefile("rwb")
                transport_stage = "authentication"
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
                        public_error = _unknown_worker_transport_error(
                            data, stage=transport_stage, reason="before_dispatch_callback_failed",
                            cause_type=type(exc).__name__,
                        )
                        del exc
                        _raise_without_exception_context(public_error)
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
               _predispatch_context: Any = None) -> dict[str, Any]:
        self._raise_if_operation_unknown()
        if kind not in {"connect", "disconnect", "model", "modelutil", "progress_log", "license_checkout", "model_snapshot", "call", "children", "walk", "public_describe", "lock_selftest", "code_compile", "code_execute", "g2_entity_identity", "g2_nodegroup_read", "g2_nodegroup_ungroup"}:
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
        from ._ephemeral_result_ticket import before_submit, after_submit
        ephemeral_audit = None
        if not source_binding_required:
            ephemeral_audit = before_submit(self, kind, body)
            self._emit_request_event("submitted", request_id=identifier, kind=kind, payload=body)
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
            self._latch_operation_unknown(JavaWorkerError(
                "Worker request outcome is unknown", reply={
                    "status": "UNKNOWN", "execution_state_unknown": True,
                    "safe_retry": False, "request_id": identifier,
                }))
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
        return {"host": endpoint_data.get("host", "127.0.0.1"), "port": endpoint_data.get("port", self._port),
                "pid": endpoint_data.get("pid"), "generation": health.get("generation"),
                "instance_id": health.get("instance_id", endpoint_data.get("instance_id", "")),
                "connected": health.get("connected", False), "server": health.get("server", "")}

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
        value = _decode_d2_typed_value(result["value"], self, node._generation)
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


def _decode_d2_typed_value(value: Any, worker: PersistentJavaWorker, generation: int) -> Any:
    if isinstance(value, Mapping) and "$worker_handle" in value:
        if set(value) != {"$worker_handle", "generation", "java_type"}:
            raise JavaWorkerError("D2 typed Java handle has missing or unknown fields")
        handle = value.get("$worker_handle")
        returned_generation = value.get("generation")
        java_type = value.get("java_type")
        if (type(handle) is not str or not handle or type(returned_generation) is not int
                or returned_generation != generation or type(java_type) is not str or not java_type):
            raise JavaWorkerError("D2 typed Java handle has malformed fields or stale generation")
        return RemoteJava(worker, handle, generation, java_type)
    return value


class RemoteJava:
    """Opaque Java object held only by the worker; stale generations fail locally."""
    def __init__(self, worker: PersistentJavaWorker, handle: str, generation: int, java_type: str = "") -> None:
        self._worker, self._handle, self._generation, self.java_type = worker, handle, generation, java_type

    def _call(self, method: str, *args: Any, request_id: str | None = None,
              queue_timeout_s: float | None = None, rpc_timeout_s: float | None = None) -> Any:
        if self._generation != self._worker.generation:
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


def _decode_reply(reply: Mapping[str, Any], worker: PersistentJavaWorker) -> Any:
    if (reply.get("execution_state_unknown") is True
            or (reply.get("status") == "SUCCEEDED" and "result" not in reply)):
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
        raise JavaWorkerError(json.dumps(dict(reply), sort_keys=True), reply=reply)
    result = reply.get("result")
    if isinstance(result, Mapping) and "$worker_handle" in result:
        return RemoteJava(worker, str(result["$worker_handle"]), int(result["generation"]), str(result.get("java_type", "")))
    return result


def _as_model(value: Any) -> RemoteModel:
    if not isinstance(value, RemoteJava):
        raise JavaWorkerError("worker did not return a model handle")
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
