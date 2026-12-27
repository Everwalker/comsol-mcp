"""Managed model lifecycle and trusted Java recipe operations.

The module is deliberately an adapter over the existing Worker, revision
ledger, ArtifactStore and G3 dispatch table.  It does not create a second
queue or accept request-supplied managed context.  Session-level operations
(``model.list/create/load``) are callable by the control-plane route while
model-level operations follow the ordinary G3 callback contract.
"""
from __future__ import annotations

import hashlib
import json
import os
import ctypes
import errno
from pathlib import Path, PurePosixPath
from pathlib import PurePosixPath, PureWindowsPath
import re
import stat
import sys
import tempfile
from typing import Any, Mapping

from ._execution_contract import ExecutionContractError, PreWriteRefusal
from ._platform_win_fs import private_mkdir, private_mkdtemp

MODEL_SAVE_FORMAT = "application/vnd.comsol.mph"
MODEL_SAVE_ROLE = "saved_model"
MODEL_SAVED_BASELINE_SCHEMA = "comsol-mcp.model-saved-baseline/1"
MODEL_SAVED_BASELINE_SCHEMA_V2 = "comsol-mcp.model-saved-baseline/2"
MODEL_RECIPE_SCHEMA = "comsol-mcp-code-recipe"
MODEL_RECIPE_FORMAT = "comsol-mcp-code-recipe/1"
MODEL_RECIPE_MAX_BYTES = 256 * 1024
MODEL_TREE_MAX_DEPTH = 32
MODEL_TREE_MAX_LIMIT = 500
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_ROLES = frozenset({"java-source", "java_source", "trusted-java-source", "trusted_java_source", "code-source", "code_source"})


def _arguments(arguments: Mapping[str, Any], allowed: set[str]) -> tuple[dict[str, Any], Mapping[str, Any]]:
    if not isinstance(arguments, Mapping):
        raise PreWriteRefusal("INVALID_REQUEST", "managed model arguments must be an object")
    context = arguments.get("_managed_context")
    if not isinstance(context, Mapping):
        raise PreWriteRefusal("MANAGED_CONTEXT_REQUIRED", "managed context must be created by the backend")
    body = {key: value for key, value in arguments.items() if key not in {
        "_managed_context", "project_id", "session_id", "model_ref", "expected_revision",
        "idempotency_key", "request_id",
    }}
    unknown = set(body) - allowed
    if unknown:
        raise PreWriteRefusal("INVALID_REQUEST", f"unsupported fields: {sorted(unknown)}")
    return body, context


def _require_context(context: Mapping[str, Any], *keys: str) -> None:
    missing = [key for key in keys if context.get(key) is None]
    if missing:
        raise PreWriteRefusal("MANAGED_CONTEXT_REQUIRED", "managed context lacks " + ", ".join(missing))


def _model_state(context: Mapping[str, Any], model_tag: str) -> tuple[Any, Any, Any]:
    _require_context(context, "execution_service", "backend", "model_ref", "source_revision", "project_id")
    service = context["execution_service"]
    ref = context.get("_model_ref_object")
    if ref is None:
        from ._execution_contract import model_ref_from_mapping
        ref = model_ref_from_mapping(dict(context["model_ref"]))
    if ref.model_tag != model_tag or ref.as_dict() != dict(context["model_ref"]):
        raise PreWriteRefusal("MODEL_IDENTITY_MISMATCH", "handler tag does not match the exact managed ModelRef")
    state = service.ledger._state_for(ref)
    if state.revision != context["source_revision"]:
        raise PreWriteRefusal("REVISION_CONFLICT", "managed context revision is stale")
    if state.dirty:
        raise PreWriteRefusal("REVISION_CONFLICT", "model is dirty")
    return service, ref, state


def _resolve_registered(context: Mapping[str, Any], artifact_id: Any, *, max_size: int | None = None) -> dict[str, Any]:
    from ._artifact_store import local_artifact_host_identity, local_engine_host_identity, resolve_registered_artifact
    _require_context(context, "project_root", "project_id", "operation_store", "backend")
    raw_ref = context.get("model_ref")
    ref_server_id = raw_ref.get("server_instance_id") if isinstance(raw_ref, Mapping) else None
    service = context.get("execution_service")
    server_id = ref_server_id or getattr(getattr(service, "ledger", None), "server_instance_id", None)
    if not isinstance(server_id, str) or not server_id:
        raise PreWriteRefusal("MANAGED_CONTEXT_REQUIRED", "registered artifact resolution lacks the attached server identity")
    try:
        return resolve_registered_artifact(
            context["project_root"], context["operation_store"], artifact_id,
            project_id=str(context["project_id"]),
            current_host_identity=local_artifact_host_identity(),
            current_engine_host_identity=local_engine_host_identity(context["backend"].endpoint_key),
            current_server_instance_id=server_id,
            max_size_bytes=max_size,
        )
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc


def _bound_project_root_identity(context: Mapping[str, Any], binding: Any) -> str:
    # The binding's path was fixed at admission; do not resolve the live path
    # again before opening a registered artifact through that binding.
    root = os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(context["project_root"]))))
    bound_root = os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(binding.path))))
    if root != bound_root:
        raise PreWriteRefusal("ARTIFACT_SCOPE_MISMATCH", "project root differs from its admitted binding")
    return hashlib.sha256(bound_root.encode("utf-8")).hexdigest()


def _check_bound_project_root(binding: Any) -> None:
    from ._project_root import open_project_root_binding
    current = open_project_root_binding(binding.path)
    try:
        if tuple(current.identity) != tuple(binding.identity):
            raise PreWriteRefusal("PROJECT_WORKSPACE_IDENTITY_MISMATCH", "project root changed after admission")
    finally:
        current.close()


def _private_model_staging(context: Mapping[str, Any], prefix: str) -> tuple[Path, dict[str, Any]]:
    """Keep Worker pathname writes outside the renameable project workspace."""
    from ._host_scoped_provider import verify_private_path_security

    binding = context.get("project_root_binding")
    if binding is not None:
        _bound_project_root_identity(context, binding)
        _check_bound_project_root(binding)
    root = Path(context["project_root"]).resolve(strict=True)
    # Both callers run this before touching the Worker. The same ACL check in
    # _verify_model_staging runs after saveModelPackage and must stay fail-closed.
    try:
        parent = Path(tempfile.gettempdir()).resolve(strict=True)
        if parent == root or root in parent.parents:
            raise PreWriteRefusal("ACCESS_VIOLATION", "model staging must be outside the project workspace")
        scratch = Path(private_mkdtemp(prefix=prefix, dir=parent))
        evidence = verify_private_path_security(scratch, directory=True)
    except ExecutionContractError as exc:
        if exc.stage is not None or exc.code not in {"HOST_PROVIDER_CONFIG_INVALID", "HOST_PROVIDER_UNSUPPORTED"}:
            raise
        raise PreWriteRefusal(exc.code, str(exc), details=exc.details) from exc
    except OSError as exc:
        raise PreWriteRefusal("SAVE_COPY_STAGE_UNAVAILABLE", "cannot create or verify private model staging",
                              details={"cause_type": type(exc).__name__}) from exc
    return scratch, dict(evidence["identity"])


def _verify_model_staging(scratch: Path, root_identity: Mapping[str, Any]) -> None:
    from ._host_scoped_provider import verify_private_path_security

    verify_private_path_security(scratch, directory=True, expected_identity=dict(root_identity))


