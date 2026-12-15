"""Artifact Store and Safe Export Service for COMSOL MCP (F08, F09).

Provides:
- Path containment validation preventing directory traversal and symlink escape.
- Pre-write outcome verification: refuses to export when evaluation has errors or cleanup failed.
- No-clobber field creation and verified overwrite with retained prior bytes.
- Bounded-memory chunk streaming reader (offset + length) without full-file RAM buffering.
- Strict format serialization: refuses non-finite JSON and unsupported formats.

The chunk reader is published as ``artifact.read`` so a host can request
bounded reads instead of receiving a whole array: NEXT_GOAL requires a real,
host-requestable artifact/chunk contract that pins the file's immutable hash,
size, offset, length and format, and explicitly rejects calling a
"read everything into memory and split it afterwards" implementation streaming.
"""
from __future__ import annotations

import base64
import csv
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes
import errno
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import stat
import sys
import tempfile
from threading import RLock
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Iterator, Mapping, Sequence

from ._execution_contract import ExecutionContractError
from ._platform_win_fs import private_mkdir


MAX_CHUNK_BYTES = 16 * 1024 * 1024
CSV_COLUMNS = (
    "axis", "expr", "outer", "inner", "point", "real", "imag", "unit",
    "coord_0", "coord_1", "coord_2",
)
_UNKNOWN_STATUS = {"UNKNOWN", "EXECUTION_STATE_UNKNOWN", "ENGINE_STATE_UNKNOWN", "STATE_UNKNOWN"}
_FAILED_STATUS = {"FAILED", "FAIL", "ERROR", "REFUSED", "REJECTED"}
_ARTIFACT_PROJECT_SCOPE: ContextVar[tuple[str, Any] | None] = ContextVar(
    "comsol_artifact_project_scope", default=None
)
_ARTIFACT_REGISTRY_LOCK = RLock()
_PROJECT_REGISTERED_ARTIFACTS: set[tuple[str, tuple[int, ...], str]] = set()
_PROJECT_ARTIFACT_IDENTITIES: dict[tuple[str, tuple[int, ...], str], tuple[int, ...]] = {}
_PROJECT_ARTIFACT_DIGESTS: dict[tuple[str, tuple[int, ...], str], str] = {}


@contextmanager
def authorized_artifact_project_scope(project_id: str, binding: Any):
    """Bind legacy path registrations to a host-authorized open project root.

    Only the managed dispatcher enters this scope, after ProjectAuthority has
    admitted the outer execution identity and opened its workspace binding.
    Domain request bodies cannot choose either value.
    """
    from ._project_root import ProjectRootBinding

    identity = getattr(binding, "identity", None)
    root = getattr(binding, "path", None)
    if (not isinstance(project_id, str) or not project_id
            or not isinstance(binding, ProjectRootBinding)
            or not isinstance(identity, tuple) or not identity
            or root is None or getattr(binding, "_closed", False)):
        raise _contract_error("PROJECT_IDENTITY_REQUIRED", "artifact registration requires an open authorized project binding")
    token = _ARTIFACT_PROJECT_SCOPE.set((project_id, binding))
    try:
        yield
    finally:
        _ARTIFACT_PROJECT_SCOPE.reset(token)


def _project_artifact_location(path: str | Path, *, worker_root: str | Path | None = None):
    scope = _ARTIFACT_PROJECT_SCOPE.get()
    if scope is None:
        return None
    project_id, binding = scope
    if getattr(binding, "_closed", False):
        return None
    try:
        root = Path(os.path.abspath(os.fspath(binding.path)))
        candidate = Path(os.path.abspath(os.fspath(Path(path).expanduser())))
        if worker_root is not None and Path(worker_root).resolve(strict=True) != root.resolve(strict=True):
            return None
        relative = candidate.relative_to(root)
        if (not relative.parts
                or any(not part or part in {".", ".."} or "/" in part or "\\" in part or "\x00" in part
                       for part in relative.parts)):
            return None
        identity = tuple(binding.identity)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None
    if not identity:
        return None
    # A still-open directory handle can outlive the name it was opened from.
    # Reopen the named root through the existing no-reparse binding API and
    # compare its native identity before using the path-keyed registry.
    try:
        from ._project_root import close_binding_releasing, open_project_root_binding
        current = open_project_root_binding(root)
        try:
            current_identity = tuple(current.identity)
        finally:
            close_binding_releasing(current, None)
    except ExecutionContractError as exc:
        if exc.details.get("cleanup_status") == "UNCONFIRMED":
            raise
        return None
    except Exception:
        return None
    if current_identity != identity:
        return None
    normalized = os.path.normcase(os.path.normpath(str(candidate)))
    return (project_id, identity, normalized), binding, tuple(relative.parts)


def _project_artifact_key(path: str | Path, *, worker_root: str | Path | None = None):
    location = _project_artifact_location(path, worker_root=worker_root)
    return None if location is None else location[0]


def _assert_project_root_name_identity(binding: Any, *, after_read: bool = False) -> None:
    """Ensure the authorized root path still names the open root handle."""
    from ._project_root import close_binding_releasing, open_project_root_binding

    code = "ARTIFACT_CHANGED" if after_read else "ACCESS_VIOLATION"
    message = ("bound project root name changed during artifact access" if after_read
               else "bound project root name no longer identifies the authorized root")
    current = None
    try:
        current = open_project_root_binding(binding.path)
        if tuple(current.identity) != tuple(binding.identity):
            raise _contract_error(code, message, stage="validation")
    except ExecutionContractError:
        raise
    except Exception as exc:
        raise _contract_error(code, message, stage="validation") from exc
    finally:
        if current is not None:
            close_binding_releasing(current, None)


