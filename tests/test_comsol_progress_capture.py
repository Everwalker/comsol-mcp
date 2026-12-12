from __future__ import annotations

import base64
import hashlib
import json
import os
import stat

import pytest

from comsol_mcp import _g3_solver_ops
from comsol_mcp import _comsol_progress_capture as progress_capture
from comsol_mcp._comsol_progress_capture import CHUNK_BYTES, MAX_STORED_BYTES, ComsolProgressCapture
from comsol_mcp._windows_parameter_publish import PublishError
from comsol_mcp import _g3_ops
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp._execution_contract import SessionLedger, model_ref_from_mapping
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._java_worker import RemoteClient
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._operation_store import OperationStore


MODEL_REF = {
    "session_id": "session-1", "model_tag": "model-1", "server_instance_id": "server-1",
    "worker_generation": 3,
}


class _Client:
    def __init__(self, payload=b"solve started\xff\nsolve finished\n", *, stop_failure=False):
        self.payload = payload
        self.stop_failure = stop_failure
        self.calls = []

    def set_progress_log(self, path):
        self.calls.append(path)
        if path is not None:
            with open(path, "wb") as stream:
                stream.write(self.payload)
            return {"active": True, "disabled": False}
        if self.stop_failure:
            raise RuntimeError("synthetic Worker stop uncertainty")
        return {"active": False, "disabled": True}


class _Worker:
    def __init__(self, client):
        self._client = client

    def client(self):
        return self._client


class _RoutingWorker:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def client(self):
        from types import SimpleNamespace
        empty = SimpleNamespace(tags=lambda: [])
        model = SimpleNamespace(func=lambda: empty, component=lambda: empty)
        return SimpleNamespace(model=lambda _tag: model,
                               set_progress_log=RemoteClient(self).set_progress_log)

    def submit(self, kind, payload, **_kwargs):
        self.calls.append((kind, dict(payload)))
        path = payload.get("path")
        if path is None:
            return {"ok": True, "result": {"active": False, "disabled": True}}
        with open(path, "wb") as stream:
            stream.write(self.payload)
        return {"ok": True, "result": {"active": True, "disabled": False}}


class _SnapshotAdapter:
    def model_snapshot(self, tag):
        return {"model_tag": tag, "server_instance_id": "server-1",
                "external_event_counter": 0, "fingerprint": "fixed"}


def _bound_job(store: OperationStore, tmp_path, *, operation="study.run"):
    execution = {
        "project_id": "project-1", "session_id": "session-1", "model_ref": MODEL_REF,
        "expected_revision": 7, "request_id": "request-1",
    }
    metadata = {"operation": operation, "arguments": {}, "execution": execution}
    record, reused = store.begin(
        request_id="request-1", idempotency_key="idempotency-1", request_hash="a" * 64,
        operation=operation, metadata=metadata,
    )
    assert reused is False
    store.update_job(record["job_id"], "RUNNING")
    return record, execution


def _capture(store, tmp_path, client, *, operation="study.run"):
    record, execution = _bound_job(store, tmp_path, operation=operation)
    capture = ComsolProgressCapture(
        _Worker(client), store, tmp_path / "project", operation_id=record["operation_id"],
        operation=operation, execution=execution, model_ref=MODEL_REF, model_revision=7,
    )
    return record, execution, capture


def _read_all(store, job_id):
    first = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": job_id, "limit": 2})
    events = list(first["events"])
    cursor = first["next_cursor"]
    while cursor:
        page = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": job_id, "cursor": cursor})
        events.extend(page["events"])
        cursor = page["next_cursor"]
    final = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": job_id, "limit": 1000})
    return final, events


def test_progress_capture_persists_job_bound_binary_chunks_and_reader_verifies_them(tmp_path):
    project_root = tmp_path / "project"
    project_root.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client(b"solve started\xff\n" + b"z" * (2 * CHUNK_BYTES + 13))
    record, execution, capture = _capture(store, tmp_path, client)

    with capture:
        assert client.calls and client.calls[0].startswith(str(project_root))

    result, events = _read_all(store, record["job_id"])
    output = result["solver_output_log"]
    chunks = [row["metadata"] for row in events if row["event"] == "COMSOLProgressChunk"]
    assert output["status"] == "CAPTURED", output
    assert output["cleanup_verified"] is True
    assert output["byte_length"] == len(client.payload)
    assert output["sha256"] == hashlib.sha256(client.payload).hexdigest()
    assert output["chunk_count"] == 3
    assert b"".join(base64.b64decode(item["content_base64"], validate=True) for item in chunks) == client.payload
    assert all(item["job_id"] == record["job_id"] for item in chunks)
    assert all(item["project_id"] == execution["project_id"] for item in chunks)
    assert all(item["model_ref"] == MODEL_REF and item["model_revision"] == 7 for item in chunks)
    assert all(item["request_id"] == "request-1" and item["request_hash"] == "a" * 64 for item in chunks)
    assert all(not any(str(project_root) in json.dumps(row) for row in events) for row in events)
    assert client.calls[-1] is None
    store.close()