def _private_saved_file(source: Path) -> dict[str, Any]:
    """Authenticate the Worker-created regular file inside verified staging."""
    from ._host_scoped_provider import verify_private_path_security

    if os.name != "nt":
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ExecutionContractError("ACCESS_VIOLATION", "private model save is not a single-link regular file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    return dict(verify_private_path_security(source, directory=False)["identity"])


def _model_failure_receipt(source: Path, root_identity: Mapping[str, Any], payload: dict[str, Any]) -> dict[str, str]:
    """Report a receipt only after a verified write, preserving the original failure."""
    scratch = source.parent
    try:
        # The Worker may have failed before the first post-dispatch check.
        _verify_model_staging(scratch, root_identity)
        if source.is_file():
            try:
                from ._artifact_store import _hash_regular_artifact
                digest, identity = _hash_regular_artifact(source)
                payload["retained_mph"] = {"path": str(source), "sha256": digest, "size_bytes": identity["size"]}
            except Exception as readback_exc:
                payload["retained_mph"] = {"path": str(source), "state": "UNKNOWN",
                                           "cause_type": type(readback_exc).__name__}
        # Hashing a large MPH can take time. Recheck before creating a file.
        _verify_model_staging(scratch, root_identity)
        receipt_path = scratch / "failure_receipt.json"
        with receipt_path.open("xb") as handle:
            handle.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except Exception as exc:
        return {"failure_receipt_error": getattr(exc, "code", type(exc).__name__)}
    return {"recovery_directory": str(scratch), "failure_receipt": str(receipt_path)}


def _hash_named_in_directory(directory_fd: int, name: str) -> tuple[str, dict[str, int]]:
    """Hash and verify a name without reopening the project pathname."""
    fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ExecutionContractError("ACCESS_VIOLATION", "overwrite readback is not a single-link regular file")
        digest, size, after = _hash_open_handle(fd)
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        fields = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if fields(before) != fields(after) or fields(before) != fields(named):
            raise ExecutionContractError("ARTIFACT_CHANGED", "overwrite readback changed while hashing")
        return digest, {"device": int(before.st_dev), "inode": int(before.st_ino), "size": int(size)}
    finally:
        os.close(fd)


def _remove_clone_source(context: Mapping[str, Any], name: str, identity: Mapping[str, Any]) -> None:
    """Remove only the clone staging inode from the admitted root object."""
    binding = context.get("project_root_binding")
    api = getattr(binding, "_api", None)
    if api is not None:
        from ._windows_model_publish import _open_existing_delete_handle
        handle = _open_existing_delete_handle(api, binding._handles[-1], name)
        try:
            actual = api.source_fingerprint(handle)
            if tuple(actual[0]) != (identity["device"], identity["inode"]):
                raise ExecutionContractError("ARTIFACT_CHANGED", "clone staging identity changed before cleanup")
            api.delete_owned(handle)
        finally:
            api.close(handle)
        return
    fd = os.dup(binding._fd) if binding is not None else os.open(
        context["project_root"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(current.st_mode)
                or (current.st_dev, current.st_ino) != (identity["device"], identity["inode"])):
            raise ExecutionContractError("ARTIFACT_CHANGED", "clone staging identity changed before cleanup")
        os.unlink(name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def _register_saved_model(context: Mapping[str, Any], relative_path: str, *, sha256: str, size: int,
                          _borrow_source=None) -> dict[str, Any]:
    from ._artifact_store import register_project_artifact
    admitted_root_binding = context.get("project_root_binding")
    expected_project_identity = getattr(admitted_root_binding, "identity", None)
    existing = context["operation_store"].get_metadata("artifacts", sha256)
    if existing is not None:
        expected = {
            "schema_version": 2, "artifact_id": sha256, "sha256": sha256,
            "size": size, "project_id": str(context["project_id"]),
            "host_identity": str(context["host_identity"]),
            "engine_host_identity": str(context["engine_host_identity"]),
            "role": MODEL_SAVE_ROLE, "classification": "project_local",
            "artifact_type": MODEL_SAVE_FORMAT, "format_version": "comsol-mph-savecopy/1",
        }
        if not isinstance(existing, Mapping) or any(existing.get(key) != value for key, value in expected.items()):
            raise PreWriteRefusal("ARTIFACT_REGISTRATION_CONFLICT", "saved MPH bytes conflict with an existing project artifact identity")
        if admitted_root_binding is None:
            resolved = _resolve_registered(context, sha256)
            if resolved.get("sha256") != sha256 or resolved.get("size") != size:
                raise PreWriteRefusal("ARTIFACT_HASH_MISMATCH", "existing saved MPH registration failed exact content readback")
        else:
            from ._artifact_store import (
                _capture_project_artifact_identity, _pinned_record_identity,
                local_artifact_host_identity, local_engine_host_identity,
            )
            try:
                raw_ref = context.get("model_ref")
                ref_server_id = raw_ref.get("server_instance_id") if isinstance(raw_ref, Mapping) else None
                service = context.get("execution_service")
                server_id = ref_server_id or getattr(getattr(service, "ledger", None), "server_instance_id", None)
                if not isinstance(server_id, str) or not server_id:
                    raise ExecutionContractError(
                        "MANAGED_CONTEXT_REQUIRED",
                        "registered artifact resolution lacks the attached server identity",
                    )
                project_id = context["project_id"]
                if not isinstance(project_id, str) or not project_id.strip():
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "a project_id is required to resolve an artifact")
                if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
                    raise ExecutionContractError(
                        "ARTIFACT_NOT_FOUND",
                        "artifact_id must be a registered lowercase SHA-256 identifier",
                    )
                root_identity = _bound_project_root_identity(context, admitted_root_binding)
                if (type(existing.get("schema_version")) is not int or existing.get("schema_version") != 2
                        or existing.get("project_id") != project_id
                        or existing.get("project_root_identity") != root_identity
                        or existing.get("host_identity") != local_artifact_host_identity()
                        or existing.get("engine_host_identity") != local_engine_host_identity(context["backend"].endpoint_key)):
                    raise ExecutionContractError(
                        "ARTIFACT_SCOPE_MISMATCH",
                        "artifact registration belongs to a different project or host",
                    )
                relative = existing.get("path")
                if not isinstance(relative, str) or not relative:
                    raise ExecutionContractError(
                        "ARTIFACT_IDENTITY_MISMATCH", "registered project artifact path must be relative",
                    )
                portable_path = PurePosixPath(relative)
                if portable_path.is_absolute() or portable_path.as_posix() != relative:
                    raise ExecutionContractError(
                        "ARTIFACT_IDENTITY_MISMATCH",
                        "registered project artifact path is not canonical relative POSIX syntax",
                    )
                if any(part in {"", ".", ".."} for part in portable_path.parts):
                    raise ExecutionContractError(
                        "ARTIFACT_IDENTITY_MISMATCH", "registered project artifact path contains traversal",
                    )
                if len(portable_path.parts) != 3 or portable_path.parts[:2] != ("g2_artifacts", "registered"):
                    raise ExecutionContractError(
                        "ARTIFACT_IDENTITY_MISMATCH",
                        "registered artifact path is outside the managed content-addressed directory",
                    )
                if re.fullmatch(re.escape(sha256) + r"(?:\.[a-z0-9]{1,16})?", portable_path.name) is None:
                    raise ExecutionContractError(
                        "ARTIFACT_IDENTITY_MISMATCH", "registered artifact filename does not match its content address",
                    )

                identity, registered_digest = _capture_project_artifact_identity(
                    admitted_root_binding, tuple(portable_path.parts),
                )
                if registered_digest != sha256:
                    raise ExecutionContractError(
                        "ARTIFACT_HASH_MISMATCH", "registered artifact bytes no longer match artifact_id",
                    )
                observed_identity = _pinned_record_identity(admitted_root_binding, identity)
                recorded_size = existing.get("size")
                if recorded_size is not None and (
                        isinstance(recorded_size, bool) or recorded_size != observed_identity["size"]):
                    raise ExecutionContractError("ARTIFACT_IDENTITY_MISMATCH", "registered artifact size changed")
                recorded_identity = existing.get("file_identity")
                if recorded_identity is not None and (
                        not isinstance(recorded_identity, Mapping)
                        or any(recorded_identity.get(key) != value for key, value in observed_identity.items())):
                    raise ExecutionContractError("ARTIFACT_IDENTITY_MISMATCH", "registered artifact file identity changed")
                if observed_identity["size"] != size:
                    raise ExecutionContractError(
                        "ARTIFACT_HASH_MISMATCH",
                        "existing saved MPH registration failed exact content readback",
                    )
            except ExecutionContractError as exc:
                raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
        return dict(existing)
    return register_project_artifact(
        context["project_root"], context["operation_store"], relative_path,
        project_id=str(context["project_id"]), role=MODEL_SAVE_ROLE, classification="project_local",
        host_identity=str(context["host_identity"]), engine_host_identity=str(context["engine_host_identity"]),
        request_id=str(context["request_id"]), registering_operation_id=str(context["operation_id"]),
        artifact_type=MODEL_SAVE_FORMAT, format_version="comsol-mph-savecopy/1",
        provenance_fields={"source_model_ref": context["model_ref"],
                           "source_revision": context["source_revision"], "size_bytes": size},
        project_root_binding=admitted_root_binding,
        expected_project_identity=expected_project_identity,
        **({"_borrow_source": _borrow_source} if _borrow_source is not None else {}),
    )


_LOAD_LINEAGE_FIELDS = ("load_operation", "load_operation_id", "load_artifact_id", "load_sha256", "load_size_bytes")

_BASELINE_ROW_FIELDS = {"schema", "state", "model_ref", "project_id", "revision", "saved_revision",
                        "source_model_revision", "artifact_id", "sha256", "size_bytes", "operation",
                        "operation_id"}


def _load_lineage_valid(lineage: Any) -> bool:
    """Strict shape check for the append-only load origin inside a saved baseline.

    The lineage is written once from a public model.load whose operation receipt has
    already been verified successful, and afterwards only inherited unchanged after
    _record_saved_baseline revalidates the old row and its producer receipt.  A save,
    clone or rollback can never introduce it, and a malformed or tampered lineage
    never stands in as load evidence by itself.
    """
    if not isinstance(lineage, Mapping) or set(lineage) != set(_LOAD_LINEAGE_FIELDS):
        return False
    if lineage.get("load_operation") != "model.load":
        return False
    if not isinstance(lineage.get("load_operation_id"), str) or not lineage.get("load_operation_id"):
        return False
    artifact = lineage.get("load_artifact_id")
    if not isinstance(artifact, str) or _SHA256.fullmatch(artifact) is None:
        return False
    if lineage.get("load_sha256") != artifact:
        return False
    size = lineage.get("load_size_bytes")
    if type(size) is not int or size <= 0:
        return False
    return True


def _baseline_row_shape_ok(record: Mapping[str, Any], required: set) -> bool:
    """Accepted saved baseline shapes: the original v1 row, or a v2 row with lineage."""
    if record.get("schema") == MODEL_SAVED_BASELINE_SCHEMA:
        return set(record) == required
    if record.get("schema") == MODEL_SAVED_BASELINE_SCHEMA_V2:
        return set(record) == required | {"load_lineage"} and _load_lineage_valid(record.get("load_lineage"))
    return False


def _baseline_load_evidence(record: Any, model_ref: Mapping[str, Any], project_id: Any):
    """Normalize a full, exactly shaped baseline row into load evidence or None.

    A v2 row contributes its append-only load_lineage; a v1 row only when its own
    operation was model.load.  The row must name the exact live ModelRef and project;
    missing, malformed, foreign or mixed-up rows never yield evidence.
    """
    if not isinstance(record, Mapping) or not _baseline_row_shape_ok(record, _BASELINE_ROW_FIELDS):
        return None
    if record.get("model_ref") != dict(model_ref):
        return None
    if str(record.get("project_id")) != str(project_id) or record.get("state") != "SAVED":
        return None
    if record.get("schema") == MODEL_SAVED_BASELINE_SCHEMA_V2 and _load_lineage_valid(record.get("load_lineage")):
        lineage = record["load_lineage"]
        return {"operation_id": lineage["load_operation_id"], "artifact_id": lineage["load_artifact_id"],
                "sha256": lineage["load_sha256"], "size_bytes": lineage["load_size_bytes"]}
    if record.get("schema") == MODEL_SAVED_BASELINE_SCHEMA and record.get("operation") == "model.load":
        artifact = record.get("artifact_id")
        if (not isinstance(artifact, str) or _SHA256.fullmatch(artifact) is None
                or record.get("sha256") != artifact or type(record.get("size_bytes")) is not int
                or record["size_bytes"] <= 0 or not isinstance(record.get("operation_id"), str)
                or not record.get("operation_id")):
            return None
        return {"operation_id": record["operation_id"], "artifact_id": artifact,
                "sha256": artifact, "size_bytes": record["size_bytes"]}
    return None


_LOAD_RECEIPT_PROVEN = "PROVEN"
_LOAD_RECEIPT_UNPROVEN = "UNPROVEN"
_LOAD_RECEIPT_UNREADABLE = "UNREADABLE"


_ATTR_BOUND = "BOUND"
_ATTR_NONE = "UNATTRIBUTED"
_ATTR_UNREADABLE = "ATTRIBUTION_UNREADABLE"


def _attributed_project(context: Mapping[str, Any]) -> tuple[str, str | None]:
    """Report the durable backend attribution of this exact live ModelRef as a tri-state.

    Returns (attribution, project).  BOUND means the backend names a project for this
    ModelRef, UNATTRIBUTED means it states that it holds no such binding, and
    ATTRIBUTION_UNREADABLE means the attribution read itself failed.  A failed read is not
    evidence that no binding exists, so a caller must not treat it like a proven absence;
    like any unreadable evidence it never authorizes anything on its own.
    """
    backend = context.get("backend")
    model_ref = context.get("model_ref")
    if backend is None or not isinstance(model_ref, Mapping):
        return _ATTR_NONE, None
    binding_fn = getattr(backend, "model_project_binding", None)
    if not callable(binding_fn):
        return _ATTR_NONE, None
    try:
        binding = binding_fn(dict(model_ref))
    except Exception:
        return _ATTR_UNREADABLE, None
    if not isinstance(binding, Mapping) or binding.get("attribution") != "PROJECT_BOUND":
        return _ATTR_NONE, None
    project_id = binding.get("project_id")
    if project_id is None:
        return _ATTR_NONE, None
    return _ATTR_BOUND, str(project_id)


def _public_operation_body(record, action, project_id):
    """Read one canonical public action and its terminal, request-bound envelope."""
    if not isinstance(record, Mapping) or record.get("status") != "SUCCEEDED":
        return None
    meta, result = record.get("metadata"), record.get("result")
    if not isinstance(meta, Mapping) or not isinstance(result, Mapping) or result.get("success") is not True:
        return None
    outer = record.get("operation")
    request, reply = meta.get("execution"), result.get("execution")
    if (meta.get("operation") != outer or not isinstance(request, Mapping) or not isinstance(reply, Mapping)
            or request.get("project_id") != project_id or reply.get("project_id") != project_id
            or not isinstance(result.get("data"), Mapping)):
        return None
    for key in ("operation_id", "request_id", "idempotency_key", "request_hash"):
        if not record.get(key) or reply.get(key) != record[key]:
            return None
    if any(request.get(k) != record[k] for k in ("request_id", "idempotency_key")):
        return None
    body = meta.get("arguments")
    if outer in {"operation_call", "registry_call"}:
        if (not isinstance(body, Mapping) or set(body) != {"operation_id", "arguments"}
                or body["operation_id"] != action):
            return None
        body = body["arguments"]
    elif outer != action:
        return None
    return body if isinstance(body, Mapping) else None


def _public_load_matches(record, context, artifact_id):
    body = _public_operation_body(record, "model.load", context.get("project_id"))
    if (body is None or set(body) - {"artifact_id", "path_policy"}
            or body.get("artifact_id") != artifact_id
            or body.get("path_policy") not in (None, {}, {"mode": "registered_artifact"})):
        return False
    ref = context["model_ref"]
    request = record["metadata"]["execution"]
    reply, data = record["result"]["execution"], record["result"]["data"]
    return (isinstance(ref, Mapping) and bool(ref.get("session_id")) and bool(ref.get("model_tag"))
            and request.get("session_id") == reply.get("session_id") == ref["session_id"]
            and reply.get("model_ref") == data.get("model_ref") == ref
            and data.get("model_tag") == ref["model_tag"] and data.get("status") == "LOADED"
            and data.get("project_id") == context["project_id"]
            and data.get("artifact_id") == data.get("sha256") == artifact_id)


def _load_receipt_verification(context: Mapping[str, Any], evidence: Mapping[str, Any]) -> tuple[str, str]:
    """Classify one durable producer receipt as PROVEN, UNPROVEN or UNREADABLE.

    PROVEN requires the record to exist and be a SUCCEEDED model.load whose persisted
    result binds this exact ModelRef, artifact id, sha256 and size, and whose project is
    proved by the recorded execution envelope, by the persisted result (both the result
    data and the result execution envelope, which is where the public model.load leaves
    its project), or by the durable backend attribution of this exact ModelRef.  Visible
    project values that disagree with each other or with the calling project are refused,
    and no project value at all stays unproven unless that equivalent attribution binds it.
    A producer read that failed, or an attribution read that failed while it is the only
    project evidence, is reported as UNREADABLE so an already recorded inline origin is not
    treated as absent; UNREADABLE never authorizes anything on its own.
    """
    store = context.get("operation_store")
    if store is None or not isinstance(evidence, Mapping):
        return _LOAD_RECEIPT_UNPROVEN, "store_or_evidence_absent"
    try:
        operation = store.get_operation(evidence["operation_id"])
    except Exception as exc:
        return _LOAD_RECEIPT_UNREADABLE, "producer_read_failed:" + type(exc).__name__
    if not isinstance(operation, Mapping):
        return _LOAD_RECEIPT_UNPROVEN, "producer_record_absent"
    if operation.get("operation_id") != evidence["operation_id"]:
        return _LOAD_RECEIPT_UNPROVEN, "producer_operation_id_mismatch"
    if operation.get("operation") in {"operation_call", "registry_call"}:
        if not _public_load_matches(operation, context, evidence["artifact_id"]):
            return _LOAD_RECEIPT_UNPROVEN, "producer_wrapped_load_mismatch"
    elif operation.get("operation") != "model.load":
        return _LOAD_RECEIPT_UNPROVEN, "producer_not_model_load"
    if operation.get("status") != "SUCCEEDED":
        return _LOAD_RECEIPT_UNPROVEN, "producer_not_succeeded"
    result = operation.get("result")
    if not isinstance(result, Mapping) or result.get("success") is not True:
        return _LOAD_RECEIPT_UNPROVEN, "producer_result_unsuccessful"
    execution = result.get("execution")
    if not isinstance(execution, Mapping) or execution.get("operation_id") != evidence["operation_id"]:
        return _LOAD_RECEIPT_UNPROVEN, "producer_execution_binding_mismatch"
    data = result.get("data")
    if not isinstance(data, Mapping):
        return _LOAD_RECEIPT_UNPROVEN, "producer_result_data_absent"
    if data.get("model_ref") != dict(context.get("model_ref")):
        return _LOAD_RECEIPT_UNPROVEN, "producer_model_ref_mismatch"
    if data.get("artifact_id") != evidence["artifact_id"] or data.get("sha256") != evidence["sha256"]:
        return _LOAD_RECEIPT_UNPROVEN, "producer_artifact_mismatch"
    if data.get("size_bytes") != evidence["size_bytes"]:
        return _LOAD_RECEIPT_UNPROVEN, "producer_size_mismatch"
    current_project = str(context.get("project_id"))
    recorded: list[str] = []
    metadata = operation.get("metadata")
    if isinstance(metadata, Mapping) and isinstance(metadata.get("execution"), Mapping):
        if metadata["execution"].get("project_id") is not None:
            recorded.append(str(metadata["execution"].get("project_id")))
    if data.get("project_id") is not None:
        recorded.append(str(data.get("project_id")))
    if execution.get("project_id") is not None:
        recorded.append(str(execution.get("project_id")))
    if any(value != current_project for value in recorded):
        return _LOAD_RECEIPT_UNPROVEN, "project_binding_mismatch"
    if not recorded:
        attribution, attributed = _attributed_project(context)
        if attribution == _ATTR_UNREADABLE:
            return _LOAD_RECEIPT_UNREADABLE, "project_attribution_unreadable"
        if attributed is None:
            return _LOAD_RECEIPT_UNPROVEN, "project_binding_absent"
        if attributed != current_project:
            return _LOAD_RECEIPT_UNPROVEN, "project_binding_mismatch"
    return _LOAD_RECEIPT_PROVEN, ""


def _load_receipt_proven(context: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    """True only when the durable receipt proves the load outright."""
    return _load_receipt_verification(context, evidence)[0] == _LOAD_RECEIPT_PROVEN


def _saved_baseline_key(model_ref: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(model_ref), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "managed-model-saved-baseline:" + hashlib.sha256(encoded).hexdigest()


def _record_saved_baseline(
    context: Mapping[str, Any], *, model_ref: Mapping[str, Any], state: str,
    saved_revision: int, operation: str, artifact_id: str | None = None,
    sha256: str | None = None, size_bytes: int | None = None,
    source_model_revision: int | None = None, prior_baseline: Any = None,
) -> dict[str, Any]:
    """Persist the saved-state boundary against this exact live ModelRef.

    This row lives in OperationStore's existing revisions table and is keyed
    by the full ModelRef digest. It records saved provenance only; it never
    revives a Worker binding after reconnect or restart.
    """
    _require_context(context, "operation_store", "project_id", "operation_id")
    if state not in {"SAVED", "UNSAVED"} or type(saved_revision) is not int or saved_revision < 0:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline state or revision is invalid")
    if state == "SAVED":
        if (not isinstance(artifact_id, str) or _SHA256.fullmatch(artifact_id) is None
                or sha256 != artifact_id or type(size_bytes) is not int or size_bytes <= 0
                or type(source_model_revision) is not int or source_model_revision < 0):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline artifact identity is incomplete")
    elif any(value is not None for value in (artifact_id, sha256, size_bytes, source_model_revision)):
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "unsaved baseline cannot name an artifact or source revision")
    row = {
        "schema": MODEL_SAVED_BASELINE_SCHEMA,
        "state": state,
        "model_ref": dict(model_ref),
        "project_id": str(context["project_id"]),
        "revision": saved_revision,
        "saved_revision": saved_revision,
        "source_model_revision": source_model_revision,
        "artifact_id": artifact_id,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "operation": operation,
        "operation_id": str(context["operation_id"]),
    }
    # Append-only load origin.  A public model.load records it once, backed by the
    # durable successful producer receipt it just completed.  Later rewrites of the same
    # exact ModelRef may only inherit an old row that itself passes the exact ModelRef,
    # project and full-shape checks and whose recorded load receipt is revalidated here.
    # A row that is foreign, malformed or whose producer is provably absent, failed or
    # inconsistent is never carried forward.  A producer read that only failed, as opposed
    # to a producer that is shown to be invalid, keeps the existing inline origin so a
    # storage outage cannot silently erase a provenance that was already recorded; such an
    # origin never authorizes an overwrite, because every overwrite path re-runs
    # _load_receipt_verification and requires a PROVEN result.
    prior = prior_baseline if isinstance(prior_baseline, Mapping) else None
    if prior_baseline is None:
        try:
            prior_read = context["operation_store"].get_metadata("revisions", _saved_baseline_key(model_ref))
        except Exception:
            prior_read = None
        prior = prior_read if isinstance(prior_read, Mapping) else None
    evidence = None
    if isinstance(prior, Mapping):
        evidence = _baseline_load_evidence(prior, model_ref, context.get("project_id"))
        if evidence is not None:
            verification, _reason = _load_receipt_verification(context, evidence)
            if verification != _LOAD_RECEIPT_PROVEN and verification != _LOAD_RECEIPT_UNREADABLE:
                evidence = None
    if evidence is None and operation == "model.load" and prior is None:
        evidence = {"operation_id": str(context["operation_id"]), "artifact_id": str(artifact_id),
                    "sha256": str(sha256), "size_bytes": int(size_bytes)}
    if evidence is not None:
        row["schema"] = MODEL_SAVED_BASELINE_SCHEMA_V2
        row["load_lineage"] = {"load_operation": "model.load", "load_operation_id": evidence["operation_id"],
                               "load_artifact_id": evidence["artifact_id"], "load_sha256": evidence["sha256"],
                               "load_size_bytes": evidence["size_bytes"]}
    try:
        context["operation_store"].put_metadata("revisions", _saved_baseline_key(model_ref), row)
    except Exception as exc:
        raise ExecutionContractError("SAVED_STATE_UNKNOWN", "saved model baseline could not be persisted",
                                     stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                       "safe_retry": False}) from exc
    return row


def _saved_baseline(context: Mapping[str, Any], model_ref: Mapping[str, Any], current_revision: int) -> dict[str, Any]:
    """Validate durable saved-state provenance and resolve its registered MPH."""
    store = context.get("operation_store")
    if store is None:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "close cannot inspect durable saved-state provenance")
    try:
        record = store.get_metadata("revisions", _saved_baseline_key(model_ref))
    except Exception as exc:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "close cannot read durable saved-state provenance",
                              details={"cause_type": type(exc).__name__}) from exc
    required = _BASELINE_ROW_FIELDS
    if (not isinstance(record, Mapping) or not _baseline_row_shape_ok(record, required)
            or record.get("model_ref") != dict(model_ref)
            or record.get("project_id") != context.get("project_id")
            or type(record.get("revision")) is not int
            or type(record.get("saved_revision")) is not int
            or record.get("revision") != record.get("saved_revision")
            or record.get("saved_revision") < 0
            or record.get("state") not in {"SAVED", "UNSAVED"}
            or not isinstance(record.get("operation_id"), str) or not record.get("operation_id")):
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "exact ModelRef has no valid durable saved-state baseline")
    artifact = None
    if record["state"] == "UNSAVED":
        if (record.get("operation") != "model.create" or record.get("saved_revision") != 0
                or any(record.get(name) is not None for name in ("artifact_id", "sha256", "size_bytes", "source_model_revision"))):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "unsaved baseline record has an invalid source")
    else:
        if (record.get("operation") not in {"model.load", "model.save", "model.clone"}
                or not isinstance(record.get("artifact_id"), str)
                or _SHA256.fullmatch(record["artifact_id"]) is None
                or record.get("sha256") != record.get("artifact_id")
                or type(record.get("size_bytes")) is not int or record["size_bytes"] <= 0
                or type(record.get("source_model_revision")) is not int
                or record["source_model_revision"] < 0):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline record has an invalid artifact identity")
        artifact_record = store.get_metadata("artifacts", record["artifact_id"])
        if not isinstance(artifact_record, Mapping):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline artifact registration is missing")
        try:
            resolved = _resolve_registered(context, record["artifact_id"])
        except ExecutionContractError as exc:
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline artifact no longer resolves",
                                  details={"cause_code": exc.code}) from exc
        if (resolved.get("sha256") != record["sha256"] or resolved.get("size") != record["size_bytes"]
                or artifact_record.get("sha256") != record["sha256"]):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline artifact hash or size changed")
        artifact = {"artifact_id": record["artifact_id"], "sha256": record["sha256"],
                    "size_bytes": record["size_bytes"]}
    try:
        operation = store.get_operation(record["operation_id"])
    except Exception as exc:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline operation cannot be read",
                              details={"cause_type": type(exc).__name__}) from exc
    producer = operation.get("operation") if isinstance(operation, Mapping) else None
    if producer in ("operation_call", "registry_call"):
        # The public MCP gateway persists the outer dispatcher name. Bind its
        # canonical inner action and the exact authorized project/session.
        meta = operation.get("metadata")
        envelope = meta.get("arguments") if isinstance(meta, Mapping) else None
        scope = meta.get("execution") if isinstance(meta, Mapping) else None
        if (not isinstance(envelope, Mapping) or not isinstance(scope, Mapping)
                or meta.get("operation") != producer
                or scope.get("project_id") != context["project_id"]
                or scope.get("session_id") != model_ref["session_id"]
                or not isinstance(envelope.get("arguments"), Mapping)):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline gateway scope is unverified")
        producer = envelope.get("operation_id")
    if (not isinstance(operation, Mapping) or operation.get("operation_id") != record["operation_id"]
            or producer != record["operation"] or operation.get("status") != "SUCCEEDED"):
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "saved baseline lacks a durable successful producer operation")
    result = operation.get("result")
    execution = result.get("execution") if isinstance(result, Mapping) else None
    data = result.get("data") if isinstance(result, Mapping) else None
    if (not isinstance(result, Mapping) or result.get("success") is not True
            or not isinstance(execution, Mapping)
            or execution.get("operation_id") != record["operation_id"]
            or not isinstance(data, Mapping) or data.get("model_ref") != dict(model_ref)):
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "baseline producer result does not bind the exact ModelRef")
    if record["state"] == "SAVED":
        if (data.get("artifact_id") != record["artifact_id"]
                or data.get("sha256") != record["sha256"]
                or data.get("size_bytes") != record["size_bytes"]):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "baseline producer result does not bind its saved artifact")
        if record["operation"] == "model.save" and data.get("source_revision") != record.get("source_model_revision"):
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "save producer result differs from its source revision")
        if record["operation"] == "model.clone" and data.get("source_model_ref") is None:
            raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "clone producer result does not bind its source ModelRef")
    return {"state": record["state"], "saved_revision": record["saved_revision"],
            "source_model_revision": record["source_model_revision"], "artifact": artifact,
            "operation_id": record["operation_id"], "operation": record["operation"],
            "revision_matches": record["saved_revision"] == current_revision}


def _owned_tags(context: Mapping[str, Any]) -> set[str] | None:
    runtime = context.get("session_context")
    tags = getattr(runtime, "owned_model_tags", None)
    return tags if isinstance(tags, set) else None


def _bind_created_model(worker: Any, tag: str, context: Mapping[str, Any], *, operation: str) -> dict[str, Any]:
    """Bind a newly created tag and persist its project identity; never adopt."""
    service, backend = context.get("execution_service"), context.get("backend")
    if service is None or backend is None:
        raise PreWriteRefusal("MANAGED_CONTEXT_REQUIRED", "model creation requires the active service and backend")
    tags = [str(value) for value in worker.client().tags()]
    if tag not in tags:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"{operation} returned a tag that is absent from ModelUtil.tags()",
                                     stage="post_dispatch", details={"tag": tag, "safe_retry": False})
    owned = _owned_tags(context)
    if owned is not None:
        owned.add(tag)
    try:
        metadata = service.bind_model(tag, ownership="mcp_owned")
        ref = metadata.get("execution", {}).get("model_ref")
        if not isinstance(ref, Mapping):
            raise RuntimeError("bind_model returned no ModelRef")
        backend._bind_model_project(ref, context["project_id"])
        backend.persist()
        return dict(ref)
    except Exception as exc:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "new model exists but its ModelRef/project binding did not verify",
                                     stage="post_dispatch", details={"tag": tag, "cause_type": type(exc).__name__,
                                                                      "safe_retry": False}) from exc


# A tags read failure cannot show which request its transport stage belongs to.
# ``PersistentJavaWorker._raise_if_operation_unknown`` re-raises the first UNKNOWN
# already latched for the operation (_java_worker.py:2711-2743) at the top of
# every submit (:2788-2793), before the current frame is serialized or written
# (:2412-2437), and ``transport_stage`` only ever records how far some submit got
# locally - ``reply_read`` means a local write and flush returned, not that the
# Worker received, parsed or ran a frame.  Nothing at this layer binds such a
# stage to the current tags call, so this route declares no dispatch stage for it.
def _tags_read_failure(exc: Exception) -> ExecutionContractError:
    """Publish a ModelUtil.tags() read failure without an unbound stage claim.

    An ``ExecutionContractError`` already carries a lower layer's judgement, so an
    explicit refusal - including a proven pre-dispatch refusal with its retry bit -
    is published exactly as raised.  A cause that certifies an unresolved Worker
    request keeps that uncertainty and the conservative ``safe_retry=false``, but
    names no stage, because the cause's own transport stage cannot be authenticated
    as belonging to this request.  The unbound evidence is still carried, under
    keys that say it is unbound, so a later query of the original request stays
    possible.  A cause with no uncertainty certification keeps the transport-shaped
    refusal and also declares no stage.  A missing stage is fail-closed for the
    managed backend, so the durable job state stays UNKNOWN instead of inventing
    a proven pre-write or post-write fact.
    """
    if isinstance(exc, ExecutionContractError):
        return exc
    details: dict[str, Any] = {"cause_type": type(exc).__name__, "stage_evidence": "unbound"}
    reply = getattr(exc, "reply", None)
    if isinstance(reply, Mapping):
        for key in ("transport_stage", "reason", "request_id"):
            value = reply.get(key)
            if isinstance(value, str) and value:
                details["unattributed_" + key] = value
    certified = (getattr(exc, "execution_state_unknown", False) is True
                 or (isinstance(reply, Mapping)
                     and (reply.get("execution_state_unknown") is True
                          or reply.get("status") == "UNKNOWN")))
    if certified:
        return ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            "ModelUtil.tags() outcome is unknown and this request was not attested as dispatched",
            details=details)
    return ExecutionContractError("ENGINE_UNRESPONSIVE", "ModelUtil.tags() could not be read", details=details)


def list_models(worker: Any, _model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, set())
    _require_context(context, "execution_service", "backend", "project_id")
    service, backend = context["execution_service"], context["backend"]
    try:
        tags = worker.client().tags()
    except Exception as exc:
        raise _tags_read_failure(exc) from exc
    if not isinstance(tags, (list, tuple)):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "ModelUtil.tags() returned an invalid shape", stage="post_dispatch")
    rows = []
    for raw_tag in tags:
        tag = str(raw_tag)
        state = service.ledger._models.get(tag)
        ref = None
        ownership = "foreign"
        project_binding = {"attribution": "UNATTRIBUTED", "project_id": None}
        if state is not None and not state.retired:
            ref = state.ref.as_dict()
            ownership = service.ledger.model_ownership.get(tag, "user_owned")
            project_binding = backend.model_project_binding(ref)
        rows.append({"model_tag": tag, "managed": ref is not None, "ownership": ownership,
                     "model_ref": ref, "project_binding": project_binding})
    rows.sort(key=lambda row: row["model_tag"])
    return {"status": "SUCCEEDED", "models": rows, "count": len(rows), "adopted": False}


def create_model(worker: Any, _model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"label", "dimension"})
    _require_context(context, "project_id", "execution_service", "backend", "operation_id")
    label = body.get("label")
    dimension = body.get("dimension")
    if not isinstance(label, str) or not label.strip() or len(label) > 256:
        raise PreWriteRefusal("INVALID_REQUEST", "label must be a nonempty string of at most 256 characters")
    if dimension is not None and (isinstance(dimension, bool) or not isinstance(dimension, int) or dimension not in {1, 2, 3}):
        raise PreWriteRefusal("INVALID_REQUEST", "dimension must be 1, 2, or 3")
    before = {str(tag) for tag in worker.client().tags()}
    try:
        model = worker.client().create(label.strip())
        tag = str(model.java.tag())
        if dimension is not None:
            java = model.java
            java.component().create("comp1", True)
            java.component("comp1").geom().create("geom1", dimension)
        after = {str(item) for item in worker.client().tags()}
    except Exception as exc:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.create was dispatched; preserve the Worker and inspect tags",
                                     stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                      "safe_retry": False}) from exc
    if tag in before or tag not in after or len(after - before) != 1:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.create did not establish exactly one new tag",
                                     stage="post_dispatch", details={"new_tags": sorted(after - before), "safe_retry": False})
    ref = _bind_created_model(worker, tag, context, operation="model.create")
    _record_saved_baseline(context, model_ref=ref, state="UNSAVED", saved_revision=0,
                           operation="model.create")
    return {"status": "CREATED", "model_tag": tag, "model_ref": ref, "label": label.strip(),
            "dimension": dimension, "ownership": "mcp_owned", "project_id": context["project_id"]}