def _bound_project_artifact_read_supported(binding: Any) -> bool:
    from ._project_root import ProjectRootBinding

    if not isinstance(binding, ProjectRootBinding) or binding._closed:
        return False
    api = getattr(binding, "_api", None)
    if api is not None:
        return bool(binding._handles) and all(callable(getattr(api, name, None)) for name in (
            "open_child_directory", "open_source_for_snapshot", "full_identity",
            "full_fingerprint", "relative_full_identity", "read_chunk", "info", "close",
        ))
    return (
        binding._fd is not None
        and os.open in getattr(os, "supports_dir_fd", set())
        and os.stat in getattr(os, "supports_dir_fd", set())
        and all(getattr(os, flag, 0) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"))
    )


def _contract_error(
    code: str,
    message: str,
    *,
    stage: str = "validation",
    details: Mapping[str, Any] | None = None,
) -> ExecutionContractError:
    return ExecutionContractError(code, message, stage=stage, details=details)


def trusted_project_root(worker: Any) -> Path:
    """Return the project root supplied by the trusted Worker configuration.

    A request body never supplies this value.  The persistent Java Worker exposes
    ``paths.resolved_project_root``; small test/adaptor Workers may expose
    ``paths.project_root`` or a backend-owned ``project_root``.  Falling back to
    the process cwd would make a file operation depend on whoever launched the
    daemon, so it is deliberately rejected.
    """
    paths = getattr(worker, "paths", None)
    candidate: Any = None
    if paths is not None:
        resolver = getattr(paths, "resolved_project_root", None)
        if resolver is not None:
            candidate = resolver() if callable(resolver) else resolver
        if candidate is None:
            candidate = getattr(paths, "project_root", None)
    if candidate is None:
        candidate = getattr(worker, "project_root", None)
    if candidate is None:
        raise _contract_error(
            "RUNTIME_CONFIGURATION_REQUIRED",
            "artifact operations require a trusted Worker project root; cwd is not an authorization source",
        )
    try:
        raw = Path(candidate).expanduser()
    except (TypeError, ValueError) as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root is not a valid path") from exc
    if not raw.is_absolute() or raw.is_symlink() or not raw.is_dir():
        raise _contract_error(
            "RUNTIME_CONFIGURATION_REQUIRED",
            f"trusted project root must be an existing non-symlink directory: {candidate!r}",
        )
    _assert_no_symlink_components(raw, field="trusted project root")
    try:
        root = raw.resolve(strict=True)
    except OSError as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root could not be resolved") from exc
    if not root.is_dir() or root.is_symlink():
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root is not a directory")
    if any(p in root.parts for p in ("site-packages", "dist-packages")):
        raise _contract_error(
            "RUNTIME_CONFIGURATION_REQUIRED",
            f"site-packages is not an authorized project root: {root!r}",
        )
    return root


def local_artifact_host_identity() -> str:
    """Return a stable, non-reversible identifier for this artifact host.

    This is provenance metadata, not an authentication token. A changed host
    name intentionally makes old project registrations fail closed.
    """
    host = socket.gethostname().strip().casefold()
    if not host:
        raise _contract_error("ARTIFACT_HOST_UNVERIFIED", "local artifact host identity is unavailable")
    return hashlib.sha256(host.encode("utf-8")).hexdigest()


def project_root_identity(project_root: str | Path) -> str:
    """Hash a normalized absolute project root without publishing its path."""
    try:
        root = Path(project_root).expanduser().resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "project root could not be resolved") from exc
    if not root.is_dir() or root.is_symlink():
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "project root must be an existing directory")
    normalized = os.path.normcase(os.path.normpath(str(root)))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def local_engine_host_identity(endpoint: Any) -> str:
    """Prove that a COMSOL endpoint is loopback-local before using local files."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise _contract_error("ARTIFACT_HOST_UNVERIFIED", "COMSOL endpoint identity is unavailable")
    value = endpoint.strip()
    if value.startswith("["):
        end = value.find("]")
        host = value[1:end] if end > 0 else ""
    else:
        host = value.rsplit(":", 1)[0] if ":" in value else value
    if host.casefold() == "localhost":
        return local_artifact_host_identity()
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise _contract_error(
            "ARTIFACT_HOST_UNVERIFIED",
            "only a literal loopback COMSOL endpoint can use this local project artifact route",
        ) from exc
    if not address.is_loopback:
        raise _contract_error(
            "ARTIFACT_HOST_UNVERIFIED",
            "COMSOL endpoint is not loopback-local; project file visibility on a remote engine is unverified",
        )
    return local_artifact_host_identity()


def _hash_regular_artifact(path: Path) -> tuple[str, dict[str, int]]:
    handle, before = _open_pinned_artifact(path)
    digest = hashlib.sha256()
    try:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
        _assert_pinned_artifact_stable(path, before, after)
    finally:
        handle.close()
    identity = {
        "device": int(before.st_dev),
        "inode": int(before.st_ino),
        "size": int(before.st_size),
        "mtime_ns": int(getattr(before, "st_mtime_ns", int(before.st_mtime * 1_000_000_000))),
    }
    return digest.hexdigest(), identity

def _pinned_record_identity(binding: Any, identity: tuple[int, ...]) -> dict[str, int]:
    """Project a bound-read identity tuple into the record's file_identity shape.

    The shape follows the handle API that produced the tuple, exactly as
    _capture_project_artifact_identity chose it: a bound POSIX read yields
    _file_identity (dev, inode, size, mtime_ns, ctime_ns) and a native Windows
    bound read yields full_fingerprint order (volume, file_id, size, created,
    changed, written, links).  Both reduce to the schema-v2 record fields, so a
    pinned registration records the same fields an unpinned one does, and the
    same-size content-change attributes that _assert_pinned_artifact_stable
    compares are the ones carried here.
    """
    if getattr(binding, "_api", None) is not None:
        device, inode, size, _created, _changed, written, _links = identity
        return {"device": int(device), "inode": int(inode), "size": int(size),
                "mtime_ns": (int(written) - 116_444_736_000_000_000) * 100}
    device, inode, size, mtime_ns, _ctime_ns = identity
    return {"device": int(device), "inode": int(inode), "size": int(size), "mtime_ns": int(mtime_ns)}


def _pinned_artifact_blocks(binding: Any, relative_parts: Sequence[str], *, _borrow_source=None,
                            _expected_source=None) -> Iterator[bytes]:
    """Stream one project file from a handle opened under the bound root object.

    The handle is opened beneath the already-open project root (native no-reparse
    chain on Windows, directory-descriptor chain on POSIX) and is closed when the
    generator is exhausted or closed, so no later pathname lookup can substitute a
    same-named directory.  The caller also closes the generator on failure.
    """
    api = getattr(binding, "_api", None)
    if api is not None:
        with _open_bound_project_artifact_windows(binding, relative_parts, _borrow_source=_borrow_source) as (handle, fingerprint):
            if _expected_source is not None and _windows_project_artifact_identity(fingerprint) != _expected_source:
                raise _contract_error("ARTIFACT_CHANGED", "registration source changed before copy")
            remaining = int(fingerprint[1])
            while remaining > 0:
                block = api.read_chunk(handle, min(1024 * 1024, remaining))
                if not block:
                    break
                if len(block) > remaining:
                    raise _contract_error("ARTIFACT_CHANGED", "pinned registration stream exceeded its fingerprinted size")
                remaining -= len(block)
                yield block
            if remaining:
                raise _contract_error("ARTIFACT_CHANGED", "pinned registration stream ended before its fingerprinted size")
        return
    with _open_bound_project_artifact(binding, relative_parts) as (fd, _before, _parent_fd, _name):
        if _expected_source is not None and _file_identity(_before) != _expected_source:
            raise _contract_error("ARTIFACT_CHANGED", "registration source changed before copy")
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                return
            yield block


class _RegisteredDirectoryFailure(Exception):
    """A directory open/create failed and all handles owned by that stage closed."""

    def __init__(self, cause: OSError, *, created: int, create_attempted: bool):
        super().__init__("registered artifact directory could not be opened or created")
        self.cause = cause
        self.created = created
        self.create_attempted = create_attempted


def _ensure_pinned_registered_directory(binding: Any, relative_parts: Sequence[str]) -> None:
    """Create missing project-relative directories from the bound root object.

    Each component is opened, and created when absent, relative to an already open
    directory object, so a project root name replaced after the binding never
    receives the new directory.  Every opened component is re-identified before the
    next one is descended; nothing here trusts a pathname.
    """
    from ._project_root import _close_owned, _propagate_cleanup_interrupts

    api = getattr(binding, "_api", None)
    created = 0
    create_attempted = False
    if api is not None:
        from ._windows_parameter_publish import _component

        root_handle = binding._handles[-1]
        if tuple(api.info(root_handle, directory=True)[0]) != tuple(binding.identity):
            raise _contract_error("ACCESS_VIOLATION", "bound Windows project root identity changed")
        current = root_handle
        opened: list[object] = []
        try:
            for index, component in enumerate(relative_parts):
                _component(component)
                add_directory = index < len(relative_parts) - 1
                try:
                    child = api.open_child_directory(current, component, add_directory=add_directory)
                except FileNotFoundError:
                    create_attempted = True
                    try:
                        child = api.create_child_directory(current, component, add_directory=add_directory)
                    except OSError as exc:
                        raise _RegisteredDirectoryFailure(exc, created=created, create_attempted=True) from exc
                    created += 1
                except OSError as exc:
                    raise _RegisteredDirectoryFailure(exc, created=created, create_attempted=create_attempted) from exc
                opened.append(child)
                identity = tuple(api.full_identity(child, directory=True))
                if tuple(api.relative_full_identity(current, component, directory=True)) != identity:
                    raise _contract_error("ACCESS_VIOLATION", "registered artifact directory changed while opening")
                current = child
        finally:
            failures, interrupts = _close_owned(api.close, reversed(opened))
            if interrupts:
                _propagate_cleanup_interrupts(interrupts)
            if failures:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "registered directory handle release could not be confirmed",
                    details={"cleanup_status": "UNCONFIRMED", "cleanup_failure_count": len(failures)},
                    stage="post_dispatch",
                ) from failures[0]
        return
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptors: list[int] = [os.dup(binding._fd)]
    try:
        opened_root = os.fstat(descriptors[0])
        if (int(opened_root.st_dev), int(opened_root.st_ino)) != tuple(binding.identity):
            raise _contract_error("ACCESS_VIOLATION", "bound project root object changed")
        current = descriptors[0]
        for component in relative_parts:
            try:
                child = os.open(component, dir_flags, dir_fd=current)
            except FileNotFoundError:
                try:
                    private_mkdir(component, dir_fd=current)
                    created += 1
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise _RegisteredDirectoryFailure(exc, created=created, create_attempted=True) from exc
                try:
                    child = os.open(component, dir_flags, dir_fd=current)
                except OSError as exc:
                    raise _RegisteredDirectoryFailure(exc, created=created, create_attempted=True) from exc
            except OSError as exc:
                raise _RegisteredDirectoryFailure(exc, created=created, create_attempted=bool(created)) from exc
            descriptors.append(child)
            opened_child = os.fstat(child)
            named = os.stat(component, dir_fd=current, follow_symlinks=False)
            if (not stat.S_ISDIR(opened_child.st_mode) or not stat.S_ISDIR(named.st_mode)
                    or (opened_child.st_dev, opened_child.st_ino) != (named.st_dev, named.st_ino)):
                raise _contract_error("ACCESS_VIOLATION", "registered artifact directory changed while opening")
            current = child
    finally:
        failures, interrupts = _close_owned(os.close, reversed(descriptors))
        if interrupts:
            _propagate_cleanup_interrupts(interrupts)
        if failures:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "registered directory descriptor release could not be confirmed",
                details={"cleanup_status": "UNCONFIRMED", "cleanup_failure_count": len(failures)},
                stage="post_dispatch",
            ) from failures[0]




def _pinned_registered_destination(binding: Any, root: Path, digest: str,
                                   relative_parts: Sequence[str], record: Any) -> Path:
    """Return a registered artifact path only after a bound-root read proves it.

    The reuse branch otherwise resolves by pathname, so a same-named directory
    that replaced the admitted root can serve a moved or hard-linked copy of the
    registered inode and the call would hand back a path inside that substitute.
    Reading the registered name beneath the admitted root object instead proves
    digest, size and file identity at use time; the bound open also re-anchors the
    root name before and after the stream, so a substituted root is refused.
    """
    record_identity, registered_digest = _capture_project_artifact_identity(binding, tuple(relative_parts))
    if registered_digest != digest:
        raise _contract_error("ARTIFACT_HASH_MISMATCH", "registered artifact bytes no longer match artifact_id")
    observed = _pinned_record_identity(binding, record_identity)
    recorded = record.get("file_identity") if isinstance(record, Mapping) else None
    if isinstance(recorded, Mapping) and any(recorded.get(key) != observed[key]
                                             for key in ("device", "inode", "size", "mtime_ns")):
        raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered artifact file identity changed")
    anchored = Path(root)
    for part in relative_parts:
        anchored = anchored / part
    return anchored


def _registered_source_witness(binding, fingerprint, project_id, root_id, relative, digest, operation_id):
    """Bind the original handle (including full Windows IDs) without exposing raw IDs."""
    facts = ["registered-source/v1", project_id, root_id, tuple(binding.identity),
             relative, digest, tuple(fingerprint), operation_id]
    return hashlib.sha256(json.dumps(facts, separators=(",", ":")).encode()).hexdigest()


def register_project_artifact(
    project_root: str | Path,
    operation_store: Any,
    source_relative_path: Any,
    *,
    project_id: str,
    role: str,
    classification: str,
    host_identity: str,
    engine_host_identity: str,
    request_id: str,
    registering_operation_id: str,
    artifact_type: str | None = None,
    format_version: str | None = None,
    provenance_fields: Mapping[str, Any] | None = None,
    project_root_binding: Any | None = None,
    expected_project_identity: tuple[int, ...] | None = None,
    _stage_callback: Any | None = None,
    _attest_saved_source: bool = False,
    _borrow_source=None,
) -> dict[str, Any]:
    """Copy and register a project-local ordinary file without widening access."""
    def stage(name: str) -> None:
        if _stage_callback is not None:
            _stage_callback(name)
    if not isinstance(project_id, str) or not project_id.strip():
        raise _contract_error("PROJECT_IDENTITY_MISMATCH", "project_id is required")
    if not isinstance(role, str) or not role.strip() or len(role) > 96:
        raise _contract_error("INVALID_REQUEST", "role must be a non-empty string of at most 96 characters")
    if not isinstance(classification, str) or not classification.strip() or len(classification) > 96:
        raise _contract_error("INVALID_REQUEST", "classification must be a non-empty string of at most 96 characters")
    if not isinstance(source_relative_path, str) or not source_relative_path.strip():
        raise _contract_error("INVALID_REQUEST", "path must be a project-relative file path")
    for field, value in (("artifact_type", artifact_type), ("format_version", format_version)):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128):
            raise _contract_error("INVALID_REQUEST", f"{field} must be a bounded non-empty string")
    if provenance_fields is None:
        provenance_fields = {}
    if not isinstance(provenance_fields, Mapping):
        raise _contract_error("INVALID_REQUEST", "provenance_fields must be an object")
    reserved_provenance = {"source_project_relative_path", "request_id", "registering_operation_id", "source_sha256",
                           "registered_source_witness"}
    if set(provenance_fields) & reserved_provenance:
        raise _contract_error("INVALID_REQUEST", "provenance_fields cannot replace registration identity")
    try:
        extra_provenance = json.loads(json.dumps(dict(provenance_fields), allow_nan=False))
        if len(json.dumps(extra_provenance, ensure_ascii=False).encode("utf-8")) > 16 * 1024:
            raise ValueError("oversized provenance")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise _contract_error("INVALID_REQUEST", "provenance_fields must be bounded JSON data") from exc
    pinned = project_root_binding is not None or expected_project_identity is not None
    if pinned and (project_root_binding is None or expected_project_identity is None):
        raise _contract_error("INVALID_REQUEST", "pinned artifact registration requires both the bound project root and its identity")
    if expected_project_identity is not None and (
            not isinstance(expected_project_identity, tuple) or not expected_project_identity
            or any(isinstance(part, bool) or not isinstance(part, int) for part in expected_project_identity)):
        raise _contract_error("INVALID_REQUEST", "expected_project_identity must be a non-empty tuple of integers")
    if pinned and not _bound_project_artifact_read_supported(project_root_binding):
        raise _contract_error("ACCESS_VIOLATION", "pinned artifact registration requires a live bound project root")
    if _borrow_source is not None and getattr(project_root_binding, "_api", None) is None:
        raise _contract_error("ACCESS_VIOLATION", "borrowed source requires a native binding")
    source_lexical = Path(source_relative_path)
    if source_lexical.is_absolute() or any(part == ".." for part in source_lexical.parts):
        raise _contract_error("ACCESS_VIOLATION", "artifact.register accepts only project-relative paths without traversal")
    try:
        root = Path(project_root).expanduser().resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root could not be resolved") from exc
    store = ArtifactStore(root)
    source = store.resolve_safe_path(source_relative_path, allow_overwrite=True)
    if not source.is_file():
        raise _contract_error("ARTIFACT_NOT_FOUND", "project-local source is not an existing regular file")
    _assert_no_symlink_components(source, field="artifact.register source")
    source_relative_parts = tuple(source.relative_to(root).parts)
    if pinned:
        # The admitted root object, not a pathname, serves the source read: the
        # admitted identity is compared against the live bound root, and the bytes
        # are digested from a handle opened beneath that open directory object, so
        # the identity check happens at use time and covers the bytes actually
        # registered.  _file_identity (POSIX) or the Windows fingerprint detects a
        # same-size in-place rewrite during the stream.
        if tuple(project_root_binding.identity) != tuple(expected_project_identity):
            raise _contract_error("PROJECT_WORKSPACE_IDENTITY_MISMATCH", "bound project root identity differs from the admitted root")
        # Only the admitted source may borrow. Registered copies always get independent snapshots.
        source_options = {"_borrow_source": _borrow_source} if _borrow_source is not None else {}
        source_file_identity, digest = _capture_project_artifact_identity(
            project_root_binding, source_relative_parts, **source_options)
        source_identity = _pinned_record_identity(project_root_binding, source_file_identity)
    else:
        digest, source_identity = _hash_regular_artifact(source)
    suffix = source.suffix.lower()
    if suffix and not re.fullmatch(r"\.[a-z0-9]{1,16}", suffix):
        raise _contract_error("INVALID_REQUEST", "artifact suffix is outside the supported safe filename vocabulary")
    relative_destination = Path("g2_artifacts") / "registered" / f"{digest}{suffix}"
    destination = store.resolve_safe_path(relative_destination.as_posix(), allow_overwrite=True)
    root_id = project_root_identity(root)
    existing = operation_store.get_metadata("artifacts", digest)
    if existing is not None:
        expected_origin = {
            "schema_version": 2,
            "artifact_id": digest,
            "sha256": digest,
            "path": relative_destination.as_posix(),
            "project_id": project_id,
            "project_root_identity": root_id,
            "host_identity": host_identity,
            "engine_host_identity": engine_host_identity,
            "role": role,
            "classification": classification,
        }
        if artifact_type is not None:
            expected_origin["artifact_type"] = artifact_type
        if format_version is not None:
            expected_origin["format_version"] = format_version
        if not isinstance(existing, Mapping) or any(existing.get(key) != value for key, value in expected_origin.items()):
            raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "this digest is already registered with different identity or classification")
        provenance = existing.get("provenance")
        if not isinstance(provenance, Mapping) or provenance.get("source_project_relative_path") != source_relative_path:
            raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "this digest was registered from a different project path")
        if pinned:
            resolved_path = _pinned_registered_destination(
                project_root_binding, root, digest, tuple(destination.relative_to(root).parts), existing)
        else:
            resolved = resolve_registered_artifact(
                root, operation_store, digest, project_id=project_id,
                current_host_identity=host_identity, current_engine_host_identity=engine_host_identity,
                current_server_instance_id="",
            )
            resolved_path = resolved["path"]
        stage("REUSE_COMPLETE")
        return {**dict(existing), "resolved_path": resolved_path, "reused": True}

    if pinned:
        # The destination is created and committed under the same open root
        # object that served the source read.  Missing directories are created
        # descriptor-relative from the bound root, so a project root name
        # replaced after admission never receives them, and the exclusive
        # commit re-checks the admitted root identity immediately before and
        # after the final name is linked.
        stage("DIRECTORY_START")
        _ensure_pinned_registered_directory(project_root_binding, ("g2_artifacts", "registered"))
        stage("DIRECTORY_COMPLETE")
        created_destination = False
        if _attest_saved_source:
            source_options["_expected_source"] = source_file_identity
        stream = _pinned_artifact_blocks(
            project_root_binding, source_relative_parts, **source_options)
        try:
            stage("PUBLICATION_START")
            _publish_project_chunks_no_clobber(
                root, relative_destination.as_posix(), stream,
                expected_sha256=digest, expected_size=int(source_identity["size"]),
                expected_project_identity=tuple(expected_project_identity),
            )
            created_destination = True
        except ExecutionContractError as exc:
            if exc.code != "DESTINATION_EXISTS":
                raise
            # The exclusive commit is the race arbiter.  A name that already
            # exists is accepted only after it is re-read through the bound
            # root object and its digest matches, so a substituted destination
            # behind the same content-addressed name cannot be adopted.
            _existing_identity, existing_digest = _capture_project_artifact_identity(
                project_root_binding, tuple(destination.relative_to(root).parts))
            if existing_digest != digest:
                raise _contract_error(
                    "ARTIFACT_REGISTRATION_CONFLICT",
                    "content-addressed destination exists with different bytes",
                ) from exc
        finally:
            stream.close()
        stage("PUBLICATION_COMPLETE")
        registered_identity, registered_digest = _capture_project_artifact_identity(
            project_root_binding, tuple(destination.relative_to(root).parts))
        destination_identity = _pinned_record_identity(project_root_binding, registered_identity)
    else:
        # Check before mkdir as well: if an attacker replaced an ancestor with a
        # symlink, recursive mkdir could otherwise create a directory outside the
        # project before the later post-create check rejected the path.
        stage("DIRECTORY_START")
        _assert_no_symlink_components(destination.parent, field="registered artifact directory")
        private_mkdir(destination.parent, parents=True, exist_ok=True)
        _assert_no_symlink_components(destination.parent, field="registered artifact directory")
        stage("DIRECTORY_COMPLETE")
        stage("PUBLICATION_START")
        created_destination = False
        if destination.exists():
            existing_digest, destination_identity = _hash_regular_artifact(destination)
            if existing_digest != digest:
                raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "content-addressed destination exists with different bytes")
        else:
            fd, temp_name = tempfile.mkstemp(prefix=f".{digest}.", suffix=".partial", dir=str(destination.parent))
            temp_path = Path(temp_name)
            try:
                output = os.fdopen(fd, "wb", closefd=True)
                source_handle, source_before = _open_pinned_artifact(source)
                copied = hashlib.sha256()
                try:
                    with output:
                        while True:
                            chunk = source_handle.read(1024 * 1024)
                            if not chunk:
                                break
                            copied.update(chunk)
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                    _assert_pinned_artifact_stable(source, source_before, os.fstat(source_handle.fileno()))
                finally:
                    source_handle.close()
                if copied.hexdigest() != digest:
                    raise _contract_error("ARTIFACT_CHANGED", "project source changed between hash and copy")
                _assert_no_symlink_components(destination.parent, field="registered artifact directory")
                try:
                    # Publish complete single-link bytes once. A hard-link followed
                    # by temp unlink changes ctime while another registrar may own
                    # a pinned read of the published inode.
                    _rename_no_clobber(temp_path, destination)
                except FileExistsError:
                    raced_digest, _ = _hash_regular_artifact(destination)
                    if raced_digest != digest:
                        raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "content-addressed destination appeared with different bytes")
                except OSError as exc:
                    # No placeholder/replace fallback: readers must never observe
                    # a partial destination when atomic exclusive rename is absent.
                    raise _contract_error("ACCESS_VIOLATION", "atomic no-clobber artifact publication is unavailable") from exc
                else:
                    created_destination = True
            finally:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        registered_digest, destination_identity = _hash_regular_artifact(destination)
    if registered_digest != digest:
        raise _contract_error("ARTIFACT_HASH_MISMATCH", "published project artifact failed digest readback")
    if destination_identity["size"] != source_identity["size"]:
        raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered file size changed during publication")
    record = {
        "schema_version": 2,
        "artifact_id": digest,
        "sha256": digest,
        "path": relative_destination.as_posix(),
        "size": destination_identity["size"],
        "file_identity": destination_identity,
        "project_id": project_id,
        "project_root_identity": root_id,
        "host_identity": host_identity,
        "engine_host_identity": engine_host_identity,
        "role": role,
        "classification": classification,
        "provenance": {
            "source_project_relative_path": source_relative_path,
            "request_id": request_id,
            "registering_operation_id": registering_operation_id,
            "source_sha256": digest,
            **extra_provenance,
        },
    }
    if (pinned and _attest_saved_source and created_destination and role == "saved_model"
            and classification == "project_local" and source_relative_path == source.relative_to(root).as_posix()
            and tuple(part.casefold() for part in source_relative_parts[:2]) != ("g2_artifacts", "registered")):
        record["provenance"]["registered_source_witness"] = _registered_source_witness(
            project_root_binding, source_file_identity, project_id, root_id, source_relative_path,
            digest, registering_operation_id)
    if artifact_type is not None:
        record["artifact_type"] = artifact_type
    if format_version is not None:
        record["format_version"] = format_version
    # Insert without upsert.  The hash-addressed data file may be shared by a
    # simultaneous registration; leaving an unreferenced immutable file after
    # a database error is safer than unlinking a file another successful row
    # may already reference.
    stage("METADATA_START")
    prior = operation_store.register_artifact_if_absent(digest, record)
    stage("METADATA_COMPLETE")
    if prior is not None:
        expected_origin = {
            "schema_version": 2,
            "artifact_id": digest,
            "sha256": digest,
            "path": relative_destination.as_posix(),
            "project_id": project_id,
            "project_root_identity": root_id,
            "host_identity": host_identity,
            "engine_host_identity": engine_host_identity,
            "role": role,
            "classification": classification,
        }
        if artifact_type is not None:
            expected_origin["artifact_type"] = artifact_type
        if format_version is not None:
            expected_origin["format_version"] = format_version
        if not isinstance(prior, Mapping) or any(prior.get(key) != value for key, value in expected_origin.items()):
            raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "this digest was concurrently registered with different identity or classification")
        prior_provenance = prior.get("provenance")
        if not isinstance(prior_provenance, Mapping) or prior_provenance.get("source_project_relative_path") != source_relative_path:
            raise _contract_error("ARTIFACT_REGISTRATION_CONFLICT", "this digest was concurrently registered from a different project path")
        if pinned:
            resolved_path = _pinned_registered_destination(
                project_root_binding, root, digest, tuple(destination.relative_to(root).parts), prior)
        else:
            resolved = resolve_registered_artifact(
                root, operation_store, digest, project_id=project_id,
                current_host_identity=host_identity, current_engine_host_identity=engine_host_identity,
                current_server_instance_id="",
            )
            resolved_path = resolved["path"]
        return {**dict(prior), "resolved_path": resolved_path, "reused": True}
    return {**record, "resolved_path": destination, "reused": not created_destination}


def publish_parameter_table_bytes_no_clobber(
    project_root: str | Path,
    destination_relative_path: Any,
    payload: bytes,
    *,
    expected_project_identity: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Publish bounded bytes inside a project using a no-clobber atomic name."""
    if not isinstance(payload, bytes) or not payload:
        raise _contract_error("INVALID_REQUEST", "published artifact bytes must be non-empty")
    return _publish_project_chunks_no_clobber(
        project_root, destination_relative_path, (payload,),
        expected_sha256=hashlib.sha256(payload).hexdigest(), expected_size=len(payload),
        expected_project_identity=expected_project_identity,
    )