def test_progress_capture_marks_truncation_and_hashes_only_the_bounded_prefix(tmp_path):
    (tmp_path / "project").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    payload = b"p" * (MAX_STORED_BYTES + 17)
    client = _Client(payload)
    record, _execution, capture = _capture(store, tmp_path, client)
    with capture:
        pass

    response = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    output = response["solver_output_log"]
    assert output["status"] == "CAPTURED_TRUNCATED", output
    assert output["file_size_bytes"] == len(payload)
    assert output["byte_length"] == MAX_STORED_BYTES
    assert output["sha256_scope"] == "prefix"
    assert output["sha256"] == hashlib.sha256(payload[:MAX_STORED_BYTES]).hexdigest()
    store.close()


def test_progress_capture_prewrite_binding_refusal_never_calls_worker(tmp_path):
    (tmp_path / "project").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    record, execution = _bound_job(store, tmp_path)
    client = _Client()
    with pytest.raises(PreWriteRefusal) as mismatch:
        ComsolProgressCapture(
            _Worker(client), store, tmp_path / "project", operation_id=record["operation_id"],
            operation="mesh.convergence_study", execution=execution,
            model_ref=MODEL_REF, model_revision=7,
        )
    assert mismatch.value.code == "OPERATION_IDENTITY_MISMATCH"
    assert client.calls == []
    store.close()