def load_model(worker: Any, _model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"artifact_id", "path_policy"})
    _require_context(context, "project_root", "project_id", "operation_store", "backend", "execution_service",
                     "host_identity", "engine_host_identity", "operation_id", "request_id")
    if body.get("path_policy") not in (None, {}, {"mode": "registered_artifact"}):
        raise PreWriteRefusal("INVALID_REQUEST", "model.load path_policy only permits a registered artifact")
    resolved = _resolve_registered(context, body.get("artifact_id"))
    record = context["operation_store"].get_metadata("artifacts", resolved["artifact_id"])
    _validate_loadable_mph(record, resolved, context)
    before = {str(tag) for tag in worker.client().tags()}
    try:
        model = worker.client().load(str(resolved["path"]))
        tag = str(model.java.tag())
        after = {str(item) for item in worker.client().tags()}
    except Exception as exc:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.load was dispatched; preserve registered artifact and inspect Worker tags",
                                     stage="post_dispatch", details={"artifact_id": resolved["artifact_id"],
                                                                      "cause_type": type(exc).__name__, "safe_retry": False}) from exc
    if tag in before or tag not in after or len(after - before) != 1:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.load did not establish exactly one new tag",
                                     stage="post_dispatch", details={"new_tags": sorted(after - before), "safe_retry": False})
    ref = _bind_created_model(worker, tag, context, operation="model.load")
    _record_saved_baseline(context, model_ref=ref, state="SAVED", saved_revision=0,
                           source_model_revision=0, operation="model.load",
                           artifact_id=str(resolved["artifact_id"]), sha256=str(resolved["sha256"]),
                           size_bytes=int(resolved["size"]))
    return {"status": "LOADED", "model_tag": tag, "model_ref": ref,
            "artifact_id": resolved["artifact_id"], "sha256": resolved["sha256"],
            "size_bytes": resolved["size"], "ownership": "mcp_owned", "project_id": context["project_id"]}


def _validate_loadable_mph(record: Any, resolved: Mapping[str, Any], context: Mapping[str, Any]) -> None:
    """Admit a pinned registered MPH without treating arbitrary paths as input.

    ``artifact.register`` predates typed media metadata, so a registered .mph
    may have no ``artifact_type``/``format_version``.  In that case the pinned
    project-local registration, canonical source suffix, and bounded safe MPH
    ZIP structure are the format evidence.  If metadata is present, it must
    agree with the MPH format.  The Worker load/readback remains the final
    native-format check.
    """
    if not isinstance(record, Mapping) or record.get("schema_version") != 2:
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "model.load requires a schema-v2 registered artifact")
    if (record.get("project_id") != context.get("project_id")
            or record.get("classification") != "project_local"):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "model.load requires a project-local registered artifact")
    if record.get("role") == "model_package":
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "model.load accepts registered MPH files; model packages require explicit extraction")
    provenance = record.get("provenance")
    if not isinstance(provenance, Mapping):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "registered model artifact has no source provenance")
    source_path = provenance.get("source_project_relative_path")
    registered_path = record.get("path")
    if (not isinstance(source_path, str) or not source_path.lower().endswith(".mph")
            or not isinstance(registered_path, str) or not registered_path.lower().endswith(".mph")
            or Path(source_path).is_absolute() or any(part in {"", ".", ".."} for part in Path(source_path).parts)):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "model.load requires a canonical project-local .mph registration")
    if record.get("artifact_type") not in (None, MODEL_SAVE_FORMAT):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "registered artifact type is not COMSOL MPH")
    if record.get("format_version") not in (None, "comsol-mph-savecopy/1", "comsol-mph/1"):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "registered MPH format version is unsupported")
    if (record.get("sha256") != resolved.get("sha256")
            or record.get("artifact_id") != resolved.get("artifact_id")
            or record.get("size") != resolved.get("size")):
        raise PreWriteRefusal("ARTIFACT_IDENTITY_MISMATCH", "resolved registered MPH identity differs from its durable record")
    try:
        # Reuse the model-package MPH reader's bounded central-directory and
        # path/special-member checks.  No FileResource temporary path is read.
        from ._g3_model_delivery import _hash_embedded_resources
        _hash_embedded_resources(Path(resolved["path"]), ())
    except (PreWriteRefusal, ExecutionContractError) as exc:
        raise PreWriteRefusal("MODEL_FORMAT_UNVERIFIED", "registered .mph bytes are not a safely readable COMSOL MPH archive",
                              details={"cause_code": getattr(exc, "code", None)}) from exc


class _RegistrationConflict(Exception):
    """These bytes already have a durable row this save may neither reuse nor replace."""

    def __init__(self, artifact_id: str, reason: str) -> None:
        super().__init__(f"existing artifact registration is not reusable: {reason}")
        self.artifact_id = artifact_id
        self.reason = reason


def _model_ref_lineage_matches(source_ref: Any, current_ref: Any) -> bool:
    """True when both ModelRefs name the same live model on the same engine instance."""
    if not isinstance(source_ref, Mapping) or not isinstance(current_ref, Mapping):
        return False
    return all(source_ref.get(field) is not None and source_ref.get(field) == current_ref.get(field)
               for field in ("server_instance_id", "model_tag", "generation"))


def _durable_load_lineage_matches(context: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """True when a public, successful model.load receipt binds this ModelRef to this row.

    A reloaded model always receives a new model tag and ModelRef, so the strict
    server-instance/tag/generation comparison can never match the ModelRef that
    originally published the bytes.  The authority is the public entry's durable
    evidence: the baseline row keyed to this exact live ModelRef must be full-shaped
    and carry load evidence (v2 append-only lineage or an unbroken v1 load row), the
    referenced model.load operation must exist as a SUCCEEDED public receipt whose
    persisted result binds this exact ModelRef, artifact, sha256 and size, and the
    registered artifact row must still stand in this project, host, engine host, role
    and type with the same bytes as the target record.  Missing, failed, UNKNOWN,
    foreign or inconsistent records never authorize.
    """
    store = context.get("operation_store")
    if store is None or not isinstance(row, Mapping):
        return False
    try:
        base = store.get_metadata("revisions", _saved_baseline_key(context["model_ref"]))
    except Exception:
        return False
    evidence = _baseline_load_evidence(base, context["model_ref"], context.get("project_id"))
    if evidence is None:
        return False
    if not _load_receipt_proven(context, evidence):
        return False
    artifact_id = evidence["artifact_id"]
    if artifact_id != row.get("artifact_id") or artifact_id != row.get("sha256"):
        return False
    try:
        current = store.get_metadata("artifacts", artifact_id)
    except Exception:
        return False
    if not isinstance(current, Mapping) or current.get("schema_version") != 2:
        return False
    if (current.get("artifact_id") != artifact_id or current.get("sha256") != artifact_id
            or current.get("sha256") != row.get("sha256") or current.get("size") != row.get("size")):
        return False
    if (str(current.get("project_id")) != str(context.get("project_id"))
            or current.get("host_identity") != str(context.get("host_identity"))
            or current.get("engine_host_identity") != str(context.get("engine_host_identity"))):
        return False
    if (current.get("role") != MODEL_SAVE_ROLE or current.get("classification") != "project_local"
            or current.get("artifact_type") != MODEL_SAVE_FORMAT
            or current.get("format_version") != "comsol-mph-savecopy/1"):
        return False
    if current.get("size") != evidence["size_bytes"]:
        return False
    binding = context.get("project_root_binding")
    if binding is not None:
        try:
            root_identity = _bound_project_root_identity(context, binding)
        except ExecutionContractError:
            return False
        if current.get("project_root_identity") != root_identity:
            return False
    return True


def _assert_registered_target_lineage(context: Mapping[str, Any], record: Mapping[str, Any]) -> None:
    """Prove the registered bytes came from the model that wants to replace them.

    Matching project, relative path, role and current digest shows that some owned
    saved_model sits at this destination.  On its own that does not show that the
    model issuing this save produced those bytes, and project write permission is not
    permission for any model to replace any target.  The durable registration records
    the ModelRef that published the artifact, so the live model must be the same model
    on the same engine server instance: same server instance, same model tag and same
    model generation.  A different session_id is allowed because the same live model
    can be admitted through another session.  Otherwise the live model may stand for
    the publisher only when the public successful model.load receipt chain proves it
    opened exactly these registered bytes.  A registration that records no source
    model provenance is refused unless that verified load receipt chain exists; byte
    or project equality alone never authorizes a replacement.
    """
    provenance = record.get("provenance") if isinstance(record.get("provenance"), Mapping) else None
    source_ref = provenance.get("source_model_ref") if isinstance(provenance, Mapping) else None
    current_ref = context.get("model_ref")
    if isinstance(source_ref, Mapping) and isinstance(current_ref, Mapping):
        for field in ("server_instance_id", "model_tag", "generation"):
            if source_ref.get(field) != current_ref.get(field):
                if _durable_load_lineage_matches(context, record):
                    return
                raise PreWriteRefusal(
                    "OVERWRITE_MODEL_LINEAGE_UNPROVEN",
                    "the registered saved_model at this destination was produced by a "
                    "different model, so replacing it is not authorized",
                    details={"mismatched_field": field,
                             "registered_model": str(source_ref.get(field)),
                             "saving_model": str(current_ref.get(field))})
        return
    # Older project registrations may legitimately carry no source model reference.
    # Absence is never an authorization on its own, but a live model holding a public
    # successful load receipt for exactly these registered bytes may still save back.
    if _durable_load_lineage_matches(context, record):
        return
    raise PreWriteRefusal("OVERWRITE_MODEL_PROVENANCE_ABSENT",
                          "the registered saved_model does not record the model that produced it "
                          "and no verified successful model.load receipt binds this live model to it")


def _registration_scope_matches(context: Mapping[str, Any], existing: Any, *,
                                sha256: str, size: int) -> tuple[bool, str]:
    """Whether an existing content-addressed row may stand for this save's bytes.

    The artifacts table is content-addressed and immutable, so identical bytes that
    are already registered inside this project, admitted root, host and engine scope
    are simply reused: the earlier row keeps its own request and operation provenance
    and is never rewritten.  A publication by a model other than the row's source
    model is legitimate for these bytes; its own durable successful save receipt is
    the publication basis, and content equality grants no overwrite authority over
    paths registered to other models.  Outside project, root, host or engine scope
    the row belongs to another principal, so it can be neither reused nor replaced
    and the caller must refuse.  A row that is not a schema-v2 project registration
    (for example a thin artifact row written by another subsystem) is not reusable
    here either.
    """
    if not isinstance(existing, Mapping):
        return False, "registration_row_unreadable"
    if type(existing.get("schema_version")) is not int or existing.get("schema_version") != 2:
        return False, "registration_row_not_schema_v2"
    if existing.get("artifact_id") != sha256 or existing.get("sha256") != sha256:
        return False, "registration_content_address_mismatch"
    if existing.get("size") != size:
        return False, "registration_size_mismatch"
    if existing.get("project_id") != str(context["project_id"]):
        return False, "registration_project_mismatch"
    if existing.get("host_identity") != str(context["host_identity"]):
        return False, "registration_host_mismatch"
    if existing.get("engine_host_identity") != str(context["engine_host_identity"]):
        return False, "registration_engine_host_mismatch"
    if (existing.get("role") != MODEL_SAVE_ROLE or existing.get("classification") != "project_local"
            or existing.get("artifact_type") != MODEL_SAVE_FORMAT
            or existing.get("format_version") != "comsol-mph-savecopy/1"):
        return False, "registration_role_or_type_mismatch"
    binding = context.get("project_root_binding")
    if binding is not None:
        try:
            root_identity = _bound_project_root_identity(context, binding)
        except ExecutionContractError:
            return False, "registration_project_root_unverifiable"
        if existing.get("project_root_identity") != root_identity:
            return False, "registration_project_root_mismatch"
    provenance = existing.get("provenance")
    if not isinstance(provenance, Mapping):
        return False, "registration_provenance_absent"
    if _model_ref_lineage_matches(provenance.get("source_model_ref"), context.get("model_ref")):
        return True, "reusable"
    if _durable_load_lineage_matches(context, existing):
        return True, "reusable_via_durable_load"
    return True, "reusable_content_registration"


def _assert_registration_reusable(context: Mapping[str, Any], *, sha256: str, size: int,
                                  destination: str) -> None:
    """Settle the registration outcome before the destination name is created.

    The candidate is hashed before it is published, so a content address whose
    durable row belongs to another scope is refused here, while the destination is
    still absent, instead of publishing the file and only then failing on
    registration and losing an otherwise completed save.
    """
    try:
        existing = context["operation_store"].get_metadata("artifacts", sha256)
    except Exception as exc:
        raise _RegistrationConflict(sha256, "registration_read_failed:" + type(exc).__name__) from exc
    if existing is None:
        return
    matches, reason = _registration_scope_matches(context, existing, sha256=sha256, size=size)
    if matches:
        return
    raise _RegistrationConflict(sha256, reason)


def _registered_overwrite_target(context: Mapping[str, Any], store: Any, target: Path,
                                 relative: str) -> tuple[dict[str, Any], str, dict[str, int]]:
    """Prove an existing destination is the exact saved_model previously published here."""
    from ._artifact_store import _capture_project_artifact_identity, _hash_regular_artifact, _pinned_record_identity

    try:
        binding = context.get("project_root_binding")
        if binding is None:
            target_digest, target_identity = _hash_regular_artifact(target)
        else:
            identity, target_digest = _capture_project_artifact_identity(binding, PurePosixPath(relative).parts)
            target_identity = _pinned_record_identity(binding, identity)
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
    candidates = []
    for row in context["operation_store"].list_metadata("artifacts"):
        provenance = row.get("provenance") if isinstance(row, Mapping) else None
        if (isinstance(provenance, Mapping)
                and provenance.get("source_project_relative_path") == relative
                and row.get("role") == MODEL_SAVE_ROLE
                and row.get("project_id") == context["project_id"]
                and row.get("sha256") == target_digest
                and provenance.get("source_sha256") == target_digest):
            candidates.append(dict(row))
    if len(candidates) != 1:
        raise PreWriteRefusal("OVERWRITE_UNSAFE", "destination bytes do not match one exact owned registered saved_model")
    record = candidates[0]
    if (record.get("schema_version") != 2 or record.get("artifact_id") != target_digest
            or record.get("classification") != "project_local"
            or record.get("artifact_type") != MODEL_SAVE_FORMAT
            or record.get("format_version") != "comsol-mph-savecopy/1"):
        raise PreWriteRefusal("OVERWRITE_UNSAFE", "registered overwrite target has incompatible metadata")
    if binding is None:
        resolved = _resolve_registered(context, target_digest)
    else:
        resolved = _register_saved_model(context, relative, sha256=target_digest, size=target_identity["size"])
    if (resolved.get("path") == relative
            or ((resolved.get("file_identity", {}).get("device"), resolved.get("file_identity", {}).get("inode"))
                == (target_identity.get("device"), target_identity.get("inode")))):
        raise PreWriteRefusal("OVERWRITE_UNSAFE", "destination aliases the immutable registered artifact")
    _assert_registered_target_lineage(context, record)
    if binding is not None:
        _require_bound_publication(context, binding, relative, target_digest, target_identity, record, identity)
    return record, target_digest, target_identity


def _registered_origin_proven(context, binding, scope, fingerprint, registration):
    """Only an original public registration plus a verified load can stand in for a save."""
    from ._artifact_store import _registered_source_witness

    provenance = registration["provenance"]
    witness = provenance.get("registered_source_witness")
    if not isinstance(witness, str) or "source_model_ref" in provenance:
        return False
    ledger = context["operation_store"]
    relative, digest = scope["relative_path"], scope["sha256"]
    project, root = scope["project_id"], scope["project_root_identity"]
    operation_id = provenance.get("registering_operation_id")
    op = ledger.get_operation(operation_id)
    body = _public_operation_body(op, "artifact.register", project)
    if (body is None or op["operation_id"] != operation_id or op["request_id"] != provenance.get("request_id")
            or body.get("path") != relative or body.get("project_id") != project
            or body.get("idempotency_key") != op["idempotency_key"]
            or registration.get("project_root_identity") != root
            or registration.get("path") == relative or registration.get("size") != fingerprint[2]):
        return False
    data = op["result"]["data"]
    if (data.get("reused") is not False or data.get("provenance") != provenance
            or any(data.get(k) != registration[k] for k in ("artifact_id", "sha256", "path", "size"))
            or any(body.get(k) != registration[k] or data.get(k) != registration[k]
                   for k in ("role", "classification", "artifact_type", "format_version"))):
        return False
    if witness != _registered_source_witness(binding, fingerprint, project, root, relative, digest, operation_id):
        raise PreWriteRefusal("TARGET_OBJECT_CHANGED", "the original registered source was replaced or changed")
    # A missing target row cannot erase a conflicting same-name or same-object publication.
    for prior in ledger.list_metadata("save_targets"):
        if ((prior.get("project_id") == project and prior.get("project_root_identity") == root
             and prior.get("relative_path") == relative)
                or (prior.get("device"), prior.get("inode")) == fingerprint[:2]):
            return False
    ref = context["model_ref"]
    evidence = _baseline_load_evidence(ledger.get_metadata("revisions", _saved_baseline_key(ref)), ref, project)
    return bool(evidence and _durable_load_lineage_matches(context, registration)
                and _public_load_matches(ledger.get_operation(evidence["operation_id"]), context, digest))


def _require_bound_publication(context, binding, relative, digest, identity, registration, fingerprint):
    """The registered copy proves content, never ownership of the destination."""
    ledger = context["operation_store"]
    scope = dict(project_id=context["project_id"],
                 project_root_identity=_bound_project_root_identity(context, binding),
                 relative_path=relative, sha256=digest)
    try:
        row = ledger.get_metadata("save_targets", _save_target_key(**scope))
        if row is None and _registered_origin_proven(context, binding, scope, fingerprint, registration):
            return
        if (not _save_target_evidence_row_ok(row, **scope, device=identity["device"], inode=identity["inode"])
                or row.get("requested_destination") != relative or row["size_bytes"] != identity["size"]):
            raise PreWriteRefusal("SAVE_EVIDENCE_UNAVAILABLE", "no matching destination publication")
        if not _save_row_object_matches(row, identity["device"], identity["inode"]):
            raise PreWriteRefusal("TARGET_OBJECT_CHANGED", "the published file object was replaced")
        if not _save_target_receipt_proven(
                ledger, operation_id=row["operation_id"], project_id=context["project_id"],
                sha256=digest, model_ref=row["model_ref"], relative_path=relative, target=row):
            raise PreWriteRefusal("SAVE_RECEIPT_UNPROVEN", "no successful public save proves this target")
    except PreWriteRefusal:
        raise
    except Exception as exc:
        raise PreWriteRefusal("SAVE_EVIDENCE_UNAVAILABLE", "destination evidence could not be read") from exc
    if not (_model_ref_lineage_matches(row["model_ref"], context["model_ref"])
            or _durable_load_lineage_matches(context, registration)):
        raise PreWriteRefusal("OVERWRITE_MODEL_LINEAGE_UNPROVEN", "the publication belongs to another model")


def _commit_admission_target(context: Mapping[str, Any], target: Path,
                             relative: str) -> tuple[dict[str, Any], str, dict[str, int]]:
    """Bind a managed commit's overwrite to the exact object its admission observed.

    A managed commit may publish on the persisted main-model name of its own project.
    Which destinations that covers is settled once, by the backend's project ladder,
    before this route runs.  Asking this route to re-derive the answer from saved_model
    registrations would add a second and narrower authorizer and refuse commit lanes the
    entry has always allowed, so this lane never asks who owns the bytes; it only refuses
    to replace something other than what the admission read.  The target is re-read
    through this request's own pinned root binding and any change of path, file object,
    size or digest stops the call before staging.  The record returned carries only the
    project-local path the journalled Windows lane needs for provenance; it is not a
    registration and is never treated as one.
    """
    from ._artifact_store import _capture_project_artifact_identity, _pinned_record_identity

    admission = context.get("managed_main_admission")
    if not isinstance(admission, Mapping):
        raise PreWriteRefusal(
            "MAIN_PUBLICATION_UNPROVEN",
            "a managed commit may only overwrite a target whose object and bytes its own "
            "pre-publication check observed, and this dispatch supplied no such admission")
    observed_sha = admission.get("sha256")
    observed_size = admission.get("size_bytes")
    observed_device = admission.get("device")
    observed_inode = admission.get("inode")
    if (admission.get("relative") != relative or not isinstance(observed_sha, str)
            or _SHA256.fullmatch(observed_sha) is None or type(observed_size) is not int
            or type(observed_device) is not int or type(observed_inode) is not int):
        raise PreWriteRefusal(
            "MAIN_PUBLICATION_UNPROVEN",
            "the target identity a managed commit observed is missing or inconsistent, "
            "so nothing is staged or published")
    binding = context.get("project_root_binding")
    if binding is None:
        raise PreWriteRefusal(
            "PROJECT_IDENTITY_REQUIRED",
            "a managed commit overwrite needs the pinned project root binding its target "
            "was read through")
    try:
        pinned, target_digest = _capture_project_artifact_identity(
            binding, PurePosixPath(relative).parts)
        target_identity = _pinned_record_identity(binding, pinned)
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
    if ((int(target_identity["device"]), int(target_identity["inode"]))
            != (int(observed_device), int(observed_inode))
            or target_digest != observed_sha
            or int(target_identity["size"]) != int(observed_size)):
        raise PreWriteRefusal(
            "TARGET_CHANGED_AFTER_CHECK",
            "the persisted main-model target is no longer the file object and bytes the "
            "managed commit admission checked, so nothing is staged or published",
            details={"destination": relative, "destination_side_effect": "none",
                     "engine_save_calls": 0})
    return {"path": relative}, target_digest, target_identity


def _hash_open_handle(file_descriptor: int) -> tuple[str, int, os.stat_result]:
    digest = hashlib.sha256()
    size = 0
    os.lseek(file_descriptor, 0, os.SEEK_SET)
    for block in iter(lambda: os.read(file_descriptor, 1024 * 1024), b""):
        size += len(block)
        digest.update(block)
    os.lseek(file_descriptor, 0, os.SEEK_SET)
    return digest.hexdigest(), size, os.fstat(file_descriptor)


def _exchange_names(directory_fd: int, first: str, second: str) -> None:
    """Atomically exchange two names relative to one already pinned directory."""
    if sys.platform == "darwin":
        exchange = getattr(ctypes.CDLL(None, use_errno=True), "renameatx_np", None)
        if exchange is None:
            raise OSError(errno.ENOTSUP, "atomic exchange is unavailable")
        exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        exchange.restype = ctypes.c_int
        result = exchange(directory_fd, os.fsencode(first), directory_fd, os.fsencode(second), 0x00000002)
    elif sys.platform.startswith("linux"):
        exchange = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if exchange is None:
            raise OSError(errno.ENOTSUP, "atomic exchange is unavailable")
        exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        exchange.restype = ctypes.c_int
        result = exchange(directory_fd, os.fsencode(first), directory_fd, os.fsencode(second), 0x00000002)
    else:
        raise OSError(errno.ENOTSUP, "atomic registered overwrite is unavailable on this platform")
    if result != 0:
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error), second)