def publish_project_file_no_clobber(
    project_root: str | Path,
    destination_relative_path: Any,
    owned_source_path: str | Path,
    *,
    expected_sha256: str,
    expected_size: int,
    owned_source_root: str | Path | None = None,
    expected_source_identity: Mapping[str, Any] | None = None,
    expected_source_root_identity: Mapping[str, Any] | None = None,
    expected_project_identity: tuple[int, ...] | None = None,
    require_full_identity: bool = False,
) -> dict[str, Any]:
    """Pin a backend-owned file and stream-publish it atomically.

    ``owned_source_path`` is an internal backend capability, never a request
    argument. By default it names a regular, non-symlink file within the
    trusted project. Native Save Copy may instead provide a host-private
    staging root and pinned identities; those paths are checked by the
    installed host-scoped ownership/ACL verifier before and after the stream.
    Source bytes are consumed once and verified against the supplied digest
    and size before the destination name is committed.

    ``expected_project_identity`` optionally pins the admitted project root
    directory identity: (device, inode) on POSIX, and the same value space as
    ProjectRootBinding.identity on Windows. When supplied, publication is
    refused before any destination bytes are created if the publish-time
    project root no longer names that directory object.
    """
    store = ArtifactStore(project_root)
    if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size <= 0):
        raise _contract_error("INVALID_REQUEST", "file publication requires a SHA-256 and positive byte size")
    try:
        source_lexical = Path(owned_source_path).expanduser()
    except (TypeError, ValueError) as exc:
        raise _contract_error("INVALID_REQUEST", "owned source path is invalid") from exc
    external_source = owned_source_root is not None
    if external_source:
        try:
            source_root_lexical = Path(owned_source_root).expanduser()
        except (TypeError, ValueError) as exc:
            raise _contract_error("INVALID_REQUEST", "owned staging root is invalid") from exc
        if not source_root_lexical.is_absolute():
            raise _contract_error("ACCESS_VIOLATION", "owned staging root must be absolute")
        source_root = Path(os.path.abspath(os.fspath(source_root_lexical)))
        if not isinstance(expected_source_identity, Mapping) or not isinstance(expected_source_root_identity, Mapping):
            raise _contract_error("INVALID_REQUEST", "host-private publication requires pinned file and directory identities")
    else:
        source_root = store.project_root
    source = source_lexical if source_lexical.is_absolute() else source_root / source_lexical
    source = Path(os.path.abspath(os.fspath(source)))
    try:
        source_relative = source.relative_to(source_root).as_posix()
    except ValueError as exc:
        raise _contract_error("ACCESS_VIOLATION", "owned source must be inside its exact authorized source root") from exc
    if not source_relative or any(part in {"", ".", ".."} for part in Path(source_relative).parts):
        raise _contract_error("ACCESS_VIOLATION", "owned source path is not canonical")
    _assert_no_symlink_components(source, field="owned package source")
    if external_source:
        _verify_owned_private_source(source_root, source, expected_source_root_identity,
                                     expected_source_identity)

    if sys.platform == "win32":
        from ._windows_parameter_publish import PublishError, _API, pinned_parent, validate_paths
        try:
            validate_paths(source_root, source_relative)
            validate_paths(project_root, destination_relative_path)
            store.resolve_safe_path(destination_relative_path, allow_overwrite=False)

            def windows_chunks() -> Iterator[bytes]:
                if external_source:
                    _verify_owned_private_source(source_root, source, expected_source_root_identity,
                                                 expected_source_identity)
                with pinned_parent(source_root, source_relative, add_file=False, _api=_API()) as (api, parent, parts, binding):
                    handle = api.open_source(parent, parts[-1])
                    try:
                        before = api.source_fingerprint(handle)
                        if before[1] != expected_size:
                            raise _contract_error("ARTIFACT_CHANGED", "owned source size differs from its pinned metadata")
                        if (external_source and before[0] !=
                                (expected_source_identity.get("device"), expected_source_identity.get("inode"))):
                            raise _contract_error("ARTIFACT_CHANGED", "pinned file handle differs from verified host-private identity")
                        read_size = 0
                        while True:
                            block = api.read_chunk(handle, 1024 * 1024)
                            if not block:
                                break
                            read_size += len(block)
                            if read_size > expected_size:
                                raise _contract_error("ARTIFACT_CHANGED", "owned source grew while being streamed")
                            yield block
                        if (read_size != expected_size or api.source_fingerprint(handle) != before
                                or api.child_identity(parent, parts[-1]) != before[0]):
                            raise _contract_error("ARTIFACT_CHANGED", "owned source changed during pinned streaming")
                        api.verify_named_binding(binding)
                        if external_source:
                            _verify_owned_private_source(source_root, source, expected_source_root_identity,
                                                         expected_source_identity)
                    finally:
                        api.close(handle)

            from ._windows_parameter_publish import publish_chunks
            try:
                return publish_chunks(project_root, destination_relative_path, windows_chunks(),
                                      **({"require_full_identity": True} if require_full_identity else {}),
                                      expected_sha256=expected_sha256, expected_size=expected_size,
                                      expected_project_identity=expected_project_identity)
            except PublishError as exc:
                raise _contract_error(exc.code, str(exc), stage=exc.stage, details=exc.details) from exc
        except PublishError as exc:
            raise _contract_error(exc.code, str(exc), stage=exc.stage, details=exc.details) from exc

    def source_chunks() -> Iterator[bytes]:
        if external_source:
            _verify_owned_private_source(source_root, source, expected_source_root_identity,
                                         expected_source_identity)
        handle, before = _open_pinned_artifact(source)
        try:
            if int(before.st_size) != expected_size:
                raise _contract_error("ARTIFACT_CHANGED", "owned source size differs from its pinned metadata")
            if (external_source and (int(before.st_dev), int(before.st_ino)) !=
                    (expected_source_identity.get("device"), expected_source_identity.get("inode"))):
                raise _contract_error("ARTIFACT_CHANGED", "pinned file handle differs from verified host-private identity")
            read_size = 0
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                read_size += len(block)
                if read_size > expected_size:
                    raise _artifact_changed(source, "file grew while being streamed")
                yield block
            _assert_pinned_artifact_stable(source, before, os.fstat(handle.fileno()))
            if read_size != expected_size:
                raise _artifact_changed(source, "file size changed while being streamed")
            if external_source:
                _verify_owned_private_source(source_root, source, expected_source_root_identity,
                                             expected_source_identity)
        finally:
            handle.close()

    return _publish_project_chunks_no_clobber(
        store.project_root, destination_relative_path, source_chunks(),
        expected_sha256=expected_sha256, expected_size=expected_size,
        expected_project_identity=expected_project_identity,
    )


def _verify_owned_private_source(source_root: Path, source: Path,
                                 expected_root_identity: Mapping[str, Any] | None,
                                 expected_source_identity: Mapping[str, Any] | None) -> None:
    """Recheck native staging root/file owner, ACL and pinned identity."""
    if not isinstance(expected_root_identity, Mapping) or not isinstance(expected_source_identity, Mapping):
        raise _contract_error("INVALID_REQUEST", "host-private source identities are required")
    from ._host_scoped_provider import verify_private_path_security
    try:
        root_evidence = verify_private_path_security(
            source_root, directory=True, expected_identity=dict(expected_root_identity),
        )
        source_evidence = verify_private_path_security(
            source, directory=False, expected_identity=dict(expected_source_identity),
        )
    except ExecutionContractError:
        raise
    except Exception as exc:
        raise _contract_error("HOST_PROVIDER_UNSUPPORTED", "native staging trust could not be verified") from exc
    if (not isinstance(root_evidence, Mapping) or not isinstance(source_evidence, Mapping)
            or root_evidence.get("identity") != dict(expected_root_identity)
            or source_evidence.get("identity") != dict(expected_source_identity)):
        raise _contract_error("AUTHORIZATION_STATE_UNKNOWN", "native staging identity or security changed")


def _publish_project_chunks_no_clobber(
    project_root: str | Path,
    destination_relative_path: Any,
    chunks: Iterator[bytes],
    *,
    expected_sha256: str,
    expected_size: int,
    expected_project_identity: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Stream bytes to a pinned project parent and commit without replacement.

    Every directory component is opened without following symlinks. The
    project-root-to-parent binding is checked immediately before and after the
    descriptor-relative commit.
    """
    if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size <= 0):
        raise _contract_error("INVALID_REQUEST", "stream publication requires a SHA-256 and positive byte size")
    try:
        chunks = iter(chunks)
    except TypeError as exc:
        raise _contract_error("INVALID_REQUEST", "stream publication requires byte chunks") from exc
    if sys.platform == "win32":
        from ._windows_parameter_publish import PublishError, publish_chunks, validate_paths
        try:
            validate_paths(project_root, destination_relative_path)
            # Preserve the production protected/private destination policy.
            # The publisher still receives the original lexical root and pins
            # its ancestor chain before creating bytes.
            ArtifactStore(project_root).resolve_safe_path(destination_relative_path, allow_overwrite=False)
            if expected_project_identity is not None:
                return publish_chunks(project_root, destination_relative_path, chunks,
                                      expected_sha256=expected_sha256, expected_size=expected_size,
                                      expected_project_identity=expected_project_identity)
            return publish_chunks(project_root, destination_relative_path, chunks,
                                  expected_sha256=expected_sha256, expected_size=expected_size)
        except PublishError as exc:
            raise _contract_error(exc.code, str(exc), stage=exc.stage, details=exc.details) from exc
    if not isinstance(destination_relative_path, str) or not destination_relative_path.strip():
        raise _contract_error("INVALID_DESTINATION", "destination must be a project-relative file path")
    lexical = Path(destination_relative_path)
    if lexical.is_absolute() or any(part in {"", ".", ".."} for part in lexical.parts):
        raise _contract_error("ACCESS_VIOLATION", "destination must be a canonical project-relative path")
    if not (sys.platform == "darwin" or sys.platform.startswith("linux")):
        raise _contract_error(
            "NOT_IMPLEMENTED",
            "descriptor-relative protected parameter publication is not implemented on this platform",
            details={"platform": sys.platform, "capability": "parameter_export_descriptor_relative_publish"},
        )
    try:
        root = Path(project_root).expanduser().resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root could not be resolved") from exc
    store = ArtifactStore(root)
    destination = store.resolve_safe_path(destination_relative_path, allow_overwrite=False)
    if destination.exists():
        raise _contract_error("DESTINATION_EXISTS", "export destination already exists")
    if not destination.parent.is_dir():
        raise _contract_error("INVALID_DESTINATION", "export destination directory must already exist")
    parent_parts = tuple(lexical.parts[:-1])
    leaf_name = lexical.parts[-1]
    directory_fds, directory_identity = _open_directory_binding(root, parent_parts)
    parent_fd = directory_fds[-1]
    temporary_name = f".parameter-export.{os.urandom(16).hex()}.partial"
    file_fd: int | None = None
    expected_file_identity: tuple[int, int] | None = None
    digest = expected_sha256

    def current_binding_matches() -> bool:
        return _directory_binding_matches(root, parent_parts, directory_identity)

    def cleanup_owned_publication() -> bool:
        """Remove only our still-named inode and prove that its name is gone."""
        if expected_file_identity is None:
            return False
        try:
            current = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != expected_file_identity:
            return False
        try:
            os.unlink(leaf_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            return False
        try:
            os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False

    def receipt_details(*, cleanup_verified: bool, cause_code: str) -> dict[str, Any]:
        identity = expected_file_identity
        return {
            "partial_change": True,
            "publication_committed": True,
            "cleanup_verified": cleanup_verified,
            "final_state": "ROLLED_BACK" if cleanup_verified else "UNKNOWN",
            "residual_status": "ABSENT" if cleanup_verified else "UNKNOWN",
            "cause_code": cause_code,
            "relative_path": PurePosixPath(*lexical.parts).as_posix(),
            "sha256": digest,
            "size_bytes": expected_size,
            "file_identity": ({"device": identity[0], "inode": identity[1]} if identity else None),
        }

    def rollback_or_unknown(code: str, message: str) -> None:
        cleanup_verified = cleanup_owned_publication()
        details = receipt_details(cleanup_verified=cleanup_verified, cause_code=code)
        if cleanup_verified:
            raise _contract_error(code, message, details=details)
        raise _contract_error("ARTIFACT_PUBLISH_UNKNOWN", message, stage="post_dispatch", details=details)

    try:
        if (expected_project_identity is not None
                and directory_identity[len(root.parts) - 1] != tuple(expected_project_identity)):
            raise _contract_error("PROJECT_WORKSPACE_IDENTITY_MISMATCH", "published project root differs from the admitted root")
        if not current_binding_matches():
            raise _contract_error("ACCESS_VIOLATION", "project directory binding changed before export preparation")
        try:
            os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise _contract_error("DESTINATION_EXISTS", "export destination appeared before preparation")

        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        file_fd = os.open(temporary_name, flags, 0o600, dir_fd=parent_fd)
        before = os.fstat(file_fd)
        expected_file_identity = (before.st_dev, before.st_ino)
        source_digest = hashlib.sha256()
        source_size = 0
        with os.fdopen(os.dup(file_fd), "wb", closefd=True) as output:
            for block in chunks:
                if not isinstance(block, bytes):
                    raise _contract_error("INVALID_REQUEST", "stream source yielded a non-byte chunk")
                if not block:
                    continue
                source_size += len(block)
                if source_size > expected_size:
                    raise _contract_error("ARTIFACT_SIZE_MISMATCH", "stream source exceeded its expected byte size")
                source_digest.update(block)
                output.write(block)
            if source_size != expected_size:
                raise _contract_error("ARTIFACT_SIZE_MISMATCH", "stream source did not match its expected byte size")
            if source_digest.hexdigest() != expected_sha256:
                raise _contract_error("ARTIFACT_HASH_MISMATCH", "stream source did not match its expected SHA-256")
            output.flush()
            os.fsync(output.fileno())
        if not current_binding_matches():
            raise _contract_error("ACCESS_VIOLATION", "project directory binding changed before export commit")
        try:
            os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise _contract_error("DESTINATION_EXISTS", "export destination appeared before publication")

        try:
            os.link(temporary_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        except FileExistsError as exc:
            raise _contract_error("DESTINATION_EXISTS", "export destination appeared before publication") from exc
        except OSError as link_error:
            # Some project filesystems refuse hard links. An exclusive rename
            # keeps the compatibility fallback atomic and no-clobber. Native
            # rename calls use the same pinned directory descriptor.
            try:
                _rename_no_clobber_at(parent_fd, temporary_name, leaf_name)
            except FileExistsError as exc:
                raise _contract_error("DESTINATION_EXISTS", "export destination appeared before publication") from exc
            except OSError as exc:
                if exc.errno == errno.EEXIST:
                    raise _contract_error("DESTINATION_EXISTS", "export destination appeared before publication") from exc
                if link_error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.EMLINK}:
                    raise _contract_error(
                        "ARTIFACT_PUBLISH_FAILED", "filesystem could not commit an atomic no-clobber export",
                    ) from link_error
                raise _contract_error(
                    "ARTIFACT_PUBLISH_FAILED",
                    "filesystem could not commit an atomic no-clobber export",
                ) from exc

        try:
            published_stat = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            rollback_or_unknown("ARTIFACT_PUBLISH_UNKNOWN", "published name could not be inspected safely")
        if (not stat.S_ISREG(published_stat.st_mode)
                or (published_stat.st_dev, published_stat.st_ino) != expected_file_identity):
            rollback_or_unknown("ARTIFACT_PUBLISH_UNKNOWN", "published name no longer identifies the owned temporary")
        try:
            os.fsync(parent_fd)
            os.lseek(file_fd, 0, os.SEEK_SET)
            observed_digest = hashlib.sha256()
            observed_size = 0
            for block in iter(lambda: os.read(file_fd, 1024 * 1024), b""):
                observed_digest.update(block)
                observed_size += len(block)
            after = os.fstat(file_fd)
        except OSError as exc:
            rollback_or_unknown("ARTIFACT_PUBLISH_UNKNOWN", "published bytes could not be durably verified")
        if ((after.st_dev, after.st_ino) != expected_file_identity
                or observed_digest.hexdigest() != digest or observed_size != expected_size):
            rollback_or_unknown("ARTIFACT_HASH_MISMATCH", "published bytes failed digest and size readback")

        if not current_binding_matches():
            rollback_or_unknown(
                "ACCESS_VIOLATION", "project directory moved during export; the owned publication was rolled back",
            )

        # A second binding check follows readback and directory synchronization
        # immediately before returning the publication receipt.
        if not current_binding_matches():
            rollback_or_unknown(
                "ACCESS_VIOLATION", "project directory moved before export receipt; publication rollback was attempted",
            )
        return {
            "relative_path": PurePosixPath(*lexical.parts).as_posix(),
            "sha256": digest,
            "size_bytes": observed_size,
            "file_identity": {"device": after.st_dev, "inode": after.st_ino},
        }
    finally:
        try:
            if file_fd is not None:
                # In the hard-link path this removes only the random temporary
                # name. In the rename path it is already absent.
                try:
                    current_temp = os.stat(temporary_name, dir_fd=parent_fd, follow_symlinks=False)
                    if expected_file_identity == (current_temp.st_dev, current_temp.st_ino):
                        os.unlink(temporary_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        except OSError:
            pass
        if file_fd is not None:
            os.close(file_fd)
        for directory_fd in reversed(directory_fds):
            os.close(directory_fd)


def _directory_identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise _contract_error("ACCESS_VIOLATION", "an export path component is not a directory")
    return info.st_dev, info.st_ino


def _open_directory_binding(root: Path, relative_parts: Sequence[str]) -> tuple[list[int], tuple[tuple[int, int], ...]]:
    """Open every root and export-parent component without following links."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptors: list[int] = [os.open(os.fspath(Path(root.anchor or "/")), flags)]
    identities: list[tuple[int, int]] = [_directory_identity(descriptors[0])]
    try:
        parts = (*root.parts[1:], *relative_parts)
        for part in parts:
            parent_fd = descriptors[-1]
            child_fd = os.open(part, flags, dir_fd=parent_fd)
            try:
                child_identity = _directory_identity(child_fd)
                named = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISDIR(named.st_mode) or child_identity != (named.st_dev, named.st_ino):
                    raise _contract_error("ACCESS_VIOLATION", "an export directory component changed while opening")
            except BaseException:
                os.close(child_fd)
                raise
            descriptors.append(child_fd)
            identities.append(child_identity)
        return descriptors, tuple(identities)
    except BaseException:
        for fd in reversed(descriptors):
            os.close(fd)
        raise


def _directory_binding_matches(
    root: Path,
    relative_parts: Sequence[str],
    expected: tuple[tuple[int, int], ...],
) -> bool:
    try:
        descriptors, actual = _open_directory_binding(root, relative_parts)
    except (OSError, ExecutionContractError, ValueError):
        return False
    try:
        return actual == expected
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _rename_no_clobber_at(directory_fd: int, source_name: str, destination_name: str) -> None:
    """Atomically rename two names in a pinned directory without replacement."""
    if sys.platform == "darwin":
        rename_exclusive = getattr(ctypes.CDLL(None, use_errno=True), "renameatx_np", None)
        if rename_exclusive is None:
            raise OSError(errno.ENOTSUP, "descriptor-relative exclusive rename is unavailable")
        rename_exclusive.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(
            directory_fd, os.fsencode(source_name), directory_fd, os.fsencode(destination_name), 0x00000004,
        )
    elif sys.platform.startswith("linux"):
        rename_exclusive = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if rename_exclusive is None:
            raise OSError(errno.ENOTSUP, "descriptor-relative exclusive rename is unavailable")
        rename_exclusive.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(
            directory_fd, os.fsencode(source_name), directory_fd, os.fsencode(destination_name), 0x00000001,
        )
    else:
        raise OSError(errno.ENOTSUP, "descriptor-relative exclusive rename is unavailable on this platform")
    if result != 0:
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error), destination_name)


