"""Bounded, job-bound capture of COMSOL client progress output.

The host creates one private file for one already-admitted operation. The
typed Worker command switches the connected ModelUtil client to that file,
then redirects the sink and disables progress before the host reads it back.
Raw bytes are stored as bounded, digest-checked OperationStore events so the
existing project-authorized ``solver.log_read`` cursor can page them.

The producer is used for the managed ``study.run`` and
``mesh.convergence_study`` routes only. Trusted Java recipes may directly
change ModelUtil's process-global progress sink, so they are deliberately not
reported as captured without a way to read back that sink identity.

This is a software producer contract. A native COMSOL run is still required to
prove that a particular model emits useful progress bytes.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import secrets
import stat
import sys
from typing import Any, Mapping

from ._execution_contract import ExecutionContractError, PreWriteRefusal


PRODUCER = "ModelUtil.showProgress(String)+showProgress(false)"
API_EVIDENCE = {
    "ModelUtil": {
        "doc": 7768, "chunk": 23171,
        "sha256": "a5e4c080407a6735a5dd78e95b9fb089d92c0f518477ffdcc4f62b3348085c4eb",
    },
    "ProgrammingReference": {
        "doc": 4086, "chunk": 16699,
        "sha256": "efba38a9c78d87e68e7306ced73ccc947c97ca43802bfb5b29045b45c56bb16a",
    },
}
MAX_STORED_BYTES = 1024 * 1024
CHUNK_BYTES = 8192
# Fixed allow-list of Worker protocol error codes this audit may publish.
# A latched reply's code is emitted verbatim only when it is exactly one of
# these protocol constants; any other present-but-untrusted code is mapped
# to UNRECOGNIZED so a corrupted or private value can never echo outward.
PUBLIC_WORKER_ERROR_CODES = frozenset({
    "ENGINE_BUSY",
    "ENGINE_CALL_FAILED",
    "ENGINE_UNRESPONSIVE",
    "EXECUTION_STATE_UNKNOWN",
    "HANDLE_RELEASE_IN_PROGRESS",
    "HANDLE_RELEASE_REQUIRES_LEASE",
    "INVALID_REQUEST",
    "METHOD_REJECTED",
    "OUTCOME_UNKNOWN",
    "RPC_TIMEOUT",
    "SERIALIZATION_FAILED",
    "WORKER_UNRESPONSIVE",
})
UNRECOGNIZED_ERROR_CODE = "UNRECOGNIZED"
_PROGRESS_LEAF = "progress.log"
PATH_CAPABILITY = "POSIX_PINNED_DIRECTORY_CHAIN"
CLEANUP_CAPABILITY = "EXCLUSIVE_QUARANTINE_AND_POSTMOVE_IDENTITY_CHECK"
CLEANUP_SAME_UID_LIMITATION = (
    "POSIX has no atomic unlink-by-inode primitive here; the private 0700 directory, random exclusive "
    "quarantine names, post-move identity checks, and deterministic replacement controls reduce the race, "
    "but do not claim protection from an arbitrary concurrent same-UID mutator after the final check."
)


def _supports_pinned_progress_cleanup() -> bool:
    return os.name == "posix" or (os.name == "nt" and sys.platform == "win32")


def _is_windows() -> bool:
    return os.name == "nt" and sys.platform == "win32"


def _binding_for_job(store: Any, operation_id: str, operation: str,
                     execution: Mapping[str, Any], model_ref: Mapping[str, Any],
                     model_revision: int) -> dict[str, Any]:
    """Bind the capture to the exact host-created job and persisted request."""
    if not isinstance(operation_id, str) or not operation_id:
        raise PreWriteRefusal("OPERATION_IDENTITY_REQUIRED", "progress capture requires a host operation id")
    if operation not in {"study.run", "mesh.convergence_study"}:
        raise PreWriteRefusal("UNSUPPORTED_OPERATION", "progress capture is supported only for managed solver routes")
    if isinstance(model_revision, bool) or not isinstance(model_revision, int) or model_revision < 0:
        raise PreWriteRefusal("REVISION_CONFLICT", "progress capture requires an exact non-negative model revision")
    try:
        job = store.operation_job(operation_id)
    except Exception as exc:
        raise PreWriteRefusal("OPERATION_STORE_UNAVAILABLE", "the operation/job binding could not be read",
                              details={"cause_type": type(exc).__name__}) from exc
    if not isinstance(job, Mapping):
        raise PreWriteRefusal("OPERATION_STORE_UNAVAILABLE", "the admitted operation has no durable job row")
    op = job.get("operation")
    op_metadata = op.get("metadata") if isinstance(op, Mapping) else None
    job_metadata = job.get("metadata")
    op_execution = op_metadata.get("execution") if isinstance(op_metadata, Mapping) else None
    job_execution = job_metadata.get("execution") if isinstance(job_metadata, Mapping) else None
    if (job.get("operation_id") != operation_id or not isinstance(op, Mapping)
            or op.get("operation_id") != operation_id or not isinstance(op_metadata, Mapping)
            or not isinstance(op_execution, Mapping) or op_execution != job_execution):
        raise PreWriteRefusal("OPERATION_IDENTITY_MISMATCH", "job and operation metadata do not share one exact execution binding")

    stored_operation = op_metadata.get("operation")
    stored_arguments = op_metadata.get("arguments")
    if stored_operation != operation:
        if (stored_operation not in {"registry_call", "operation_call"}
                or not isinstance(stored_arguments, Mapping)
                or stored_arguments.get("operation_id") != operation):
            raise PreWriteRefusal("OPERATION_IDENTITY_MISMATCH", "persisted request does not select the solver operation being captured")

    project_id = execution.get("project_id")
    session_id = execution.get("session_id")
    request_ref = execution.get("model_ref")
    request_id = op.get("request_id")
    if (not isinstance(project_id, str) or not project_id
            or not isinstance(session_id, str) or not session_id
            or not isinstance(request_ref, Mapping) or dict(request_ref) != dict(model_ref)
            or op_execution.get("project_id") != project_id
            or op_execution.get("session_id") != session_id
            or op_execution.get("model_ref") != dict(model_ref)
            or op_execution.get("expected_revision") != model_revision
            or (execution.get("request_id") is not None and execution.get("request_id") != request_id)
            or not isinstance(request_id, str) or not request_id
            or not isinstance(op.get("request_hash"), str) or len(op["request_hash"]) != 64
            or any(char not in "0123456789abcdef" for char in op["request_hash"])
            or not isinstance(op.get("idempotency_key"), str) or not op["idempotency_key"]
            or not isinstance(job.get("job_id"), str) or not job.get("job_id")):
        raise PreWriteRefusal("MODEL_IDENTITY_MISMATCH", "progress capture is missing an exact project/session/model/revision/request binding")
    return {
        "schema": "comsol-job-progress-capture/1",
        "producer": PRODUCER,
        "capture_id": secrets.token_hex(16),
        "job_id": job["job_id"],
        "operation_id": operation_id,
        "request_id": request_id,
        "request_hash": op["request_hash"],
        "idempotency_key": op["idempotency_key"],
        "project_id": project_id,
        "session_id": session_id,
        "model_ref": dict(model_ref),
        "model_revision": model_revision,
        "operation": operation,
    }


def _identity_key(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (int(info.st_dev), int(info.st_ino), int(info.st_size),
            int(info.st_mtime_ns), int(info.st_ctime_ns))


def _nofollow_file_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _renameat_noreplace(source_parent_fd: int, source_leaf: str,
                        destination_parent_fd: int, destination_leaf: str) -> None:
    """Use ArtifactStore's reviewed pinned-directory exclusive rename primitive."""
    if source_parent_fd != destination_parent_fd:
        raise OSError("progress cleanup quarantine must stay in one pinned parent")
    from ._artifact_store import _rename_no_clobber_at
    _rename_no_clobber_at(source_parent_fd, source_leaf, destination_leaf)