def _atomic_exchange_publish(root: Path, relative: str, source: Path, *,
                             expected_sha256: str, expected_size: int,
                             old_sha256: str, old_identity: Mapping[str, int],
                             expected_project_identity: tuple[int, ...] | None = None) -> dict[str, Any]:
    """Replace one registered destination by atomic exchange, retaining old bytes until registration."""
    from ._artifact_store import (
        _assert_pinned_artifact_stable, _directory_binding_matches,
        _open_directory_binding, _open_pinned_artifact,
    )

    lexical = PurePosixPath(relative)
    if (lexical.is_absolute() or not lexical.parts or lexical.as_posix() != relative
            or any(part in {"", ".", ".."} for part in lexical.parts)):
        raise PreWriteRefusal("INVALID_DESTINATION", "overwrite destination must be canonical project-relative syntax")
    if sys.platform not in {"darwin", "linux"}:
        raise PreWriteRefusal("OVERWRITE_PLATFORM_UNSUPPORTED", "safe atomic overwrite is unavailable on this platform")
    parent_parts = tuple(lexical.parts[:-1])
    leaf = lexical.parts[-1]
    descriptors, directory_identity = _open_directory_binding(root, parent_parts)
    parent_fd = descriptors[-1]
    temporary = f".model-save-{os.urandom(16).hex()}.partial"
    temporary_identity: tuple[int, int] | None = None
    swapped = False
    retained_backup = False

    def binding_matches() -> bool:
        return _directory_binding_matches(root, parent_parts, directory_identity)

    def named_stat(name: str) -> os.stat_result:
        value = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(value.st_mode):
            raise PreWriteRefusal("OVERWRITE_UNSAFE", "overwrite path is not a regular file")
        return value

    def cleanup_temporary(expected: tuple[int, int] | None) -> bool:
        if expected is None:
            return True
        try:
            found = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if not stat.S_ISREG(found.st_mode) or (found.st_dev, found.st_ino) != expected:
            return False
        try:
            os.unlink(temporary, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            return False
        try:
            os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False

    def rollback_exchange() -> bool:
        try:
            if not binding_matches() or temporary_identity is None:
                return False
            current = named_stat(leaf)
            backup = named_stat(temporary)
            if ((current.st_dev, current.st_ino) != temporary_identity
                    or (backup.st_dev, backup.st_ino) != (old_identity.get("device"), old_identity.get("inode"))):
                return False
            _exchange_names(parent_fd, temporary, leaf)
            final = named_stat(leaf)
            staged = named_stat(temporary)
            final_hash, final_identity = _hash_named_in_directory(parent_fd, leaf)
            staged_hash, staged_identity = _hash_named_in_directory(parent_fd, temporary)
            if ((final.st_dev, final.st_ino) != (old_identity.get("device"), old_identity.get("inode"))
                    or final_hash != old_sha256 or final_identity["size"] != old_identity.get("size")
                    or (staged.st_dev, staged.st_ino) != temporary_identity
                    or staged_hash != expected_sha256 or staged_identity["size"] != expected_size):
                return False
            return cleanup_temporary(temporary_identity)
        except (OSError, ExecutionContractError, ValueError):
            return False

    try:
        root_stat = os.fstat(descriptors[-len(parent_parts) - 1])
        if (expected_project_identity is not None
                and (root_stat.st_dev, root_stat.st_ino) != tuple(expected_project_identity)):
            raise PreWriteRefusal("PROJECT_WORKSPACE_IDENTITY_MISMATCH", "project root changed before overwrite")
        if not binding_matches():
            raise PreWriteRefusal("ACCESS_VIOLATION", "project directory binding changed before overwrite")
        old_fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), dir_fd=parent_fd)
        try:
            old_before = os.fstat(old_fd)
            old_hash, old_size, old_after = _hash_open_handle(old_fd)
            if ((old_before.st_dev, old_before.st_ino) != (old_identity.get("device"), old_identity.get("inode"))
                    or (old_after.st_dev, old_after.st_ino) != (old_before.st_dev, old_before.st_ino)
                    or old_hash != old_sha256 or old_size != old_identity.get("size")):
                raise PreWriteRefusal("ARTIFACT_CHANGED", "registered overwrite destination changed after preflight")
        finally:
            os.close(old_fd)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        output_fd = os.open(temporary, flags, 0o600, dir_fd=parent_fd)
        temporary_stat = os.fstat(output_fd)
        temporary_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        source_handle, source_before = _open_pinned_artifact(source)
        try:
            source_hash = hashlib.sha256()
            source_size = 0
            with os.fdopen(os.dup(output_fd), "wb", closefd=True) as output:
                while True:
                    block = source_handle.read(1024 * 1024)
                    if not block:
                        break
                    source_size += len(block)
                    if source_size > expected_size:
                        raise ExecutionContractError("ARTIFACT_CHANGED", "saved MPH grew while staging overwrite")
                    source_hash.update(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            _assert_pinned_artifact_stable(source, source_before, os.fstat(source_handle.fileno()))
        finally:
            source_handle.close()
        if source_size != expected_size or source_hash.hexdigest() != expected_sha256:
            raise ExecutionContractError("ARTIFACT_HASH_MISMATCH", "staged MPH differs from its verified SHA/size")
        staged_hash, staged_size, staged_after = _hash_open_handle(output_fd)
        if ((staged_after.st_dev, staged_after.st_ino) != temporary_identity
                or staged_hash != expected_sha256 or staged_size != expected_size):
            raise ExecutionContractError("ARTIFACT_HASH_MISMATCH", "staged overwrite failed same-handle readback")
        os.fsync(output_fd)
        if not binding_matches():
            raise PreWriteRefusal("ACCESS_VIOLATION", "project directory binding changed before overwrite commit")
        current_old = named_stat(leaf)
        if ((current_old.st_dev, current_old.st_ino) != (old_identity.get("device"), old_identity.get("inode"))
                or current_old.st_size != old_identity.get("size")):
            raise PreWriteRefusal("ARTIFACT_CHANGED", "registered overwrite destination changed before commit")
        _exchange_names(parent_fd, temporary, leaf)
        swapped = True
        os.fsync(parent_fd)
        published = named_stat(leaf)
        backup = named_stat(temporary)
        published_hash, published_identity = _hash_named_in_directory(parent_fd, leaf)
        backup_path = root / PurePosixPath(*parent_parts, temporary)
        backup_hash, backup_identity = _hash_named_in_directory(parent_fd, temporary)
        if ((published.st_dev, published.st_ino) != temporary_identity
                or published_hash != expected_sha256 or published_identity["size"] != expected_size
                or (backup.st_dev, backup.st_ino) != (old_identity.get("device"), old_identity.get("inode"))
                or backup_hash != old_sha256 or backup_identity["size"] != old_identity.get("size")
                or not binding_matches()):
            if not rollback_exchange():
                retained_backup = True
                raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "atomic overwrite readback failed and rollback could not be verified",
                                             stage="post_dispatch", details={"safe_retry": False,
                                                 "destination": relative, "recovery_path": backup_path.relative_to(root).as_posix()})
            swapped = False
            raise ExecutionContractError("OVERWRITE_ROLLED_BACK", "atomic overwrite failed readback and the original bytes were restored",
                                         stage="post_dispatch", details={"safe_retry": False, "destination": relative})
        retained_backup = True
        return {"relative_path": relative, "backup_relative_path": backup_path.relative_to(root).as_posix(),
                "backup_name": temporary, "parent_parts": list(parent_parts),
                "directory_identity": [list(pair) for pair in directory_identity],
                "old_sha256": old_sha256, "old_size_bytes": int(old_identity["size"]),
                "old_identity": {"device": int(old_identity["device"]), "inode": int(old_identity["inode"])},
                "new_sha256": expected_sha256, "new_size_bytes": expected_size,
                "new_identity": {"device": temporary_identity[0], "inode": temporary_identity[1]}}
    except BaseException:
        if swapped:
            if rollback_exchange():
                swapped = False
                retained_backup = False
            else:
                retained_backup = True
                raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "overwrite failed after exchange; preserve destination and retained bytes",
                                             stage="post_dispatch", details={"safe_retry": False, "destination": relative,
                                                 "recovery_path": (root / PurePosixPath(*parent_parts, temporary)).relative_to(root).as_posix()})
        if not retained_backup:
            cleanup_temporary(temporary_identity)
        raise
    finally:
        try:
            os.close(output_fd)  # noqa: F821 - initialized on the only path that reaches the staging block
        except (OSError, UnboundLocalError):
            pass
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _finalize_overwrite(root: Path, receipt: Mapping[str, Any]) -> None:
    """Remove the verified old-name backup after durable artifact registration."""
    from ._artifact_store import _directory_binding_matches, _open_directory_binding

    relative = receipt["relative_path"]
    parent_parts = tuple(receipt["parent_parts"])
    expected_binding = tuple(tuple(pair) for pair in receipt["directory_identity"])
    descriptors, opened_binding = _open_directory_binding(root, parent_parts)
    parent_fd = descriptors[-1]
    backup_name = receipt["backup_name"]
    try:
        if opened_binding != expected_binding or not _directory_binding_matches(root, parent_parts, expected_binding):
            raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "project directory binding changed before old-byte cleanup",
                                         stage="post_dispatch", details={"safe_retry": False,
                                             "recovery_path": receipt["backup_relative_path"]})
        backup = os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
        expected = receipt["old_identity"]
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        backup_fd = os.open(backup_name, flags, dir_fd=parent_fd)
        try:
            before = os.fstat(backup_fd)
            digest, size, after = _hash_open_handle(backup_fd)
        finally:
            os.close(backup_fd)
        if (not stat.S_ISREG(backup.st_mode) or not stat.S_ISREG(before.st_mode)
                or (backup.st_dev, backup.st_ino) != (expected["device"], expected["inode"])
                or (before.st_dev, before.st_ino) != (backup.st_dev, backup.st_ino)
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                or digest != receipt["old_sha256"] or size != receipt["old_size_bytes"]
                or not _directory_binding_matches(root, parent_parts, expected_binding)):
            raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "retained original bytes changed before cleanup",
                                         stage="post_dispatch", details={"safe_retry": False,
                                             "recovery_path": receipt["backup_relative_path"]})
        os.unlink(backup_name, dir_fd=parent_fd)
        os.fsync(parent_fd)
        try:
            os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "retained original name remains after cleanup",
                                         stage="post_dispatch", details={"safe_retry": False,
                                             "recovery_path": receipt["backup_relative_path"]})
    except OSError as exc:
        raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "old-byte backup cleanup could not be verified",
                                     stage="post_dispatch", details={"safe_retry": False,
                                         "cause_type": type(exc).__name__,
                                         "recovery_path": receipt["backup_relative_path"]}) from exc
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _rollback_registered_overwrite(root: Path, receipt: Mapping[str, Any]) -> bool:
    """Restore the prior registered bytes if later registration fails."""
    from ._artifact_store import _directory_binding_matches, _open_directory_binding

    relative = receipt["relative_path"]
    parent_parts = tuple(receipt["parent_parts"])
    expected_binding = tuple(tuple(pair) for pair in receipt["directory_identity"])
    descriptors, opened_binding = _open_directory_binding(root, parent_parts)
    parent_fd = descriptors[-1]
    backup_name = receipt["backup_name"]
    try:
        if opened_binding != expected_binding or not _directory_binding_matches(root, parent_parts, expected_binding):
            return False
        current = os.stat(relative.rsplit("/", 1)[-1], dir_fd=parent_fd, follow_symlinks=False)
        backup = os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
        if ((current.st_dev, current.st_ino) != (receipt["new_identity"]["device"], receipt["new_identity"]["inode"])
                or (backup.st_dev, backup.st_ino) != (receipt["old_identity"]["device"], receipt["old_identity"]["inode"])):
            return False
        _exchange_names(parent_fd, backup_name, relative.rsplit("/", 1)[-1])
        os.fsync(parent_fd)
        original_hash, original_identity = _hash_named_in_directory(parent_fd, relative.rsplit("/", 1)[-1])
        staged_hash, staged_identity = _hash_named_in_directory(parent_fd, backup_name)
        if (original_hash != receipt["old_sha256"] or original_identity["size"] != receipt["old_size_bytes"]
                or staged_hash != receipt["new_sha256"] or staged_identity["size"] != receipt["new_size_bytes"]
                or not _directory_binding_matches(root, parent_parts, expected_binding)):
            return False
        os.unlink(backup_name, dir_fd=parent_fd)
        os.fsync(parent_fd)
        try:
            os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        return False
    except (OSError, ExecutionContractError, ValueError):
        return False
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def tree(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"path", "depth", "cursor", "limit"})
    _model_state(context, model_tag)
    depth = body.get("depth", MODEL_TREE_MAX_DEPTH)
    limit = body.get("limit", 100)
    if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= MODEL_TREE_MAX_DEPTH:
        raise PreWriteRefusal("INVALID_REQUEST", "depth must be an integer between 0 and 32")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MODEL_TREE_MAX_LIMIT:
        raise PreWriteRefusal("INVALID_REQUEST", "limit must be between 1 and 500")
    cursor = body.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
        raise PreWriteRefusal("INVALID_CURSOR", "cursor must be a bounded string")
    path = body.get("path", {"segments": []})
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_REQUEST", "path must be a NodePath object")
    from ._g2_engine import find_nodes
    base_depth = len(path.get("segments", []))
    result = find_nodes(worker, model_tag, {"_managed_tree_depth": depth}, root=path, limit=limit,
                        cursor=cursor, model_revision=int(context["source_revision"]),
                        budget={"max_nodes": 100_000, "max_seconds": 600.0, "max_rpc": 1_000_000})
    rows = [row for row in result["results"]
            if len(row["path"].get("segments", [])) - base_depth <= depth]
    return {"status": result["status"], "path": path, "depth": depth, "nodes": rows,
            "count": len(rows), "complete": result["complete"], "truncated": result["truncated"],
            "next_cursor": result["next_cursor"], "errors": result["errors"],
            "model_ref": context["model_ref"], "revision": context["source_revision"]}


SAVE_TARGET_EVIDENCE_SCHEMA = "comsol-mcp-save-target/v2"
SAVE_TARGET_MARKER_SCHEMA = "comsol-mcp-save-target-publish/v1"
SAVE_TARGET_ENTRY_OPERATIONS = ("model.save", "save_model", "commit_current_main_model")