def resolve_registered_artifact(
    project_root: str | Path,
    operation_store: Any,
    artifact_id: Any,
    *,
    project_id: str,
    current_host_identity: str,
    current_engine_host_identity: str,
    current_server_instance_id: str,
    max_size_bytes: int | None = None,
) -> dict[str, Any]:
    """Resolve and verify one project-scoped artifact registration.

    New records are stable across Worker restarts and bind to the managed
    project and local host. Older saved-model records are accepted only in the
    exact Worker connection epoch that created them. The returned absolute
    path is for the immediate engine call; callers should publish only the
    relative path and digest.
    """
    if not isinstance(artifact_id, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_id):
        raise _contract_error("ARTIFACT_NOT_FOUND", "artifact_id must be a registered lowercase SHA-256 identifier")
    if not isinstance(project_id, str) or not project_id.strip():
        raise _contract_error("PROJECT_IDENTITY_MISMATCH", "a project_id is required to resolve an artifact")
    if max_size_bytes is not None and (
        isinstance(max_size_bytes, bool) or not isinstance(max_size_bytes, int) or max_size_bytes < 0
    ):
        raise _contract_error("INVALID_REQUEST", "max_size_bytes must be a non-negative integer")
    try:
        root = Path(project_root).expanduser().resolve(strict=True)
    except (OSError, TypeError, ValueError) as exc:
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root could not be resolved") from exc
    if not root.is_dir() or root.is_symlink():
        raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "trusted project root must be an existing directory")
    root_id = project_root_identity(root)
    record = operation_store.get_metadata("artifacts", artifact_id)
    if not isinstance(record, Mapping):
        raise _contract_error("ARTIFACT_NOT_FOUND", "artifact_id has no registration in the current managed project store")
    if record.get("artifact_id", artifact_id) != artifact_id or record.get("sha256") != artifact_id:
        raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "artifact store key and registered digest do not match")

    schema_version = record.get("schema_version", 1)
    if type(schema_version) is int and schema_version == 2:
        if (record.get("project_id") != project_id
                or record.get("project_root_identity") != root_id
                or record.get("host_identity") != current_host_identity
                or record.get("engine_host_identity") != current_engine_host_identity):
            raise _contract_error("ARTIFACT_SCOPE_MISMATCH", "artifact registration belongs to a different project or host")
        relative = record.get("path")
        if not isinstance(relative, str) or not relative:
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered project artifact path must be relative")
        portable_path = PurePosixPath(relative)
        if portable_path.is_absolute() or portable_path.as_posix() != relative:
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered project artifact path is not canonical relative POSIX syntax")
        if any(part in {"", ".", ".."} for part in portable_path.parts):
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered project artifact path contains traversal")
        if len(portable_path.parts) != 3 or portable_path.parts[:2] != ("g2_artifacts", "registered"):
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered artifact path is outside the managed content-addressed directory")
        if re.fullmatch(re.escape(artifact_id) + r"(?:\.[a-z0-9]{1,16})?", portable_path.name) is None:
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered artifact filename does not match its content address")
        path = ArtifactStore(root).resolve_safe_path(relative, allow_overwrite=True)
    elif schema_version is None or (type(schema_version) is int and schema_version == 1):
        model_ref = record.get("model_ref")
        if (not isinstance(model_ref, Mapping)
                or not isinstance(model_ref.get("server_instance_id"), str)
                or not model_ref.get("server_instance_id")
                or model_ref.get("server_instance_id") != current_server_instance_id):
            raise _contract_error(
                "ARTIFACT_SCOPE_MISMATCH",
                "legacy saved-model artifacts are limited to the Worker connection epoch that created them",
            )
        raw_path = record.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "legacy artifact record has no path")
        path = ArtifactStore(root).resolve_safe_path(raw_path, allow_overwrite=True)
    else:
        raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "unsupported artifact record schema")

    _assert_no_symlink_components(path, field="registered artifact")
    try:
        handle, before = _open_pinned_artifact(path)
    except ExecutionContractError:
        raise
    digest = hashlib.sha256()
    if max_size_bytes is not None and before.st_size > max_size_bytes:
        handle.close()
        raise _contract_error("ARTIFACT_TOO_LARGE", "registered artifact exceeds the caller's bounded read limit")
    streamed_size = 0
    try:
        for chunk in iter(lambda: handle.read(64 * 1024 if max_size_bytes is not None else 1024 * 1024), b""):
            streamed_size += len(chunk)
            if max_size_bytes is not None and streamed_size > max_size_bytes:
                raise _contract_error("ARTIFACT_TOO_LARGE", "registered artifact exceeds the caller's bounded read limit")
            digest.update(chunk)
        after = os.fstat(handle.fileno())
        _assert_pinned_artifact_stable(path, before, after)
    finally:
        handle.close()
    actual_identity = {
        "device": int(before.st_dev),
        "inode": int(before.st_ino),
        "size": int(before.st_size),
        "mtime_ns": int(getattr(before, "st_mtime_ns", int(before.st_mtime * 1_000_000_000))),
    }
    if digest.hexdigest() != artifact_id:
        raise _contract_error("ARTIFACT_HASH_MISMATCH", "registered artifact bytes no longer match artifact_id")
    recorded_size = record.get("size")
    if recorded_size is not None and (isinstance(recorded_size, bool) or recorded_size != actual_identity["size"]):
        raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered artifact size changed")
    recorded_identity = record.get("file_identity")
    if recorded_identity is not None:
        if not isinstance(recorded_identity, Mapping) or any(
            recorded_identity.get(key) != value for key, value in actual_identity.items()
        ):
            raise _contract_error("ARTIFACT_IDENTITY_MISMATCH", "registered artifact file identity changed")
    return {
        "artifact_id": artifact_id,
        "path": path,
        "relative_path": path.relative_to(root).as_posix(),
        "sha256": artifact_id,
        "size": actual_identity["size"],
        "file_identity": actual_identity,
        "role": record.get("role"),
        "classification": record.get("classification"),
        "record_schema_version": schema_version,
    }