class ComsolProgressCapture:
    """One bounded progress-log lifecycle inside the already-serialized job."""

    def __init__(self, worker: Any, store: Any, project_root: str | Path, *,
                 operation_id: str, operation: str, execution: Mapping[str, Any],
                 model_ref: Mapping[str, Any], model_revision: int) -> None:
        self.worker = worker
        self.store = store
        self.root = Path(project_root).expanduser()
        self.binding = _binding_for_job(store, operation_id, operation, execution, model_ref, model_revision)
        self.scratch: Path | None = None
        self.log_path: Path | None = None
        self.client: Any = None
        self.active = False
        self._scratch_identity: tuple[int, int] | None = None
        self._file_identity: tuple[int, int] | None = None
        self._root_fds: list[int] = []
        self._root_links: list[tuple[int, str, dict[str, int]]] = []
        self._root_identity: dict[str, int] | None = None
        self._scratch_fd: int | None = None
        self._scratch_leaf: str | None = None
        self._file_leaf = _PROGRESS_LEAF
        self._windows_pin: Any = None
        self._windows_api: Any = None
        self._windows_root: Any = None
        self._windows_scratch: Any = None
        self._windows_binding: Any = None
        self._windows_creation_unknown = False

    def _latch_gate_refusal(self) -> BaseException | None:
        """Return the error the Worker unknown-operation gate would raise
        before emitting any request event for our next submit, or None.

        Read-only probe: it re-runs the Worker's own first gate statement
        (_raise_if_operation_unknown) without sending anything, so a
        non-None result is evidence that a following submit is refused
        before dispatch and that the gate replays one identical exception
        object. Only that same-object shape is ever classified here; other
        local refusals keep the baseline description untouched.
        """
        probe = getattr(self.worker, "_raise_if_operation_unknown", None)
        if not callable(probe):
            return None
        try:
            probe()
        except BaseException as exc:
            return exc
        return None

    @staticmethod
    def _sanitized_refusal_fields(refusal: BaseException) -> dict[str, Any]:
        """Auditable refusal fields with no raw exception text or paths.

        Only two things about the prior request are published. The code is
        published only when it is exactly a member of
        PUBLIC_WORKER_ERROR_CODES, so any other present code is mapped to
        UNRECOGNIZED, and the execution-state-unknown bit is published as a
        three-state observation. No original-error stage and no original
        request id are published at all: a bare post_dispatch or
        execution_state_unknown field inside a latched reply is not
        independent proof of a stage, a wrk-shaped id proves only a shape,
        and this exception object only proves that this capture's own step
        hit the latch gate. Stage and request association are left to the
        durable request rows that a reader queries separately. Scratch
        retention is never claimed: until the pinned identity is reverified
        it stays UNKNOWN.
        """
        reply = getattr(refusal, "reply", None)
        top = reply if isinstance(reply, Mapping) else {}
        failure = top.get("failure") if isinstance(top.get("failure"), Mapping) else {}
        code = failure.get("code")
        if not (isinstance(code, str) and code):
            code = top.get("code")
        if isinstance(code, str) and code:
            code = code if code in PUBLIC_WORKER_ERROR_CODES else UNRECOGNIZED_ERROR_CODE
        else:
            code = None
        unknown_bits = (top.get("execution_state_unknown"),
                        failure.get("execution_state_unknown"))
        if True in unknown_bits:
            original_unknown = True
        elif unknown_bits == (False, False):
            original_unknown = False
        else:
            original_unknown = None
        return {"refusal_reason": "operation_unknown_latch",
                "refusal_cause_type": type(refusal).__name__,
                "original_error_code": code,
                "original_execution_state_unknown": original_unknown,
                "scratch_state": "UNKNOWN"}

    def _windows_metadata(self) -> dict[str, Any]:
        if _is_windows():
            return {"path_capability": "WINDOWS_PINNED_HANDLE_CHAIN",
                    "cleanup_capability": "WINDOWS_QUARANTINE_AND_FILE_DISPOSITION_DELETE",
                    "same_uid_mutation_limitation": None}
        return {"path_capability": PATH_CAPABILITY, "cleanup_capability": CLEANUP_CAPABILITY,
                "same_uid_mutation_limitation": CLEANUP_SAME_UID_LIMITATION}

    def _windows_check_binding(self) -> None:
        api = self._windows_api
        if api is None or self._windows_root is None or self._windows_scratch is None:
            raise OSError("Windows progress handles are not pinned")
        api.verify_named_binding(self._windows_binding)
        if (api.full_identity(self._windows_scratch, directory=True) != self._scratch_identity
                or api.relative_full_identity(self._windows_root, self._scratch_leaf, directory=True)
                != self._scratch_identity):
            raise OSError("Windows progress directory binding changed")

    def _enter_windows(self) -> None:
        from ._windows_parameter_publish import pinned_parent
        self._scratch_leaf = ".comsol-progress-" + secrets.token_hex(16)
        self.scratch = self.root / self._scratch_leaf
        self.log_path = self.scratch / self._file_leaf
        pin = pinned_parent(self.root, self._scratch_leaf, add_file=False, add_directory=True)
        api, root, parts, binding = pin.__enter__()
        self._windows_pin, self._windows_api = pin, api
        self._windows_root, self._windows_binding = root, binding
        if parts != (self._scratch_leaf,):
            raise OSError("Windows progress directory is not a direct child")
        api.verify_named_binding(binding)

        def note_create_failure(exc: BaseException) -> None:
            # Creation uncertainty is reserved for a create whose completion
            # is not terminal (ACQUISITION_STATE_UNKNOWN): the object may
            # exist with no handle proving it. A clean classified refusal
            # (name collision, reparse ACCESS_VIOLATION, access denial) is
            # terminal for FILE_CREATE and proves our object was never
            # created, so it must not mark creation unknown; the separate
            # cleanup proof then decides whether entry fails as a clean
            # pre-write refusal or as a legitimate cleanup UNKNOWN.
            if getattr(exc, "code", None) == "ACQUISITION_STATE_UNKNOWN":
                self._windows_creation_unknown = True
            raise exc

        try:
            handle = api._open_relative(root, self._scratch_leaf, directory=True, create=True,
                                        add_file=True, list_directory=True)
        except BaseException as exc:
            note_create_failure(exc)
        # The directory create returned; from here every failure means a
        # returned handle was not proven by recorded identity and pinned-name
        # checks, which is exactly when creation uncertainty is legitimate
        # and half-established scratch cleanup must stay refused (fail closed).
        self._windows_scratch = handle
        try:
            self._scratch_identity = api.full_fingerprint(handle, directory=True)[0]
            self._windows_check_binding()
        except BaseException:
            self._windows_creation_unknown = True
            raise
        try:
            file_handle = api.create_owned(handle, self._file_leaf)
        except BaseException as exc:
            note_create_failure(exc)
        try:
            fingerprint = api.full_fingerprint(file_handle)
            self._file_identity = fingerprint[0]
            if fingerprint[1] != 0 or fingerprint[5] != 1:
                raise OSError("Windows progress file is not an empty single-link file")
            if api.relative_full_identity(handle, self._file_leaf) != self._file_identity:
                raise OSError("Windows progress file binding changed")
        except BaseException:
            self._windows_creation_unknown = True
            raise
        finally:
            api.close(file_handle)

    def _read_windows(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        api = self._windows_api
        self._windows_check_binding()
        if {row['name'] for row in api.enumerate_directory(self._windows_scratch)} != {self._file_leaf}:
            raise OSError("Windows progress directory contains unexpected entries")
        handle = api.open_source_for_snapshot(self._windows_scratch, self._file_leaf)
        try:
            before = api.full_fingerprint(handle)
            if (before[0] != self._file_identity or before[5] != 1
                    or api.relative_full_identity(self._windows_scratch, self._file_leaf) != self._file_identity):
                raise OSError("Windows progress file identity changed")
            limit = min(before[1], MAX_STORED_BYTES)
            digest = hashlib.sha256()
            chunks = []
            captured = 0
            while captured < limit:
                raw = api.read_chunk(handle, min(CHUNK_BYTES, limit - captured))
                if not raw:
                    raise OSError("Windows progress file shortened during readback")
                digest.update(raw)
                chunks.append({"event": "COMSOLProgressChunk", "metadata": {
                    **self.binding, "chunk_index": len(chunks), "byte_offset": captured,
                    "byte_length": len(raw), "chunk_sha256": hashlib.sha256(raw).hexdigest(),
                    "content_base64": base64.b64encode(raw).decode("ascii"), "content_encoding": "base64"}})
                captured += len(raw)
            if (api.full_fingerprint(handle) != before
                    or api.relative_full_identity(self._windows_scratch, self._file_leaf) != self._file_identity):
                raise OSError("Windows progress file changed during readback")
            self._windows_check_binding()
        finally:
            api.close(handle)
        truncated = before[1] > MAX_STORED_BYTES
        return {"capture_state": "CAPTURED_TRUNCATED" if truncated else ("CAPTURED" if captured else "NO_PROGRESS_TEXT"),
                "complete": not truncated, "truncated": truncated, "file_size_bytes": before[1],
                "captured_bytes": captured, "chunk_count": len(chunks), "captured_sha256": digest.hexdigest(),
                "captured_sha256_scope": "prefix" if truncated else "complete_file"}, chunks

    def _cleanup_windows(self) -> bool:
        api = self._windows_api
        if self._windows_creation_unknown:
            return False
        self._windows_check_binding()
        scratch, root = self._windows_scratch, self._windows_root
        if self._file_identity is not None:
            fh = api.open_child_file_for_delete(scratch, self._file_leaf)
            quarantine = ".cleanup-file-" + secrets.token_hex(16)
            try:
                fingerprint = api.full_fingerprint(fh)
                if (fingerprint[0] != self._file_identity or fingerprint[5] != 1
                        or api.relative_full_identity(scratch, self._file_leaf) != self._file_identity):
                    return False
                api.rename(fh, scratch, quarantine)
                if api.relative_full_identity(scratch, quarantine) != self._file_identity:
                    return False
                api.delete_owned(fh)
            finally:
                api.close(fh)
            if api.exists_child(scratch, quarantine) or api.exists_child(scratch, self._file_leaf):
                return False
        if api.enumerate_directory(scratch):
            return False
        self._windows_check_binding()
        self._windows_scratch = None
        api.close(scratch)
        dh = api.cleanup_open(root, self._scratch_leaf, directory=True)
        quarantine = ".cleanup-dir-" + secrets.token_hex(16)
        try:
            if (api.full_identity(dh, directory=True) != self._scratch_identity
                    or api.relative_full_identity(root, self._scratch_leaf, directory=True) != self._scratch_identity
                    or api.enumerate_directory(dh)):
                return False
            api.verify_named_binding(self._windows_binding)
            api.rename(dh, root, quarantine)
            if (api.relative_full_identity(root, quarantine, directory=True) != self._scratch_identity
                    or api.enumerate_directory(dh)):
                return False
            api.delete_owned(dh)
        finally:
            api.close(dh)
        api.verify_named_binding(self._windows_binding)
        absent = (not api.exists_child(root, self._scratch_leaf, directory=True)
                  and not api.exists_child(root, quarantine, directory=True))
        if not absent:
            return False
        pin = self._windows_pin
        self._windows_pin = None
        pin.__exit__(None, None, None)
        return True

    def _event(self, name: str, metadata: Mapping[str, Any]) -> None:
        self.store.add_event(self.binding["job_id"], name,
                             {**self.binding, **dict(metadata)})

    def _cleanup_scratch(self) -> bool:
        if _is_windows():
            try:
                if self._windows_creation_unknown:
                    return False
                if self._scratch_identity is None:
                    return True
                return self._cleanup_windows()
            except Exception:
                return False
            finally:
                self._close_pinned_handles()
        if self.scratch is None or self.log_path is None or self._scratch_identity is None:
            self._close_pinned_handles()
            return True
        try:
            if not _supports_pinned_progress_cleanup():
                # The current publisher API can pin/create the directory tree,
                # but it has no reviewed open-for-delete/verified-remove seam
                # for this file lifecycle. Retain it and report UNKNOWN rather
                # than falling back to a checked absolute-path unlink.
                return False
            from ._state_backup import _posix_directory_flags, _verify_posix_directory_links

            if (not self._root_fds or self._scratch_fd is None or self._scratch_leaf is None
                    or self._root_identity is None or self._scratch_identity is None):
                return False
            root_fd = self._root_fds[-1]
            _verify_posix_directory_links(self._root_links)
            self._check_pinned_scratch_binding()

            # Quarantine the leaf using an exclusive relative rename. If the
            # name was swapped after the preceding check, inspect the actual
            # moved object and put a foreign object back without replacement.
            try:
                named_file = os.stat(self._file_leaf, dir_fd=self._scratch_fd, follow_symlinks=False)
            except FileNotFoundError:
                named_file = None
            if named_file is not None:
                if (self._file_identity is None
                        or (int(named_file.st_dev), int(named_file.st_ino)) != self._file_identity
                        or not stat.S_ISREG(named_file.st_mode)):
                    return False
                file_quarantine = ".cleanup-file-" + secrets.token_hex(16)
                _renameat_noreplace(self._scratch_fd, self._file_leaf,
                                    self._scratch_fd, file_quarantine)
                moved_file = os.open(file_quarantine, _nofollow_file_flags(), dir_fd=self._scratch_fd)
                try:
                    moved_info = os.fstat(moved_file)
                    moved_identity = (int(moved_info.st_dev), int(moved_info.st_ino))
                finally:
                    os.close(moved_file)
                if moved_identity != self._file_identity:
                    try:
                        _renameat_noreplace(self._scratch_fd, file_quarantine,
                                            self._scratch_fd, self._file_leaf)
                    except OSError:
                        return False
                    return False
                # This name is unpredictable and lives in the private pinned
                # directory. Recheck its exact inode immediately before unlink;
                # any deterministic replacement is retained as UNKNOWN.
                current_quarantine = os.stat(file_quarantine, dir_fd=self._scratch_fd,
                                             follow_symlinks=False)
                if (int(current_quarantine.st_dev), int(current_quarantine.st_ino)) != self._file_identity:
                    try:
                        _renameat_noreplace(self._scratch_fd, file_quarantine,
                                            self._scratch_fd, self._file_leaf)
                    except OSError:
                        pass
                    return False
                os.unlink(file_quarantine, dir_fd=self._scratch_fd)

            if os.listdir(self._scratch_fd):
                return False
            _verify_posix_directory_links(self._root_links)
            self._check_pinned_scratch_binding()
            dir_quarantine = ".cleanup-dir-" + secrets.token_hex(16)
            _renameat_noreplace(root_fd, self._scratch_leaf, root_fd, dir_quarantine)
            moved_dir = os.open(dir_quarantine, _posix_directory_flags(), dir_fd=root_fd)
            try:
                moved_info = os.fstat(moved_dir)
                moved_identity = (int(moved_info.st_dev), int(moved_info.st_ino))
                if moved_identity != self._scratch_identity:
                    try:
                        os.close(moved_dir)
                    finally:
                        moved_dir = -1
                    _renameat_noreplace(root_fd, dir_quarantine, root_fd, self._scratch_leaf)
                    return False
                if os.listdir(moved_dir):
                    return False
            finally:
                if moved_dir >= 0:
                    os.close(moved_dir)
            try:
                _verify_posix_directory_links(self._root_links)
            except Exception:
                try:
                    _renameat_noreplace(root_fd, dir_quarantine, root_fd, self._scratch_leaf)
                except OSError:
                    pass
                return False
            quarantined_info = os.stat(dir_quarantine, dir_fd=root_fd, follow_symlinks=False)
            if (not stat.S_ISDIR(quarantined_info.st_mode)
                    or (int(quarantined_info.st_dev), int(quarantined_info.st_ino)) != self._scratch_identity):
                try:
                    _renameat_noreplace(root_fd, dir_quarantine, root_fd, self._scratch_leaf)
                except OSError:
                    pass
                return False
            os.rmdir(dir_quarantine, dir_fd=root_fd)
            try:
                _verify_posix_directory_links(self._root_links)
            except Exception:
                return False
            try:
                os.stat(self._scratch_leaf, dir_fd=root_fd, follow_symlinks=False)
                return False
            except FileNotFoundError:
                return True
        except Exception:
            return False
        finally:
            self._close_pinned_handles()

    def _close_pinned_handles(self) -> None:
        if self._windows_scratch is not None:
            try:
                self._windows_api.close(self._windows_scratch)
            except Exception:
                pass
            self._windows_scratch = None
        if self._scratch_fd is not None:
            try:
                os.close(self._scratch_fd)
            except OSError:
                pass
            self._scratch_fd = None
        for descriptor in reversed(self._root_fds):
            try:
                os.close(descriptor)
            except OSError:
                pass
        self._root_fds = []
        if self._windows_pin is not None:
            try:
                self._windows_pin.__exit__(None, None, None)
            except Exception:
                pass
            self._windows_pin = None

    def _check_pinned_scratch_binding(self) -> None:
        assert self._root_fds and self._scratch_fd is not None and self._scratch_leaf is not None
        root_fd = self._root_fds[-1]
        scratch_info = os.stat(self._scratch_leaf, dir_fd=root_fd, follow_symlinks=False)
        scratch_fd_info = os.fstat(self._scratch_fd)
        identity = (int(scratch_info.st_dev), int(scratch_info.st_ino))
        if (not stat.S_ISDIR(scratch_info.st_mode) or identity != self._scratch_identity
                or identity != (int(scratch_fd_info.st_dev), int(scratch_fd_info.st_ino))):
            raise OSError("private progress directory name no longer names its pinned inode")

    def __enter__(self) -> "ComsolProgressCapture":
        try:
            if not _supports_pinned_progress_cleanup():
                raise PreWriteRefusal(
                    "COMSOL_PROGRESS_PATH_ADAPTER_UNAVAILABLE",
                    "Windows progress-file capture is disabled until a verified handle-relative file cleanup adapter exists",
                    details={"native_operation_dispatched": False, "cleanup_verified": True,
                             "residual_status": "ABSENT", "capability_state": "NOT_CONFIGURED"},
                )
            if _is_windows():
                self._enter_windows()
            else:
                self._enter_posix()
            self._event("COMSOLProgressCaptureRequested", {
                "capture_state": "REQUESTED", "scratch_id": self.scratch.name,
                "byte_limit": MAX_STORED_BYTES, "chunk_bytes": CHUNK_BYTES,
                **self._windows_metadata(), "api_evidence": API_EVIDENCE,
            })
        except PreWriteRefusal:
            raise
        except Exception as exc:
            cleaned = self._cleanup_scratch()
            if not cleaned:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "progress capture setup failed and its handle-pinned scratch cleanup is unverified",
                    stage="pre_dispatch",
                    details={"partial_change": self._scratch_identity is not None or self._windows_creation_unknown,
                             "publication_committed": False, "native_operation_dispatched": False,
                             "cleanup_verified": False, "residual_status": "UNKNOWN",
                             "safe_retry": False, "cause_type": type(exc).__name__},
                ) from exc
            raise PreWriteRefusal("COMSOL_PROGRESS_LOG_UNAVAILABLE",
                                  "a private per-job progress file could not be prepared",
                                  details={"cause_type": type(exc).__name__,
                                           "partial_change": False, "cleanup_verified": True,
                                           "residual_status": "ABSENT"}) from exc

        latched_before_enable = self._latch_gate_refusal()
        enable_audit_persisted = False
        try:
            self.client = self.worker.client()
            result = self.client.set_progress_log(str(self.log_path))
            if not isinstance(result, Mapping) or result.get("active") is not True:
                raise RuntimeError("Worker did not confirm the progress-file sink")
            self.active = True
            self._event("COMSOLProgressCaptureActivated", {
                "capture_state": "ACTIVE", "sink_path_persisted": False,
            })
            return self
        except Exception as exc:
            # Only the same-object latch replay proves this capture's own
            # enable step was refused before dispatch. That fact stays in
            # the capture-step fields; the overall stage and the overall
            # native dispatch claim stay at the baseline conservative
            # values, because only a complete witness or operation receipt
            # can decide those. No Worker request is added for this audit.
            replayed_latch = latched_before_enable is not None and exc is latched_before_enable
            refusal_fields = ({"enable_dispatched": False,
                               **self._sanitized_refusal_fields(exc)} if replayed_latch else {})
            self.active = True
            try:
                self._event("COMSOLProgressCaptureActivationUnknown", {
                    "capture_state": "UNKNOWN", "cause_type": type(exc).__name__,
                    "scratch_id": self.scratch.name if self.scratch else None,
                    **refusal_fields,
                })
                if refusal_fields:
                    enable_audit_persisted = True
            except Exception:
                pass
            self._close_pinned_handles()
            details = {"job_id": self.binding["job_id"],
                       "capture_id": self.binding["capture_id"],
                       "cause_type": type(exc).__name__, "partial_change": True,
                       "native_operation_dispatched": True,
                       "cleanup_verified": False, "residual_status": "UNKNOWN",
                       "safe_retry": False, **refusal_fields}
            if replayed_latch:
                details["capture_audit_persisted"] = enable_audit_persisted
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "COMSOL progress sink activation did not return a verified receipt",
                stage="post_dispatch", details=details,
            ) from exc

    def _enter_posix(self) -> None:
            from ._artifact_store import _assert_no_symlink_components
            from ._state_backup import (_create_directory_tree, _directory_identity,
                                       _open_posix_directory_chain, _posix_directory_flags,
                                       _verify_posix_directory_links)

            if not self.root.is_absolute() or self.root.is_symlink() or not self.root.is_dir():
                raise OSError("the active project workspace is not a regular directory")
            _assert_no_symlink_components(self.root, field="progress capture project root")
            self.root = self.root.resolve(strict=True)
            self._root_identity = _directory_identity(self.root)
            self._root_fds, self._root_links, _ = _open_posix_directory_chain(
                self.root, expected_identity=self._root_identity)
            root_fd = self._root_fds[-1]
            _verify_posix_directory_links(self._root_links)
            self._scratch_leaf = ".comsol-progress-" + secrets.token_hex(16)
            self.scratch = self.root / self._scratch_leaf
            self._scratch_identity = tuple(_create_directory_tree(
                self.root, self._scratch_leaf, expected_root_identity=self._root_identity).values())
            # The helper returns device/inode as an ordered identity mapping.
            if len(self._scratch_identity) != 2:
                raise OSError("private progress directory identity is malformed")
            _verify_posix_directory_links(self._root_links)
            self._scratch_fd = os.open(self._scratch_leaf, _posix_directory_flags(), dir_fd=root_fd)
            scratch_info = os.fstat(self._scratch_fd)
            scratch_name_info = os.stat(self._scratch_leaf, dir_fd=root_fd, follow_symlinks=False)
            if (not stat.S_ISDIR(scratch_name_info.st_mode)
                    or self._scratch_identity != (int(scratch_info.st_dev), int(scratch_info.st_ino))
                    or self._scratch_identity != (int(scratch_name_info.st_dev), int(scratch_name_info.st_ino))):
                raise OSError("private progress directory changed during handle-relative open")
            self.log_path = self.scratch / self._file_leaf
            fd = os.open(self._file_leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                         | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=self._scratch_fd)
            try:
                file_info = os.fstat(fd)
                if not stat.S_ISREG(file_info.st_mode):
                    raise OSError("private progress output is not a regular file")
                self._file_identity = (int(file_info.st_dev), int(file_info.st_ino))
            finally:
                os.close(fd)

    def _read_chunks(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if _is_windows():
            return self._read_windows()
        from ._state_backup import _verify_posix_directory_links

        assert self.scratch is not None and self.log_path is not None
        if not _supports_pinned_progress_cleanup() or self._scratch_fd is None or not self._root_fds:
            raise OSError("handle-relative progress readback is unavailable")
        _verify_posix_directory_links(self._root_links)
        self._check_pinned_scratch_binding()
        if set(os.listdir(self._scratch_fd)) != {self._file_leaf}:
            raise OSError("the private progress directory contains an unexpected entry")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(self._file_leaf, flags, dir_fd=self._scratch_fd)
        chunks: list[dict[str, Any]] = []
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise OSError("COMSOL progress output is not a regular file")
            if ((int(before.st_dev), int(before.st_ino)) != self._file_identity):
                raise OSError("COMSOL progress output is not the exact private file created for this job")
            if before.st_size < 0:
                raise OSError("COMSOL progress output has an invalid size")
            limit = min(int(before.st_size), MAX_STORED_BYTES)
            digest = hashlib.sha256()
            captured = 0
            chunk_index = 0
            while captured < limit:
                raw = os.read(fd, min(CHUNK_BYTES, limit - captured))
                if not raw:
                    raise OSError("COMSOL progress output changed before its declared size was read")
                digest.update(raw)
                chunks.append({
                    "event": "COMSOLProgressChunk",
                    "metadata": {
                        **self.binding,
                        "chunk_index": chunk_index,
                        "byte_offset": captured,
                        "byte_length": len(raw),
                        "chunk_sha256": hashlib.sha256(raw).hexdigest(),
                        "content_base64": base64.b64encode(raw).decode("ascii"),
                        "content_encoding": "base64",
                    },
                })
                captured += len(raw)
                chunk_index += 1
            after = os.fstat(fd)
            path_after = os.stat(self._file_leaf, dir_fd=self._scratch_fd, follow_symlinks=False)
            if (_identity_key(before) != _identity_key(after)
                    or _identity_key(after) != _identity_key(path_after)
                    or stat.S_ISLNK(path_after.st_mode)):
                raise OSError("COMSOL progress output changed during readback")
            _verify_posix_directory_links(self._root_links)
            self._check_pinned_scratch_binding()
        finally:
            os.close(fd)
        truncated = int(before.st_size) > MAX_STORED_BYTES
        summary = {
            "capture_state": "CAPTURED_TRUNCATED" if truncated else ("CAPTURED" if captured else "NO_PROGRESS_TEXT"),
            "complete": not truncated,
            "truncated": truncated,
            "file_size_bytes": int(before.st_size),
            "captured_bytes": captured,
            "chunk_count": len(chunks),
            "captured_sha256": digest.hexdigest(),
            "captured_sha256_scope": "prefix" if truncated else "complete_file",
        }
        return summary, chunks

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if not self.active:
            return False
        cleanup_attempted = False
        cleanup_verified = False
        failure_step = "disable"
        latched_before_disable = self._latch_gate_refusal()
        refusal_fields: dict[str, Any] = {}
        disable_audit_persisted = False
        try:
            stopped = self.client.set_progress_log(None)
            if not isinstance(stopped, Mapping) or stopped.get("active") is not False or stopped.get("disabled") is not True:
                raise RuntimeError("Worker did not confirm progress redirection and disable")
            self.active = False
            failure_step = "readback"
            summary, chunks = self._read_chunks()
            failure_step = "persist_chunk"
            for chunk in chunks:
                self.store.add_event(self.binding["job_id"], chunk["event"], chunk["metadata"])
            failure_step = "cleanup"
            cleanup_attempted = True
            cleaned = self._cleanup_scratch()
            cleanup_verified = cleaned
            summary.update({"cleanup_verified": cleaned,
                            "scratch_retained": not cleaned,
                            "scratch_id": self.scratch.name if self.scratch else None,
                            **self._windows_metadata(),
                            "api_evidence": API_EVIDENCE})
            failure_step = "persist_summary"
            self._event("COMSOLProgressCaptureCompleted", summary)
            if not cleaned:
                failure_step = "cleanup"
                raise OSError("private progress scratch cleanup could not be verified")
        except Exception as failure:
            # Same-object latch replay proves this capture's disable step
            # was refused before dispatch, with zero request events for it.
            # Only capture-step fields change; the overall stage and the
            # overall native dispatch claim keep the baseline values.
            if latched_before_disable is not None and failure is latched_before_disable:
                refusal_fields = {"disable_dispatched": False,
                                  **self._sanitized_refusal_fields(failure)}
            # OS exception text can include the private project path.
            diagnostic: dict[str, Any] = {"failure_step": failure_step, **refusal_fields}
            if isinstance(failure, OSError):
                for key in ("errno", "winerror"):
                    number = getattr(failure, key, None)
                    if type(number) is int:
                        diagnostic[key] = number
            try:
                self._event("COMSOLProgressCaptureFailed", {
                    **diagnostic,
                    "capture_state": "UNKNOWN", "cause_type": type(failure).__name__,
                    "scratch_id": self.scratch.name if self.scratch else None,
                    "worker_sink_state": "UNKNOWN" if self.active else "DISABLED",
                    "cleanup_verified": cleanup_verified,
                    "residual_status": "ABSENT" if cleanup_verified else "UNKNOWN",
                    "native_operation_dispatched": True,
                    **self._windows_metadata(),
                    "safe_retry": False,
                })
                if refusal_fields:
                    disable_audit_persisted = True
            except Exception:
                pass
            self._close_pinned_handles()
            details: dict[str, Any] = {
                **diagnostic,
                "job_id": self.binding["job_id"], "capture_id": self.binding["capture_id"],
                "cause_type": type(failure).__name__, "partial_change": True,
                "native_operation_dispatched": True, "cleanup_attempted": cleanup_attempted,
                "cleanup_verified": cleanup_verified,
                "residual_status": "ABSENT" if cleanup_verified else "UNKNOWN",
                "safe_retry": False,
            }
            if refusal_fields:
                details["capture_audit_persisted"] = disable_audit_persisted
            if exc is not None:
                details["prior_error"] = {"type": type(exc).__name__, "message": str(exc)[:500]}
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "COMSOL progress capture did not complete its disable/readback/persistence proof",
                stage="post_dispatch", details=details,
            ) from failure
        return False


__all__ = ["API_EVIDENCE", "CHUNK_BYTES", "CLEANUP_CAPABILITY", "CLEANUP_SAME_UID_LIMITATION",
           "MAX_STORED_BYTES", "PATH_CAPABILITY", "PRODUCER", "PUBLIC_WORKER_ERROR_CODES",
           "UNRECOGNIZED_ERROR_CODE", "ComsolProgressCapture"]