def _save_target_record_key(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _save_target_key(*, project_id: Any, project_root_identity: str,
                     relative_path: str, sha256: str) -> str:
    """Key naming one (admitted scope, destination, published bytes) claim."""
    return _save_target_record_key({
        "kind": "target", "schema": SAVE_TARGET_EVIDENCE_SCHEMA, "project_id": str(project_id),
        "project_root_identity": project_root_identity, "relative_path": relative_path,
        "sha256": sha256})


def _save_object_key(*, project_id: Any, project_root_identity: str, device: Any, inode: Any,
                     sha256: str) -> str:
    """Key naming one (admitted scope, physical object, published bytes) claim.

    This is how a destination is traced when one object is reached through another
    project-local name: the key names the object the admitted root actually opened,
    never the bytes on their own.
    """
    return _save_target_record_key({
        "kind": "object", "schema": SAVE_TARGET_EVIDENCE_SCHEMA, "project_id": str(project_id),
        "project_root_identity": project_root_identity, "device": int(device),
        "inode": int(inode), "sha256": sha256})


def _save_publish_key(*, device: Any, inode: Any, sha256: str) -> str:
    """Key naming one (physical object, published bytes) publication, with no owner data."""
    return _save_target_record_key({
        "kind": "publish", "schema": SAVE_TARGET_MARKER_SCHEMA, "device": int(device),
        "inode": int(inode), "sha256": sha256})


def _save_row_common_ok(row: Any, *, schema: str, kind: str, sha256: str) -> bool:
    """Whether one row is well-formed for the digest part of the key it was read under.

    Every evidence key carries the digest, so a row that records different bytes than the
    key it was found under is inconsistent.  Physical object identity is deliberately not
    compared here: a destination record legitimately names the object that published the
    bytes, and the caller compares that pair with the object standing at the target now,
    so a replaced file is reported as a changed target rather than as a broken record.
    """
    if not isinstance(row, Mapping) or row.get("schema") != schema or row.get("kind") != kind:
        return False
    if row.get("sha256") != sha256 or _SHA256.fullmatch(str(sha256)) is None:
        return False
    if type(row.get("device")) is not int or type(row.get("inode")) is not int:
        return False
    return type(row.get("size_bytes")) is int and int(row["size_bytes"]) > 0


def _save_row_object_matches(row: Mapping, device: Any, inode: Any) -> bool:
    """Whether one well-formed row names this exact physical object."""
    return (int(row["device"]), int(row["inode"])) == (int(device), int(inode))


def _save_target_evidence_row_ok(row: Any, *, project_id: Any, project_root_identity: str,
                                 relative_path: str, sha256: str, device: Any, inode: Any) -> bool:
    """Whether one row is the complete destination claim its key makes.

    The destination key does not contain the object identity, so this only checks that the
    row names one object at all; whether that object is still the one standing at the
    target is the caller's comparison, which is what distinguishes a moved target from a
    corrupt record.
    """
    if not _save_row_common_ok(row, schema=SAVE_TARGET_EVIDENCE_SCHEMA, kind="target",
                               sha256=sha256):
        return False
    if (str(row.get("project_id")) != str(project_id)
            or row.get("project_root_identity") != project_root_identity
            or row.get("relative_path") != relative_path):
        return False
    if not isinstance(row.get("model_ref"), Mapping):
        return False
    if row.get("operation") not in SAVE_TARGET_ENTRY_OPERATIONS:
        return False
    operation_id = row.get("operation_id")
    return isinstance(operation_id, str) and bool(operation_id)


def _save_object_row_ok(row: Any, *, project_id: Any, project_root_identity: str,
                        device: Any, inode: Any, sha256: str) -> bool:
    """Whether one row is the complete same-object claim its key makes."""
    if not _save_row_common_ok(row, schema=SAVE_TARGET_EVIDENCE_SCHEMA, kind="object",
                               sha256=sha256):
        return False
    if not _save_row_object_matches(row, device, inode):
        return False
    if (str(row.get("project_id")) != str(project_id)
            or row.get("project_root_identity") != project_root_identity):
        return False
    if row.get("operation") not in SAVE_TARGET_ENTRY_OPERATIONS:
        return False
    operation_id = row.get("operation_id")
    return isinstance(operation_id, str) and bool(operation_id)


def _save_publish_marker_ok(row: Any, *, device: Any, inode: Any, sha256: str) -> bool:
    """Whether one row is a well-formed detail-free publication marker."""
    if not _save_row_common_ok(row, schema=SAVE_TARGET_MARKER_SCHEMA, kind="publish",
                               sha256=sha256):
        return False
    if not _save_row_object_matches(row, device, inode):
        return False
    forbidden = {"project_id", "project_root_identity", "relative_path", "model_ref",
                 "operation_id", "requested_destination"}
    return forbidden.isdisjoint(set(row))


def _receipt_object_identity(receipt: Any, *, require_full_identity: bool = False) -> tuple[int, int] | None:
    """The (device, inode) pair a publisher verified for the object it committed.

    The atomic exchange lane reports ``new_identity`` and the no-clobber lane reports
    ``file_identity``.  A lane that reports neither leaves the identity link unproven, and
    an unproven link keeps a later rollback from removing an object this call cannot show
    it published.
    """
    if not isinstance(receipt, Mapping):
        return None
    for field in (("full_identity",) if require_full_identity else ("new_identity", "file_identity")):
        pair = receipt.get(field)
        if (isinstance(pair, Mapping) and type(pair.get("device")) is int
                and type(pair.get("inode")) is int):
            return (int(pair["device"]), int(pair["inode"]))
    return None


def _restore_saved_baseline_after_failure(context: Mapping[str, Any], *, model_ref: Any,
                                          previous: Any, source_revision: int) -> str:
    """Put the saved-state row back after a publication is undone, or report that it cannot.

    A save that published and then lost its destination record had already advanced the
    durable saved baseline, so undoing the publication is only complete when the row this
    call read stands again.  The outcome is returned rather than assumed: a ledger that
    cannot take the restore leaves an open state, and reporting it as a rollback would be
    an inference about a write that did not happen.
    """
    try:
        if isinstance(previous, Mapping):
            context["operation_store"].put_metadata(
                "revisions", _saved_baseline_key(model_ref), dict(previous))
        else:
            _record_saved_baseline(context, model_ref=model_ref, state="UNSAVED",
                                   saved_revision=int(source_revision),
                                   operation="model.save.rollback", prior_baseline=None)
        return "restored"
    except Exception as exc:
        return "failed:" + type(exc).__name__


def _record_save_target_evidence(context: Mapping[str, Any], *, binding: Any, relative: str,
                                 destination: str, sha: str, size: int,
                                 entry_operation: str = "model.save",
                                 published_identity: tuple[int, int] | None = None, _borrow_source=None) -> str:
    """Record the bounded save facts of one completed publication, or raise for rollback.

    The call happens only after the destination file, its durable registration and
    any overwrite finalize have completed, so a failed, rolled back or fenced save
    leaves nothing behind.  Three keyed rows are written for one published object:
    the destination claim (admitted root identity, project-relative destination, the
    requested destination spelling, digest, size, device/inode, ModelRef, operation
    and operation id), the same-object claim inside the same admitted scope, and a
    detail-free publication marker naming only the physical object and its bytes.  No
    row authorizes anything by itself; the managed commit entry re-reads the durable
    public save receipt and the live object identity, so a record can only ever lose
    authorization, never grant it.  All three rows land in one transaction, and a
    store that cannot take them raises: the caller still holds a verified rollback, so
    a failed record never leaves published bytes with nothing behind them.
    When the publisher verified which file object it committed, ``published_identity``
    carries that (device, inode) pair.  Bytes that still match while the object does not
    are reported rather than recorded, because whoever owns the file now standing at the
    destination is unknown to this call.
    """
    try:
        if binding is None:
            return "NOT_APPLICABLE_NO_BOUND_ROOT"
        if _SHA256.fullmatch(str(sha)) is None or type(size) is not int or int(size) <= 0:
            return "NOT_APPLICABLE_UNVERIFIED_BYTES"
        root_identity = _bound_project_root_identity(context, binding)
        from ._artifact_store import _capture_project_artifact_identity, _pinned_record_identity
        pinned, readback = _capture_project_artifact_identity(
            binding, PurePosixPath(relative).parts,
            **({"_borrow_source": _borrow_source} if _borrow_source is not None else {}))
        identity = _pinned_record_identity(binding, pinned)
        if getattr(binding, "_api", None) is not None and published_identity is None:
            return "REFUSED_TARGET_IDENTITY_MISMATCH"
        if readback != sha:
            return "REFUSED_TARGET_READBACK_MISMATCH"
        device, inode = int(identity["device"]), int(identity["inode"])
        if (published_identity is not None
                and (device, inode) != (int(published_identity[0]), int(published_identity[1]))):
            # Equal bytes at a different file object: this call cannot show that it
            # published what now stands at the destination, so no row may claim it.
            return "REFUSED_TARGET_IDENTITY_MISMATCH"
        project_id = str(context["project_id"])
        operation_id = str(context["operation_id"])
        model_ref = dict(context["model_ref"])
        scope = {"project_id": project_id, "project_root_identity": root_identity}
        entry = {"schema": SAVE_TARGET_EVIDENCE_SCHEMA, **scope, "sha256": sha,
                 "size_bytes": int(size), "device": device, "inode": inode,
                 "model_ref": model_ref, "operation": entry_operation,
                 "operation_id": operation_id}
        store = context["operation_store"]
        # One transaction, three keyed rows: the destination claim, the same-object claim
        # inside this admitted scope, and the detail-free publication marker.  A reader can
        # only ever see all three or none, so another scope cannot fall through to the
        # ordinary-file lane just because one of the writes was lost.
        store.put_metadata_rows("save_targets", [
            (_save_target_key(project_id=project_id, project_root_identity=root_identity,
                              relative_path=relative, sha256=sha),
             {**entry, "kind": "target", "relative_path": relative,
              "requested_destination": str(destination)}),
            (_save_object_key(project_id=project_id, project_root_identity=root_identity,
                              device=device, inode=inode, sha256=sha),
             {**entry, "kind": "object", "relative_path": relative}),
            (_save_publish_key(device=device, inode=inode, sha256=sha),
             {"schema": SAVE_TARGET_MARKER_SCHEMA, "kind": "publish", "device": device,
              "inode": inode, "sha256": sha, "size_bytes": int(size)}),
        ])
        return "WRITTEN"
    except Exception:
        # Propagated on purpose: the caller still holds a verified rollback, and a
        # destination record that cannot be written must never be reported as a plain
        # success of a publication that then has no proof behind it.
        raise



def _save_target_receipt_proven(store: Any, *, operation_id: str, project_id: Any,
                                sha256: str, model_ref: Any,
                                relative_path: str | None = None,
                                target: Mapping[str, Any] | None = None) -> bool:
    """Whether a durable public save receipt proves this publication.

    An evidence row is only a pointer.  What authorizes is the terminal receipt the
    public entry itself left in the ledger: the operation must exist, be SUCCEEDED,
    come from a public save entry, and its persisted result must bind this project,
    this ModelRef, these bytes and - when the claim names one - this project-relative
    destination.  A missing, failed, UNKNOWN or inconsistent operation grants nothing,
    so a save that never completed or whose ledger write was rolled back cannot
    authorize an overwrite.  Store read errors propagate; the caller must refuse.
    """
    record = store.get_operation(operation_id)
    if not isinstance(record, Mapping):
        return False
    if record.get("status") != "SUCCEEDED":
        return False
    operation = record.get("operation")
    if target is not None:
        # Ordinary bound overwrites alone accept a canonical wrapped model.save.
        # The public save_model bridge also records its inner entry as model.save.
        metadata = record.get("metadata", {})
        if not isinstance(metadata, Mapping) or metadata.get("operation", operation) != operation:
            return False
        request = metadata.get("execution", {})
        if (not isinstance(request, Mapping) or request.get("project_id", project_id) != project_id
                or request.get("model_ref", model_ref) != model_ref):
            return False
        if operation in {"operation_call", "registry_call"}:
            outer = metadata.get("arguments")
            if (not isinstance(outer, Mapping) or set(outer) != {"operation_id", "arguments"}
                    or outer["operation_id"] != "model.save" or not isinstance(outer["arguments"], Mapping)
                    or outer["arguments"].get("destination") != relative_path):
                return False
            operation = "model.save"
        if target["operation"] != operation and (target["operation"], operation) != ("model.save", "save_model"):
            return False
    if operation not in SAVE_TARGET_ENTRY_OPERATIONS:
        return False
    result = record.get("result")
    if not isinstance(result, Mapping):
        return False
    # The row names an operation; the ledger row must still be that operation and must
    # itself report success, so a record rewritten under another id or a terminal failure
    # that kept a result payload grants nothing.
    if record.get("operation_id") != str(operation_id) or result.get("success") is not True:
        return False
    data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
    execution = result.get("execution") if isinstance(result.get("execution"), Mapping) else {}
    if record.get("operation") == "commit_current_main_model":
        # A bridged managed commit publishes through this same route, so its own durable
        # terminal receipt carries the publication under main_publication.  Only that
        # payload is read; a commit receipt without a published save grants nothing.
        publication = data.get("main_publication")
        if not isinstance(publication, Mapping):
            return False
        if publication.get("save_target_evidence") != "WRITTEN":
            return False
        data = publication
    if target is not None and (data.get("size_bytes") != target["size_bytes"]
            or data.get("save_target_evidence") != "WRITTEN"
            or execution.get("operation_id") != operation_id
            or data.get("model_ref", model_ref) != model_ref):
        return False
    if data.get("status") != "SAVED" or data.get("sha256") != sha256:
        return False
    if str(execution.get("project_id")) != str(project_id):
        return False
    receipt_ref = execution.get("model_ref")
    if not isinstance(receipt_ref, Mapping) or dict(receipt_ref) != dict(model_ref):
        return False
    if relative_path is not None and data.get("destination") != relative_path:
        return False
    return True


def _registered_save_target_matches(context: Mapping[str, Any], row: Any, *, relative_path: str,
                                    sha256: str, size: int) -> bool:
    """Whether one project-scoped saved_model registration describes this destination.

    The lineage helper assumes its caller already matched project, admitted root,
    current digest and role, so this does the remaining matching: schema v2, the
    saved_model role, this project's relative destination, and the recorded size.  The
    row's own file_identity names the registered copy the writer made under this root,
    not the destination file, so it is only checked as a shape and is never compared
    with the target object; the destination is already pinned by the digest the caller
    read through its own admitted binding.  Anything else stands for another
    destination and is never used as authority here.
    """
    if not isinstance(row, Mapping):
        return False
    if type(row.get("schema_version")) is not int or row.get("schema_version") != 2:
        return False
    if row.get("role") != MODEL_SAVE_ROLE or row.get("artifact_id") != sha256:
        return False
    if row.get("sha256") != sha256 or type(row.get("size")) is not int or int(row["size"]) != int(size):
        return False
    provenance = row.get("provenance") if isinstance(row.get("provenance"), Mapping) else {}
    if str(provenance.get("source_project_relative_path", "")) != relative_path:
        return False
    recorded = row.get("file_identity") if isinstance(row.get("file_identity"), Mapping) else None
    if not isinstance(recorded, Mapping):
        return False
    return (type(recorded.get("device")) is int and type(recorded.get("inode")) is int
            and int(recorded.get("size", -1)) == int(size))

def save_model(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"destination", "overwrite", "include_solution"})
    _service, _ref, _state = _model_state(context, model_tag)
    _require_context(context, "project_root", "project_id", "operation_store", "host_identity",
                     "engine_host_identity", "operation_id", "request_id", "model_ref")
    destination = body.get("destination")
    overwrite = body.get("overwrite")
    include_solution = body.get("include_solution", True)
    if not isinstance(destination, str) or not destination.strip():
        raise PreWriteRefusal("INVALID_REQUEST", "destination must be nonempty and project-relative")
    if type(overwrite) is not bool or type(include_solution) is not bool:
        raise PreWriteRefusal("INVALID_REQUEST", "overwrite and include_solution must be booleans")
    destination_lexical = PurePosixPath(destination)
    if (destination_lexical.is_absolute() or destination_lexical.as_posix() != destination
            or "\\" in destination or any(part in {"", ".", ".."} for part in destination.split("/"))):
        raise PreWriteRefusal("INVALID_DESTINATION", "destination must use canonical project-relative POSIX syntax")
    admitted_root_binding = context.get("project_root_binding")
    expected_project_identity = getattr(admitted_root_binding, "identity", None)
    if admitted_root_binding is not None:
        _bound_project_root_identity(context, admitted_root_binding)
        _check_bound_project_root(admitted_root_binding)
    root = Path(context["project_root"]).resolve(strict=True)
    from ._artifact_store import ArtifactStore
    # Validate the destination and its durable ownership before dispatch.
    store = ArtifactStore(root)
    try:
        target = store.resolve_safe_path(destination, allow_overwrite=overwrite)
    except ExecutionContractError as exc:
        if exc.code == "DESTINATION_EXISTS" and overwrite:
            target = store.resolve_safe_path(destination, allow_overwrite=True)
        else:
            raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
    if target.is_absolute() and Path(destination).is_absolute():
        raise PreWriteRefusal("ACCESS_VIOLATION", "destination must use canonical project-relative syntax")
    if not target.parent.is_dir():
        raise PreWriteRefusal("INVALID_DESTINATION", "model.save requires an existing project-local destination directory")
    relative = target.relative_to(root).as_posix()
    existing_record = None
    old_digest = None
    old_identity = None
    # A managed commit's main-file publication reuses this exact route.  The flag only
    # selects which authorized lane publishes the name; it never widens who may write.
    managed_main_commit = context.get("managed_main_commit") is True
    if managed_main_commit and isinstance(context.get("managed_main_admission"), Mapping):
        # Whether the name already existed is part of what the admission checked.  A name
        # that appeared or disappeared afterwards is a different publication: the lane that
        # overwrites a known object and the lane that creates a new one carry different
        # guarantees, so this call stops instead of letting the answer be re-decided here.
        admission = context["managed_main_admission"]
        if bool(target.exists()) is not (admission.get("existed") is True):
            raise PreWriteRefusal(
                "TARGET_CHANGED_AFTER_CHECK",
                "the destination this managed commit admitted no longer has the existence the "
                "admission checked, so nothing is staged or published",
                details={"destination": relative, "destination_side_effect": "none",
                         "engine_save_calls": 0})
    if target.exists():
        if not overwrite:
            raise PreWriteRefusal("DESTINATION_EXISTS", "existing destination is not an owned registered saved_model; it cannot be overwritten")
        if managed_main_commit:
            existing_record, old_digest, old_identity = _commit_admission_target(context, target, relative)
        else:
            existing_record, old_digest, old_identity = _registered_overwrite_target(context, store, target, relative)
        if sys.platform not in {"darwin", "linux", "win32"}:
            raise PreWriteRefusal("OVERWRITE_PLATFORM_UNSUPPORTED", "safe atomic overwrite is unavailable on this platform")
    dispatched = False
    succeeded = False
    overwrite_receipt = None
    windows_overwrite = None
    published_identity: tuple[int, int] | None = None
    registration_succeeded = False
    stage = "preflight"
    try:
        previous_saved_baseline = context["operation_store"].get_metadata(
            "revisions", _saved_baseline_key(context["model_ref"]))
    except Exception as exc:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "model.save cannot preserve the prior saved baseline") from exc
    if previous_saved_baseline is not None and (
            not isinstance(previous_saved_baseline, Mapping)
            or not _baseline_row_shape_ok(previous_saved_baseline, _BASELINE_ROW_FIELDS)):
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN",
                              "the prior saved baseline row for this live ModelRef is unreadable or malformed")
    scratch, scratch_identity = _private_model_staging(context, "model-save-")
    source = scratch / "model.mph"
    staging_rejected = False
    try:
        live_model = worker.client().model(model_tag).java
        before_path = str(live_model._call("getFilePath") or "")
        if admitted_root_binding is not None:
            _check_bound_project_root(admitted_root_binding)
        stage = "save_copy"
        dispatched = True
        receipt = live_model._call("saveModelPackage", str(source), include_solution)
        try:
            _verify_model_staging(scratch, scratch_identity)
        except Exception:
            staging_rejected = True
            raise
        if not source.is_file() or source.stat().st_size <= 0:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "COMSOL saveCopy produced no nonempty MPH", stage="post_dispatch",
                                         details={"safe_retry": False, "receipt": receipt})
        source_identity = _private_saved_file(source)
        from ._artifact_store import _hash_regular_artifact, publish_project_file_no_clobber
        sha, identity = _hash_regular_artifact(source)
        size = int(identity["size"])
        after_path = str(live_model._call("getFilePath") or "")
        if before_path != after_path:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "saveCopy changed the live model filepath",
                                         stage="post_dispatch", details={"before": before_path, "after": after_path,
                                                                          "safe_retry": False})
        # Container gate: staging bytes whose archive cannot be opened are not a saved model, so
        # they are registered and published neither at a new name nor at an owned one.  This reuses
        # the check the managed load path already applies (_validate_loadable_mph calls
        # _hash_embedded_resources with no members): zipfile parses the central directory and the
        # entry-count bound is then applied to that listing, no member is extracted, and the bound is
        # a refusal threshold rather than an allocation limit.  The engine save already ran once, so
        # the refusal stays post-dispatch and claims no safe retry.
        stage = "container_gate"
        from ._g3_model_delivery import _hash_embedded_resources
        try:
            _hash_embedded_resources(source, ())
        except (PreWriteRefusal, ExecutionContractError) as gate_exc:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "COMSOL saveCopy left a nonempty staging file that is not a readable MPH archive, "
                "so nothing was registered and no destination name was created or replaced",
                stage="post_dispatch",
                details={"safe_retry": False, "cause_code": getattr(gate_exc, "code", None),
                         "container_gate_code": getattr(gate_exc, "code", None),
                         "destination": relative, "engine_save_calls": 1,
                         "destination_side_effect": "none",
                         "staged_sha256": sha, "staged_size_bytes": size}) from gate_exc
        # The durable artifacts row is content-addressed and immutable, so whether
        # these bytes may be registered at all is settled before the destination name
        # is created.  Identical bytes already registered inside this project, admitted
        # root, host and engine scope are reused by the row that already exists, whose
        # own provenance is never rewritten; a row from another scope can be neither
        # reused nor replaced, so the call is refused while the destination is still
        # absent.  The engine save already ran once; the refusal reports that exactly.
        native = getattr(admitted_root_binding, "_api", None) is not None
        stage = "registration_preflight"
        _assert_registration_reusable(context, sha256=sha, size=size, destination=relative)
        if existing_record is not None:
            stage = "overwrite_publish"
            if (not managed_main_commit and admitted_root_binding is not None
                    and existing_record["provenance"].get("registered_source_witness")):
                # The engine ran between admission and publication. Never adopt
                # a different target or registration when repeating the proof.
                current, digest_now, identity_now = _registered_overwrite_target(
                    context, store, target, relative)
                if current != existing_record or digest_now != old_digest or identity_now != old_identity:
                    raise ExecutionContractError("ARTIFACT_CHANGED", "registered source changed after admission",
                                                 stage="post_dispatch", safe_retry=False)
            if sys.platform == "win32":
                from ._windows_model_publish import begin_registered_overwrite
                windows_overwrite = begin_registered_overwrite(
                    root, relative, source,
                    operation_store=context["operation_store"],
                    project_id=str(context["project_id"]),
                    operation_id=str(context["operation_id"]),
                    request_id=str(context["request_id"]),
                    model_ref=context["model_ref"],
                    source_revision=int(context["source_revision"]),
                    old_sha256=str(old_digest), old_identity=old_identity,
                    old_artifact_relative_path=str(existing_record["path"]),
                    new_sha256=sha, new_size_bytes=size, source_identity=identity,
                    owned_source_root=scratch, expected_source_identity=source_identity,
                    expected_source_root_identity=scratch_identity,
                    project_root_binding=admitted_root_binding,
                    expected_project_identity=expected_project_identity,
                )
                overwrite_receipt = windows_overwrite.receipt
            else:
                overwrite_receipt = _atomic_exchange_publish(root, relative, source,
                    expected_sha256=sha, expected_size=size, old_sha256=str(old_digest), old_identity=old_identity,
                    expected_project_identity=expected_project_identity)
            published_identity = _receipt_object_identity(overwrite_receipt, require_full_identity=native)
            published = {"sha256": sha, "size_bytes": size, "reused_existing": False}
        else:
            stage = "publish"
            receipt_publish = publish_project_file_no_clobber(root, relative, source,
                                                              expected_sha256=sha, expected_size=size,
                                                              owned_source_root=scratch,
                                                              expected_source_identity=source_identity,
                                                              expected_source_root_identity=scratch_identity,
                                                              expected_project_identity=expected_project_identity,
                                                              **({"require_full_identity": True} if native else {}))
            published_identity = _receipt_object_identity(receipt_publish, require_full_identity=native)
            published = {"sha256": receipt_publish["sha256"], "size_bytes": receipt_publish["size_bytes"],
                         "reused_existing": False}
        stage = "register"
        try:
            source_options = {}
            if native and windows_overwrite is not None:
                source_options["_borrow_source"] = windows_overwrite.source_reader(
                    str(context["project_id"]), context["operation_store"])
            registration = _register_saved_model(context, relative, sha256=sha, size=size, **source_options)
            registration_succeeded = True
        except Exception:
            if windows_overwrite is not None:
                try:
                    windows_overwrite.rollback()
                except Exception as rollback_exc:
                    raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "artifact registration failed and Windows rollback is blocked",
                                                 stage="post_dispatch", details={"safe_retry": False,
                                                     "destination": relative,
                                                     "recovery_path": overwrite_receipt.get("recovery_path"),
                                                     "journal_id": overwrite_receipt.get("journal_id"),
                                                     "rollback_cause_type": type(rollback_exc).__name__}) from rollback_exc
                windows_overwrite = None
                overwrite_receipt = None
            elif overwrite_receipt is not None and not _rollback_registered_overwrite(root, overwrite_receipt):
                raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "artifact registration failed after overwrite; the prior destination could not be restored",
                                             stage="post_dispatch", details={"safe_retry": False,
                                                 "destination": relative,
                                                 "recovery_path": overwrite_receipt["backup_relative_path"]})
            else:
                overwrite_receipt = None
            raise
        # A successful model.save runs under the existing write-ticket path,
        # which advances the managed revision once even though saveCopy leaves
        # the live model tree untouched. Bind the durable saved baseline to
        # that terminal revision; the source artifact provenance still records
        # the exact pre-save revision whose bytes COMSOL copied.
        if not managed_main_commit:
            _record_saved_baseline(context, model_ref=context["model_ref"], state="SAVED",
                                   saved_revision=int(context["source_revision"]) + 1,
                                   source_model_revision=int(context["source_revision"]),
                                   operation="model.save", artifact_id=str(registration["artifact_id"]),
                                   sha256=sha, size_bytes=size,
                                   prior_baseline=previous_saved_baseline if isinstance(previous_saved_baseline, Mapping) else None)
        # The destination record set is written while the overwrite lane still holds a
        # verified rollback of its own: the previous object survives under a retained name,
        # so a ledger that cannot take the record can still be answered by exchanging the
        # two names back after reading the destination.  A first publication has no previous
        # object to go back to, and its only withdrawal would be an unlink by name, which
        # cannot be made conditional on the object this call published; that case keeps the
        # scene, records what stands at the destination, and reports the state instead.
        stage = "target_evidence"

        def _undo_unrecorded_publication(exc: BaseException, evidence_state: str):
            """Undo a publication the destination record could not describe, or report its state.

            The record is what lets a later managed commit prove the object it is about to
            replace, so a publication without one is withdrawn where a verified rollback
            exists.  Only the overwrite lane can do that: it still holds the previous object
            under a retained name, and it exchanges the two names back only after reading the
            destination and proving it is still the object this call published.

            A first publication has no previous object to go back to, and its only possible
            withdrawal is an unlink by name.  Nothing in this route can prove, at the moment of
            that unlink, that the name still resolves to the object it published: the checks and
            the unlink are separate steps, so a replacement landing in between is what gets
            removed, and a same-bytes replacement passes every content check on the way there.
            Destroying a file this call cannot prove it owns is a write this route has no
            authority to make, so the scene is kept: the destination stays as it is, its bytes
            and identity are read back into the durable failure record, and the state is
            reported as unproven rather than as rolled back.

            The saved baseline this call advanced belongs to the same answer.  A destination
            that came back while its ledger row stayed advanced is a partial change, and a
            ledger that cannot take the restore says so.
            """
            file_restored = False
            undo = "not_attempted_first_publication"
            if overwrite_receipt is not None and windows_overwrite is None:
                file_restored = _rollback_registered_overwrite(root, overwrite_receipt)
                undo = ("registered_target_exchanged_back" if file_restored
                        else "registered_target_exchange_refused")
            baseline_state = "not_applicable"
            if not managed_main_commit:
                baseline_state = _restore_saved_baseline_after_failure(
                    context, model_ref=context["model_ref"], previous=previous_saved_baseline,
                    source_revision=int(context["source_revision"]))
            recovery = (overwrite_receipt or {}).get("backup_relative_path")
            # A rollback is only complete when both durable halves of this call came back: the
            # destination object and the saved baseline row it advanced.  Claiming a restored
            # file while the ledger row stayed advanced would report a change-free outcome the
            # route cannot show.
            complete = file_restored and baseline_state in {"restored", "not_applicable"}
            details = {"destination": relative, "engine_save_calls": 1,
                       "save_target_evidence": evidence_state,
                       "baseline_restore_state": baseline_state,
                       "file_restored": file_restored, "undo": undo,
                       "accounting_code": ("SAVE_ACCOUNTING_ROLLED_BACK" if complete
                                           else "SAVE_ACCOUNTING_FAILED")}
            # The retained backup is named only while it is really still there: a completed
            # exchange removes it, and pointing a caller at an absent name is worse than
            # saying nothing about a recovery file.
            if isinstance(recovery, str) and (root / recovery).is_file():
                details["recovery_path"] = recovery
            if complete:
                details.update({"safe_retry": True, "partial_change": False,
                                "destination_side_effect": "rolled_back"})
                raise ExecutionContractError(
                    "SAVE_ACCOUNTING_ROLLED_BACK",
                    "the destination record could not be written, so this publication was undone and the "
                    "destination keeps the bytes it had before this call",
                    stage="post_dispatch", safe_retry=True, details=details) from exc
            details.update({"safe_retry": False, "partial_change": True,
                            "destination_side_effect": ("destination_restored_baseline_unproven"
                                                        if file_restored else "published_unproven")})
            raise ExecutionContractError(
                "SAVE_ACCOUNTING_FAILED",
                "the destination record could not be written and the publication was not completely "
                "undone, so these bytes authorize no overwrite and the destination state is reported",
                stage="post_dispatch", safe_retry=False, details=details) from exc

        try:
            save_target_evidence = _record_save_target_evidence(
                context, binding=admitted_root_binding, relative=relative,
                destination=destination, sha=sha, size=size,
                entry_operation=str(context.get("entry_operation") or "model.save"),
                published_identity=published_identity, **source_options)
        except Exception as exc:
            _undo_unrecorded_publication(exc, "NOT_RECORDED")
        if admitted_root_binding is not None and save_target_evidence != "WRITTEN":
            # Under an admitted root a bound publication is reported SAVED only with its
            # destination record standing.  A refused readback or a refused object identity is
            # the same case as a ledger that raised: the bytes are restored when this call can
            # prove what it replaces, and kept with their owner unreported when it cannot.
            _undo_unrecorded_publication(
                ExecutionContractError(
                    "SAVE_ACCOUNTING_FAILED",
                    "the destination record for this publication was refused",
                    stage="post_dispatch", safe_retry=False,
                    details={"destination": relative}),
                save_target_evidence)
        if windows_overwrite is not None:
            stage = "overwrite_finalize"
            overwrite_receipt = windows_overwrite.commit()
        if overwrite_receipt is not None:
            if windows_overwrite is None:
                stage = "overwrite_finalize"
                _finalize_overwrite(root, overwrite_receipt)
                overwrite_receipt = None
        succeeded = True
        return {"status": "SAVED", "model_ref": context["model_ref"], "source_revision": context["source_revision"],
                "destination": relative, "artifact_id": registration["artifact_id"], "sha256": sha,
                "size_bytes": size, "include_solution": include_solution, "overwrite": overwrite,
                "overwrite_policy": ("OWNED_REGISTERED_TARGET_JOURNALLED_NO_CLOBBER" if sys.platform == "win32"
                                     and existing_record is not None else
                                     ("MANAGED_COMMIT_ADMISSION_TARGET_ATOMIC_EXCHANGE"
                                      if existing_record is not None and managed_main_commit
                                      else "OWNED_REGISTERED_TARGET_ATOMIC_EXCHANGE")),
                "atomic_new_file_publication": True,
                "save_target_evidence": save_target_evidence,
                "atomic_path_replacement": bool(existing_record is not None and sys.platform in {"darwin", "linux"}),
                "visibility_gap_possible": bool(existing_record is not None and sys.platform == "win32"),
                "overwrite_recovery": (dict(overwrite_receipt) if existing_record is not None and sys.platform == "win32" else None),
                "publication": published,
                "live_filepath_preserved": True}
    except _RegistrationConflict as exc:
        # Raised from the pre-publication gate above.  Only private staging was
        # written by this call, never the destination name, so the refusal reports
        # the engine call it really made and keeps the staged candidate as evidence.
        refusal_details = {
            "safe_retry": False, "destination": relative, "artifact_id": exc.artifact_id,
            "conflict_reason": exc.reason, "engine_save_calls": 1,
            "destination_side_effect": "none", "save_stage": "registration_preflight",
        }
        try:
            refusal_payload = {
                "schema": "comsol-mcp-model-save-refusal", "version": 1,
                "request_id": context.get("request_id"), "operation_id": context.get("operation_id"),
                "model_ref": context.get("model_ref"), "source_revision": context["source_revision"],
                "destination": relative, "stage": "registration_preflight", "dispatched": True,
                "safe_retry": False, "cause_code": "ARTIFACT_REGISTRATION_CONFLICT",
                "cause_message": str(exc)[:500], "conflict_reason": exc.reason,
            }
            refusal_details.update(_model_failure_receipt(source, scratch_identity, refusal_payload))
        except Exception as receipt_exc:
            refusal_details["failure_receipt_state"] = "unverified:" + type(receipt_exc).__name__
        raise ExecutionContractError(
            "ARTIFACT_REGISTRATION_CONFLICT",
            "these saved MPH bytes are already registered in a scope this save may not reuse "
            "or replace, so the destination was left untouched",
            stage="pre_publication", details=refusal_details,
        ) from exc
    except Exception as exc:
        if (dispatched and isinstance(exc, ExecutionContractError)
                and exc.code not in {"EXECUTION_STATE_UNKNOWN", "OVERWRITE_STATE_UNKNOWN", "OVERWRITE_ROLLED_BACK"}):
            exc = ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.save was dispatched before publication failed",
                                         stage="post_dispatch", details={**exc.details, "safe_retry": False,
                                                                          "cause_code": exc.code})
        if windows_overwrite is not None and not windows_overwrite.closed:
            baseline_error = None
            try:
                baseline_key = _saved_baseline_key(context["model_ref"])
                if isinstance(previous_saved_baseline, Mapping):
                    context["operation_store"].put_metadata(
                        "revisions", baseline_key, dict(previous_saved_baseline))
                else:
                    _record_saved_baseline(context, model_ref=context["model_ref"], state="UNSAVED",
                                           saved_revision=int(context["source_revision"]),
                                           operation="model.save.rollback",
                                           prior_baseline=previous_saved_baseline if isinstance(previous_saved_baseline, Mapping) else None)
            except Exception as restore_exc:
                baseline_error = restore_exc
            try:
                if baseline_error is not None:
                    from ._windows_model_publish import _set_status
                    _set_status(context["operation_store"], windows_overwrite.journal,
                                "ROLLBACK_INTENT", baseline_restore_failed=type(baseline_error).__name__)
                    raise ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "Windows overwrite baseline rollback could not be persisted",
                                                 stage="post_dispatch", details={"safe_retry": False,
                                                     "destination": relative,
                                                     "journal_id": windows_overwrite.receipt.get("journal_id"),
                                                     "baseline_restore_cause_type": type(baseline_error).__name__}) from exc
                windows_overwrite.rollback()
            except Exception as rollback_exc:
                windows_overwrite = None
                exc = ExecutionContractError("OVERWRITE_STATE_UNKNOWN", "Windows overwrite failed and exact rollback is blocked",
                                             stage="post_dispatch", details={"safe_retry": False,
                                                 "destination": relative,
                                                 "recovery_path": (overwrite_receipt or {}).get("recovery_path"),
                                                 "journal_id": (overwrite_receipt or {}).get("journal_id"),
                                                 "rollback_cause_type": type(rollback_exc).__name__})
            else:
                windows_overwrite = None
        receipt_details = {}
        if dispatched and not staging_rejected:
            payload = {"schema": "comsol-mcp-model-save-failure", "version": 1,
                       "request_id": context.get("request_id"), "operation_id": context.get("operation_id"),
                       "model_ref": context.get("model_ref"),
                       "source_revision": context.get("source_revision"), "destination": relative,
                       "stage": stage, "dispatched": True, "safe_retry": False,
                       "cause_type": type(exc).__name__, "cause_code": getattr(exc, "code", None),
                       "cause_message": str(exc)[:500]}
            # Preserve the exact recovery pointer emitted by the publisher.
            # In particular, a failed atomic rollback leaves the prior MPH at
            # that project-relative path and the operation fenced UNKNOWN.
            details = getattr(exc, "details", None)
            if isinstance(details, Mapping):
                recovery_details = {key: details[key] for key in
                                    ("destination", "recovery_path", "backup_path", "cause_code", "safe_retry")
                                    if key in details and isinstance(details[key], (str, bool))}
                if recovery_details:
                    payload["recovery_details"] = recovery_details
            if overwrite_receipt is not None:
                payload["overwrite_recovery"] = {"backup_path": overwrite_receipt.get("backup_relative_path"),
                                                  "old_sha256": overwrite_receipt.get("old_sha256"),
                                                  "new_sha256": overwrite_receipt.get("new_sha256"),
                                                  "registration_succeeded": registration_succeeded}
            if admitted_root_binding is not None or target.exists():
                try:
                    from ._artifact_store import _capture_project_artifact_identity, _hash_regular_artifact, _pinned_record_identity
                    if admitted_root_binding is not None:
                        pinned, digest = _capture_project_artifact_identity(admitted_root_binding, PurePosixPath(relative).parts)
                        identity = _pinned_record_identity(admitted_root_binding, pinned)
                    else:
                        digest, identity = _hash_regular_artifact(target)
                    payload["destination_readback"] = {"state": "VERIFIED", "sha256": digest,
                                                        "size_bytes": identity["size"]}
                except Exception as readback_exc:
                    payload["destination_readback"] = {"state": "UNKNOWN",
                                                        "cause_type": type(readback_exc).__name__}
            receipt_details = _model_failure_receipt(source, scratch_identity, payload)
        if dispatched and isinstance(exc, ExecutionContractError):
            exc.safe_retry = False
            exc.details = {**exc.details, **receipt_details, "save_stage": stage, "safe_retry": False}
            raise exc
        if dispatched:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.save did not complete with a verified artifact receipt",
                                         stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                          **receipt_details,
                                                                          "safe_retry": False}) from exc
        raise
    finally:
        # A failed post-save publication keeps the scratch model and receipt.
        if succeeded or not dispatched:
            source.unlink(missing_ok=True)
            (scratch / "failure_receipt.json").unlink(missing_ok=True)
            scratch.rmdir()