def _reject_nonfinite(value: Any, *, path: str = "value") -> None:
    """Validate values before a serializer or destination side effect runs."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _contract_error(
                "SERIALIZATION_ERROR",
                f"non-finite numeric value at {path}: {value!r}",
                stage="post_dispatch",
            )
        return
    if isinstance(value, complex):
        raise _contract_error(
            "SERIALIZATION_ERROR",
            f"raw complex value at {path} must be represented by explicit real/imag fields",
            stage="post_dispatch",
        )
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise _contract_error("SERIALIZATION_ERROR", f"mapping key at {path} is not a string", stage="post_dispatch")
            _reject_nonfinite(child, path=f"{path}.{key}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        for index, child in enumerate(value):
            _reject_nonfinite(child, path=f"{path}[{index}]")
        return
    raise _contract_error(
        "SERIALIZATION_ERROR",
        f"unsupported value type at {path}: {type(value).__name__}",
        stage="post_dispatch",
    )


def _empty_values(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, Mapping) or (isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))):
        return len(value) == 0
    return False


def _evaluation_ok(eval_result: Mapping[str, Any]) -> None:
    """Reject failed, partial, unknown, or unverified evaluation outcomes."""
    status = eval_result.get("status")
    if isinstance(status, Mapping):
        if status.get("ok") is False or status.get("execution_state_unknown") is True:
            raise _contract_error("EXPORT_FAILED", f"evaluation status is not publishable: {status}", stage="post_dispatch")
        token = status.get("status")
        if isinstance(token, str) and token.upper() in (_UNKNOWN_STATUS | _FAILED_STATUS):
            raise _contract_error("EXPORT_FAILED", f"evaluation status is not publishable: {status}", stage="post_dispatch")
        if status.get("engine_error") or status.get("cleanup_failed") is True:
            raise _contract_error("EXPORT_FAILED", f"evaluation status contains an error: {status}", stage="post_dispatch")
    elif isinstance(status, str) and status.upper() in (_UNKNOWN_STATUS | _FAILED_STATUS):
        raise _contract_error("EXPORT_FAILED", f"evaluation status is not publishable: {status!r}", stage="post_dispatch")
    for key in ("execution_state_unknown", "engine_state_unknown", "cleanup_failed", "partial_change"):
        if eval_result.get(key) is True:
            raise _contract_error("EXPORT_FAILED", f"evaluation carries {key}=true", stage="post_dispatch")
    cleanup = eval_result.get("cleanup")
    if isinstance(cleanup, Mapping) and cleanup.get("cleanup_failed") is True:
        raise _contract_error("EXPORT_FAILED", f"evaluation cleanup failed: {cleanup}", stage="post_dispatch")
    if eval_result.get("engine_error") or eval_result.get("error"):
        raise _contract_error("EXPORT_FAILED", "evaluation returned an error", stage="post_dispatch")
    if "values" not in eval_result or _empty_values(eval_result.get("values")):
        raise _contract_error("EXPORT_FAILED", "evaluation produced no non-empty values", stage="post_dispatch")
    _reject_nonfinite(eval_result.get("values"), path="values")


def _json_payload(eval_result: Mapping[str, Any]) -> dict[str, Any]:
    metadata = {
        key: value for key, value in eval_result.items()
        if key not in {"values", "artifact", "storage"}
    }
    payload = {
        "spec": eval_result.get("spec", {}),
        "values": eval_result["values"],
        "metadata": metadata,
    }
    _reject_nonfinite(payload, path="payload")
    return payload


def _row_for_leaf(path: tuple[Any, ...], value: Any, eval_result: Mapping[str, Any]) -> list[Any]:
    metadata = value if isinstance(value, Mapping) else {}

    field_info = eval_result.get("field_array")
    field_coords: dict[str, Any] = {}
    field_axes: list[str] = []
    field_units: dict[str, Any] = {}
    if isinstance(field_info, Mapping):
        field_coords = dict(field_info.get("coords") or {})
        field_axes = list(field_info.get("axes") or [])
        raw_units = field_info.get("units")
        field_units = dict(raw_units) if isinstance(raw_units, Mapping) else {}
    elif hasattr(field_info, "coords"):
        field_coords = dict(getattr(field_info, "coords", None) or {})
        field_axes = list(getattr(field_info, "axes", None) or [])
        raw_units = getattr(field_info, "units", None)
        field_units = dict(raw_units) if isinstance(raw_units, Mapping) else {}

    _VALID_AXES = {"expression", "outer", "inner", "point", "component", "time", "parameter"}
    if field_axes and any(ax not in _VALID_AXES for ax in field_axes):
        raise _contract_error("DATA_INTEGRITY_ERROR", f"Invalid or unknown axes in field array: {field_axes}")

    if not field_axes:
        if len(path) == 4:
            field_axes = ["expression", "outer", "inner", "point"]
        elif len(path) == 3:
            field_axes = ["expression", "outer", "inner"]
        elif len(path) == 2:
            field_axes = ["expression", "point"]
        elif len(path) == 1:
            field_axes = ["expression"]

    # Real and imag separation
    if isinstance(value, complex):
        real, imag = value.real, value.imag
    elif isinstance(value, Mapping) and ("real" in value or "imag" in value):
        real, imag = value.get("real", ""), value.get("imag", "")
    elif isinstance(value, Mapping) and "value" in value:
        val = value["value"]
        if isinstance(val, complex):
            real, imag = val.real, val.imag
        else:
            real, imag = val, ""
    else:
        real, imag = value, ""

    # Expression resolution
    expr = metadata.get("expr")
    expr_idx = None
    if "expression" in field_axes:
        pos = field_axes.index("expression")
        if pos < len(path) and isinstance(path[pos], int):
            expr_idx = path[pos]
    elif path and isinstance(path[0], int):
        expr_idx = path[0]

    if not expr:
        expr_coords = field_coords.get("expression") or eval_result.get("expressions")
        if isinstance(expr_coords, Sequence) and expr_idx is not None and expr_idx < len(expr_coords):
            expr = expr_coords[expr_idx]
        elif expr_idx is not None:
            expr = expr_idx
        else:
            expr = ""

    # Outer axis label
    outer = metadata.get("outer")
    if outer is None or outer == "":
        if "outer" in field_axes:
            pos = field_axes.index("outer")
            if pos < len(path) and isinstance(path[pos], int):
                outer_idx = path[pos]
                outer_coords = field_coords.get("outer")
                if isinstance(outer_coords, Sequence) and outer_idx < len(outer_coords):
                    outer = outer_coords[outer_idx]
                else:
                    outer = outer_idx
            else:
                outer = ""
        else:
            outer = ""

    # Inner axis label
    inner = metadata.get("inner")
    if inner is None or inner == "":
        if "inner" in field_axes:
            pos = field_axes.index("inner")
            if pos < len(path) and isinstance(path[pos], int):
                inner_idx = path[pos]
                inner_coords = field_coords.get("inner")
                if isinstance(inner_coords, Sequence) and inner_idx < len(inner_coords):
                    inner = inner_coords[inner_idx]
                else:
                    inner = inner_idx
            else:
                inner = ""
        else:
            inner = ""

    # Point axis label
    point = metadata.get("point")
    point_idx = None
    if point is None or point == "":
        if "point" in field_axes:
            pos = field_axes.index("point")
            if pos < len(path) and isinstance(path[pos], int):
                point_idx = path[pos]
                point_coords = field_coords.get("point")
                if isinstance(point_coords, Sequence) and point_idx < len(point_coords):
                    point = point_coords[point_idx]
                else:
                    point = point_idx + 1
            else:
                point = ""
        elif path and isinstance(path[-1], int):
            point_idx = path[-1]
            point = point_idx + 1
        else:
            point = ""
    elif "point" in field_axes:
        pos = field_axes.index("point")
        if pos < len(path) and isinstance(path[pos], int):
            point_idx = path[pos]

    # Unit resolution
    unit = metadata.get("unit")
    if unit is None or unit == "":
        unit_val = None
        if field_units:
            expr_units = field_units.get("expression")
            if isinstance(expr_units, Mapping) and expr in expr_units:
                unit_val = expr_units[expr]
            elif isinstance(expr_units, Sequence) and expr_idx is not None and expr_idx < len(expr_units):
                unit_val = expr_units[expr_idx]
            elif expr in field_units:
                unit_val = field_units[expr]
        if unit_val is None:
            raw_eval_units = eval_result.get("expression_units")
            if isinstance(raw_eval_units, Mapping) and expr in raw_eval_units:
                unit_val = raw_eval_units[expr]
            elif isinstance(raw_eval_units, Sequence) and expr_idx is not None and expr_idx < len(raw_eval_units):
                unit_val = raw_eval_units[expr_idx]
        unit = unit_val if unit_val is not None else ""

    # Spatial coordinates
    coords = metadata.get("coords")
    if not coords or not isinstance(coords, Sequence):
        spatial = field_coords.get("spatial")
        if isinstance(spatial, Sequence) and point_idx is not None and point_idx < len(spatial):
            coords = spatial[point_idx]
        else:
            coords = eval_result.get("coordinates", ())
    if not isinstance(coords, Sequence) or isinstance(coords, (str, bytes)):
        coords = ()

    return [
        metadata.get("axis", "values"),
        expr,
        outer,
        inner,
        point,
        real,
        imag,
        unit,
        coords[0] if len(coords) > 0 else "",
        coords[1] if len(coords) > 1 else "",
        coords[2] if len(coords) > 2 else "",
    ]


def _iter_csv_rows(value: Any, eval_result: Mapping[str, Any], path: tuple[Any, ...] = ()) -> Iterator[list[Any]]:
    if isinstance(value, Mapping):
        if "real" in value or "imag" in value or "value" in value:
            yield _row_for_leaf(path, value, eval_result)
            return
        for key, child in value.items():
            yield from _iter_csv_rows(child, eval_result, path + (key,))
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, child in enumerate(value):
            yield from _iter_csv_rows(child, eval_result, path + (index,))
        return
    yield _row_for_leaf(path, value, eval_result)


def _assert_no_symlink_components(path: Path, *, field: str) -> None:
    """Reject symlink components without first resolving them away."""
    lexical = Path(os.path.abspath(os.fspath(path)))
    current = Path(lexical.anchor)
    for component in lexical.parts[1:]:
        current = current / component
        try:
            if current.is_symlink():
                raise _contract_error(
                    "ACCESS_VIOLATION",
                    f"{field} contains a symlink component: {current}",
                )
        except OSError as exc:
            raise _contract_error(
                "ACCESS_VIOLATION",
                f"{field} could not be inspected safely: {current}",
            ) from exc


def _rename_no_clobber(source: Path, destination: Path) -> None:
    """Atomically move a same-directory temporary without replacing a name."""
    if os.name == "nt":
        # Windows rename refuses to replace an existing destination.
        os.rename(source, destination)
        return
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename_exclusive = getattr(library, "renamex_np", None)
        if rename_exclusive is None:
            raise OSError(errno.ENOTSUP, "exclusive rename is unavailable")
        rename_exclusive.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(os.fsencode(source), os.fsencode(destination), 0x00000004)
    elif sys.platform.startswith("linux"):
        rename_exclusive = getattr(library, "renameat2", None)
        if rename_exclusive is None:
            raise OSError(errno.ENOTSUP, "exclusive rename is unavailable")
        rename_exclusive.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
        ]
        rename_exclusive.restype = ctypes.c_int
        result = rename_exclusive(
            -100, os.fsencode(source), -100, os.fsencode(destination), 0x00000001,
        )
    else:
        raise OSError(errno.ENOTSUP, "exclusive rename is unavailable on this platform")
    if result != 0:
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error), os.fspath(destination))


def _stream_file_hash(path: Path, *, block_size: int = 1024 * 1024) -> tuple[int, str]:
    """Hash a completed file with bounded memory and return (size, digest)."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(block_size), b""):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


def _file_identity(st: os.stat_result) -> tuple[int, ...]:
    """Return the identity/version fields pinned for one artifact read.

    ``st_dev`` and ``st_ino`` bind the pathname to the opened inode while the
    size and nanosecond mtime/ctime fields detect replacement or in-place
    mutation during the bounded hash-and-read operation.  atime is omitted
    because reading a file may legitimately update it.
    On Windows NTFS, creation/metadata time (ctime) fluctuates between stat
    and fstat upon initial file descriptor open, so ctime is omitted on win32.
    """
    if sys.platform == "win32":
        return (
            int(st.st_dev),
            int(st.st_ino),
            int(st.st_size),
            int(st.st_mtime_ns),
        )
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_size),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


def _artifact_changed(path: Path, message: str) -> ExecutionContractError:
    return _contract_error(
        "ARTIFACT_CHANGED",
        f"Artifact {path} changed during its pinned read: {message}",
        stage="validation",
    )