def test_progress_capture_fails_closed_when_pinned_path_cleanup_adapter_is_unavailable(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    record, execution = _bound_job(store, tmp_path)
    client = _Client()
    capture = ComsolProgressCapture(
        _Worker(client), store, project, operation_id=record["operation_id"],
        operation="study.run", execution=execution, model_ref=MODEL_REF, model_revision=7)
    monkeypatch.setattr(progress_capture, "_supports_pinned_progress_cleanup", lambda: False)
    with pytest.raises(PreWriteRefusal) as unsupported:
        capture.__enter__()
    assert unsupported.value.code == "COMSOL_PROGRESS_PATH_ADAPTER_UNAVAILABLE"
    assert unsupported.value.details["native_operation_dispatched"] is False
    assert unsupported.value.details["residual_status"] == "ABSENT"
    assert client.calls == []
    assert list(project.iterdir()) == []
    store.close()


def test_progress_capture_stop_uncertainty_retains_scratch_and_marks_unknown(tmp_path):
    (tmp_path / "project").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client(stop_failure=True)
    record, _execution, capture = _capture(store, tmp_path, client)
    with pytest.raises(ExecutionContractError) as failure:
        with capture:
            pass
    assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
    assert failure.value.stage == "post_dispatch"
    assert failure.value.details["safe_retry"] is False
    assert capture.scratch is not None and capture.scratch.is_dir()
    result = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    assert result["solver_output_log"]["status"] == "UNKNOWN"
    store.close()


@pytest.mark.parametrize("step", ["readback", "persist_chunk"])
def test_capture_failure_records_phase_and_numeric_error_only(tmp_path, monkeypatch, step):
    (tmp_path / "project").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    record, _, capture = _capture(store, tmp_path, _Client())
    add = store.add_event

    def conflict(*_):
        error = PermissionError(13, "private diagnostic text", str(tmp_path))
        error.winerror = 32
        raise error

    def write(job_id, event, metadata):
        if event == "COMSOLProgressChunk":
            conflict()
        return add(job_id, event, metadata)

    if step == "readback":
        monkeypatch.setattr(capture, "_read_chunks", conflict)
    else:
        monkeypatch.setattr(store, "add_event", write)
    try:
        with pytest.raises(ExecutionContractError) as failure:
            with capture:
                pass
        assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
        events = store.events(record["job_id"])
        event, = [item["metadata"] for item in events if item["event"] == "COMSOLProgressCaptureFailed"]
        for data in (event, failure.value.details):
            assert data["failure_step"] == step
            assert data["winerror"] == 32 and data["errno"] == 13
            assert data["safe_retry"] is False and data["cleanup_verified"] is False
            assert "private diagnostic text" not in str(data) and str(tmp_path) not in str(data)
        assert event["worker_sink_state"] == "DISABLED"
        assert not any(item["event"] == "COMSOLProgressCaptureCompleted" for item in events)
    finally:
        store.close()


def test_progress_cleanup_failure_preserves_prior_operation_failure(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client()
    record, _execution, capture = _capture(store, tmp_path, client)
    monkeypatch.setattr(capture, "_cleanup_scratch", lambda: False)
    with pytest.raises(ExecutionContractError) as failure:
        with capture:
            raise RuntimeError("prior solve callback failed")
    assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
    assert failure.value.details["prior_error"]["type"] == "RuntimeError"
    assert failure.value.details["safe_retry"] is False
    result = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    assert result["solver_output_log"]["status"] == "UNKNOWN"
    store.close()


def test_progress_parent_reparse_replacement_before_relative_create_writes_nothing_outside(
        tmp_path, monkeypatch):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    record, execution = _bound_job(store, tmp_path)
    client = _Client()
    capture = ComsolProgressCapture(
        _Worker(client), store, project, operation_id=record["operation_id"],
        operation="study.run", execution=execution, model_ref=MODEL_REF, model_revision=7)
    from comsol_mcp import _state_backup
    create_tree = _state_backup._create_directory_tree
    moved_project = tmp_path / "project-original"

    def replace_parent_after_pin(*args, **kwargs):
        project.rename(moved_project)
        project.symlink_to(outside, target_is_directory=True)
        return create_tree(*args, **kwargs)

    monkeypatch.setattr(_state_backup, "_create_directory_tree", replace_parent_after_pin)
    with pytest.raises(PreWriteRefusal) as refusal:
        capture.__enter__()
    assert refusal.value.details["cleanup_verified"] is True
    assert client.calls == []
    assert list(outside.iterdir()) == []
    assert project.is_symlink()
    project.unlink()
    moved_project.rename(project)
    store.close()


def test_progress_foreign_file_swapped_after_check_is_quarantined_and_restored(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client(b"native-looking but synthetic\n")
    record, _execution, capture = _capture(store, tmp_path, client)
    real_rename = progress_capture._renameat_noreplace
    swapped = False

    def replace_file_after_identity_check(src_parent, src_leaf, dst_parent, dst_leaf):
        nonlocal swapped
        if src_leaf == "progress.log" and dst_leaf.startswith(".cleanup-file-") and not swapped:
            swapped = True
            owned = capture.scratch / "owned-file-preserved"
            (capture.scratch / "progress.log").rename(owned)
            (capture.scratch / "progress.log").write_bytes(b"foreign bytes must survive")
        return real_rename(src_parent, src_leaf, dst_parent, dst_leaf)

    monkeypatch.setattr(progress_capture, "_renameat_noreplace", replace_file_after_identity_check)
    with pytest.raises(ExecutionContractError) as failure:
        with capture:
            pass
    assert swapped is True
    assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
    assert failure.value.details["safe_retry"] is False
    assert (capture.scratch / "progress.log").read_bytes() == b"foreign bytes must survive"
    assert (capture.scratch / "owned-file-preserved").read_bytes() == client.payload
    response = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    assert response["solver_output_log"]["status"] == "UNKNOWN"
    store.close()


def test_progress_foreign_scratch_swapped_after_check_is_restored_not_deleted(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client(b"progress to retain until review\n")
    _record, _execution, capture = _capture(store, tmp_path, client)
    real_rename = progress_capture._renameat_noreplace
    swapped = False
    owned_scratch = project / "owned-scratch-preserved"

    def replace_scratch_after_identity_check(src_parent, src_leaf, dst_parent, dst_leaf):
        nonlocal swapped
        if src_leaf == capture.scratch.name and dst_leaf.startswith(".cleanup-dir-") and not swapped:
            swapped = True
            capture.scratch.rename(owned_scratch)
            capture.scratch.mkdir()
        return real_rename(src_parent, src_leaf, dst_parent, dst_leaf)

    monkeypatch.setattr(progress_capture, "_renameat_noreplace", replace_scratch_after_identity_check)
    with pytest.raises(ExecutionContractError) as failure:
        with capture:
            pass
    assert swapped is True
    assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
    assert capture.scratch.is_dir()
    assert owned_scratch.is_dir()
    assert list(owned_scratch.iterdir()) == []
    assert list(capture.scratch.iterdir()) == []
    store.close()


def test_progress_parent_replaced_during_cleanup_retains_unknown_without_outside_write(tmp_path, monkeypatch):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    client = _Client(b"progress from the exact pinned project\n")
    _record, _execution, capture = _capture(store, tmp_path, client)
    real_rename = progress_capture._renameat_noreplace
    moved_project = tmp_path / "project-original"
    swapped = False

    def replace_parent_after_binding_check(src_parent, src_leaf, dst_parent, dst_leaf):
        nonlocal swapped
        if src_leaf == capture.scratch.name and dst_leaf.startswith(".cleanup-dir-") and not swapped:
            swapped = True
            project.rename(moved_project)
            project.symlink_to(outside, target_is_directory=True)
        return real_rename(src_parent, src_leaf, dst_parent, dst_leaf)

    monkeypatch.setattr(progress_capture, "_renameat_noreplace", replace_parent_after_binding_check)
    with pytest.raises(ExecutionContractError) as failure:
        with capture:
            pass
    assert swapped is True
    assert failure.value.code == "EXECUTION_STATE_UNKNOWN"
    assert list(outside.iterdir()) == []
    assert project.is_symlink()
    assert (moved_project / capture.scratch.name).is_dir()
    project.unlink()
    moved_project.rename(project)
    store.close()


def test_solver_log_read_reports_only_structured_worker_causes_or_summary(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite")
    record, _execution = _bound_job(store, tmp_path)
    store.add_event(record["job_id"], "worker_request", {
        "request_id": "worker-req-1", "kind": "call", "phase": "observed",
        "reply": {"status": "FAILED", "failure": {
            "code": "ENGINE_CALL_FAILED", "message": "failed",
            "cause_chain": [{"type": "com.comsol.util.exceptions.FlException", "message": "native cause"}],
        }},
    })
    response = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    assert response["exception_chain"]["status"] == "CAPTURED"
    assert response["exception_chain"]["items"][0]["type"].endswith("FlException")
    assert response["solver_output_log"]["status"] == "NOT_CAPTURED"
    store.close()


def test_managed_study_run_uses_the_private_capture_inside_its_real_write_ticket(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    project_root.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite")
    service = ExecutionService(SessionLedger("session-1", "server-1"), _SnapshotAdapter(),
                               project_root=project_root)
    bound = service.bind_model("model-1")
    ref = model_ref_from_mapping(bound["execution"]["model_ref"])
    execution = {
        "project_id": "project-1", "session_id": "session-1", "model_ref": ref.as_dict(),
        "expected_revision": 0, "request_id": "request-managed", "idempotency_key": "managed-key",
    }
    metadata = {"operation": "study.run", "arguments": {}, "execution": execution}
    record, reused = store.begin(
        request_id="request-managed", idempotency_key="managed-key", request_hash="b" * 64,
        operation="study.run", metadata=metadata,
    )
    assert not reused
    store.update_job(record["job_id"], "RUNNING")
    worker = _RoutingWorker(b"a real worker reply would contain native progress\n")
    backend = ManagedBackend(tmp_path / "home", store, service=service, worker=worker,
                             registry={}, project_root=project_root)
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    monkeypatch.setitem(_g3_ops.DISPATCH, "study.run", lambda *_: {
        "status": {"ok": True, "status": "COMPLETED"}, "applied": [], "failed": [], "not_executed": [],
    })

    result = backend._invoke_g3_model("study.run", ref, {}, execution,
                                     record["operation_id"], "session-1")

    assert result["success"] is True, result
    assert [item[0] for item in worker.calls] == ["progress_log", "progress_log"]
    store.finish(record["operation_id"], status="SUCCEEDED", result=result)
    page = _g3_solver_ops.solver_log_read(store, "project-1", {"job_id": record["job_id"]})
    assert page["solver_output_log"]["status"] == "CAPTURED"
    assert page["solver_output_log"]["byte_length"] == len(worker.payload)
    assert any(event["event"] == "COMSOLProgressChunk" for event in page["events"])
    backend.close()
    store.close()


_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


class _WindowsProgressFake:
    """Opaque-handle API seam: identity, sharing, snapshot and disposition
    state live on fake handle objects; real files only back the payload bytes."""

    class _Node:
        def __init__(self, path, identity, *, directory):
            self.path = path
            self.identity = identity
            self.directory = directory
            self.holders = 0
            self.snapshot_holders = 0
            self.delete_pending = False

    class _Handle:
        def __init__(self, node, fd, kind):
            self.node = node
            self.fd = fd
            self.kind = kind
            self.closed = False

    def __init__(self, root):
        self.root = root
        self.nodes = {}
        self.delete_failure = False
        self.stuck_delete = False
        self.file_nlink_override = 0
        self.fail_dir_create = None
        self.fail_file_create = None
        self.plant_foreign_dir_at_leaf = False
        self.plant_symlink_at_leaf = False
        self.precreate_raise_dir = None
        self.precreate_raise_file = None
        self.plant_foreign_file_child_on_file_create = False
        self.swap_name_after_dir_create = False
        self.open_handles = 0
        self.live_handles = 0

    def _node_for(self, path, *, directory):
        info = path.lstat()
        identity = (info.st_dev, info.st_ino)
        node = self.nodes.get(identity)
        if node is None:
            node = self._Node(path, identity, directory=directory)
            self.nodes[identity] = node
        return node

    def _handle(self, node, kind):
        flags = _DIR_OPEN_FLAGS if node.directory else _FILE_OPEN_FLAGS
        handle = self._Handle(node, os.open(node.path, flags), kind)
        node.holders += 1
        self.open_handles += 1
        self.live_handles += 1
        return handle

    def open_pinned_root(self):
        return self._handle(self._node_for(self.root, directory=True), "pin")

    def root_identity(self):
        info = self.root.stat()
        return (info.st_dev, info.st_ino)

    def _open_relative(self, parent, leaf, *, directory=False, create=False, add_file=False,
                       add_directory=False, read_data=False, read_control=False, delete=False,
                       metadata=False, deny_write=False, list_directory=False, snapshot_read=False):
        if not leaf or "/" in leaf or "\\" in leaf:
            raise PublishError("ACCESS_VIOLATION", "relative open requires one bare leaf name")
        path = parent.node.path / leaf
        if path.is_symlink():
            raise PublishError("ACCESS_VIOLATION", "relative open encountered a reparse point")
        existing = None if not path.exists() else path.lstat()
        if create:
            refusal = self.precreate_raise_dir if directory else self.precreate_raise_file
            if refusal is not None:
                # The create call itself refuses terminally: no object exists
                # under the leaf and no handle is returned.
                raise refusal
            if not directory and self.plant_foreign_file_child_on_file_create:
                # A foreign object claims the leaf between our directory
                # create and the file FILE_CREATE, so the create refuses on
                # a name collision while the scratch already exists.
                self.plant_foreign_file_child_on_file_create = False
                path.touch()
                existing = path.lstat()
            if existing is not None:
                raise FileExistsError(183, "relative entry already exists", leaf)
            return self._create_child(parent, path, leaf, directory=directory)
        if existing is None:
            raise FileNotFoundError(2, "relative entry does not exist", leaf)
        if stat.S_ISDIR(existing.st_mode) != directory:
            raise PublishError("ACCESS_VIOLATION", "relative open produced the wrong object type")
        node = self._node_for(path, directory=directory)
        if node.delete_pending:
            raise PublishError("ACCESS_VIOLATION", "relative open encountered a delete-pending object")
        if delete and node.snapshot_holders:
            raise PermissionError(32, "sharing violation: a held snapshot denies delete access", leaf)
        return self._handle(node, "delete" if delete else "open")

    def _create_child(self, parent, path, leaf, *, directory):
        hook = self.fail_dir_create if directory else self.fail_file_create
        if directory:
            path.mkdir()
        else:
            path.touch()
        fd = os.open(path, _DIR_OPEN_FLAGS if directory else _FILE_OPEN_FLAGS)
        if hook is not None:
            # A non-terminal create may still have landed the object; only the
            # completion is unknown, so no handle is returned here.
            os.close(fd)
            raise hook
        node = self._node_for(path, directory=directory)
        handle = self._Handle(node, fd, "create")
        node.holders += 1
        self.open_handles += 1
        self.live_handles += 1
        if directory and self.swap_name_after_dir_create:
            # The create returned its handle, but the pinned name was then
            # redirected at another object before any caller check could run.
            self.swap_name_after_dir_create = False
            path.rename(path.with_name(leaf + "-foreign-swap"))
            path.mkdir()
        return handle

    def create_owned(self, parent, leaf):
        return self._open_relative(parent, leaf, create=True)

    def full_fingerprint(self, handle, *, directory=False):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "full identity on a closed handle")
        node = handle.node
        if node.delete_pending:
            raise PublishError("ACCESS_VIOLATION", "full identity requires an ordinary non-pending object")
        info = os.fstat(handle.fd)
        identity = (info.st_dev, info.st_ino)
        if identity != node.identity:
            raise PublishError("ACCESS_VIOLATION", "handle object identity changed")
        if stat.S_ISDIR(info.st_mode) != directory:
            raise PublishError("ACCESS_VIOLATION", "full identity object type mismatch")
        links = info.st_nlink
        if not directory and self.file_nlink_override:
            links = self.file_nlink_override
        return (identity, int(info.st_size), int(info.st_ctime_ns), int(info.st_ctime_ns),
                int(info.st_mtime_ns), int(links))

    def full_identity(self, handle, *, directory=False):
        return self.full_fingerprint(handle, directory=directory)[0]

    def relative_full_identity(self, parent, leaf, *, directory=False):
        handle = self._open_relative(parent, leaf, directory=directory, metadata=True)
        try:
            return self.full_identity(handle, directory=directory)
        finally:
            self.close(handle)

    def verify_named_binding(self, binding):
        for path, expected in binding:
            info = os.stat(path)
            if (info.st_dev, info.st_ino) != expected:
                raise PublishError("ACCESS_VIOLATION", "pinned ancestor identity changed")

    def enumerate_directory(self, handle, *, max_entries=40000):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "enumeration on a closed handle")
        if handle.node.delete_pending:
            raise PublishError("ACCESS_VIOLATION", "enumeration on a delete-pending object")
        rows = []
        with os.scandir(handle.fd) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise PublishError("ACCESS_VIOLATION", "enumeration encountered a reparse point")
                rows.append({"name": entry.name})
        return rows

    def open_source_for_snapshot(self, parent, leaf):
        handle = self._open_relative(parent, leaf, read_data=True, snapshot_read=True)
        handle.kind = "snapshot"
        handle.node.snapshot_holders += 1
        return handle

    def read_chunk(self, handle, size):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "read on a closed handle")
        return os.read(handle.fd, size)

    def open_child_file_for_delete(self, parent, leaf):
        return self._open_relative(parent, leaf, delete=True, read_control=True)

    def cleanup_open(self, parent, leaf, *, directory=False):
        return self._open_relative(parent, leaf, directory=directory, delete=True,
                                   read_control=True, list_directory=directory)

    def rename(self, handle, parent, leaf):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "rename on a closed handle")
        node = handle.node
        if node.delete_pending or node.snapshot_holders:
            raise PermissionError(32, "sharing violation: rename denied while the object is held", leaf)
        destination = parent.node.path / leaf
        if destination.is_symlink() or destination.exists():
            raise FileExistsError(183, "rename target already exists", leaf)
        os.rename(node.path, destination)
        node.path = destination

    def delete_owned(self, handle):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "disposition on a closed handle")
        if self.delete_failure:
            raise OSError("synthetic disposition failure")
        handle.node.delete_pending = True

    def exists_child(self, parent, leaf, *, directory=False):
        try:
            self.relative_full_identity(parent, leaf, directory=directory)
            return True
        except FileNotFoundError:
            return False

    def close(self, handle):
        if handle.closed:
            raise PublishError("ACCESS_VIOLATION", "handle was closed twice")
        handle.closed = True
        self.live_handles -= 1
        node = handle.node
        node.holders -= 1
        if handle.kind == "snapshot":
            node.snapshot_holders -= 1
        try:
            os.close(handle.fd)
        except OSError:
            pass
        if node.delete_pending and node.holders <= 0 and not self.stuck_delete:
            try:
                (node.path.rmdir() if node.directory else node.path.unlink())
            except FileNotFoundError:
                pass
            self.nodes.pop(node.identity, None)


def _fake_windows_progress(monkeypatch, root):
    from contextlib import contextmanager
    from pathlib import Path
    from comsol_mcp import _windows_parameter_publish as wp
    api = _WindowsProgressFake(root)

    @contextmanager
    def pin(project_root, leaf, **kwargs):
        assert Path(project_root) == root
        if api.plant_foreign_dir_at_leaf:
            (root / leaf).mkdir()
        if api.plant_symlink_at_leaf:
            (root / leaf).symlink_to(root, target_is_directory=True)
        handle = api.open_pinned_root()
        try:
            yield api, handle, (leaf,), [(str(root), api.root_identity())]
        finally:
            api.close(handle)

    monkeypatch.setattr(progress_capture, '_is_windows', lambda: True)
    monkeypatch.setattr(wp, 'pinned_parent', pin)
    return api


@pytest.mark.parametrize('payload', [b'windows progress', b'x' * (MAX_STORED_BYTES + 5)])
def test_windows_progress_fake_capture_and_truncation(tmp_path, monkeypatch, payload):
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    store = OperationStore(tmp_path / 'operations.sqlite')
    record, _, capture = _capture(store, tmp_path, _Client(payload))
    try:
        with capture:
            assert capture._windows_creation_unknown is False
        result = _g3_solver_ops.solver_log_read(store, 'project-1', {'job_id': record['job_id']})
        assert result['solver_output_log']['byte_length'] == min(len(payload), MAX_STORED_BYTES)
        assert result['solver_output_log']['cleanup_verified'] is True
        assert not capture.scratch.exists()
        assert capture._windows_creation_unknown is False
        assert api.live_handles == 0
        assert list(root.iterdir()) == []
    finally:
        store.close()


@pytest.mark.parametrize('kind', ['foreign', 'reparse', 'swap', 'identity_replace',
                                  'delete_failure', 'delete_pending', 'share_conflict'])
def test_windows_progress_fake_refuses_unsafe_cleanup(tmp_path, monkeypatch, kind):
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    held = None
    try:
        with pytest.raises(ExecutionContractError) as error:
            with capture:
                if kind == 'foreign':
                    (capture.scratch / 'foreign').write_bytes(b'foreign')
                elif kind == 'reparse':
                    (capture.scratch / 'foreign').symlink_to(root, target_is_directory=True)
                elif kind == 'swap':
                    moved = api.open_child_file_for_delete(capture._windows_scratch, 'progress.log')
                    api.rename(moved, capture._windows_scratch, 'original')
                    api.close(moved)
                    (capture.scratch / 'progress.log').write_bytes(b'foreign')
                elif kind == 'identity_replace':
                    planted = capture.scratch / 'planted'
                    planted.write_bytes(b'foreign')
                    os.replace(planted, capture.scratch / 'progress.log')
                elif kind == 'delete_failure':
                    api.delete_failure = True
                elif kind == 'delete_pending':
                    api.stuck_delete = True
                else:
                    held = api.open_source_for_snapshot(capture._windows_scratch, 'progress.log')
        assert error.value.code == 'EXECUTION_STATE_UNKNOWN'
        assert error.value.details['cleanup_verified'] is False
        assert capture.scratch.exists()
        # Creation completed and verified for every cleanup-phase fault, so
        # the creation guard must not be the fail-closed mechanism here.
        assert capture._windows_creation_unknown is False
        if kind == 'delete_pending':
            assert any(p.name.startswith('.cleanup-') for p in capture.scratch.iterdir())
    finally:
        if held is not None:
            api.close(held)
        store.close()


@pytest.mark.parametrize('phase', ['directory', 'file'])
def test_windows_progress_unknown_create_keeps_guard_fails_closed(tmp_path, monkeypatch, phase):
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    failure = PublishError("ACQUISITION_STATE_UNKNOWN",
                           "NtCreateFile acquisition or completion is not terminal",
                           details={"safe_retry": False, "native_output_present": True},
                           stage="post_dispatch")
    if phase == 'directory':
        api.fail_dir_create = failure
    else:
        api.fail_file_create = failure
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(ExecutionContractError) as error:
            capture.__enter__()
        assert error.value.code == 'EXECUTION_STATE_UNKNOWN'
        assert error.value.details['partial_change'] is True
        assert error.value.details['cleanup_verified'] is False
        assert error.value.details['residual_status'] == 'UNKNOWN'
        assert capture._windows_creation_unknown is True
        assert capture.scratch.exists()
        assert api.live_handles == 0
    finally:
        store.close()


def test_windows_progress_handle_returned_with_binding_drift_keeps_guard(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    api.swap_name_after_dir_create = True
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(ExecutionContractError) as error:
            capture.__enter__()
        assert error.value.code == 'EXECUTION_STATE_UNKNOWN'
        assert error.value.details['partial_change'] is True
        assert error.value.details['residual_status'] == 'UNKNOWN'
        # The create returned a handle, but the pinned-name identity check
        # against it failed: the guard stays raised until safe cleanup.
        assert capture._windows_creation_unknown is True
        assert capture.scratch.exists()
        assert api.live_handles == 0
    finally:
        store.close()


def test_windows_progress_file_create_record_failure_keeps_guard(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    api.file_nlink_override = 2
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(ExecutionContractError) as error:
            capture.__enter__()
        assert error.value.code == 'EXECUTION_STATE_UNKNOWN'
        assert error.value.details['partial_change'] is True
        # A returned file handle whose identity record fails keeps the
        # creation guard raised and refuses scratch cleanup.
        assert capture._windows_creation_unknown is True
        assert capture.scratch.exists()
        assert api.live_handles == 0
    finally:
        store.close()


@pytest.mark.parametrize('failure,cause_type', [
    ('collision', 'FileExistsError'),
    ('reparse', 'PublishError'),
    ('access_denied', 'PermissionError'),
])
def test_windows_progress_clean_directory_create_refusal_is_not_unknown(
        tmp_path, monkeypatch, failure, cause_type):
    """A terminal pre-creation refusal at the scratch-directory create is not
    creation uncertainty: with safe cleanup proven, entry fails closed as a
    pre-write refusal, never as EXECUTION_STATE_UNKNOWN."""
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    if failure == 'collision':
        api.plant_foreign_dir_at_leaf = True
    elif failure == 'reparse':
        api.plant_symlink_at_leaf = True
    else:
        api.precreate_raise_dir = PermissionError(5, "access is denied")
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(PreWriteRefusal) as error:
            capture.__enter__()
        assert error.value.code == 'COMSOL_PROGRESS_LOG_UNAVAILABLE'
        assert error.value.details['cause_type'] == cause_type
        assert error.value.details['partial_change'] is False
        assert error.value.details['cleanup_verified'] is True
        assert error.value.details['residual_status'] == 'ABSENT'
        # Nothing of ours was created, so the guard must not be the reason
        # this failed closed; it is a refusal, not an UNKNOWN.
        assert capture._windows_creation_unknown is False
        assert api.live_handles == 0
        if failure == 'collision':
            # The leaf was claimed by a foreign object before FILE_CREATE:
            # it is not ours and must never be deleted.
            assert capture.scratch.is_dir()
        elif failure == 'reparse':
            assert os.path.islink(capture.scratch)
        else:
            assert not capture.scratch.exists()
            assert list(root.iterdir()) == []
    finally:
        store.close()


@pytest.mark.parametrize('failure,cause_type', [
    ('access_denied', 'PermissionError'),
    ('io_error', 'OSError'),
])
def test_windows_progress_clean_file_create_refusal_is_not_unknown(
        tmp_path, monkeypatch, failure, cause_type):
    """A terminal pre-creation refusal at the progress-file create leaves an
    empty owned scratch; verified quarantine-delete cleanup makes the entry a
    pre-write refusal, not EXECUTION_STATE_UNKNOWN."""
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    api.precreate_raise_file = (PermissionError(5, "access is denied") if failure == 'access_denied'
                                else OSError(22, "synthetic pre-create I/O refusal"))
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(PreWriteRefusal) as error:
            capture.__enter__()
        assert error.value.code == 'COMSOL_PROGRESS_LOG_UNAVAILABLE'
        assert error.value.details['cause_type'] == cause_type
        assert error.value.details['partial_change'] is False
        assert error.value.details['cleanup_verified'] is True
        assert error.value.details['residual_status'] == 'ABSENT'
        assert capture._windows_creation_unknown is False
        # Our empty scratch directory was created and then provably removed.
        assert not capture.scratch.exists()
        assert list(root.iterdir()) == []
        assert api.live_handles == 0
    finally:
        store.close()


def test_windows_progress_file_create_collision_is_cleanup_failure_not_creation_unknown(
        tmp_path, monkeypatch):
    """A name collision at the progress-file create is terminal for the
    create, so the guard stays clear; UNKNOWN here is legitimate only as the
    refused cleanup of a foreign child, and the foreign file is retained."""
    root = tmp_path / 'project'
    root.mkdir()
    api = _fake_windows_progress(monkeypatch, root)
    api.plant_foreign_file_child_on_file_create = True
    store = OperationStore(tmp_path / 'operations.sqlite')
    _, _, capture = _capture(store, tmp_path, _Client())
    try:
        with pytest.raises(ExecutionContractError) as error:
            capture.__enter__()
        assert error.value.code == 'EXECUTION_STATE_UNKNOWN'
        assert error.value.details['cause_type'] == 'FileExistsError'
        assert error.value.details['partial_change'] is True
        assert error.value.details['cleanup_verified'] is False
        assert error.value.details['residual_status'] == 'UNKNOWN'
        # The create refusal is terminal and clean: the UNKNOWN comes from
        # the foreign child precluding safe cleanup, not automatic creation
        # uncertainty.
        assert capture._windows_creation_unknown is False
        assert capture.scratch.is_dir()
        assert [p.name for p in capture.scratch.iterdir()] == ['progress.log']
        # The foreign leaf was planted, never written by us, and never deleted.
        assert (capture.scratch / 'progress.log').read_bytes() == b''
        assert list(root.iterdir()) == [capture.scratch]
        assert api.live_handles == 0
    finally:
        store.close()