def clone_model(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"label", "include_solution"})
    _service, _ref, _state = _model_state(context, model_tag)
    _require_context(context, "project_root", "project_id", "backend", "execution_service", "operation_id")
    label = body.get("label")
    include_solution = body.get("include_solution", True)
    if not isinstance(label, str) or not label.strip() or len(label) > 256 or type(include_solution) is not bool:
        raise PreWriteRefusal("INVALID_REQUEST", "clone requires a bounded label and boolean include_solution")
    scratch, scratch_identity = _private_model_staging(context, "model-clone-")
    mph_path = scratch / "clone.mph"
    staging_rejected = False
    binding = context.get("project_root_binding")
    dispatched = False
    succeeded = False
    staged_project_source = None
    staged_project_identity = None
    try:
        client = worker.client()
        before_tags = {str(item) for item in client.tags()}
        source = client.model(model_tag).java
        try:
            before_snapshot = worker.backend_snapshot(model_tag)
            before_path = str(source._call("getFilePath") or "")
        except Exception as exc:
            raise PreWriteRefusal("MODEL_IDENTITY_MISMATCH", "clone source snapshot is unavailable before saveCopy",
                                  details={"cause_type": type(exc).__name__}) from exc
        if binding is not None:
            _check_bound_project_root(binding)
        dispatched = True
        source._call("saveModelPackage", str(mph_path), include_solution)
        try:
            _verify_model_staging(scratch, scratch_identity)
        except Exception:
            staging_rejected = True
            raise
        if not mph_path.is_file() or mph_path.stat().st_size <= 0:
            raise RuntimeError("saveCopy produced no nonempty clone source")
        source_identity = _private_saved_file(mph_path)
        if binding is not None:
            _check_bound_project_root(binding)
        tag = str(client.uniquetag("mcp_clone"))
        if not tag or tag in before_tags:
            raise RuntimeError("ModelUtil.uniquetag did not return a fresh clone tag")
        # The Java Worker exposes only the generic, method-allowlisted ModelUtil
        # route. This is a typed ModelUtil.loadCopy call; no Java source is run.
        submit = getattr(worker, "submit", None)
        if callable(submit):
            reply = submit("modelutil", {"method": "loadCopy", "args": [tag, str(mph_path)]},
                           request_id=str(context.get("operation_id")))
            if isinstance(reply, Mapping) and reply.get("ok") is False:
                failure = reply.get("failure") if isinstance(reply.get("failure"), Mapping) else {}
                raise ExecutionContractError(str(failure.get("code") or "MODEL_CLONE_FAILED"),
                                             str(failure.get("message") or "ModelUtil.loadCopy failed"),
                                             stage="post_dispatch", details={"safe_retry": False})
        else:
            load_copy = getattr(client, "loadCopy", None)
            if not callable(load_copy):
                raise PreWriteRefusal("WORKER_METHOD_UNAVAILABLE", "typed ModelUtil.loadCopy route is not available in this Worker")
            load_copy(tag, str(mph_path))
        clone = client.model(tag)
        clone.label(label.strip())
        after_tags = {str(item) for item in client.tags()}
        if tag in before_tags or tag not in after_tags or after_tags - before_tags != {tag}:
            raise RuntimeError("ModelUtil.loadCopy did not establish exactly one independent tag")
        after_snapshot = worker.backend_snapshot(model_tag)
        if after_snapshot != before_snapshot or str(source._call("getFilePath") or "") != before_path:
            raise RuntimeError("clone changed the source model snapshot or filepath")
        ref = _bind_created_model(worker, tag, context, operation="model.clone")
        from ._artifact_store import _hash_regular_artifact
        clone_sha, clone_identity = _hash_regular_artifact(mph_path)
        clone_size = int(clone_identity["size"])
        clone_context = {**dict(context), "model_ref": ref, "source_revision": 0}
        prior_clone_artifact = context["operation_store"].get_metadata("artifacts", clone_sha)
        if prior_clone_artifact is not None:
            # Content-addressed registration may already have these exact MPH
            # bytes from an earlier save. Reuse only the same project-bound,
            # saved-model registration after the normal resolver proves it.
            if (not isinstance(prior_clone_artifact, Mapping)
                    or prior_clone_artifact.get("schema_version") != 2
                    or prior_clone_artifact.get("artifact_id") != clone_sha
                    or prior_clone_artifact.get("sha256") != clone_sha
                    or prior_clone_artifact.get("size") != clone_size
                    or prior_clone_artifact.get("project_id") != context["project_id"]
                    or prior_clone_artifact.get("role") != MODEL_SAVE_ROLE
                    or prior_clone_artifact.get("format_version") != "comsol-mph-savecopy/1"):
                raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "clone snapshot bytes conflict with an existing artifact registration")
            resolved_clone = (_resolve_registered(context, clone_sha) if binding is None else
                              _register_saved_model(context, "", sha256=clone_sha, size=clone_size))
            if resolved_clone.get("sha256") != clone_sha or resolved_clone.get("size") != clone_size:
                raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "existing clone snapshot artifact failed exact content readback")
            clone_artifact = prior_clone_artifact
        else:
            from ._artifact_store import publish_project_file_no_clobber
            staged_project_source = "model-clone-" + os.urandom(16).hex() + ".mph"
            staged = publish_project_file_no_clobber(
                context["project_root"], staged_project_source, mph_path,
                expected_sha256=clone_sha, expected_size=clone_size,
                owned_source_root=scratch, expected_source_identity=source_identity,
                expected_source_root_identity=scratch_identity,
                expected_project_identity=getattr(binding, "identity", None),
            )
            staged_project_identity = staged["file_identity"]
            clone_artifact = _register_saved_model(
                clone_context, staged_project_source,
                sha256=clone_sha, size=clone_size,
            )
        _record_saved_baseline(clone_context, model_ref=ref, state="SAVED", saved_revision=0,
                               source_model_revision=0, operation="model.clone",
                               artifact_id=str(clone_artifact["artifact_id"]), sha256=clone_sha,
                               size_bytes=clone_size)
        if staged_project_source is not None:
            _remove_clone_source(context, staged_project_source, staged_project_identity)
        succeeded = True
        return {"status": "CLONED", "source_model_ref": context["model_ref"], "source_tag": model_tag,
                "model_ref": ref, "model_tag": tag, "label": label.strip(),
                "include_solution": include_solution, "source_preserved": True,
                "copy_method": "ModelUtil.loadCopy", "artifact_id": clone_artifact["artifact_id"],
                "sha256": clone_sha, "size_bytes": clone_size}
    except Exception as exc:
        if dispatched and isinstance(exc, ExecutionContractError) and exc.code != "EXECUTION_STATE_UNKNOWN":
            exc = ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model.clone was dispatched before completion failed",
                                         stage="post_dispatch", details={**exc.details, "safe_retry": False,
                                                                          "cause_code": exc.code})
        receipt_details = {}
        if dispatched and not staging_rejected:
            known_new_tags = None
            try:
                known_new_tags = sorted({str(item) for item in client.tags()} - before_tags)
            except Exception:
                pass
            payload = {"schema": "comsol-mcp-model-clone-failure", "version": 1,
                       "operation_id": context.get("operation_id"), "model_ref": context.get("model_ref"),
                       "source_revision": context.get("source_revision"), "source_tag": model_tag,
                       "stage": "savecopy_or_loadcopy_or_readback", "safe_retry": False,
                       "cause_type": type(exc).__name__, "cause_code": getattr(exc, "code", None),
                       "cause_message": str(exc)[:500], "known_new_tags": known_new_tags}
            if staged_project_identity is not None:
                payload["staged_project_source"] = {"path": staged_project_source,
                                                    "file_identity": dict(staged_project_identity)}
            receipt_details = _model_failure_receipt(mph_path, scratch_identity, payload)
        if dispatched and isinstance(exc, ExecutionContractError):
            exc.safe_retry = False
            exc.details = {**exc.details, **receipt_details, "safe_retry": False}
            raise exc
        if dispatched:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "clone was dispatched; inspect source and new ModelUtil tags before retry",
                                         stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                          **receipt_details,
                                                                          "safe_retry": False}) from exc
        raise
    finally:
        if succeeded or not dispatched:
            mph_path.unlink(missing_ok=True)
            scratch.rmdir()