def _open_pinned_artifact(path: Path) -> tuple[Any, os.stat_result]:
    """Open a regular artifact with final-component ``O_NOFOLLOW``.

    The caller must consume and validate the returned handle before closing it.
    The path stat is compared with the first fd stat so a replacement between
    the lexical checks and ``os.open`` cannot be mistaken for the requested
    artifact.
    """
    _assert_no_symlink_components(path, field="artifact")
    try:
        path_before = os.stat(os.fspath(path), follow_symlinks=False)
    except FileNotFoundError as exc:
        raise _contract_error("ARTIFACT_NOT_FOUND", f"Artifact file not found: {path}") from exc
    except OSError as exc:
        raise _contract_error("ACCESS_VIOLATION", f"Artifact could not be inspected safely: {path}") from exc
    if not stat.S_ISREG(path_before.st_mode):
        raise _contract_error("ARTIFACT_NOT_FOUND", f"Artifact is not a regular file: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError as exc:
        raise _contract_error("ARTIFACT_NOT_FOUND", f"Artifact file not found: {path}") from exc
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ELOOP:
            raise _contract_error("ACCESS_VIOLATION", f"Artifact became a symlink: {path}") from exc
        raise _contract_error("ARTIFACT_NOT_FOUND", f"Artifact could not be opened: {path}") from exc

    try:
        handle = os.fdopen(fd, "rb", closefd=True)
        fd = -1
        fd_before = os.fstat(handle.fileno())
        if not stat.S_ISREG(fd_before.st_mode) or _file_identity(fd_before) != _file_identity(path_before):
            raise _artifact_changed(path, "pathname identity changed before reading")
        return handle, fd_before
    except BaseException:
        if fd >= 0:
            os.close(fd)
        else:
            # ``fdopen`` owns the descriptor after it succeeds.
            try:
                handle.close()  # type: ignore[name-defined]
            except (NameError, OSError):
                pass
        raise


@contextmanager
def _open_bound_project_artifact(binding: Any, relative_parts: Sequence[str]):
    """Open one POSIX file beneath the already-open project root."""
    from ._project_root import _finish_cleanup

    if (not _bound_project_artifact_read_supported(binding)
            or getattr(binding, "_api", None) is not None):
        raise _contract_error(
            "ACCESS_VIOLATION",
            "POSIX descriptor-relative artifact reads are unavailable",
        )
    parts = tuple(relative_parts)
    if (not parts or any(not isinstance(part, str) or not part or part in {".", ".."}
                         or "/" in part or "\\" in part or "\x00" in part for part in parts)):
        raise _contract_error("ACCESS_VIOLATION", "registered artifact path is not project-relative")

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    directories: list[int] = []
    directory_names: list[tuple[int, str, int, tuple[int, int]]] = []
    file_fd: int | None = None
    primary_error: BaseException | None = None
    try:
        _assert_project_root_name_identity(binding)
        current = os.dup(binding._fd)
        directories.append(current)
        for component in parts[:-1]:
            child = os.open(component, dir_flags, dir_fd=current)
            directories.append(child)
            opened = os.fstat(child)
            named = os.stat(component, dir_fd=current, follow_symlinks=False)
            if (not stat.S_ISDIR(opened.st_mode) or not stat.S_ISDIR(named.st_mode)
                    or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
                raise _contract_error("ACCESS_VIOLATION", "registered artifact directory changed while opening")
            directory_names.append((current, component, child, (opened.st_dev, opened.st_ino)))
            current = child

        name = parts[-1]
        named_before = os.stat(name, dir_fd=current, follow_symlinks=False)
        if not stat.S_ISREG(named_before.st_mode) or named_before.st_nlink != 1:
            raise _contract_error("ACCESS_VIOLATION", "registered artifact must be a single-link regular file")
        file_fd = os.open(name, file_flags, dir_fd=current)
        opened_before = os.fstat(file_fd)
        if (not stat.S_ISREG(opened_before.st_mode) or opened_before.st_nlink != 1
                or _file_identity(opened_before) != _file_identity(named_before)):
            raise _contract_error("ACCESS_VIOLATION", "registered artifact identity changed while opening")
        yield file_fd, opened_before, current, name

        opened_after = os.fstat(file_fd)
        named_after = os.stat(name, dir_fd=current, follow_symlinks=False)
        if (not stat.S_ISREG(opened_after.st_mode) or not stat.S_ISREG(named_after.st_mode)
                or opened_after.st_nlink != 1 or named_after.st_nlink != 1
                or _file_identity(opened_after) != _file_identity(opened_before)
                or _file_identity(named_after) != _file_identity(opened_before)):
            raise _contract_error("ARTIFACT_CHANGED", "registered artifact identity changed during access", stage="validation")
        for parent_fd, component, child_fd, identity in directory_names:
            opened_dir = os.fstat(child_fd)
            named_dir = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
            if (not stat.S_ISDIR(opened_dir.st_mode) or not stat.S_ISDIR(named_dir.st_mode)
                    or (opened_dir.st_dev, opened_dir.st_ino) != identity
                    or (named_dir.st_dev, named_dir.st_ino) != identity):
                raise _contract_error("ARTIFACT_CHANGED", "registered artifact directory changed during access", stage="validation")
        _assert_project_root_name_identity(binding, after_read=True)
    except ExecutionContractError as exc:
        primary_error = exc
        raise
    except OSError as exc:
        primary_error = _contract_error(
            "ACCESS_VIOLATION",
            "registered artifact path could not be opened beneath its bound project root",
        )
        raise primary_error from exc
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        owned = ([] if file_fd is None else [file_fd]) + list(reversed(directories))
        _finish_cleanup(os.close, owned, primary_error)


def _windows_project_artifact_identity(fingerprint: Any) -> tuple[int, ...]:
    file_identity, size, created, changed, written, links = fingerprint
    return tuple(int(value) for value in file_identity) + (
        int(size), int(created), int(changed), int(written), int(links),
    )


@contextmanager
def _open_bound_project_artifact_windows(binding: Any, relative_parts: Sequence[str], *, _borrow_source=None):
    """Hold a native no-reparse chain and a read-only Windows artifact handle."""
    from ._project_root import _finish_cleanup
    from ._windows_parameter_publish import _component

    if not _bound_project_artifact_read_supported(binding) or binding._api is None:
        raise _contract_error(
            "ACCESS_VIOLATION",
            "Windows artifact reads require the native bound-project handle API",
        )
    parts = tuple(relative_parts)
    if (not parts or any(not isinstance(part, str) or not part or part in {".", ".."}
                         or "/" in part or "\\" in part or "\x00" in part for part in parts)):
        raise _contract_error("ACCESS_VIOLATION", "registered artifact path is not project-relative")

    api = binding._api
    directories: list[tuple[object, str, object, tuple[int, ...]]] = []
    file_handle = None
    primary_error: BaseException | None = None
    try:
        _assert_project_root_name_identity(binding)
        root_handle = binding._handles[-1]
        if tuple(api.info(root_handle, directory=True)[0]) != tuple(binding.identity):
            raise _contract_error("ACCESS_VIOLATION", "bound Windows project root identity changed")
        current = root_handle
        for component in parts[:-1]:
            _component(component)
            child = api.open_child_directory(current, component)
            directories.append((current, component, child, ()))
            identity = tuple(api.full_identity(child, directory=True))
            directories[-1] = (current, component, child, identity)
            if tuple(api.relative_full_identity(current, component, directory=True)) != identity:
                raise _contract_error("ACCESS_VIOLATION", "registered artifact directory changed while opening")
            current = child

        leaf = parts[-1]
        _component(leaf)
        # A loan is scoped to the exact root object and relative components. The
        # transaction owns its cursor and lifetime, including on failed reads.
        file_handle = (api.open_source_for_snapshot(current, leaf) if _borrow_source is None
                       else _borrow_source(binding, parts))
        before = api.full_fingerprint(file_handle)
        if int(before[5]) != 1:
            raise _contract_error("ACCESS_VIOLATION", "registered artifact must be a single-link regular file")
        if tuple(api.relative_full_identity(current, leaf)) != tuple(before[0]):
            raise _contract_error("ACCESS_VIOLATION", "registered artifact identity changed while opening")
        yield file_handle, before

        after = api.full_fingerprint(file_handle)
        if _windows_project_artifact_identity(after) != _windows_project_artifact_identity(before):
            raise _contract_error("ARTIFACT_CHANGED", "registered artifact changed while being streamed", stage="validation")
        for parent, component, child, identity in directories:
            if (tuple(api.full_identity(child, directory=True)) != identity
                    or tuple(api.relative_full_identity(parent, component, directory=True)) != identity):
                raise _contract_error("ARTIFACT_CHANGED", "registered artifact directory changed while being read", stage="validation")
        if tuple(api.info(root_handle, directory=True)[0]) != tuple(binding.identity):
            raise _contract_error("ARTIFACT_CHANGED", "bound Windows project root changed while being read", stage="validation")
        if tuple(api.relative_full_identity(current, leaf)) != tuple(before[0]):
            raise _contract_error("ARTIFACT_CHANGED", "registered artifact name changed while being read", stage="validation")
        _assert_project_root_name_identity(binding, after_read=True)
    except ExecutionContractError as exc:
        primary_error = exc
        raise
    except FileNotFoundError as exc:
        primary_error = _contract_error("ARTIFACT_NOT_FOUND", "registered artifact or a project directory is unavailable")
        raise primary_error from exc
    except Exception as exc:
        primary_error = _contract_error("ACCESS_VIOLATION", "Windows artifact path could not be opened beneath its bound project root")
        raise primary_error from exc
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        owned = ([] if file_handle is None or _borrow_source is not None else [file_handle]) + [item[2] for item in reversed(directories)]
        _finish_cleanup(api.close, owned, primary_error)


def _capture_project_artifact_identity(
    binding: Any, relative_parts: Sequence[str], *, _borrow_source=None,
) -> tuple[tuple[int, ...], str]:
    """Pin identity and SHA-256 from one bounded stream on the opened handle."""
    if getattr(binding, "_api", None) is not None:
        api = binding._api
        with _open_bound_project_artifact_windows(binding, relative_parts, _borrow_source=_borrow_source) as (handle, fingerprint):
            file_size = int(fingerprint[1])
            digest = hashlib.sha256()
            observed_size = 0
            while observed_size < file_size:
                requested = min(1024 * 1024, file_size - observed_size)
                block = api.read_chunk(handle, requested)
                if not block:
                    break
                if len(block) > requested:
                    raise _contract_error("ARTIFACT_CHANGED", "artifact stream exceeded its registered size", stage="validation")
                digest.update(block)
                observed_size += len(block)
            if observed_size != file_size:
                raise _contract_error("ARTIFACT_CHANGED", "artifact stream changed during registration", stage="validation")
            return _windows_project_artifact_identity(fingerprint), digest.hexdigest()
    with _open_bound_project_artifact(binding, relative_parts) as (fd, before, _parent_fd, _name):
        file_size = int(before.st_size)
        digest = hashlib.sha256()
        observed_size = 0
        while observed_size < file_size:
            block = os.read(fd, min(1024 * 1024, file_size - observed_size))
            if not block:
                break
            digest.update(block)
            observed_size += len(block)
        if observed_size != file_size:
            raise _contract_error("ARTIFACT_CHANGED", "artifact stream changed during registration", stage="validation")
        return _file_identity(before), digest.hexdigest()


def _read_registered_project_artifact_windows(
    path: Path,
    binding: Any,
    relative_parts: Sequence[str],
    registered_identity: tuple[int, ...],
    registered_digest: str,
    *,
    offset: int,
    length: int,
) -> dict[str, Any]:
    api = binding._api
    with _open_bound_project_artifact_windows(binding, relative_parts) as (handle, before):
        file_size = int(before[1])
        if _windows_project_artifact_identity(before) != registered_identity:
            raise _contract_error(
                "ACCESS_VIOLATION",
                "the registered artifact name now identifies a different Windows file version",
                stage="validation",
            )
        if offset >= file_size:
            raise _contract_error(
                "INVALID_CHUNK_RANGE",
                f"Offset {offset} is out of bounds for file of size {file_size}",
            )

        digest = hashlib.sha256()
        captured = bytearray()
        observed_size = 0
        while observed_size < file_size:
            requested = min(1024 * 1024, file_size - observed_size)
            block = api.read_chunk(handle, requested)
            if not block:
                break
            if len(block) > requested:
                raise _contract_error("ARTIFACT_CHANGED", "Windows artifact stream exceeded its fingerprinted size", stage="validation")
            block_end = observed_size + len(block)
            chunk_start = max(offset, observed_size)
            chunk_end = min(offset + length, block_end)
            if chunk_start < chunk_end:
                captured.extend(block[chunk_start - observed_size:chunk_end - observed_size])
            digest.update(block)
            observed_size = block_end
        if observed_size != file_size:
            raise _contract_error("ARTIFACT_CHANGED", "Windows artifact stream ended before its fingerprinted size", stage="validation")

        whole_file_sha256 = digest.hexdigest()
        chunk_data = bytes(captured)
        result = {
            "file_path": str(path),
            "file_size": file_size,
            "whole_file_sha256": whole_file_sha256,
            "offset": offset,
            "length": len(chunk_data),
            "chunk_sha256": hashlib.sha256(chunk_data).hexdigest(),
            "data_bytes": chunk_data,
            "eof": (offset + len(chunk_data)) >= file_size,
        }
    if whole_file_sha256 != registered_digest:
        raise _contract_error("ARTIFACT_CHANGED", "registered artifact content digest changed", stage="validation")
    return result


def _read_registered_project_artifact(
    path: Path,
    binding: Any,
    relative_parts: Sequence[str],
    registered_identity: tuple[int, ...],
    registered_digest: str,
    *,
    offset: int,
    length: int,
) -> dict[str, Any]:
    """Hash and capture a chunk from the one registered file handle opened under the project fd."""
    if getattr(binding, "_api", None) is not None:
        return _read_registered_project_artifact_windows(
            path, binding, relative_parts, registered_identity, registered_digest,
            offset=offset, length=length,
        )
    with _open_bound_project_artifact(binding, relative_parts) as (fd, before, parent_fd, name):
        file_size = int(before.st_size)
        opened_identity = _file_identity(before)
        if opened_identity != registered_identity:
            raise _contract_error(
                "ACCESS_VIOLATION",
                "the registered artifact name now identifies a different file",
                stage="validation",
            )
        if offset >= file_size:
            raise _contract_error(
                "INVALID_CHUNK_RANGE",
                f"Offset {offset} is out of bounds for file of size {file_size}",
            )

        digest = hashlib.sha256()
        captured = bytearray()
        observed_size = 0
        while observed_size < file_size:
            block = os.read(fd, min(1024 * 1024, file_size - observed_size))
            if not block:
                break
            block_end = observed_size + len(block)
            chunk_start = max(offset, observed_size)
            chunk_end = min(offset + length, block_end)
            if chunk_start < chunk_end:
                captured.extend(block[chunk_start - observed_size:chunk_end - observed_size])
            digest.update(block)
            observed_size = block_end

        if observed_size != file_size:
            raise _contract_error("ARTIFACT_CHANGED", "artifact stream ended before its fingerprinted size", stage="validation")
        whole_file_sha256 = digest.hexdigest()

        after = os.fstat(fd)
        try:
            named_after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            raise _artifact_changed(path, "project-relative name could not be revalidated") from exc
        if (not stat.S_ISREG(after.st_mode) or not stat.S_ISREG(named_after.st_mode)
                or after.st_nlink != 1 or named_after.st_nlink != 1
                or observed_size != file_size
                or _file_identity(after) != opened_identity
                or _file_identity(named_after) != opened_identity):
            raise _artifact_changed(path, "registered file identity or contents changed during the read")

        chunk_data = bytes(captured)
        result = {
            "file_path": str(path),
            "file_size": file_size,
            "whole_file_sha256": whole_file_sha256,
            "offset": offset,
            "length": len(chunk_data),
            "chunk_sha256": hashlib.sha256(chunk_data).hexdigest(),
            "data_bytes": chunk_data,
            "eof": (offset + len(chunk_data)) >= file_size,
        }
    if whole_file_sha256 != registered_digest:
        raise _contract_error("ARTIFACT_CHANGED", "registered artifact content digest changed", stage="validation")
    return result


def _assert_pinned_artifact_stable(path: Path, before: os.stat_result, after: os.stat_result) -> None:
    """Verify both fd metadata and current pathname identity after reading."""
    if not stat.S_ISREG(after.st_mode) or _file_identity(after) != _file_identity(before):
        raise _artifact_changed(path, "opened-file metadata changed")
    try:
        path_after = os.stat(os.fspath(path), follow_symlinks=False)
    except OSError as exc:
        raise _artifact_changed(path, f"pathname could not be revalidated: {exc}") from exc
    if not stat.S_ISREG(path_after.st_mode) or _file_identity(path_after) != _file_identity(before):
        raise _artifact_changed(path, "pathname no longer names the opened file")


_WHOLE_FILE_HASH_CACHE: dict[tuple[int, int, int, int, int], str] = {}


def _read_pinned_chunk(path: Path, offset: int, length: int) -> dict[str, Any]:
    """Hash and read one chunk from the same opened descriptor.

    Keeping the hash and payload read on one fd closes the old race where a
    same-size replacement could pair the old whole-file digest with new chunk
    bytes.  The descriptor and pathname are checked before and after both
    operations, with only bounded hash and chunk buffers allocated.
    """
    handle, before = _open_pinned_artifact(path)
    try:
        file_size = int(before.st_size)
        if offset >= file_size:
            raise _contract_error(
                "INVALID_CHUNK_RANGE",
                f"Offset {offset} is out of bounds for file of size {file_size}",
            )

        identity = _file_identity(before)
        # Windows does not expose a sufficiently stable mutation token in the
        # metadata tuple used here. Reusing a cached digest could pair stale
        # whole-file bytes with a fresh chunk after an in-place rewrite that
        # preserves size and mtime. Rehash per request and capture the requested
        # range from that same byte stream until a native pinned-handle design
        # is independently established.
        windows_stream = sys.platform == "win32"
        cached_hash = None if windows_stream else _WHOLE_FILE_HASH_CACHE.get(identity)
        captured_chunk = bytearray() if windows_stream else None
        if cached_hash is not None:
            whole_sha256 = cached_hash
        else:
            digest = hashlib.sha256()
            hashed_size = 0
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                if captured_chunk is not None:
                    block_start = hashed_size
                    block_end = block_start + len(block)
                    chunk_start = max(offset, block_start)
                    chunk_end = min(offset + length, block_end)
                    if chunk_start < chunk_end:
                        captured_chunk.extend(block[chunk_start - block_start:chunk_end - block_start])
                digest.update(block)
                hashed_size += len(block)
            if hashed_size != file_size:
                raise _artifact_changed(path, f"size changed while hashing ({file_size} -> {hashed_size})")
            whole_sha256 = digest.hexdigest()
            if sys.platform != "win32":
                if len(_WHOLE_FILE_HASH_CACHE) > 1024:
                    _WHOLE_FILE_HASH_CACHE.clear()
                _WHOLE_FILE_HASH_CACHE[identity] = whole_sha256

        if captured_chunk is not None:
            chunk_data = bytes(captured_chunk)
        else:
            handle.seek(offset)
            chunk_data = handle.read(length)
        after = os.fstat(handle.fileno())
        _assert_pinned_artifact_stable(path, before, after)

        chunk_sha256 = hashlib.sha256(chunk_data).hexdigest()
        return {
            "file_path": str(path),
            "file_size": file_size,
            "whole_file_sha256": whole_sha256,
            "offset": offset,
            "length": len(chunk_data),
            "chunk_sha256": chunk_sha256,
            "data_bytes": chunk_data,
            "eof": (offset + len(chunk_data)) >= file_size,
        }
    finally:
        handle.close()


def _count_values(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, Mapping):
        return sum(_count_values(child) for child in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return sum(_count_values(child) for child in value)
    return 1


class ArtifactStore:
    """Manages project-scoped artifacts, atomic exports, and chunk streaming."""

    def __init__(self, project_root: Path | None = None) -> None:
        if project_root is None:
            raise _contract_error(
                "RUNTIME_CONFIGURATION_REQUIRED",
                "ArtifactStore requires an explicit trusted project root; cwd is not an authorization source",
            )
        try:
            raw_root = Path(project_root).expanduser()
        except (TypeError, ValueError) as exc:
            raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "project root is not a valid path") from exc
        if not raw_root.is_absolute():
            raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", "project root must be an absolute path")
        _assert_no_symlink_components(raw_root, field="project root")
        if not raw_root.is_dir():
            raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", f"project root is not a directory: {raw_root}")
        self.project_root = raw_root.resolve(strict=True)
        if self.project_root.is_symlink() or not self.project_root.is_dir():
            raise _contract_error("RUNTIME_CONFIGURATION_REQUIRED", f"project root is not a directory: {raw_root}")

    def resolve_safe_path(self, dest: str, *, allow_overwrite: bool = False) -> Path:
        """Resolve a path strictly inside the project root.

        ``allow_overwrite`` is an explicit destination contract.  It only affects
        an existing regular file; it never widens the root or permits a symlink.
        """
        if not isinstance(dest, (str, os.PathLike)) or not str(dest).strip():
            raise _contract_error("INVALID_DESTINATION", "destination must be a non-empty path")
        if not isinstance(allow_overwrite, bool):
            raise _contract_error("INVALID_REQUEST", "allow_overwrite must be boolean")

        raw_p = Path(dest).expanduser()
        candidate = raw_p if raw_p.is_absolute() else self.project_root / raw_p
        # Normalize ``..`` lexically without resolving symlinks; resolving first
        # would hide a symlink that points back inside the root.
        candidate = Path(os.path.abspath(os.fspath(candidate)))
        try:
            rel = candidate.relative_to(self.project_root)
        except ValueError as exc:
            raise _contract_error(
                "ACCESS_VIOLATION",
                f"Export destination {dest!r} escapes authorized project root {self.project_root}",
            ) from exc

        _PROTECTED_DIR_PREFIXES = (
            ".phase1-private",
            ".g3-private",
            ".git",
            ".env",
            ".credentials",
            ".token",
            ".secret",
            "comsol_prefs",
            ".comsol_prefs",
            "comsol-server-home",
            "site-packages",
            "dist-packages",
            "comsol_mcp",
            ".venv",
            "venv",
            "__pycache__",
        )
        _PROTECTED_TOKENS = {
            "token",
            "tokens",
            "token.json",
            "tokens.json",
            "credential",
            "credentials",
            "credentials.ini",
            "secret",
            "secrets",
            "secret.key",
            "secret_model.mph",
            "id_rsa",
            "id_dsa",
            "id_ecdsa",
            "id_ed25519",
            "master.key",
            "auth_token",
            "comsol.prefs",
            "login.properties",
            "transactions.json",
            "docs_index.sqlite3",
        }
        _PROTECTED_EXTENSIONS = (
            ".pem",
            ".key",
            ".crt",
            ".pfx",
            ".p12",
            ".sqlite3",
            ".db",
            ".py",
            ".pyc",
            ".pyo",
        )

        def _is_protected(part_str: str) -> bool:
            p_low = part_str.lower()
            s_low = Path(p_low).stem
            return (
                part_str.startswith(".")
                or any(p_low.startswith(prefix) for prefix in _PROTECTED_DIR_PREFIXES)
                or p_low in _PROTECTED_TOKENS
                or s_low in _PROTECTED_TOKENS
                or any(p_low.endswith(ext) for ext in _PROTECTED_EXTENSIONS)
            )

        for part in rel.parts:
            if _is_protected(part):
                raise _contract_error(
                    "ACCESS_VIOLATION",
                    f"Destination {dest!r} enters protected or private path component {part!r}",
                )

        _assert_no_symlink_components(candidate, field="destination")
        resolved = candidate.resolve(strict=False)
        try:
            rel_resolved = resolved.relative_to(self.project_root)
        except ValueError as exc:
            # Protect the race where a component appeared as a symlink between the
            # lexical check and the first resolve.
            raise _contract_error(
                "ACCESS_VIOLATION",
                f"Export destination {dest!r} escapes authorized project root {self.project_root}",
            ) from exc

        for part in rel_resolved.parts:
            if _is_protected(part):
                raise _contract_error(
                    "ACCESS_VIOLATION",
                    f"Resolved destination {resolved!r} enters protected or private path component {part!r}",
                )

        _assert_no_symlink_components(candidate, field="destination")

        if resolved.exists():
            if resolved.is_symlink() or resolved.is_dir():
                raise _contract_error(
                    "INVALID_DESTINATION",
                    f"Destination path is not an existing regular file: {resolved}",
                )
            if not allow_overwrite:
                raise _contract_error(
                    "DESTINATION_EXISTS",
                    f"Destination file already exists and overwrite is not authorized: {resolved}",
                )

        return resolved

    _REGISTERED_ARTIFACTS: set[str] = set()

    @classmethod
    def register_artifact(cls, path_or_id: str | Path) -> str:
        resolved_str = str(Path(path_or_id).resolve())
        location = _project_artifact_location(path_or_id)
        scoped_key = None
        scoped_identity = None
        scoped_digest = None
        if location is not None:
            scoped_key, binding, relative_parts = location
            try:
                scoped_identity, scoped_digest = _capture_project_artifact_identity(binding, relative_parts)
            except (ExecutionContractError, OSError, ValueError, TypeError) as exc:
                if (isinstance(exc, ExecutionContractError)
                        and exc.details.get("cleanup_status") == "UNCONFIRMED"):
                    raise
                # Keep the legacy path index behavior. An unsafe or unavailable
                # file simply receives no project-read authorization.
                scoped_identity = None
                scoped_digest = None
        with _ARTIFACT_REGISTRY_LOCK:
            cls._REGISTERED_ARTIFACTS.add(resolved_str)
            cls._REGISTERED_ARTIFACTS.add(str(path_or_id))
            if scoped_key is not None and scoped_identity is not None and scoped_digest is not None:
                _PROJECT_REGISTERED_ARTIFACTS.add(scoped_key)
                _PROJECT_ARTIFACT_IDENTITIES[scoped_key] = scoped_identity
                _PROJECT_ARTIFACT_DIGESTS[scoped_key] = scoped_digest
        return resolved_str

    @classmethod
    def is_registered_artifact(cls, path_or_id: str | Path) -> bool:
        p_str = str(path_or_id)
        with _ARTIFACT_REGISTRY_LOCK:
            if p_str in cls._REGISTERED_ARTIFACTS:
                return True
            try:
                return str(Path(path_or_id).resolve()) in cls._REGISTERED_ARTIFACTS
            except Exception:
                return False

    @classmethod
    def is_registered_for_current_project(
        cls, path_or_id: str | Path, *, worker_root: str | Path,
    ) -> bool:
        return cls.registered_project_artifact(path_or_id, worker_root=worker_root) is not None

    @classmethod
    def registered_project_artifact(
        cls, path_or_id: str | Path, *, worker_root: str | Path,
    ) -> tuple[Any, tuple[str, ...], tuple[int, ...], str] | None:
        location = _project_artifact_location(path_or_id, worker_root=worker_root)
        if location is None:
            return None
        key, binding, relative_parts = location
        with _ARTIFACT_REGISTRY_LOCK:
            identity = _PROJECT_ARTIFACT_IDENTITIES.get(key)
            digest = _PROJECT_ARTIFACT_DIGESTS.get(key)
            if key not in _PROJECT_REGISTERED_ARTIFACTS or identity is None or digest is None:
                return None
        return binding, relative_parts, identity, digest

    @classmethod
    def unregister_artifact(cls, path_or_id: str | Path) -> None:
        """Remove one path from both compatibility and project-scoped indexes."""
        raw = str(path_or_id)
        try:
            resolved = str(Path(path_or_id).resolve())
        except (OSError, RuntimeError, TypeError, ValueError):
            resolved = raw
        normalized = os.path.normcase(os.path.normpath(resolved))
        with _ARTIFACT_REGISTRY_LOCK:
            cls._REGISTERED_ARTIFACTS.discard(raw)
            cls._REGISTERED_ARTIFACTS.discard(resolved)
            removed = [key for key in _PROJECT_REGISTERED_ARTIFACTS if key[2] == normalized]
            _PROJECT_REGISTERED_ARTIFACTS.difference_update(removed)
            for key in removed:
                _PROJECT_ARTIFACT_IDENTITIES.pop(key, None)
                _PROJECT_ARTIFACT_DIGESTS.pop(key, None)

    def _exchange_field_export(
        self, target: Path, stage: Path, parent_fd: int, binding: tuple[tuple[int, int], ...],
        initial: os.stat_result, stage_inode: tuple[int, int], byte_size: int, sha256: str,
    ) -> None:
        """Keep the displaced file until both names and their contents are accounted for."""
        from ._g3_managed_models import _exchange_names, _hash_named_in_directory

        relative = target.relative_to(self.project_root)
        names = (target.name, stage.name)

        def versions():
            return tuple(_file_identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
                         for name in names)

        def unchanged(expected):
            if (not _directory_binding_matches(self.project_root, relative.parts[:-1], binding)
                    or versions() != expected):
                raise OSError("field export names changed during verification")

        def read_pair():
            # The exchange can change ctime. Compare inode, size and SHA across
            # exchanges, and the full stat versions within each stable interval.
            before = versions()
            current, retained = (_hash_named_in_directory(parent_fd, name) for name in names)
            unchanged(before)
            return current, retained, before

        try:
            original, candidate, before = read_pair()
            if (before[0] != _file_identity(initial) or before[1][:2] != stage_inode
                    or candidate[0] != sha256 or candidate[1]["size"] != byte_size):
                raise OSError("field export input changed before publication")
        except (OSError, ExecutionContractError) as exc:
            raise _contract_error(
                "DESTINATION_CHANGED", "field export changed before publication", stage="post_dispatch",
                details={"destination": relative.as_posix(), "staging_path": relative.with_name(stage.name).as_posix(),
                         "parent_identity": list(binding[-1]), "final_state": "NOT_PUBLISHED",
                         "sha256": sha256, "safe_retry": False},
            ) from exc

        phase = "exchange"
        try:
            _exchange_names(parent_fd, stage.name, target.name)
            os.fsync(parent_fd)
            phase = "readback"
            published, displaced, observed = read_pair()
            if published != candidate:
                raise OSError("another writer owns the destination")
            conflict = displaced != original
            if conflict:
                # Restore the actual concurrent bytes, even if their inode is
                # different. A second writer racing rollback must survive too.
                phase = "rollback"
                _exchange_names(parent_fd, stage.name, target.name)
                os.fsync(parent_fd)
                restored, returned, observed = read_pair()
                if restored != displaced or returned != candidate:
                    raise OSError("field export rollback could not be verified")
            else:
                phase = "registration"
                self.register_artifact(target)
            phase = "cleanup"
            unchanged(observed)
            os.unlink(stage.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except Exception as exc:
            # Either name may now hold user bytes. Never replay an exchange
            # or unlink an unverified name after a missing acknowledgement.
            raise _contract_error(
                "ARTIFACT_PUBLISH_UNKNOWN", "field overwrite could not be confirmed",
                stage="post_dispatch",
                details={"destination": relative.as_posix(), "staging_path": relative.with_name(stage.name).as_posix(),
                         "parent_identity": list(binding[-1]),
                         "phase": phase, "final_state": "UNKNOWN", "safe_retry": False,
                         "sha256": sha256, "prior_sha256": original[0]},
            ) from exc
        if conflict:
            raise _contract_error(
                "DESTINATION_CHANGED", "concurrent field destination restored after exchange",
                stage="post_dispatch", details={"destination": relative.as_posix(), "final_state": "ROLLED_BACK",
                                                "restored_sha256": displaced[0], "safe_retry": False},
            )

    def _overwrite_field_windows(
        self, target: Path, stage: Path, original: tuple[str, dict[str, int]],
        stage_inode: tuple[int, int], byte_size: int, sha256: str,
    ) -> None:
        """Retain the exact old file, then publish without replacing a gap writer."""
        from ._windows_model_publish import _open_existing_delete_handle, _verify_named
        from ._windows_parameter_publish import pinned_parent, publish_chunks

        relative = target.relative_to(self.project_root)
        backup = ".field-old-" + os.urandom(16).hex() + ".partial"
        prior_sha, prior = original
        phase = "preflight"
        try:
            with pinned_parent(self.project_root, relative.as_posix()) as (api, parent, parts, binding):
                root_id = binding[-len(parts)][1]
                scope = _ARTIFACT_PROJECT_SCOPE.get()
                if scope is not None and (scope[1]._closed or root_id != tuple(scope[1].identity)):
                    raise OSError("field overwrite project root changed")
                if api.exists_child(parent, backup):
                    raise FileExistsError("recovery name is occupied")
                with ExitStack() as held:
                    old = _open_existing_delete_handle(api, parent, target.name)
                    held.callback(api.close, old)
                    source = _open_existing_delete_handle(api, parent, stage.name)
                    held.callback(api.close, source)
                    # Stat uses the full Windows volume serial and file ID.
                    # The legacy publisher receipt uses a different representation.
                    def verify_full_name(leaf, handle, expected):
                        if (api.full_identity(handle) != expected
                                or api.relative_full_identity(parent, leaf) != expected):
                            raise OSError("field name no longer refers to the admitted file")

                    verify_full_name(stage.name, source, stage_inode)
                    staged = api.source_fingerprint(source)
                    if staged[1] != byte_size or staged[4] != 1:
                        raise OSError("field staging size or link count changed")
                    phase = "verify_target"
                    old_id = (prior["device"], prior["inode"])
                    verify_full_name(target.name, old, old_id)
                    before = _verify_named(api, parent, target.name, old, prior_sha, prior["size"])
                    if before[4] != 1:
                        raise OSError("field destination must have one link")
                    api.verify_named_binding(binding)

                    # Both renames are handle-relative and no-clobber. Keep the
                    # source separate so even a lost publish ack leaves it intact.
                    phase = "retain_original"
                    api.rename(old, parent, backup)
                    verify_full_name(backup, old, old_id)
                    _verify_named(api, parent, backup, old, prior_sha, prior["size"])
                    api.verify_named_binding(binding)
                    phase = "publish"
                    receipt = publish_chunks(
                        self.project_root, relative.as_posix(),
                        iter(lambda: api.read_chunk(source, 1024 * 1024), b""),
                        expected_sha256=sha256, expected_size=byte_size,
                        expected_project_identity=root_id, _api=api,
                    )
                    phase = "readback"
                    if not isinstance(receipt.get("file_identity"), Mapping):
                        raise OSError("no-clobber publisher did not confirm the file identity")
                    new = api.open_source_for_snapshot(parent, target.name)
                    held.callback(api.close, new)
                    published = _verify_named(api, parent, target.name, new, sha256, byte_size, receipt["file_identity"])
                    if published[4] != 1:
                        raise OSError("published field destination must have one link")
                    verify_full_name(backup, old, old_id)
                    _verify_named(api, parent, backup, old, prior_sha, prior["size"])
                    verify_full_name(stage.name, source, stage_inode)
                    _verify_named(api, parent, stage.name, source, sha256, byte_size)
                    api.verify_named_binding(binding)
                    phase = "registration"
                    self.register_artifact(target)
                    phase = "cleanup"
                    api.delete_owned(old)
                    api.delete_owned(source)
                if api.exists_child(parent, backup) or api.exists_child(parent, stage.name):
                    raise OSError("field overwrite cleanup could not be verified")
        except Exception as exc:
            attempted = phase not in {"preflight", "verify_target"}
            code = "DESTINATION_CHANGED" if phase == "verify_target" else "OVERWRITE_UNSAFE"
            raise _contract_error(
                "ARTIFACT_PUBLISH_UNKNOWN" if attempted else code, "Windows field overwrite unconfirmed",
                stage="post_dispatch",
                details={"destination": relative.as_posix(), "staging_path": relative.with_name(stage.name).as_posix(),
                         "recovery_path": relative.with_name(backup).as_posix() if attempted else None,
                         "phase": phase, "final_state": "UNKNOWN" if attempted else "NOT_PUBLISHED",
                         "safe_retry": False, "sha256": sha256, "prior_sha256": prior_sha,
                         "visibility_gap_possible": attempted, "atomic_path_replacement": False},
            ) from exc

    def export_field_data(
        self,
        dest: str,
        eval_result: Mapping[str, Any],
        fmt: str = "json",
        *,
        chunk_size: int = 1024 * 64,
        allow_overwrite: bool = False,
    ) -> dict[str, Any]:
        """Export to a validated file, retaining the prior bytes during replacement."""
        if not isinstance(eval_result, Mapping):
            raise _contract_error("EXPORT_FAILED", "evaluation result must be a mapping", stage="post_dispatch")
        if not isinstance(fmt, str):
            raise _contract_error("API_UNSUPPORTED", "format must be 'json' or 'csv'")
        fmt_lower = fmt.strip().lower()
        if fmt_lower not in ("json", "csv"):
            raise _contract_error(
                "API_UNSUPPORTED",
                f"Unsupported export format {fmt!r}; supported formats are 'json', 'csv'",
            )
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not (0 < chunk_size <= MAX_CHUNK_BYTES):
            raise _contract_error(
                "INVALID_REQUEST",
                f"chunk_size must be an integer from 1 to {MAX_CHUNK_BYTES}",
            )
        if not isinstance(allow_overwrite, bool):
            raise _contract_error("INVALID_REQUEST", "allow_overwrite must be boolean")

        # Semantic and destination checks happen before a directory is made or a
        # temporary file is opened.  A failed/unknown outcome can never publish.
        _evaluation_ok(eval_result)
        target_path = self.resolve_safe_path(dest, allow_overwrite=allow_overwrite)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_components(target_path.parent, field="destination parent")
        initial_target = None
        if allow_overwrite:
            try:
                initial_target = target_path.lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise _contract_error("ACCESS_VIOLATION", "export destination could not be observed") from exc
        replace_existing = allow_overwrite and initial_target is not None

        values = eval_result["values"]
        tmp_path: Path | None = None
        directory_fds = []
        stage_inode = None
        try:
            if replace_existing and sys.platform == "win32":
                scope = _ARTIFACT_PROJECT_SCOPE.get()
                if scope is not None:
                    if scope[1]._closed or scope[1].path != self.project_root:
                        raise _contract_error("ACCESS_VIOLATION", "field overwrite project root changed")
                    _assert_project_root_name_identity(scope[1])
                try:
                    windows_original = _hash_regular_artifact(target_path)
                except OSError as exc:
                    raise _contract_error("OVERWRITE_UNSAFE", "field destination could not be verified") from exc
                prior = windows_original[1]
                if (prior["device"], prior["inode"], prior["size"], prior["mtime_ns"]) != _file_identity(initial_target):
                    raise _contract_error("DESTINATION_CHANGED", "field destination changed during preflight")
            elif replace_existing:
                if sys.platform != "darwin" and not sys.platform.startswith("linux"):
                    raise _contract_error("OVERWRITE_PLATFORM_UNSUPPORTED",
                                          "field overwrite requires descriptor-relative atomic exchange")
                parts = target_path.relative_to(self.project_root).parts
                try:
                    directory_fds, binding = _open_directory_binding(self.project_root, parts[:-1])
                except OSError as exc:
                    raise _contract_error("ACCESS_VIOLATION", "could not pin field overwrite directory") from exc
                scope = _ARTIFACT_PROJECT_SCOPE.get()
                if scope is not None and (scope[1]._closed or binding[-len(parts)] != tuple(scope[1].identity)):
                    raise _contract_error("ACCESS_VIOLATION", "field overwrite project root changed")
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target_path.name}.tmp.", suffix=".partial", dir=str(target_path.parent)
            )
            tmp_path = Path(tmp_name)
            try:
                if replace_existing:
                    stage_inode = _file_identity(os.fstat(fd))[:2]
            finally:
                os.close(fd)
            _assert_no_symlink_components(target_path.parent, field="destination parent")
            if fmt_lower == "json":
                payload = _json_payload(eval_result)
                with tmp_path.open("w", encoding="utf-8", newline="") as handle:
                    json.dump(payload, handle, allow_nan=False, sort_keys=True, indent=2, ensure_ascii=False)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            else:
                with tmp_path.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(CSV_COLUMNS)
                    for row in _iter_csv_rows(values, eval_result):
                        writer.writerow(row)
                    handle.flush()
                    os.fsync(handle.fileno())

            byte_size, sha256 = _stream_file_hash(tmp_path)

            # Re-authorize immediately before publication.  The first
            # destination check is intentionally early (before evaluation and
            # serialization), while this second check closes the long window in
            # which a parent component or destination could have changed.
            authorized_target = self.resolve_safe_path(dest, allow_overwrite=allow_overwrite)
            if authorized_target != target_path:
                raise _contract_error(
                    "ACCESS_VIOLATION",
                    "destination changed between preflight and publication",
                    stage="post_dispatch",
                )
            _assert_no_symlink_components(authorized_target.parent, field="destination parent")

            if replace_existing:
                try:
                    current_target = authorized_target.lstat()
                    if _file_identity(current_target) != _file_identity(initial_target):
                        raise ValueError("destination changed after preflight")
                except (OSError, ValueError) as exc:
                    raise _contract_error(
                        "DESTINATION_CHANGED",
                        "export destination could not be confirmed unchanged before publication",
                        stage="post_dispatch",
                    ) from exc
                # Only the publisher may clean up after this point. On POSIX
                # the staging name can now refer to a concurrent writer's file.
                stage, tmp_path = tmp_path, None
                if sys.platform == "win32":
                    self._overwrite_field_windows(authorized_target, stage, windows_original,
                                                  stage_inode, byte_size, sha256)
                else:
                    self._exchange_field_export(authorized_target, stage, directory_fds[-1], binding,
                                                initial_target, stage_inode, byte_size, sha256)
            else:
                # ``os.link`` is an atomic no-clobber publish when the temp file
                # lives in the same directory.  It cannot overwrite a target
                # that appeared after preflight, unlike os.replace.
                try:
                    os.link(tmp_path, authorized_target)
                except FileExistsError as exc:
                    raise _contract_error(
                        "DESTINATION_EXISTS",
                        f"Destination appeared before atomic no-clobber publish: {authorized_target}",
                        stage="post_dispatch",
                    ) from exc
                except OSError as exc:
                    # As with replace, an error observed after dispatch does
                    # not prove that publication had no effect. Retain the
                    # staging name for inspection and prohibit blind retry.
                    staging_path = tmp_path.relative_to(self.project_root).as_posix()
                    tmp_path = None
                    raise _contract_error(
                        "ARTIFACT_PUBLISH_UNKNOWN",
                        "no-clobber publication could not be confirmed",
                        stage="post_dispatch",
                        details={"destination": authorized_target.relative_to(self.project_root).as_posix(),
                                 "staging_path": staging_path, "final_state": "UNKNOWN",
                                 "sha256": sha256, "safe_retry": False},
                    ) from exc
                try:
                    tmp_path.unlink()
                except OSError as exc:
                    raise _contract_error(
                        "PUBLISH_FAILED",
                        f"Published artifact but could not remove temporary link {tmp_path}: {exc}",
                        stage="post_dispatch",
                    ) from exc
            tmp_path = None
        except (TypeError, ValueError, OverflowError) as exc:
            raise _contract_error(
                "SERIALIZATION_ERROR",
                f"serialization failed: {type(exc).__name__}: {exc}",
                stage="post_dispatch",
            ) from exc
        finally:
            if tmp_path is not None:
                try:
                    if directory_fds:
                        current = os.stat(tmp_path.name, dir_fd=directory_fds[-1], follow_symlinks=False)
                        if _file_identity(current)[:2] == stage_inode:
                            os.unlink(tmp_path.name, dir_fd=directory_fds[-1])
                    elif not replace_existing or _file_identity(tmp_path.lstat())[:2] == stage_inode:
                        tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            for directory_fd in reversed(directory_fds):
                os.close(directory_fd)

        total_elements = eval_result.get("total_elements", 0)
        if isinstance(total_elements, bool) or not isinstance(total_elements, int) or total_elements < 0:
            total_elements = _count_values(values)
        if total_elements == 0:
            total_elements = _count_values(values)
        if not replace_existing:
            self.register_artifact(authorized_target)
        return {
            "file_path": str(target_path),
            "sha256": sha256,
            "format": fmt_lower,
            "byte_size": byte_size,
            "total_elements": total_elements,
            "chunk_info": {
                "chunk_size": chunk_size,
                "total_chunks": max(1, math.ceil(byte_size / chunk_size)),
                "hash_algorithm": "sha256",
                "streaming": True,
            },
            "evaluation_summary": {
                key: eval_result.get(key)
                for key in ("expressions", "dataset", "solution", "complex_mode", "is_complex")
            },
        }

    @staticmethod
    def read_chunk(file_path: str, offset: int, length: int) -> dict[str, Any]:
        """Read a single byte chunk from an artifact file with bounded memory."""
        p = Path(file_path)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise _contract_error("INVALID_CHUNK_RANGE", "offset must be a non-negative integer")
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0 or length > MAX_CHUNK_BYTES:
            raise _contract_error(
                "INVALID_CHUNK_RANGE",
                f"length must be an integer from 1 to {MAX_CHUNK_BYTES}",
            )
        _assert_no_symlink_components(p, field="artifact")
        pinned = _read_pinned_chunk(p, offset=offset, length=length)
        return {
            "file_path": pinned["file_path"],
            "offset": pinned["offset"],
            "length": pinned["length"],
            "chunk_sha256": pinned["chunk_sha256"],
            "data_bytes": pinned["data_bytes"],
            "eof": pinned["eof"],
        }


def _require_string(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ExecutionContractError(
            "INVALID_REQUEST", f"artifact.read requires a non-empty string {key!r}"
        )
    return value


def artifact_read(
    worker: Any, model_tag: str | None, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Read one bounded chunk of a published artifact.

    This publishes the catalogue's ``artifact.read`` (effect READ, scope project,
    signature ``artifact_id, offset?, length?, expected_sha256?, expected_chunk_sha256?``)
    rather than inventing a sibling
    name: the design catalogue is the source of truth for effects, and an operation
    whose effect came from a private table would break that invariant.

    ``worker`` supplies the trusted project root.  It is never replaced by a root
    or project identifier in the request body.  ``model_tag`` is accepted for
    signature compatibility with the other G3 operations; reads do not touch the
    engine.  ``project_id`` and ``request_id`` are accepted-and-ignored; ``path``
    is accepted as an alias for ``artifact_id``. Project authorization comes
    from the active host-managed project binding, never either body field.

    Two extra optional keys carry the integrity pins ACCEPTANCE C13 needs
    (``expected_sha256`` for the whole file, ``expected_chunk_sha256`` for the served
    chunk).  A catalogue-only caller that omits them still gets a per-chunk digest
    plus the file's reported digest and size.

    The destination is gated by the project-root containment check *before* any file
    is opened (a request cannot widen the root, because the root comes from the
    process and never from the request body), the pinned whole-file digest is verified
    before the chunk is handed out, and each chunk carries its own digest.  Bytes
    travel base64 encoded because the operation response is JSON.

    Memory bound: one chunk read allocates at most ``length`` payload bytes (capped
    at 16 MiB) plus the base64 wire copy, and never buffers the whole file.  The
    whole-file digest is computed with a 1 MiB block buffer, so its memory remains
    bounded by the block size rather than file size.
    """
    if not isinstance(arguments.get("artifact_id"), str) or not arguments["artifact_id"].strip():
        # ``path`` stays accepted as an alias so the export-side reference can be passed
        # through unchanged.
        path = _require_string(arguments, "path")
    else:
        path = arguments["artifact_id"]
    offset = arguments.get("offset", 0)
    length = arguments.get("length", 1024 * 64)
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise _contract_error("INVALID_REQUEST", f"offset must be a non-negative integer, got {offset!r}")
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0 or length > MAX_CHUNK_BYTES:
        raise _contract_error(
            "INVALID_REQUEST",
            f"length must be an integer from 1 to {MAX_CHUNK_BYTES}, got {length!r}",
        )

    root = trusted_project_root(worker)
    store = ArtifactStore(project_root=root)
    # ``allow_overwrite=True`` here means an existing regular file may be read; it
    # does not permit a write and still rejects all symlinks.
    resolved = store.resolve_safe_path(path, allow_overwrite=True)
    if not resolved.is_relative_to(store.project_root):
        raise _contract_error(
            "ACCESS_VIOLATION",
            f"Artifact reads are limited to the project root {store.project_root}; {resolved} is outside it",
        )
    if not resolved.is_file():
        raise _contract_error("ARTIFACT_NOT_FOUND", f"Artifact file not found: {resolved}")

    # The process-global compatibility registry is deliberately not an
    # authorization source. Only a registration made while this exact
    # authenticated project binding was active can authorize a public read.
    registration = store.registered_project_artifact(resolved, worker_root=root)
    if registration is None:
        scope = _ARTIFACT_PROJECT_SCOPE.get()
        if scope is not None and not _bound_project_artifact_read_supported(scope[1]):
            raise _contract_error(
                "ACCESS_VIOLATION",
                "platform cannot securely open a registered artifact relative to its bound project root",
                stage="validation",
            )
        raise _contract_error(
            "ACCESS_VIOLATION",
            f"Artifact {resolved} is not registered in the current authorized project; reading arbitrary project files is prohibited",
            stage="validation",
        )

    _assert_no_symlink_components(resolved, field="artifact")
    binding, relative_parts, registered_identity, registered_digest = registration
    pinned = _read_registered_project_artifact(
        resolved,
        binding,
        relative_parts,
        registered_identity,
        registered_digest,
        offset=offset,
        length=length,
    )
    file_size = pinned["file_size"]
    whole_sha256 = pinned["whole_file_sha256"]
    expected_whole = arguments.get("expected_sha256")
    if expected_whole is not None:
        if whole_sha256.lower() != str(expected_whole).lower():
            raise _contract_error(
                "ARTIFACT_HASH_MISMATCH",
                f"Artifact {resolved} hashes to {whole_sha256}, not the pinned {expected_whole}",
                details={
                    "path": str(resolved),
                    "actual_sha256": whole_sha256,
                    "expected_sha256": str(expected_whole),
                },
            )

    # ``pinned`` contains the payload read from the same descriptor used for
    # the whole-file hash.  Do not reopen the pathname here: doing so would
    # allow an old digest to be paired with bytes from a same-size replacement.
    chunk = pinned
    expected_chunk = arguments.get("expected_chunk_sha256")
    if expected_chunk is not None and chunk["chunk_sha256"].lower() != str(expected_chunk).lower():
        raise _contract_error(
            "CHUNK_HASH_MISMATCH",
            f"Chunk at offset {chunk['offset']} hashes to {chunk['chunk_sha256']}, "
            f"not the expected {expected_chunk}",
            details={
                "path": str(resolved),
                "offset": chunk["offset"],
                "actual_sha256": chunk["chunk_sha256"],
                "expected_sha256": str(expected_chunk),
            },
        )

    return {
        "file_path": str(resolved),
        "file_size": file_size,
        "format": resolved.suffix.lstrip(".") or None,
        "whole_file_sha256": whole_sha256,
        "whole_file_sha256_pinned": expected_whole is not None,
        "offset": chunk["offset"],
        "length": chunk["length"],
        "eof": chunk["eof"],
        "chunk_sha256": chunk["chunk_sha256"],
        "encoding": "base64",
        "data_base64": base64.b64encode(chunk["data_bytes"]).decode("ascii"),
    }


def csv_to_field_array(csv_data: str | Path | os.PathLike) -> Any:
    """Reconstruct a FieldArray from a CSV exported by export_field_data."""
    from ._solution_binding import FieldArray

    if isinstance(csv_data, (Path, os.PathLike)) or (isinstance(csv_data, str) and os.path.exists(csv_data)):
        with open(csv_data, "r", encoding="utf-8", newline="") as f:
            reader = list(csv.DictReader(f))
    elif isinstance(csv_data, str):
        reader = list(csv.DictReader(csv_data.strip().splitlines()))
    else:
        raise _contract_error("INVALID_REQUEST", "csv_data must be a file path or CSV string")

    if not reader:
        raise _contract_error("INVALID_REQUEST", "CSV data is empty")

    expressions: list[str] = []
    outers: list[Any] = []
    inners: list[Any] = []
    points: list[Any] = []
    spatial_by_point: dict[Any, list[float]] = {}
    units_by_expr: dict[str, str] = {}
    has_complex = False

    def _parse_num(val_str: str) -> Any:
        try:
            return int(val_str)
        except ValueError:
            try:
                return float(val_str)
            except ValueError:
                return val_str

    for row in reader:
        expr = row.get("expr", "")
        if expr not in expressions:
            expressions.append(expr)

        outer_val = _parse_num(row.get("outer", ""))
        if outer_val != "" and outer_val not in outers:
            outers.append(outer_val)

        inner_val = _parse_num(row.get("inner", ""))
        if inner_val != "" and inner_val not in inners:
            inners.append(inner_val)

        point_val = _parse_num(row.get("point", ""))
        if point_val != "" and point_val not in points:
            points.append(point_val)

        unit = row.get("unit", "")
        if expr and unit:
            units_by_expr[expr] = unit

        imag_str = row.get("imag", "")
        if imag_str not in ("", None):
            try:
                if float(imag_str) != 0.0:
                    has_complex = True
            except ValueError:
                pass

        c0, c1, c2 = row.get("coord_0", ""), row.get("coord_1", ""), row.get("coord_2", "")
        if c0 != "" or c1 != "" or c2 != "":
            coords_list = []
            for c in (c0, c1, c2):
                if c != "":
                    try:
                        coords_list.append(float(c))
                    except ValueError:
                        coords_list.append(c)
            spatial_by_point[point_val] = coords_list

    if not outers:
        outers = [1]
    if not inners:
        inners = [1]
    if not points:
        points = [1]

    grid: dict[tuple[Any, Any, Any, Any], Any] = {}
    for row in reader:
        expr = row.get("expr", "")
        outer_val = _parse_num(row.get("outer", "")) if row.get("outer", "") != "" else outers[0]
        inner_val = _parse_num(row.get("inner", "")) if row.get("inner", "") != "" else inners[0]
        point_val = _parse_num(row.get("point", "")) if row.get("point", "") != "" else points[0]

        real_str = row.get("real", "")
        imag_str = row.get("imag", "")
        real_val = float(real_str) if real_str != "" else 0.0
        imag_val = float(imag_str) if imag_str != "" else 0.0
        if has_complex:
            grid[(expr, outer_val, inner_val, point_val)] = complex(real_val, imag_val)
        else:
            grid[(expr, outer_val, inner_val, point_val)] = real_val

    data: list[list[list[list[Any]]]] = []
    for e in expressions:
        e_list = []
        for o in outers:
            o_list = []
            for i in inners:
                i_list = []
                for p in points:
                    i_list.append(grid.get((e, o, i, p), 0.0))
                o_list.append(i_list)
            e_list.append(o_list)
        data.append(e_list)

    coords: dict[str, Any] = {
        "expression": expressions,
        "outer": outers,
        "inner": inners,
        "point": points,
    }
    if spatial_by_point:
        coords["spatial"] = [spatial_by_point.get(p, []) for p in points]

    units: dict[str, Any] = {
        "expression": units_by_expr,
    }

    return FieldArray(
        data,
        axes=("expression", "outer", "inner", "point"),
        coords=coords,
        units=units,
        is_complex=has_complex,
    )


#: Host-requestable surface.  ``artifact.read`` is the catalogue's own operation for a
#: bounded chunk read (effect READ, scope project, gate G4); publishing it is what
#: ACCEPTANCE C13's chunk contract needs.  Its effect comes from the catalogue, so the
#: operations surface keeps a single source of truth for effects.
OPERATIONS: dict[str, Any] = {
    "artifact.read": artifact_read,
}