def close_model(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"discard_changes", "authorization_ref"})
    _require_context(context, "execution_service", "backend", "model_ref", "source_revision", "project_id")
    service, backend = context["execution_service"], context["backend"]
    from ._execution_contract import model_ref_from_mapping
    ref = model_ref_from_mapping(dict(context["model_ref"]))
    if ref.model_tag != model_tag:
        raise PreWriteRefusal("MODEL_IDENTITY_MISMATCH", "close tag does not match the exact ModelRef")
    state = service.ledger._state_for(ref)
    if state.revision != context["source_revision"]:
        raise PreWriteRefusal("REVISION_CONFLICT", "close expected_revision is stale")
    if state.active_operation_id is not None and state.active_operation_id != context.get("close_lifecycle_ticket"):
        raise PreWriteRefusal("ENGINE_BUSY", "active model cannot be closed")
    if type(body.get("discard_changes")) is not bool:
        raise PreWriteRefusal("INVALID_REQUEST", "discard_changes must be boolean")
    owner = service.ledger.model_ownership.get(model_tag)
    binding = backend.model_project_binding(ref.as_dict())
    if owner != "mcp_owned" or binding != {"attribution": "PROJECT_BOUND", "project_id": context["project_id"]}:
        raise PreWriteRefusal("MODEL_OWNERSHIP_UNKNOWN", "only the exact project-bound MCP-owned model can be closed")
    baseline = _saved_baseline(context, ref.as_dict(), state.revision)
    uncertain = state.dirty or state.external_event_counter != state.observed_external_event_counter
    baseline_unknown = baseline["state"] not in {"SAVED", "UNSAVED"}
    unsaved = (baseline["state"] == "UNSAVED" or not baseline["revision_matches"])
    if uncertain and not body["discard_changes"]:
        raise PreWriteRefusal("MODEL_STATE_UNKNOWN", "close cannot preserve a model with an unobserved or uncertain engine change")
    if baseline_unknown and not body["discard_changes"]:
        raise PreWriteRefusal("SAVED_STATE_UNKNOWN", "close cannot prove this exact model revision was saved")
    if unsaved and not body["discard_changes"]:
        raise PreWriteRefusal("UNSAVED_CHANGES", "model has changes newer than its durable saved baseline")
    requires_authorization = uncertain or baseline_unknown or unsaved
    if requires_authorization:
        authorization = body.get("authorization_ref")
        verifier = context.get("authorization_scope_verifier")
        if not isinstance(authorization, str) or not authorization or not callable(verifier):
            raise PreWriteRefusal("AUTHORIZATION_STATE_UNKNOWN", "discarding unsaved or uncertain model state requires a scoped authorization verifier")
        try:
            accepted = verifier(context["project_id"], "model.close", ref.as_dict(), state.revision, None, authorization)
        except Exception as exc:
            raise PreWriteRefusal("AUTHORIZATION_STATE_UNKNOWN", "close authorization could not be verified",
                                  details={"cause_type": type(exc).__name__}) from exc
        if accepted is not True:
            raise PreWriteRefusal("AUTHORIZATION_REQUIRED", "close authorization does not match project/model/revision scope")
    elif body.get("authorization_ref") is not None:
        # A clean model needs no approval; an unused reference must not be
        # treated as evidence or silently consumed as a generic capability.
        raise PreWriteRefusal("INVALID_REQUEST", "authorization_ref is only meaningful for a dirty close")
    callback = context.get("close_bound_model")
    if not callable(callback):
        raise PreWriteRefusal("CONTROL_PLANE_ROUTE_REQUIRED", "model.close needs the lifecycle-aware queue finalizer")
    return callback(worker=worker, model_tag=model_tag, model_ref=ref.as_dict(),
                    expected_revision=state.revision, discard_changes=body["discard_changes"])


def _strict_json(raw: bytes, *, code: str) -> dict[str, Any]:
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                           parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise PreWriteRefusal(code, "strict UTF-8 JSON is required", details={"cause_type": type(exc).__name__}) from exc
    if not isinstance(value, dict):
        raise PreWriteRefusal(code, "JSON root must be an object")
    return value


def _resolve_recipe_source(context: Mapping[str, Any], source_id: Any, entrypoint: str = ""):
    if not isinstance(source_id, str) or _SHA256.fullmatch(source_id) is None:
        raise PreWriteRefusal("ARTIFACT_NOT_FOUND", "recipe source must name a registered content digest")
    record = context["operation_store"].get_metadata("artifacts", source_id)
    if (not isinstance(record, Mapping) or record.get("schema_version") != 2
            or record.get("artifact_id") != source_id or record.get("sha256") != source_id
            or record.get("project_id") != context["project_id"] or record.get("role") not in _SOURCE_ROLES):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "recipe source must be a schema-v2 registered Java source artifact")
    relative = record.get("path")
    portable = PurePosixPath(relative) if isinstance(relative, str) else None
    if (portable is None or portable.is_absolute() or portable.as_posix() != relative
            or len(portable.parts) != 3 or portable.parts[:2] != ("g2_artifacts", "registered")
            or re.fullmatch(re.escape(source_id) + r"\.java", portable.name) is None):
        raise PreWriteRefusal("ARTIFACT_IDENTITY_MISMATCH", "registered Java source path is not canonical content-addressed storage")
    if (record.get("classification") != "project_local"
            or type(record.get("size")) is not int or not 0 < record["size"] <= 2 * 1024 * 1024
            or not isinstance(record.get("file_identity"), Mapping)):
        raise PreWriteRefusal("ARTIFACT_IDENTITY_MISMATCH", "registered Java source metadata is invalid or exceeds 2 MiB")
    from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
    root_text = str(context["project_root"])
    expected_root_id = hashlib.sha256(os.path.normcase(os.path.normpath(root_text)).encode("utf-8")).hexdigest()
    raw_ref = context.get("model_ref")
    server_id = raw_ref.get("server_instance_id") if isinstance(raw_ref, Mapping) else None
    server_id = server_id or getattr(getattr(context.get("execution_service"), "ledger", None), "server_instance_id", None)
    if (record.get("project_root_identity") != expected_root_id
            or record.get("host_identity") != local_artifact_host_identity()
            or record.get("engine_host_identity") != local_engine_host_identity(context["backend"].endpoint_key)
            or not isinstance(server_id, str) or not server_id):
        raise PreWriteRefusal("ARTIFACT_SCOPE_MISMATCH", "registered Java source belongs to a different project or host")
    from ._g2_code import describe_snapshot, read_source_snapshot
    try:
        snapshot = read_source_snapshot(context.get("project_root_binding") or context["project_root"], relative)
        if (len(snapshot.raw_bytes) != record["size"] or snapshot.sha256 != source_id
                or any(snapshot.file_identity.get(key) != record["file_identity"].get(key)
                       for key in ("device", "inode", "size", "mtime_ns"))):
            raise PreWriteRefusal("ARTIFACT_HASH_MISMATCH", "registered Java source bytes or identity changed")
        description = describe_snapshot(snapshot, entrypoint)
        if entrypoint:
            # Comments/literals and nested declarations must not force an inferred
            # entrypoint. Explicit class identity still must exist in this source.
            code = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', " ", snapshot.source, flags=re.S)
            declared = set(re.findall(r"\b(?:class|interface|record)\s+([A-Za-z_$][\w$]*)", code))
            class_name = description["entrypoint"].split("#", 1)[0]
            package = re.search(r"\bpackage\s+([\w.]+)\s*;", code)
            prefix = package.group(1) + "." if package else ""
            if not class_name.startswith(prefix) or class_name[len(prefix):] not in declared:
                raise PreWriteRefusal("INVALID_REQUEST", "explicit recipe entrypoint class is not declared in this source")
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
    resolved = {"artifact_id": source_id, "path": snapshot.path, "relative_path": relative,
                "sha256": source_id, "size": record["size"],
                "file_identity": dict(record["file_identity"]), "role": record.get("role"),
                "classification": record.get("classification"), "record_schema_version": 2}
    return resolved, dict(record), description, snapshot


def _open_registered_source(resolved: Mapping[str, Any]):
    from ._artifact_store import _open_pinned_artifact
    return _open_pinned_artifact(Path(resolved["path"]))


def _check_registered_identity(resolved: Mapping[str, Any], before: os.stat_result, handle: Any, raw: bytes) -> None:
    from ._artifact_store import _assert_pinned_artifact_stable
    _assert_pinned_artifact_stable(Path(resolved["path"]), before, os.fstat(handle.fileno()))
    expected = resolved.get("file_identity")
    current = {"device": int(before.st_dev), "inode": int(before.st_ino), "size": int(before.st_size),
               "mtime_ns": int(getattr(before, "st_mtime_ns", int(before.st_mtime * 1_000_000_000)))}
    if current != expected or len(raw) != resolved["size"]:
        raise PreWriteRefusal("ARTIFACT_CHANGED", "registered source identity changed during its pinned read")


def _test_runtime_observation(context: Mapping[str, Any], record: Mapping[str, Any], *, expected_version: str,
                              require_current_worker: bool) -> dict[str, Any] | None:
    metadata = record.get("metadata")
    binding = metadata.get("runtime_binding") if isinstance(metadata, Mapping) else None
    result = record.get("result")
    execution = result.get("execution") if isinstance(result, Mapping) else None
    observation = execution.get("runtime_observation") if isinstance(execution, Mapping) else None
    identity = observation.get("runtime_identity") if isinstance(observation, Mapping) else None
    backend = context.get("backend")
    bound_identity = getattr(backend, "worker_identity", None)
    service = context.get("execution_service")
    if (not isinstance(observation, Mapping) or observation.get("schema") != "comsol-worker-runtime-observation/v1"
            or observation.get("status") != "OBSERVED" or observation.get("comsol_version") != expected_version
            or not isinstance(identity, Mapping) or not isinstance(binding, Mapping)
            or service is None):
        return None
    identity_fields = ("runtime_id", "worker_instance_id", "connection_epoch", "server_instance_id", "endpoint")
    if (not all(isinstance(identity.get(name), str) and identity.get(name)
                for name in ("runtime_id", "worker_instance_id", "server_instance_id", "endpoint"))
            or type(identity.get("connection_epoch")) is not int or identity["connection_epoch"] < 1):
        return None
    result_model_ref = execution.get("model_ref") if isinstance(execution, Mapping) else None
    if (binding.get("worker_instance_id") != identity.get("worker_instance_id")
            or binding.get("worker_epoch") != identity.get("connection_epoch")):
        return None
    if binding.get("endpoint") is not None and binding.get("endpoint") != identity.get("endpoint"):
        return None
    # The durable observation is historical provenance. Its runtime binding,
    # outer execution identity and exact ModelRef must agree with one another,
    # but a later recipe run may use a new Worker/session or a relocated
    # project. Only registration requires the original target to remain live.
    if (binding.get("project_id") != context.get("project_id")
            or not isinstance(binding.get("session_id"), str) or not binding.get("session_id")
            or not isinstance(result_model_ref, Mapping)
            or result_model_ref.get("session_id") != binding.get("session_id")
            or result_model_ref.get("server_instance_id") != identity.get("server_instance_id")):
        return None
    if require_current_worker:
        if not isinstance(bound_identity, Mapping):
            return None
        if any(identity.get(name) != bound_identity.get(name) for name in identity_fields):
            return None
        if (identity.get("server_instance_id") != service.ledger.server_instance_id
                or identity.get("endpoint") != getattr(backend, "endpoint_key", None)
                or binding.get("session_id") != service.ledger.session_id):
            return None
        # New producers bind installation identity separately from the catalog
        # label. Preserve original historical v1 provenance, while requiring
        # this new witness to agree with its still-live trusted attach context.
        if "installation_runtime_id" in observation:
            attached = getattr(backend, "_runtime_observation_binding", None)
            if (attached is None or observation["installation_runtime_id"] != attached.installation_runtime_id
                    or observation["comsol_version"] != attached.comsol_version):
                return None
            try:
                backend._bound_runtime_observation_identity(attached)
            except Exception:
                return None
    return {"comsol_version": expected_version,
            "runtime_identity": {name: identity.get(name) for name in identity_fields}}


def _worker_source_path_matches(source_artifact: Any, registered_relative_path: str) -> bool:
    """Bind a historical Worker path to the content-addressed relative name.

    The durable event records the absolute path seen by the old Worker. That
    absolute root may legitimately change after project relocation; its final
    registered-artifact components remain stable and are sufficient here
    because the independent host-minted execution result binds the source SHA.
    """
    if not isinstance(source_artifact, str) or not source_artifact:
        return False
    expected_posix = PurePosixPath(registered_relative_path)
    raw_posix = PurePosixPath(source_artifact)
    if raw_posix.is_absolute() and not any(part == ".." for part in raw_posix.parts):
        parts = raw_posix.parts
        expected = expected_posix.parts
        if len(parts) >= len(expected) and parts[-len(expected):] == expected:
            return True
    raw_windows = PureWindowsPath(source_artifact)
    if raw_windows.is_absolute() and not any(part == ".." for part in raw_windows.parts):
        parts = tuple(part.casefold() for part in raw_windows.parts)
        expected = tuple(part.casefold() for part in expected_posix.parts)
        if len(parts) >= len(expected) and parts[-len(expected):] == expected:
            return True
    return False


def _durable_java_test_arguments(record: Mapping[str, Any] | None,
                                 metadata: Mapping[str, Any] | None,
                                 project_id: str) -> tuple[Any, bool]:
    """Project only an exact persisted public wrapper; never caller runtime claims."""
    if not isinstance(record, Mapping) or not isinstance(metadata, Mapping):
        return None, False
    operation = record.get("operation")
    arguments = metadata.get("arguments")
    if operation == "code.execute_java":
        return arguments, metadata.get("operation") == operation
    if (operation not in {"operation_call", "registry_call"}
            or metadata.get("operation") != operation
            or not isinstance(arguments, Mapping)
            or set(arguments) != {"operation_id", "arguments"}
            or arguments.get("operation_id") != "code.execute_java"):
        return None, False
    inner = arguments.get("arguments")
    execution = metadata.get("execution")
    if (not isinstance(inner, Mapping) or not isinstance(execution, Mapping)
            or not isinstance(execution.get("project_id"), str)
            or execution.get("project_id") != project_id):
        return None, False
    # The stored execution remains authority. Optional body claims must agree,
    # including JSON types (True must not equal generation 1).
    for claim in ("project_id", "session_id", "model_ref"):
        if claim in inner:
            if claim not in execution:
                return None, False
            try:
                if json.dumps(inner[claim], sort_keys=True, allow_nan=False) != json.dumps(execution[claim], sort_keys=True, allow_nan=False):
                    return None, False
            except (TypeError, ValueError):
                return None, False
    return inner, True


def _validate_test_refs(context: Mapping[str, Any], refs: Any, *, source_sha256: str,
                        source_artifact_id: str, source_path: str, entrypoint: str,
                        expected_version: str, require_current_worker: bool) -> list[dict[str, Any]]:
    if not isinstance(refs, list) or not refs or len(refs) > 64:
        raise PreWriteRefusal("RECIPE_TEST_REQUIRED", "test_refs must contain 1 to 64 durable test operation ids")
    if any(not isinstance(ref, str) or not ref or len(ref) > 128 for ref in refs) or len(set(refs)) != len(refs):
        raise PreWriteRefusal("INVALID_REQUEST", "test_refs must be unique nonempty operation ids")
    rows = []
    store = context["operation_store"]
    for ref in refs:
        record = store.get_operation(ref)
        metadata = record.get("metadata") if isinstance(record, Mapping) else None
        stored_execution = metadata.get("execution") if isinstance(metadata, Mapping) else None
        arguments, durable_java_operation = _durable_java_test_arguments(record, metadata, context["project_id"])
        result = record.get("result") if isinstance(record, Mapping) else None
        data = result.get("data") if isinstance(result, Mapping) else None
        result_execution = result.get("execution") if isinstance(result, Mapping) else None
        worker_reply = data.get("worker") if isinstance(data, Mapping) else None
        readback = data.get("readback") if isinstance(data, Mapping) else None
        before = data.get("before") if isinstance(data, Mapping) else None
        after = data.get("after") if isinstance(data, Mapping) else None
        model_ref = result_execution.get("model_ref") if isinstance(result_execution, Mapping) else None
        source_record = store.get_metadata("artifacts", source_artifact_id)
        provenance = source_record.get("provenance") if isinstance(source_record, Mapping) else None
        path_registered = (isinstance(provenance, Mapping)
                           and isinstance(provenance.get("source_project_relative_path"), str)
                           and source_record.get("path") == source_path)
        worker_execution_observed = False
        job_id = record.get("job_id") if isinstance(record, Mapping) else None
        try:
            job_record = store.operation_job(ref) if hasattr(store, "operation_job") else None
        except Exception:
            job_record = None
        if not isinstance(job_id, str) or not job_id:
            job_id = job_record.get("job_id") if isinstance(job_record, Mapping) else None
        job_terminal = (isinstance(job_record, Mapping) and job_record.get("status") == "SUCCEEDED"
                        and job_record.get("operation_id") == ref and job_record.get("job_id") == job_id)
        if isinstance(job_id, str) and job_id:
            try:
                event_rows = store.events(job_id, offset=0, limit=1000)
            except Exception:
                event_rows = []
            execution_events = [row.get("metadata") for row in event_rows
                                if isinstance(row, Mapping) and row.get("event") == "worker_request"
                                and isinstance(row.get("metadata"), Mapping)
                                and row["metadata"].get("kind") == "code_execute"
                                and row["metadata"].get("operation_id") == record.get("operation_id")]
            submitted = [row for row in execution_events if row.get("phase") == "submitted"]
            observed = [row for row in execution_events if row.get("phase") == "observed"
                        and row.get("status") == "SUCCEEDED"]
            if len(submitted) == 1 and len(observed) == 1:
                sent, received = submitted[0], observed[0]
                sent_payload = sent.get("metadata")
                received_payload = received.get("metadata")
                # V2 events bind a basename and source digest, not a path.
                # The persisted public request independently binds the full
                # project-relative path below. Preserve historical v1 path
                # evidence only when the event is actually a v1 path frame.
                v2_source = False
                if isinstance(sent_payload, Mapping) and "source_name" in sent_payload:
                    from ._java_worker import _SOURCE_BINDING_WORKER_BUILD_ID
                    observed_reply = received.get("reply")
                    observed_result = (observed_reply.get("result")
                                       if isinstance(observed_reply, Mapping) else None)
                    runtime_observation = (result_execution.get("runtime_observation")
                                           if isinstance(result_execution, Mapping) else None)
                    runtime_identity = (runtime_observation.get("runtime_identity")
                                        if isinstance(runtime_observation, Mapping) else None)
                    v2_source = bool(
                        "source_artifact" not in sent_payload
                        and sent_payload.get("type") == "code_execute"
                        and sent_payload.get("request_id") == sent.get("request_id")
                        and sent_payload.get("source_name") == PurePosixPath(source_path).name
                        and sent_payload.get("source_snapshot_b64") == "<redacted>"
                        and sent_payload.get("expected_source_sha256") == source_sha256
                        and sent_payload.get("expected_worker_build_id") == _SOURCE_BINDING_WORKER_BUILD_ID
                        and isinstance(readback, Mapping)
                        and readback.get("worker_build_id") == _SOURCE_BINDING_WORKER_BUILD_ID
                        and isinstance(runtime_identity, Mapping)
                        and isinstance(runtime_identity.get("worker_instance_id"), str)
                        and bool(runtime_identity["worker_instance_id"])
                        and sent_payload.get("expected_worker_instance_id") == runtime_identity["worker_instance_id"]
                        and readback.get("worker_instance_id") == runtime_identity["worker_instance_id"]
                        and isinstance(data, Mapping) and data.get("source_binding_verified") is True
                        and isinstance(observed_reply, Mapping)
                        and observed_reply.get("ok") is True
                        and observed_reply.get("status") == "SUCCEEDED"
                        and observed_reply.get("type") == "code_execute"
                        and observed_reply.get("request_id") == sent.get("request_id")
                        and observed_reply.get("_source_binding_verified") is True
                        and isinstance(observed_result, Mapping)
                        and all(observed_result.get(key) == readback.get(key)
                                for key in ("executed", "model_tag", "source_sha256", "entrypoint",
                                            "worker_build_id", "worker_instance_id"))
                    )
                legacy_source = (isinstance(sent_payload, Mapping)
                                 and "source_name" not in sent_payload
                                 and "source_snapshot_b64" not in sent_payload
                                 and _worker_source_path_matches(sent_payload.get("source_artifact"), source_path))
                worker_execution_observed = bool(
                    sent.get("request_id") == received.get("request_id")
                    and sent.get("request_hash") == received.get("request_hash")
                    and isinstance(sent.get("request_id"), str) and sent["request_id"]
                    and isinstance(sent_payload, Mapping)
                    and isinstance(received_payload, Mapping)
                    and sent_payload == received_payload
                    and (v2_source or legacy_source)
                    and sent_payload.get("entrypoint") == entrypoint
                    and isinstance(model_ref, Mapping)
                    and sent_payload.get("tag") == model_ref.get("model_tag")
                )
        evidence_checks = {
            "operation_terminal": job_terminal and isinstance(record, Mapping) and record.get("status") == "SUCCEEDED"
                                  and (record.get("operation") == "code.execute_java" or durable_java_operation),
            "project_and_arguments": isinstance(metadata, Mapping)
                                     and durable_java_operation
                                     and isinstance(stored_execution, Mapping)
                                     and stored_execution.get("project_id") == context["project_id"]
                                     and isinstance(arguments, Mapping)
                                     and arguments.get("source_artifact") == source_path
                                     and arguments.get("entrypoint") == entrypoint
                                     and arguments.get("mode") in {"trusted", "execute"},
            "registered_source": isinstance(source_record, Mapping)
                                and source_record.get("schema_version") == 2
                                and source_record.get("project_id") == context["project_id"]
                                and source_record.get("role") in _SOURCE_ROLES
                                and source_record.get("sha256") == source_sha256 and path_registered,
            "host_success": isinstance(result, Mapping) and result.get("success") is True
                            and isinstance(data, Mapping) and data.get("execution_success") is True
                            and data.get("source_sha256") == source_sha256
                            and data.get("entrypoint") == entrypoint,
            "worker_reply": isinstance(worker_reply, Mapping) and worker_reply.get("ok") is True
                           and isinstance(worker_reply.get("result"), Mapping),
            "readback": isinstance(readback, Mapping) and isinstance(worker_reply, Mapping)
                        and readback == worker_reply.get("result")
                        and readback.get("executed") is True and isinstance(model_ref, Mapping)
                        and readback.get("model_tag") == model_ref.get("model_tag")
                        and readback.get("source_sha256") == source_sha256
                        and readback.get("entrypoint") == entrypoint,
            "model_snapshots": isinstance(model_ref, Mapping)
                              and isinstance(before, Mapping) and before.get("model_tag") == model_ref.get("model_tag")
                              and isinstance(before.get("fingerprint"), str) and bool(before.get("fingerprint"))
                              and type(before.get("external_event_counter")) is int
                              and isinstance(after, Mapping) and after.get("model_tag") == model_ref.get("model_tag")
                              and isinstance(after.get("fingerprint"), str) and bool(after.get("fingerprint"))
                              and type(after.get("external_event_counter")) is int,
            "outer_execution_identity": isinstance(result_execution, Mapping) and isinstance(model_ref, Mapping)
                                       and result_execution.get("project_id") == context["project_id"]
                                       and result_execution.get("session_id") == model_ref.get("session_id")
                                       and result_execution.get("operation_id") == record.get("operation_id")
                                       and result_execution.get("request_id") == record.get("request_id")
                                       and type(result_execution.get("dirty")) is bool,
            "observed_worker_event_pair": worker_execution_observed,
        }
        if not all(evidence_checks.values()):
            raise PreWriteRefusal("RECIPE_TEST_UNVERIFIED", "test_ref must resolve to a durable same-project Worker execution of this registered source SHA and entrypoint",
                                  details={"test_ref": ref, "scope": "EXECUTION_SMOKE",
                                           "failed_checks": [name for name, valid in evidence_checks.items()
                                                             if not valid]})
        try:
            from ._execution_contract import model_ref_from_mapping
            bound_ref = model_ref_from_mapping(dict(model_ref))
        except Exception as exc:
            raise PreWriteRefusal("RECIPE_TEST_UNVERIFIED", "test_ref has an invalid exact ModelRef",
                                  details={"test_ref": ref}) from exc
        if require_current_worker:
            binding = context["backend"].model_project_binding(bound_ref.as_dict())
            if (binding != {"attribution": "PROJECT_BOUND", "project_id": context["project_id"]}
                    or bound_ref.server_instance_id != context["execution_service"].ledger.server_instance_id
                    or bound_ref.session_id != context["execution_service"].ledger.session_id):
                raise PreWriteRefusal("RECIPE_TEST_UNVERIFIED", "test_ref ModelRef is not bound to this project and attached server",
                                      details={"test_ref": ref})
        runtime = _test_runtime_observation(context, record, expected_version=expected_version,
                                            require_current_worker=require_current_worker)
        if runtime is None:
            raise PreWriteRefusal("RECIPE_TEST_UNVERIFIED", "test_ref has no exact observed runtime identity for the attached Worker",
                                  details={"test_ref": ref, "scope": "EXECUTION_SMOKE"})
        rows.append({"test_ref": ref, "operation_id": record["operation_id"],
                     "source_artifact": source_artifact_id, "source_sha256": source_sha256,
                     "entrypoint": entrypoint, "status": "SUCCEEDED_EXECUTION_SMOKE",
                     "scope": "EXECUTION_SMOKE", "durable": True, **runtime,
                     "model_ref": bound_ref.as_dict()})
    return rows


def _validate_input_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, Mapping) or len(json.dumps(schema, ensure_ascii=False).encode("utf-8")) > 64 * 1024:
        raise PreWriteRefusal("RECIPE_INVALID", "input_schema must be a JSON Schema object no larger than 64 KiB")
    try:
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(dict(schema))
        if schema.get("type") != "object":
            raise ValueError("recipe input schema root type must be object")
        copied = json.loads(json.dumps(dict(schema), sort_keys=True, allow_nan=False))
    except Exception as exc:
        raise PreWriteRefusal("RECIPE_INVALID", "input_schema is not a strict valid Draft 2020-12 object schema",
                              details={"cause_type": type(exc).__name__}) from exc
    return copied


def recipe_register(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"source_artifact", "input_schema", "test_refs", "entrypoint"})
    if "entrypoint" in body and (not isinstance(body["entrypoint"], str) or not body["entrypoint"].strip()
                                 or len(body["entrypoint"]) > 256):
        raise PreWriteRefusal("INVALID_REQUEST", "explicit recipe entrypoint must be a nonempty bounded string")
    _model_state(context, model_tag)
    _require_context(context, "project_root", "project_id", "operation_store", "host_identity",
                     "engine_host_identity", "request_id", "operation_id", "model_ref", "source_revision")
    admitted_root_binding = context.get("project_root_binding")
    expected_project_identity = getattr(admitted_root_binding, "identity", None)
    if admitted_root_binding is not None:
        _bound_project_root_identity(context, admitted_root_binding)
        _check_bound_project_root(admitted_root_binding)
    resolved, _record, description, _snapshot = _resolve_recipe_source(
        context, body.get("source_artifact"), body.get("entrypoint", ""))
    input_schema = _validate_input_schema(body.get("input_schema"))
    from ._g3_model_delivery import _current_version
    exact_version = _current_version(worker)
    evidence = _validate_test_refs(context, body.get("test_refs"), source_sha256=resolved["sha256"],
                                   source_artifact_id=resolved["artifact_id"],
                                   source_path=resolved["relative_path"], entrypoint=description["entrypoint"],
                                   expected_version=exact_version, require_current_worker=True)
    recipe = {
        "schema": MODEL_RECIPE_SCHEMA,
        "version": 1,
        "runtime": {"comsol_versions": [exact_version]},
        "source": {"artifact_id": resolved["artifact_id"], "sha256": resolved["sha256"],
                   "entrypoint": description["entrypoint"]},
        "input_schema": input_schema,
        "test_refs": [row["test_ref"] for row in evidence],
        "accepted_test_evidence": evidence,
    }
    raw = json.dumps(recipe, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MODEL_RECIPE_MAX_BYTES:
        raise PreWriteRefusal("RECIPE_INVALID", "registered recipe exceeds the 256 KiB bound")
    digest = hashlib.sha256(raw).hexdigest()
    relative = f"recipes/{digest}.json"
    from ._artifact_store import (ArtifactStore, _capture_project_artifact_identity,
                                  _ensure_pinned_registered_directory, _hash_regular_artifact,
                                  _pinned_record_identity, publish_parameter_table_bytes_no_clobber,
                                  register_project_artifact)
    if admitted_root_binding is not None:
        _check_bound_project_root(admitted_root_binding)
        _ensure_pinned_registered_directory(admitted_root_binding, ("recipes",))
    store = ArtifactStore(Path(context["project_root"]))
    target = store.resolve_safe_path(relative, allow_overwrite=True)
    if target.exists():
        if admitted_root_binding is None:
            existing_sha, existing_identity = _hash_regular_artifact(target)
        else:
            pinned, existing_sha = _capture_project_artifact_identity(admitted_root_binding, PurePosixPath(relative).parts)
            existing_identity = _pinned_record_identity(admitted_root_binding, pinned)
        if existing_sha != digest or existing_identity["size"] != len(raw):
            raise PreWriteRefusal("ARTIFACT_HASH_MISMATCH", "content-addressed recipe filename contains different bytes")
    else:
        if admitted_root_binding is None:
            private_mkdir(target.parent, parents=True, exist_ok=True)
        publish_parameter_table_bytes_no_clobber(
            context["project_root"], relative, raw,
            expected_project_identity=expected_project_identity,
        )
    registered = register_project_artifact(
        context["project_root"], context["operation_store"], relative,
        project_id=str(context["project_id"]), role="code_recipe", classification="project_local",
        host_identity=str(context["host_identity"]), engine_host_identity=str(context["engine_host_identity"]),
        request_id=str(context["request_id"]), registering_operation_id=str(context["operation_id"]),
        artifact_type="application/json", format_version=MODEL_RECIPE_FORMAT,
        provenance_fields={"source_artifact_sha256": resolved["sha256"],
                           "test_refs": [row["test_ref"] for row in evidence],
                           "registered_model_ref": context["model_ref"],
                           "registered_source_revision": context["source_revision"]},
        project_root_binding=admitted_root_binding,
        expected_project_identity=expected_project_identity,
    )
    return {"status": "REGISTERED", "recipe_id": registered["artifact_id"],
            "recipe_artifact": {"artifact_id": registered["artifact_id"], "sha256": registered["sha256"],
                                "size_bytes": registered["size"], "role": "code_recipe"},
            "source_artifact": {"artifact_id": resolved["artifact_id"], "sha256": resolved["sha256"],
                                "entrypoint": description["entrypoint"]},
            "runtime": recipe["runtime"], "test_refs": evidence,
            "input_schema_sha256": hashlib.sha256(json.dumps(input_schema, sort_keys=True, separators=(",", ":"),
                                                       allow_nan=False).encode("utf-8")).hexdigest(),
            "immutable": True, "model_ref": context["model_ref"], "source_revision": context["source_revision"]}


def _read_code_recipe(context: Mapping[str, Any], recipe_id: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    binding = context.get("project_root_binding")
    if binding is None:
        resolved = _resolve_registered(context, recipe_id, max_size=MODEL_RECIPE_MAX_BYTES)
        record = context["operation_store"].get_metadata("artifacts", resolved["artifact_id"])
    else:
        _require_context(context, "project_root", "project_id", "operation_store", "backend")
        if not isinstance(recipe_id, str) or _SHA256.fullmatch(recipe_id) is None:
            raise PreWriteRefusal("ARTIFACT_NOT_FOUND", "recipe_id must be a registered lowercase SHA-256 identifier")
        record = context["operation_store"].get_metadata("artifacts", recipe_id)
    if (not isinstance(record, Mapping) or record.get("schema_version") != 2
            or record.get("role") != "code_recipe" or record.get("artifact_type") != "application/json"
            or record.get("format_version") != MODEL_RECIPE_FORMAT):
        raise PreWriteRefusal("ARTIFACT_ROLE_MISMATCH", "recipe_id is not an immutable registered code_recipe artifact")
    if binding is None:
        handle, before = _open_registered_source(resolved)
        try:
            raw = handle.read(MODEL_RECIPE_MAX_BYTES + 1)
            _check_registered_identity(resolved, before, handle, raw)
        finally:
            handle.close()
    else:
        from ._artifact_store import local_artifact_host_identity, local_engine_host_identity
        raw_ref = context.get("model_ref")
        server_id = raw_ref.get("server_instance_id") if isinstance(raw_ref, Mapping) else None
        server_id = server_id or getattr(getattr(context.get("execution_service"), "ledger", None), "server_instance_id", None)
        if not isinstance(server_id, str) or not server_id:
            raise PreWriteRefusal("MANAGED_CONTEXT_REQUIRED", "registered artifact resolution lacks the attached server identity")
        if (type(record.get("schema_version")) is not int or record.get("artifact_id") != recipe_id
                or record.get("sha256") != recipe_id or record.get("classification") != "project_local"
                or not isinstance(context["project_id"], str) or not context["project_id"].strip()
                or record.get("project_id") != context["project_id"]
                or record.get("project_root_identity") != _bound_project_root_identity(context, binding)
                or record.get("host_identity") != local_artifact_host_identity()
                or record.get("engine_host_identity") != local_engine_host_identity(context["backend"].endpoint_key)):
            raise PreWriteRefusal("ARTIFACT_SCOPE_MISMATCH", "registered recipe belongs to a different project or host")
        relative = record.get("path")
        portable = PurePosixPath(relative) if isinstance(relative, str) else None
        if (portable is None or portable.is_absolute() or portable.as_posix() != relative
                or len(portable.parts) != 3 or portable.parts[:2] != ("g2_artifacts", "registered")
                or re.fullmatch(re.escape(recipe_id) + r"(?:\.[a-z0-9]{1,16})?", portable.name) is None):
            raise PreWriteRefusal("ARTIFACT_IDENTITY_MISMATCH", "registered recipe path is not canonical content-addressed storage")
        if (type(record.get("size")) is not int or not 0 < record["size"] <= MODEL_RECIPE_MAX_BYTES
                or not isinstance(record.get("file_identity"), Mapping)):
            raise PreWriteRefusal("ARTIFACT_IDENTITY_MISMATCH", "registered recipe size or file identity is invalid")
        try:
            _check_bound_project_root(binding)
            raw, identity = binding.read_file(portable.parts, max_bytes=MODEL_RECIPE_MAX_BYTES)
            _check_bound_project_root(binding)
        except ExecutionContractError as exc:
            raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
        if identity != record["file_identity"]:
            raise PreWriteRefusal("ARTIFACT_CHANGED", "registered recipe file identity changed during its pinned read")
        resolved = {"artifact_id": recipe_id, "path": str(binding.path.joinpath(*portable.parts)),
                    "relative_path": relative, "sha256": recipe_id, "size": record["size"],
                    "file_identity": dict(identity), "role": record["role"],
                    "classification": record["classification"], "record_schema_version": 2}
    if len(raw) != resolved["size"] or hashlib.sha256(raw).hexdigest() != resolved["sha256"]:
        raise PreWriteRefusal("ARTIFACT_HASH_MISMATCH", "recipe bytes differ from their registered content address")
    recipe = _strict_json(raw, code="RECIPE_INVALID")
    expected_keys = {"schema", "version", "runtime", "source", "input_schema", "test_refs", "accepted_test_evidence"}
    if set(recipe) != expected_keys or recipe.get("schema") != MODEL_RECIPE_SCHEMA or type(recipe.get("version")) is not int or recipe["version"] != 1:
        raise PreWriteRefusal("RECIPE_VERSION_UNSUPPORTED", "recipe schema, version or fields are unsupported")
    runtime = recipe.get("runtime")
    versions = runtime.get("comsol_versions") if isinstance(runtime, Mapping) else None
    if not isinstance(versions, list) or not versions or len(versions) > 16:
        raise PreWriteRefusal("RECIPE_INVALID", "recipe runtime compatibility declaration is malformed")
    source = recipe.get("source")
    if (not isinstance(source, Mapping) or set(source) != {"artifact_id", "sha256", "entrypoint"}
            or source.get("artifact_id") != source.get("sha256") or not isinstance(source.get("sha256"), str)
            or _SHA256.fullmatch(source["sha256"]) is None or not isinstance(source.get("entrypoint"), str)):
        raise PreWriteRefusal("RECIPE_INVALID", "recipe source identity is malformed")
    _validate_input_schema(recipe.get("input_schema"))
    return recipe, resolved


def recipe_run(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    body, context = _arguments(arguments, {"recipe_id", "arguments"})
    _service, _ref, state = _model_state(context, model_tag)
    _require_context(context, "project_root", "project_id", "operation_store", "backend", "model_ref",
                     "host_identity", "engine_host_identity", "operation_id", "request_id", "project_authorizer")
    if "trusted_code" not in _service.ledger.permissions:
        raise PreWriteRefusal("PERMISSION_DENIED", "code.recipe_run requires trusted_code permission")
    authorize = context.get("project_authorizer")
    if not callable(authorize):
        raise PreWriteRefusal("PROJECT_AUTHORITY_UNAVAILABLE", "trusted-code project policy is unavailable")
    try:
        authorize(str(context["project_id"]), "trusted_code")
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details=dict(exc.details)) from exc
    recipe, recipe_resolved = _read_code_recipe(context, body.get("recipe_id"))
    data = body.get("arguments")
    if not isinstance(data, Mapping):
        raise PreWriteRefusal("INVALID_REQUEST", "arguments must be an object")
    try:
        from jsonschema import Draft202012Validator
        errors = sorted(Draft202012Validator(recipe["input_schema"]).iter_errors(dict(data)),
                        key=lambda item: list(item.absolute_path))
    except Exception as exc:
        raise PreWriteRefusal("RECIPE_INVALID", "stored input_schema cannot be evaluated",
                              details={"cause_type": type(exc).__name__}) from exc
    if errors:
        raise PreWriteRefusal("RECIPE_ARGUMENTS_INVALID", "arguments do not satisfy the registered JSON Schema",
                              details={"validation_errors": [item.message[:240] for item in errors[:16]]})
    from ._g3_model_delivery import _current_version, _parse_version_declaration
    actual_version = _current_version(worker)
    try:
        admitted = {_parse_version_declaration(value) for value in recipe["runtime"]["comsol_versions"]}
        actual = _parse_version_declaration(actual_version)
    except (ValueError, TypeError) as exc:
        raise PreWriteRefusal("RUNTIME_VERSION_UNAVAILABLE", "recipe or attached Worker has no explicit release/build") from exc
    if actual not in admitted:
        raise PreWriteRefusal("RUNTIME_VERSION_MISMATCH", "recipe does not admit this exact COMSOL release/build",
                              details={"actual_comsol_version": actual_version,
                                       "admitted_comsol_versions": recipe["runtime"]["comsol_versions"]})
    source_id = recipe["source"]["artifact_id"]
    source, _source_record, description, snapshot = _resolve_recipe_source(
        context, source_id, recipe["source"]["entrypoint"])
    if description["source_sha256"] != recipe["source"]["sha256"] or description["entrypoint"] != recipe["source"]["entrypoint"]:
        raise PreWriteRefusal("ARTIFACT_HASH_MISMATCH", "recipe source no longer matches the registered source SHA/entrypoint")
    evidence = _validate_test_refs(context, recipe["test_refs"], source_sha256=source["sha256"],
                                   source_artifact_id=source["artifact_id"], source_path=source["relative_path"],
                                   entrypoint=description["entrypoint"], expected_version=actual_version,
                                   require_current_worker=False)
    if evidence != recipe["accepted_test_evidence"]:
        raise PreWriteRefusal("RECIPE_TEST_UNVERIFIED", "registered execution-smoke evidence differs from current durable records")
    model = worker.client().model(model_tag)
    before = worker.backend_snapshot(model_tag)
    from ._g2_code import execution_result
    try:
        reply = worker.execute_java(model_tag, snapshot.path.name, description["entrypoint"], dict(data),
                                    source_bytes=snapshot.raw_bytes,
                                    expected_source_sha256=snapshot.sha256,
                                    request_id=str(context["operation_id"]))
    except Exception as exc:
        preserved = getattr(exc, "reply", None)
        if isinstance(preserved, Mapping) and preserved.get("source_operation_dispatched") is False:
            # Capability refusal happened before the code request frame; keep
            # the explicit no-dispatch proof as structured data.
            reply = dict(preserved)
        else:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "trusted recipe was dispatched; automatic replay is unsafe",
                                         stage="post_dispatch", details={"cause_type": type(exc).__name__,
                                                                          "safe_retry": False, "recipe_id": recipe_resolved["artifact_id"]}) from exc
    # Worker identity is checked before any after-snapshot or other Worker
    # read. Once a dispatched action has an incomplete/mismatched success
    # receipt, the result is UNKNOWN and no later observation may downgrade it.
    result = execution_result(description=description, worker_reply=reply, before=before,
                              expected_model_tag=model_tag)
    if result.get("success") is not True:
        data_result = result.get("data", {})
        data_result.update({"recipe_id": recipe_resolved["artifact_id"], "safe_retry": False,
                            "model_ref": context["model_ref"], "source_revision": state.revision})
        error = result.get("error") if isinstance(result.get("error"), Mapping) else {}
        unknown = error.get("code") == "EXECUTION_STATE_UNKNOWN"
        failure = {"code": error.get("code") or "ENGINE_CALL_FAILED",
                   "message": str(error.get("message") or "trusted recipe did not produce a verified execution"),
                   "safe_retry": False}
        status = "EXECUTION_STATE_UNKNOWN" if unknown else "FAILED"
        failure_data = {"status": status,
                "recipe_id": recipe_resolved["artifact_id"],
                "source_artifact": recipe["source"]["artifact_id"],
                "source_sha256": description["source_sha256"],
                "entrypoint": description["entrypoint"],
                "worker_result": data_result,
                "model_ref": context["model_ref"], "source_revision": state.revision}
        return {"success": False, "status": status,
                "error": failure,
                "execution_state_unknown": unknown,
                "partial_change": bool(data_result.get("partial_change", unknown)),
                "safe_retry": False,
                "data": failure_data}
    after = worker.backend_snapshot(model_tag)
    result = execution_result(description=description, worker_reply=reply, before=before, after=after,
                              expected_model_tag=model_tag)
    if result.get("success") is not True:
        # Identity was valid, but the subsequent observation itself may have
        # raced with the action; keep that outcome conservative.
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "trusted recipe outcome could not be observed safely",
                                     stage="post_dispatch", details={"source_sha256": description["source_sha256"],
                                                                      "safe_retry": False,
                                                                      "execution_state_unknown": True,
                                                                      "reply": result})
    return {"status": "EXECUTED", "recipe_id": recipe_resolved["artifact_id"],
            "source_artifact": recipe["source"]["artifact_id"], "source_sha256": description["source_sha256"],
            "entrypoint": description["entrypoint"], "runtime": actual_version,
            "worker_result": result["data"], "test_refs": evidence,
            "model_ref": context["model_ref"], "source_revision": state.revision,
            "execution_state_unknown": False, "safe_retry": False}


OPERATIONS = {
    "model.list": list_models,
    "model.create": create_model,
    "model.load": load_model,
    "model.tree": tree,
    "model.save": save_model,
    "model.clone": clone_model,
    "model.close": close_model,
    "code.recipe_register": recipe_register,
    "code.recipe_run": recipe_run,
}
