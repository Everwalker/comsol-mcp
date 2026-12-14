"""T37: the raw commit entry may only overwrite a destination it can prove.

Every case enters through ControlDaemon.dispatch, so the project record, the
admitted root binding, the serialized project queue, the durable OperationStore
rows, the real G3 model.save route and the public model.load lineage all run
together.  Only the Worker is a synthetic double: no COMSOL, no user model, no
native route, no remote host, no Windows.  The asserted receipts are the rows
and bytes those public routes write themselves.  The harness helpers below are
shared with the earlier T37 dispatch file; the assertions in this file are new.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
import io
import json
import zipfile
from types import SimpleNamespace
from pathlib import Path

import pytest

from comsol_mcp import _g3_ops
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import (
    ExecutionContractError,
    SessionLedger,
    model_ref_from_mapping,
)
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._g3_managed_models import MODEL_SAVE_ROLE
import comsol_mcp._managed_backend as mb_module
from comsol_mcp._g3_managed_models import _saved_baseline_key
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._server import session_server as srv
from comsol_mcp._session_context import (
    SessionEndpointIdentity,
    SessionRuntimeConfig,
    SessionRuntimeContext,
    use_session_context,
)
from comsol_mcp._state import _read_workflow_state, project_workflow_state_scope

PROJECT_A = "project-t37-snap2-a"
PROJECT_B = "project-t37-snap2-b"
MAIN_RELATIVE = "main/main_model.mph"


def _zip_info() -> zipfile.ZipInfo:
    info = zipfile.ZipInfo("model/state.xml", date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = 0o600 << 16
    return info


def mph_bytes(payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(_zip_info(), payload)
    return buffer.getvalue()


def zip_member(path: Path) -> bytes:
    with zipfile.ZipFile(path, "r") as archive:
        return archive.read("model/state.xml")


class FakeModelJava:
    def __init__(self, tag: str, *, file_path: str = "/server/source.mph"):
        self._tag = tag
        self._label = tag
        self._path = file_path
        self.payload = b"model bytes " + tag.encode("utf-8")
        self.engine_error = ""
        self.fail_raw_after = 0
        self.calls: list = []
        self.java = self

    def tag(self) -> str:
        return self._tag

    def label(self, *args):
        self.calls.append(("label", args))
        if args:
            self._label = str(args[0])
            return self
        return self._label

    def getFilePath(self) -> str:
        return self._path

    def _call(self, method: str, *args):
        self.calls.append((method, args))
        if method == "getFilePath":
            return self._path
        if method == "saveModelPackage":
            if self.engine_error:
                raise RuntimeError(self.engine_error)
            with zipfile.ZipFile(args[0], "w") as archive:
                archive.writestr(_zip_info(), self.payload)
            return {"saved": True, "live_filepath_preserved": True}
        raise AssertionError("unexpected engine protocol call: " + method)

    def save(self, target, *flags):
        self.calls.append(("raw_save", (str(target),)))
        if self.engine_error or (self.fail_raw_after
                                 and self.counts("raw_save") > self.fail_raw_after):
            raise RuntimeError(self.engine_error or "engine refused this raw save call")
        Path(str(target)).parent.mkdir(parents=True, exist_ok=True)
        Path(str(target)).write_bytes(mph_bytes(self.payload))

    def java_save(self, target, *flags):
        self.save(target, *flags)

    def counts(self, kind: str) -> int:
        return sum(1 for entry in self.calls if entry[0] == kind)


class FakeClient:
    def __init__(self, worker):
        self.worker = worker

    def model(self, tag):
        return self.worker.models[tag]

    def models(self):
        return [self.worker.models[tag] for tag in sorted(self.worker.models)]

    def tags(self):
        return sorted(self.worker.models)

    def modelsUsedByOtherClients(self):
        return []

    def uniquetag(self, prefix):
        self.worker.counter += 1
        return prefix + str(self.worker.counter)

    def load(self, path):
        tag = self.uniquetag("mcp_load")
        self.worker.models[tag] = FakeModelJava(tag, file_path=str(path))
        return self.worker.models[tag]

    def remove(self, tag):
        del self.worker.models[tag]


class FakeWorker:
    generation = 1

    def __init__(self):
        self.models = {"m": FakeModelJava("m"), "b": FakeModelJava("b")}
        self.instance_id = "worker-t37-snap2"
        self.worker_generation = 1
        self.counter = 0
        self._client = FakeClient(self)

    def client(self):
        return self._client

    @contextmanager
    def operation_context(self, operation_id, on_request_event=None):
        yield

    def model_snapshot(self, tag):
        model = self.models[tag]
        digest = hashlib.sha256(
            (tag + "\u0000" + model.getFilePath() + "\u0000" + model.label()).encode("utf-8")
        ).hexdigest()
        return {"model_tag": tag, "fingerprint": digest, "external_event_counter": 0}

    backend_snapshot = model_snapshot

    def runtime_metadata(self):
        return {"connected": True, "server": "127.0.0.1:2039",
                "instance_id": self.instance_id, "generation": self.worker_generation}
# --- durable-receipt section: the same entries through ControlDaemon.dispatch ---
#
# A public model.load mints a new ModelRef, and what lets that reopened model keep
# saving or committing the target it opened is the durable SUCCEEDED model.load
# receipt that the dispatcher persists.  A bare backend.invoke writes no operations
# row, so these two cases run the real ControlDaemon: project record, workspace
# binding, serialized project queue, OperationStore receipt, G3 model.save and the
# public model.load lineage.  Still only a synthetic Worker; no COMSOL process.


def _daemon_lane(tmp_path, monkeypatch):
    """One project created by project.create and dispatched through the daemon."""
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    workspace = tmp_path / "workspace"
    worker = FakeWorker()
    service = ExecutionService(
        SessionLedger("t37-s2d-session", "t37-s2d-server",
                      permissions={"inspect", "project_write", "compute"}),
        worker, project_root=workspace)
    daemon = ControlDaemon(tmp_path / "control", service=service, worker=worker,
                           project_root=tmp_path)
    daemon.backend.endpoint_key = "127.0.0.1:2039"
    created = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "t37 commit lineage", "workspace": "workspace",
                      "policy": {"permissions": ["inspect", "project_write", "compute"]}},
        "execution": {"request_id": "s2d-project", "idempotency_key": "s2d-project"}})
    assert created["success"] is True, _text(created)
    project_id = created["data"]["project"]["project_id"]
    # G3 model.save never creates a destination directory, so the project owns it.
    (workspace / "main").mkdir(parents=True, exist_ok=True)
    ref_a = service.bind_model("m", ownership="mcp_owned")["execution"]["model_ref"]
    daemon.backend._bind_model_project(ref_a, project_id)
    daemon.backend.worker_identity = {"worker_instance_id": worker.instance_id,
                                      "runtime_id": worker.instance_id, "connection_epoch": 1}
    daemon.backend.persist()
    # A production managed attach publishes these legacy server globals
    # (_managed_backend.py:1537-1540), and the commit callback reads them; there is
    # no real mph.Client in a software-only run, so the fixture carries the same
    # binding the attach would have installed and restores it afterwards.
    globals_backup = (srv._client, srv._client_connected, srv._current_model,
                          srv._current_model_path, srv._current_model_origin)
    srv._client = worker.client()
    srv._client_connected = True
    return {"daemon": daemon, "service": service, "worker": worker, "store": daemon.store,
            "root": workspace, "workspace_root": tmp_path, "project_id": project_id,
            "ref_a": ref_a,
            "globals_backup": globals_backup,
            "model_a": worker.models["m"]}


def _daemon_invoke(env, operation: str, arguments: dict, *, request: str, ref=None,
                   project: str | None = None):
    execution = {"project_id": project or env["project_id"], "request_id": request,
                 "idempotency_key": request}
    execution["session_id"] = env["service"].ledger.session_id
    if ref is not None:
        execution["model_ref"] = dict(ref)
        execution["expected_revision"] = env["service"].ledger.revision(
            model_ref_from_mapping(dict(ref)))
    return env["daemon"].dispatch({"operation": operation, "arguments": dict(arguments),
                                   "execution": execution})


def _daemon_publish(env, ref, request: str) -> dict:
    """Real G3 model.save through the public dispatcher, with its registered row."""
    saved = _daemon_invoke(env, "save_model", {"path": MAIN_RELATIVE},
                           request=request, ref=ref)
    assert saved["success"] is True, _text(saved)
    assert saved["data"].get("managed_save_route") == "model.save", _text(saved)
    target = env["root"] / MAIN_RELATIVE
    assert hashlib.sha256(target.read_bytes()).hexdigest() == saved["data"]["sha256"], _text(saved)
    return saved


def _daemon_configure_workflow(env, request: str) -> None:
    configured = _daemon_invoke(
        env, "configure_single_main_workflow",
        {"current_main_model_path": MAIN_RELATIVE, "snapshot_dir": "snapshot-tree"},
        request=request)
    assert configured["success"] is True, _text(configured)



def _restore_server_globals(env) -> None:
    (srv._client, srv._client_connected, srv._current_model,
     srv._current_model_path, srv._current_model_origin) = env["globals_backup"]
class _OsShim:
    """Delegating os shim so a refusal can be checked for foreign path reads."""

    def __init__(self, module):
        self._module = module
        self.calls = []

    def __getattr__(self, name):
        return getattr(self._module, name)

    def stat(self, path, *args, **kwargs):
        self.calls.append(os.fspath(path))
        return self._module.stat(path, *args, **kwargs)

    def lstat(self, path, *args, **kwargs):
        self.calls.append(os.fspath(path))
        return self._module.lstat(path, *args, **kwargs)

    def _note(self, path):
        self.calls.append(os.fspath(path))

    def open(self, path, *args, **kwargs):
        self._note(path)
        return self._module.open(path, *args, **kwargs)

    def remove(self, path, *args, **kwargs):
        self._note(path)
        return self._module.remove(path, *args, **kwargs)

    def unlink(self, path, *args, **kwargs):
        self._note(path)
        return self._module.unlink(path, *args, **kwargs)

    def replace(self, src, dst, *args, **kwargs):
        self._note(src)
        self._note(dst)
        return self._module.replace(src, dst, *args, **kwargs)

    def rename(self, src, dst, *args, **kwargs):
        self._note(src)
        self._note(dst)
        return self._module.rename(src, dst, *args, **kwargs)


def _bind_os_recorder(monkeypatch):
    shim = _OsShim(os)
    monkeypatch.setattr(mb_module, "os", shim)
    return shim


def _foreign_authorizer_guard(env, requesting_project: str):
    """Fail the test if the refusal consults any project other than the admitted one."""
    backend = env["daemon"].backend
    original = backend.project_authorizer
    calls = []

    def spy(project_id, permission):
        calls.append((str(project_id), str(permission)))
        if str(project_id) != str(requesting_project):
            raise AssertionError(
                "a commit refusal must not read another project's authority or paths")
        return original(project_id, permission)

    backend.project_authorizer = spy
    return calls



def _daemon_project(env, workspace: str, request: str):
    """Create another approved project in the same daemon workspace root."""
    created = env["daemon"].dispatch({"operation": "project.create", "arguments": {
        "label": workspace.replace("/", "-"), "workspace": workspace,
        "policy": {"permissions": ["inspect", "project_write", "compute"]}},
        "execution": {"request_id": request, "idempotency_key": request}})
    assert created["success"] is True, _text(created)
    return (created["data"]["project"]["project_id"],
            env["workspace_root"] / workspace)


def _daemon_bind(env, tag: str, project_id: str):
    ref = env["service"].bind_model(tag, ownership="mcp_owned")["execution"]["model_ref"]
    env["daemon"].backend._bind_model_project(ref, project_id)
    env["daemon"].backend.persist()
    return ref

# ---------------------------------------------------------------------------------
# This round: destination-traced save evidence, verified against its durable receipt.
#
# The question stays narrow: may this raw commit overwrite the bytes that are at the
# persisted main-model destination right now?  The answer is read from the target -
# digest plus device/inode taken through this request's own admitted root binding -
# and from records keyed by that target identity, never from a content digest shared
# with other projects.  Authority additionally requires the durable public save
# operation to be SUCCEEDED and to bind this project, model and bytes, so a failed,
# fenced or rolled-back save cannot leave anything authorizable behind.
# ---------------------------------------------------------------------------------
import comsol_mcp._artifact_store as as_module
import comsol_mcp._g3_managed_models as g3_module
from comsol_mcp._g3_managed_models import (SAVE_TARGET_EVIDENCE_SCHEMA, SAVE_TARGET_MARKER_SCHEMA,
                                           _bound_project_root_identity, _save_object_key,
                                           _save_publish_key, _save_target_key)


def _text(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _object_of(path: Path) -> tuple:
    stat = path.stat()
    return (stat.st_dev, stat.st_ino)


def _evidence(env):
    return env["store"].list_metadata("save_targets")


def _evidence_of(env, kind):
    return [row for row in _evidence(env) if row.get("kind") == kind]


def _scope_of(env, project_id=None):
    project_id = project_id or env["project_id"]
    return [row for row in _evidence(env)
            if str(row.get("project_id", "")) == str(project_id)]


def _commit(env, ref, request, project=None):
    return _daemon_invoke(env, "commit_current_main_model", {"snapshot_label": "label"},
                          request=request, ref=ref, project=project)


def _refused(result):
    text = _text(result)
    assert result["success"] is False, text
    assert result["error"]["stage"] == "pre_dispatch", text
    for field in ("engine_save_calls", "snapshot_saved", "model_saved", "target_evidence_proven"):
        assert result["error"]["details"][field] in (0, False), text
    return text


def _no_commit(env, root=None):
    with project_workflow_state_scope(root or env["root"]):
        workflow = _read_workflow_state()
    assert "last_commit_at" not in workflow, _text(workflow)


def _no_side_effect(model, before, root):
    assert (model.counts("raw_save"), model.counts("label")) == before, _text(model.calls)
    assert not list((root / "snapshot-tree").glob("*.mph")), _text(list((root / "snapshot-tree").glob("*")))


def _foreign_projects(calls, requesting):
    return sorted({project for project, _permission in calls if project != str(requesting)})


def _only_own_ledger_reads(calls, model_ref, own_digests=()) -> None:
    """Every ledger read a dispatch made is keyed to this request's own identity.

    Evidence reads are save_targets seeks by keyed lookup; a bridged publication also
    reads the artifacts table by the digest of the bytes it is publishing, which is a
    content-addressed key this request read from its own file and never a foreign scope
    (a row from another scope can only ever refuse the write, never authorize it).  The
    only other table is the revisions row of the ModelRef that issued this request.  Any
    other row, or a digest this request never handled, would show up here.
    """
    allowed = {str(digest) for digest in own_digests}
    for table, key in calls:
        if table == "save_targets":
            continue
        if table == "artifacts":
            assert key in allowed, _text(calls)
            continue
        assert table == "revisions", _text(calls)
        if key.startswith("managed-model-saved-baseline:"):
            # The publication route reads the saved-state row of the ModelRef that issued
            # this request; the key is that ModelRef's own digest, recomputed here.
            encoded = json.dumps(dict(model_ref), sort_keys=True, separators=(",", ":"),
                                  allow_nan=False).encode("utf-8")
            assert key == "managed-model-saved-baseline:" + hashlib.sha256(encoded).hexdigest(), \
                _text(calls)
            continue
        assert json.loads(key) == dict(model_ref), _text(calls)


def _configure(env, relative, request, project=None):
    configured = _daemon_invoke(
        env, "configure_single_main_workflow",
        {"current_main_model_path": relative, "snapshot_dir": "snapshot-tree"},
        request=request, project=project)
    assert configured["success"] is True, _text(configured)


def _publish_destination(env, ref, destination: str, request: str) -> dict:
    """The public G3 envelope: model.save with a destination, not the legacy path field."""
    saved = _daemon_invoke(env, "model.save",
                           {"destination": destination, "overwrite": False,
                            "include_solution": True},
                           request=request, ref=ref)
    assert saved["success"] is True, _text(saved)
    assert saved["data"].get("save_target_evidence") == "WRITTEN", _text(saved)
    target = env["root"] / destination
    assert _sha(target) == saved["data"]["sha256"], _text(saved)
    return saved


def _publish(env, ref, request: str, path: str = MAIN_RELATIVE) -> dict:
    """The legacy public envelope: save_model with a path argument."""
    saved = _daemon_invoke(env, "save_model", {"path": path}, request=request, ref=ref)
    assert saved["success"] is True, _text(saved)
    assert saved["data"].get("managed_save_route") == "model.save", _text(saved)
    assert saved["data"].get("save_target_evidence") == "WRITTEN", _text(saved)
    target = env["root"] / path
    assert _sha(target) == saved["data"]["sha256"], _text(saved)
    return saved


def _watch(env, monkeypatch):
    """Record the ledger reads a refusal makes, plus this module's own os calls.

    The ledger audit is the one that answers the privacy question: which tables, which
    keys, which scopes and which operations a refusal consulted.  Only the backend
    module's own os module is wrapped for path calls; _artifact_store is left alone on
    purpose, because its descriptor-relative bound reads check that os.open and os.stat
    are the interpreter's own callables, and a delegating wrapper makes that capability
    probe fail closed, which would refuse the save before any evidence was consulted.
    """
    store = env["store"]
    seen = {"metadata": [], "scoped": [], "operations": [], "listed": []}
    real = (store.get_metadata, store.get_project_artifact_metadata, store.get_operation,
            store.list_metadata)

    def get_metadata(table, key):
        seen["metadata"].append((str(table), str(key)))
        return real[0](table, key)

    def get_project_artifact_metadata(artifact_id, **scope):
        seen["scoped"].append((str(artifact_id), {key: str(value) for key, value in scope.items()}))
        return real[1](artifact_id, **scope)

    def get_operation(operation_id):
        seen["operations"].append(str(operation_id))
        return real[2](operation_id)

    def list_metadata(table):
        seen["listed"].append(str(table))
        return real[3](table)

    monkeypatch.setattr(store, "get_metadata", get_metadata)
    monkeypatch.setattr(store, "get_project_artifact_metadata", get_project_artifact_metadata)
    monkeypatch.setattr(store, "get_operation", get_operation)
    monkeypatch.setattr(store, "list_metadata", list_metadata)
    recorder = _OsShim(os)
    monkeypatch.setattr(mb_module, "os", recorder)
    return seen, recorder


def _mark_operation(env, operation_id: str, status: str) -> None:
    """Rewrite one durable ledger status, to prove which terminal states authorize."""
    with env["store"].lock:
        env["store"].db.execute("UPDATE operations SET status=? WHERE operation_id=?",
                                (status, operation_id))
        env["store"].db.commit()


def test_completed_save_records_target_object_and_detail_free_publication(tmp_path, monkeypatch):
    """Positive: one publication writes three bounded, differently-keyed records."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        first = _publish(env, env["ref_a"], "r2-save-path-envelope")
        (env["root"] / "g3").mkdir(parents=True, exist_ok=True)
        second = _publish_destination(env, env["ref_a"], "g3/dest.mph", "r2-save-destination-envelope")
        assert first["data"]["sha256"] == second["data"]["sha256"], _text(second)
        targets = _evidence_of(env, "target")
        objects = _evidence_of(env, "object")
        markers = _evidence_of(env, "publish")
        assert len(targets) == 2 and len(objects) == 2, _text(targets + objects)
        main = env["root"] / MAIN_RELATIVE
        digest = first["data"]["sha256"]
        row = next(item for item in targets if item["relative_path"] == MAIN_RELATIVE)
        assert row["schema"] == SAVE_TARGET_EVIDENCE_SCHEMA, _text(row)
        assert str(row["project_id"]) == str(env["project_id"]), _text(row)
        assert row["requested_destination"] == MAIN_RELATIVE, _text(row)
        assert row["sha256"] == digest and row["size_bytes"] == main.stat().st_size > 0, _text(row)
        assert (row["device"], row["inode"]) == _object_of(main), _text(row)
        assert row["model_ref"] == env["ref_a"], _text(row)
        assert row["operation"] == "model.save", _text(row)
        receipt = env["store"].get_operation(row["operation_id"])
        assert receipt["status"] == "SUCCEEDED", _text(receipt)
        key = _save_target_key(project_id=str(env["project_id"]),
                               project_root_identity=row["project_root_identity"],
                               relative_path=MAIN_RELATIVE, sha256=digest)
        assert env["store"].get_metadata("save_targets", key) == row, "destination claim must be seekable"
        object_row = next(item for item in objects if item["relative_path"] == MAIN_RELATIVE)
        object_key = _save_object_key(project_id=str(env["project_id"]),
                                      project_root_identity=object_row["project_root_identity"],
                                      device=row["device"], inode=row["inode"], sha256=digest)
        assert env["store"].get_metadata("save_targets", object_key) == object_row, _text(object_row)
        assert len(markers) == 2, _text(markers)
        main_object = _object_of(main)
        marker = next(item for item in markers
                      if (item["device"], item["inode"]) == main_object)
        assert marker["schema"] == SAVE_TARGET_MARKER_SCHEMA, _text(marker)
        assert marker["sha256"] == digest, _text(marker)
        for item in markers:
            for owner_field in ("project_id", "project_root_identity", "relative_path",
                                "model_ref", "operation_id", "requested_destination"):
                assert owner_field not in item, "the publication marker must carry no owner data"
        marker_key = _save_publish_key(device=marker["device"], inode=marker["inode"], sha256=digest)
        assert env["store"].get_metadata("save_targets", marker_key) == marker, "marker must be seekable"
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_own_save_keeps_its_commit_lane_through_both_envelopes(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-lane-legacy")
        _configure(env, MAIN_RELATIVE, "r2-lane-configure")
        env["model_a"].payload = b"committed by the model that saved it"
        result = _commit(env, env["ref_a"], "r2-lane-commit")
        assert result["success"] is True, _text(result)
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"committed by the model that saved it"
        (env["root"] / "g3").mkdir(parents=True, exist_ok=True)
        env["model_a"].payload = b"published at a second destination envelope"
        _publish_destination(env, env["ref_a"], "g3/dest.mph", "r2-lane-destination")
        _configure(env, "g3/dest.mph", "r2-lane-configure-destination")
        env["model_a"].payload = b"committed at the destination envelope target"
        result = _commit(env, env["ref_a"], "r2-lane-commit-destination")
        assert result["success"] is True, _text(result)
        assert (zip_member(env["root"] / "g3" / "dest.mph")
                == b"committed at the destination envelope target"), _text(result)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_sibling_projects_with_identical_bytes_keep_their_own_lanes(tmp_path, monkeypatch):
    """Positive control the rejected draft failed: equal bytes at another root are no conflict.

    Two admitted roots, two different physical files, byte-identical content.  The
    baseline lets the second project commit its own file, and it still does: nothing
    keyed by a shared content digest is consulted, and the other project's record,
    root and paths are never read.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved_a = _publish(env, env["ref_a"], "r2-sibling-save-a")
        other_project, other_root = _daemon_project(env, "other-workspace", "r2-sibling-project-b")
        ref_b = _daemon_bind(env, "b", other_project)
        model_b = env["worker"].models["b"]
        target = other_root / MAIN_RELATIVE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((env["root"] / MAIN_RELATIVE).read_bytes())
        digest = _sha(target)
        assert digest == saved_a["data"]["sha256"], _text(saved_a)
        assert _object_of(target) != _object_of(env["root"] / MAIN_RELATIVE), "distinct physical objects"
        assert _scope_of(env, other_project) == [], _text(_evidence(env))
        _configure(env, MAIN_RELATIVE, "r2-sibling-configure-b", project=other_project)
        calls = _foreign_authorizer_guard(env, other_project)
        seen, recorder = _watch(env, monkeypatch)
        mark = (len(seen["metadata"]), len(seen["scoped"]))
        model_b.payload = b"committed by the sibling project"
        result = _commit(env, ref_b, "r2-sibling-commit-b", project=other_project)
        assert result["success"] is True, _text(result)
        assert zip_member(target) == b"committed by the sibling project", _text(result)
        assert _foreign_projects(calls, other_project) == [], _text(calls)
        metadata_calls = seen["metadata"][mark[0]:]
        assert any(table == "save_targets" for table, _key in metadata_calls), _text(metadata_calls)
        _only_own_ledger_reads(metadata_calls, ref_b, own_digests={digest, _sha(target)})
        assert seen["listed"] == [], "no evidence read may enumerate a table"
        foreign_reads = [path for path in recorder.calls
                         if other_root != path and other_root in Path(str(path)).parents]
        assert foreign_reads == [], _text(recorder.calls)
        assert _sha(env["root"] / MAIN_RELATIVE) == digest, "the other project's file is untouched"
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_nested_project_on_one_physical_file_stays_closed_without_probing(tmp_path, monkeypatch):
    """Negative control: the same file object reached from a child root is not a second target.

    The parent published the file at child/main/main_model.mph; the child project names
    the same object as main/main_model.mph.  The child holds no save of its own, so the
    refusal must come from the target's own physical identity, with no lookup of the
    parent's record, root or path and no side effect at all.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        child_project, child_root = _daemon_project(env, "workspace/child", "r2-nested-project-child")
        (child_root / "main").mkdir(parents=True, exist_ok=True)
        saved = _publish(env, env["ref_a"], "r2-nested-save-parent", path="child/main/main_model.mph")
        target = child_root / "main" / "main_model.mph"
        digest = _sha(target)
        assert digest == saved["data"]["sha256"], _text(saved)
        assert len(_scope_of(env, env["project_id"])) == 2, _text(_evidence(env))
        assert len(_evidence_of(env, "publish")) == 1, _text(_evidence(env))
        assert _scope_of(env, child_project) == [], _text(_evidence(env))
        ref_child = _daemon_bind(env, "b", child_project)
        model_b = env["worker"].models["b"]
        model_b.payload = b"committed by the nested project"
        _configure(env, "main/main_model.mph", "r2-nested-configure-child", project=child_project)
        calls = _foreign_authorizer_guard(env, child_project)
        published = {str(row["operation_id"]) for row in _evidence(env)
                     if "operation_id" in row}
        seen, recorder = _watch(env, monkeypatch)
        mark = (len(seen["metadata"]), len(seen["scoped"]), len(seen["operations"]))
        before = (model_b.counts("raw_save"), model_b.counts("label"))
        refused = _commit(env, ref_child, "r2-nested-commit-child", project=child_project)
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_UNSAFE", text
        assert env["project_id"] not in text, text
        assert str(child_project) not in text, text
        assert "another project" not in text, text
        assert _foreign_projects(calls, child_project) == [], text
        _only_own_ledger_reads(seen["metadata"][mark[0]:], ref_child)
        assert all(scope.get("project_id") == str(child_project) for _id, scope in seen["scoped"][mark[1]:]), \
            _text(seen["scoped"][mark[1]:])
        assert published.isdisjoint(seen["operations"][mark[2]:]), \
            "the refusal must not read the save receipt that belongs to the other scope"
        assert seen["listed"] == [], _text(seen["listed"])
        assert str(env["root"] / MAIN_RELATIVE) not in [str(value) for value in recorder.calls], \
            _text(recorder.calls)
        _no_side_effect(model_b, before, child_root)
        assert _sha(target) == digest, text
        _no_commit(env, child_root)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_another_model_of_the_same_project_without_a_receipt_is_refused(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-same-project-save")
        ref_b = _daemon_bind(env, "b", env["project_id"])
        model_b = env["worker"].models["b"]
        model_b.payload = b"must never reach the disk"
        _configure(env, MAIN_RELATIVE, "r2-same-project-configure")
        before = (model_b.counts("raw_save"), model_b.counts("label"))
        refused = _commit(env, ref_b, "r2-same-project-commit-b")
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", text
        _no_side_effect(model_b, before, env["root"])
        assert _sha(env["root"] / MAIN_RELATIVE) == saved["data"]["sha256"], text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_each_destination_and_each_saver_keeps_its_own_record(tmp_path, monkeypatch):
    """Non-last destinations survive, and a record stands only for the model that wrote it."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        (env["root"] / "multi").mkdir(parents=True, exist_ok=True)
        first = _publish_destination(env, env["ref_a"], "multi/path2.mph", "r2-multi-first")
        second = _publish_destination(env, env["ref_a"], "multi/path3.mph", "r2-multi-second")
        assert first["data"]["sha256"] == second["data"]["sha256"], _text(second)
        assert sorted(row["relative_path"] for row in _evidence_of(env, "target")) == \
            ["multi/path2.mph", "multi/path3.mph"], _text(_evidence(env))
        env["model_a"].payload = b"committed at the first destination"
        _configure(env, "multi/path2.mph", "r2-multi-configure")
        result = _commit(env, env["ref_a"], "r2-multi-commit")
        assert result["success"] is True, _text(result)
        assert (zip_member(env["root"] / "multi" / "path2.mph")
                == b"committed at the first destination"), _text(result)
        assert _sha(env["root"] / "multi" / "path3.mph") == first["data"]["sha256"], _text(result)
        (env["root"] / "other").mkdir(parents=True, exist_ok=True)
        ref_b = _daemon_bind(env, "b", env["project_id"])
        env["worker"].models["b"].payload = b"model b publishes its own bytes here"
        saved_b = _publish_destination(env, ref_b, "other/copy.mph", "r2-other-save-b")
        copy_path = env["root"] / "other" / "copy.mph"
        _configure(env, "other/copy.mph", "r2-other-configure")
        env["model_a"].payload = b"must not overwrite another model's save"
        refused = _commit(env, env["ref_a"], "r2-other-commit-a")
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", text
        assert _sha(copy_path) == saved_b["data"]["sha256"], text
        env["worker"].models["b"].payload = b"committed by the model that saved this path"
        result = _commit(env, ref_b, "r2-other-commit-b")
        assert result["success"] is True, _text(result)
        assert (zip_member(copy_path)
                == b"committed by the model that saved this path"), _text(result)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_destination_record_is_answered_only_by_its_own_receipt(tmp_path, monkeypatch):
    """A destination claim travels with the receipt that published at that destination.

    One model saves the same bytes at two project-local destinations, so project, root,
    ModelRef, bytes and even the record shape all match.  Pointing the record of one
    destination at the other destination's receipt is refused, and putting the record
    back restores the legal commit: the claim is answered by its own terminal receipt, at
    its own path, and never by equal bytes saved somewhere else.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        (env["root"] / "multi").mkdir(parents=True, exist_ok=True)
        first = _publish_destination(env, env["ref_a"], "multi/path2.mph", "r2-receipt-path-save-one")
        second = _publish_destination(env, env["ref_a"], "multi/path3.mph", "r2-receipt-path-save-two")
        assert first["data"]["sha256"] == second["data"]["sha256"], _text(second)
        here = env["root"] / "multi" / "path3.mph"
        other = env["root"] / "multi" / "path2.mph"
        assert _object_of(here) != _object_of(other), "two destinations, two objects"
        rows = {row["relative_path"]: row for row in _evidence_of(env, "target")}
        own = rows["multi/path3.mph"]
        key = _save_target_key(project_id=str(env["project_id"]),
                               project_root_identity=str(own["project_root_identity"]),
                               relative_path="multi/path3.mph", sha256=second["data"]["sha256"])
        tampered = dict(own)
        tampered["operation_id"] = rows["multi/path2.mph"]["operation_id"]
        env["store"].put_metadata("save_targets", key, tampered)
        _configure(env, "multi/path3.mph", "r2-receipt-path-configure-one")
        env["model_a"].payload = b"must not use another destination's receipt"
        refused = _commit(env, env["ref_a"], "r2-receipt-path-commit-refused")
        text = _refused(refused)
        assert refused["error"]["code"] == "SAVE_RECEIPT_UNPROVEN", text
        assert _sha(here) == second["data"]["sha256"], text
        assert _sha(other) == first["data"]["sha256"], text
        _no_commit(env)
        env["store"].put_metadata("save_targets", key, dict(own))
        _configure(env, "multi/path3.mph", "r2-receipt-path-configure-two")
        env["model_a"].payload = b"committed with its own receipt restored"
        result = _commit(env, env["ref_a"], "r2-receipt-path-commit-allowed")
        assert result["success"] is True, _text(result)
        assert zip_member(here) == b"committed with its own receipt restored", _text(result)
        assert _sha(other) == first["data"]["sha256"], _text(result)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_same_path_republish_is_answered_by_the_current_bytes(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        first = _publish(env, env["ref_a"], "r2-republish-one")
        env["model_a"].payload = b"republished bytes at the same path"
        env["model_a"].fail_raw_after = 0
        second = _daemon_invoke(env, "save_model", {"path": MAIN_RELATIVE},
                                request="r2-republish-two", ref=env["ref_a"])
        assert second["success"] is True, _text(second)
        assert second["data"]["sha256"] != first["data"]["sha256"], _text(second)
        assert len(_evidence_of(env, "target")) == 2, _text(_evidence(env))
        seen, recorder = _watch(env, monkeypatch)
        mark = len(seen["metadata"])
        _configure(env, MAIN_RELATIVE, "r2-republish-configure")
        env["model_a"].payload = b"committed after the republish"
        result = _commit(env, env["ref_a"], "r2-republish-commit")
        assert result["success"] is True, _text(result)
        queried = [key for _table, key in seen["metadata"][mark:]]
        identity = _bound_project_root_identity({"project_root": str(env["root"])},
                                                SimpleNamespace(path=str(env["root"])))
        stale = _save_target_key(project_id=str(env["project_id"]), project_root_identity=identity,
                                 relative_path=MAIN_RELATIVE, sha256=first["data"]["sha256"])
        assert stale not in queried, "a superseded destination record must not be consulted"
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"committed after the republish", _text(result)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_public_model_load_receipt_still_carries_the_commit_lane(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-reopen-save")
        loaded = _daemon_invoke(env, "model.load", {"artifact_id": saved["data"]["sha256"]},
                                request="r2-reopen-load")
        assert loaded["success"] is True, _text(loaded)
        reopened = loaded["execution"]["model_ref"]
        assert reopened != env["ref_a"], "a reload must carry a new ModelRef"
        receipt = env["store"].get_operation(loaded["execution"]["operation_id"])
        assert receipt["status"] == "SUCCEEDED" and receipt["operation"] == "model.load", _text(receipt)
        model = env["worker"].models[reopened["model_tag"]]
        model.payload = b"committed after a public load"
        _configure(env, MAIN_RELATIVE, "r2-reopen-configure")
        result = _commit(env, reopened, "r2-reopen-commit")
        assert result["success"] is True, _text(result)
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"committed after a public load", _text(result)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_stale_record_and_stale_lineage_cannot_replace_current_bytes(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-stale-save")
        loaded = _daemon_invoke(env, "model.load", {"artifact_id": saved["data"]["sha256"]},
                                request="r2-stale-load")
        reopened = loaded["execution"]["model_ref"]
        model = env["worker"].models[reopened["model_tag"]]
        model.payload = b"written by the reopened model"
        again = _publish(env, reopened, "r2-stale-save-reopened")
        target = env["root"] / MAIN_RELATIVE
        assert again["data"]["sha256"] != saved["data"]["sha256"], _text(again)
        _configure(env, MAIN_RELATIVE, "r2-stale-configure")
        before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
        refused = _commit(env, env["ref_a"], "r2-stale-commit-original")
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", text
        _no_side_effect(env["model_a"], before, env["root"])
        assert zip_member(target) == b"written by the reopened model", text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_same_bytes_on_a_replaced_object_cannot_use_the_old_record(tmp_path, monkeypatch):
    """Negative control: identical bytes behind a different file object stay refused."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-inode-save")
        target = env["root"] / MAIN_RELATIVE
        payload = target.read_bytes()
        old_object = _object_of(target)
        target.unlink()
        target.write_bytes(payload)
        assert _sha(target) == saved["data"]["sha256"], "identical bytes"
        assert _object_of(target) != old_object, "a different physical object"
        _configure(env, MAIN_RELATIVE, "r2-inode-configure")
        env["model_a"].payload = b"must not overwrite a replaced target"
        before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
        refused = _commit(env, env["ref_a"], "r2-inode-commit")
        text = _refused(refused)
        assert refused["error"]["code"] in ("TARGET_OBJECT_CHANGED", "TARGET_CHANGED_AFTER_CHECK"), text
        _no_side_effect(env["model_a"], before, env["root"])
        assert target.read_bytes() == payload, text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_save_that_never_completed_leaves_nothing_authorizable(tmp_path, monkeypatch):
    """Negative control: publication is recorded only once the save really finished.

    Two ways a publication does not finish are checked.  First the save stops before
    anything is published, so the destination stays as it was and no record is written;
    the next save to that destination succeeds and is the only thing that has records.
    Then an engine failure is checked at a second destination, where it likewise leaves
    no record and no file.  A failed engine call also leaves the ledger holding an
    unresolved job, which is pre-existing behavior, so it runs last.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        blocked = env["root"] / MAIN_RELATIVE
        blocked.mkdir(parents=True, exist_ok=True)
        failed = _daemon_invoke(env, "save_model", {"path": MAIN_RELATIVE},
                                request="r2-blocked-destination", ref=env["ref_a"])
        assert failed["success"] is False, _text(failed)
        assert _evidence(env) == [], _text(_evidence(env))
        assert blocked.is_dir(), "an unfinished save leaves no published file"
        blocked.rmdir()
        fresh = _publish(env, env["ref_a"], "r2-good-save")
        assert len(_evidence(env)) == 3, _text(_evidence(env))
        assert fresh["data"]["save_target_evidence"] == "WRITTEN", _text(fresh)
        assert {row["relative_path"] for row in _evidence_of(env, "target")} == {MAIN_RELATIVE}, \
            _text(_evidence(env))
        (env["root"] / "later").mkdir(parents=True, exist_ok=True)
        env["model_a"].engine_error = "engine refused this save copy"
        second = _daemon_invoke(env, "model.save",
                                {"destination": "later/copy.mph", "overwrite": False,
                                 "include_solution": True},
                                request="r2-failed-engine", ref=env["ref_a"])
        env["model_a"].engine_error = ""
        assert second["success"] is False, _text(second)
        assert len(_evidence(env)) == 3, "an engine failure adds no record"
        assert not (env["root"] / "later" / "copy.mph").exists(), _text(second)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_record_without_a_durable_successful_operation_authorizes_nothing(tmp_path, monkeypatch):
    """Negative control: the row is only a pointer to the terminal public receipt.

    A record whose operation is UNKNOWN or FAILED grants nothing, and neither does one
    whose operation row is simply gone, which is what a rolled-back ledger write looks
    like.  Restoring the same operation to SUCCEEDED opens the lane again, so it is the
    terminal public receipt that carries the authority.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-receipt-save")
        row = _evidence_of(env, "target")[0]
        for status in ("UNKNOWN", "FAILED"):
            _mark_operation(env, row["operation_id"], status)
            _configure(env, MAIN_RELATIVE, "r2-receipt-configure-" + status)
            before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
            refused = _commit(env, env["ref_a"], "r2-receipt-commit-" + status)
            text = _refused(refused)
            assert refused["error"]["code"] == "SAVE_RECEIPT_UNPROVEN", text
            _no_side_effect(env["model_a"], before, env["root"])
            assert _sha(env["root"] / MAIN_RELATIVE) == saved["data"]["sha256"], text
            _no_commit(env)
        _mark_operation(env, row["operation_id"], "SUCCEEDED")
        env["model_a"].payload = b"committed once the receipt is really SUCCEEDED"
        result = _commit(env, env["ref_a"], "r2-receipt-commit-restored")
        assert result["success"] is True, _text(result)
        env["model_a"].payload = b"republished while its ledger write is rolled back"
        (env["root"] / "g3").mkdir(parents=True, exist_ok=True)
        again = _publish_destination(env, env["ref_a"], "g3/again.mph", "r2-receipt-rollback-save")
        current = next(item for item in _evidence_of(env, "target")
                       if item["sha256"] == again["data"]["sha256"])
        assert current["relative_path"] == "g3/again.mph", _text(_evidence(env))
        with env["store"].lock:
            env["store"].db.execute("DELETE FROM operations WHERE operation_id=?",
                                    (current["operation_id"],))
            env["store"].db.commit()
        _configure(env, "g3/again.mph", "r2-receipt-rollback-configure")
        env["model_a"].payload = b"must not follow a receipt that is not there"
        before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
        snapshots = sorted(path.name for path in (env["root"] / "snapshot-tree").glob("*.mph"))
        refused = _commit(env, env["ref_a"], "r2-receipt-rollback-commit")
        text = _refused(refused)
        assert refused["error"]["code"] == "SAVE_RECEIPT_UNPROVEN", text
        assert (env["model_a"].counts("raw_save"),
                env["model_a"].counts("label")) == before, _text(env["model_a"].calls)
        assert sorted(path.name for path in (env["root"] / "snapshot-tree").glob("*.mph")) \
            == snapshots, text
        assert _sha(env["root"] / "g3" / "again.mph") == again["data"]["sha256"], text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_evidence_store_read_failure_stays_a_refusal(tmp_path, monkeypatch):
    """Negative control: an unreadable evidence store never becomes the ordinary-file lane."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-readfail-save")
        real = env["store"].get_metadata

        def failing(table, key):
            if str(table) == "save_targets":
                raise RuntimeError("simulated ledger read failure")
            return real(table, key)

        monkeypatch.setattr(env["store"], "get_metadata", failing)
        _configure(env, MAIN_RELATIVE, "r2-readfail-configure")
        env["model_a"].payload = b"must not be written while evidence is unreadable"
        before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
        refused = _commit(env, env["ref_a"], "r2-readfail-commit")
        text = _refused(refused)
        assert refused["error"]["code"] == "SAVE_EVIDENCE_UNAVAILABLE", text
        _no_side_effect(env["model_a"], before, env["root"])
        assert _sha(env["root"] / MAIN_RELATIVE) == saved["data"]["sha256"], text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_target_replaced_during_the_check_is_refused_at_the_final_read(tmp_path, monkeypatch):
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-race-save")
        target = env["root"] / MAIN_RELATIVE
        payload = target.read_bytes()
        real = env["store"].get_metadata
        state = {"swapped": False}

        def swapping(table, key):
            value = real(table, key)
            if str(table) == "save_targets" and not state["swapped"]:
                state["swapped"] = True
                target.unlink()
                target.write_bytes(payload)
            return value

        monkeypatch.setattr(env["store"], "get_metadata", swapping)
        _configure(env, MAIN_RELATIVE, "r2-race-configure")
        env["model_a"].payload = b"must not follow a target that moved"
        before = (env["model_a"].counts("raw_save"), env["model_a"].counts("label"))
        refused = _commit(env, env["ref_a"], "r2-race-commit")
        text = _refused(refused)
        assert refused["error"]["code"] == "TARGET_CHANGED_AFTER_CHECK", text
        assert state["swapped"] is True, text
        _no_side_effect(env["model_a"], before, env["root"])
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_legacy_registration_lane_still_checks_path_role_and_publisher(tmp_path, monkeypatch):
    """Data written before these records existed keeps the accepted lineage proof.

    With the new save-target rows deleted, only the pre-existing schema-v2 saved_model
    registration is left.  A different model of the same project is still refused,
    because that registration names the publishing model and the other model holds no
    successful public model.load receipt for these bytes; the publishing model keeps
    its accepted lane, and the file is left untouched in between.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        saved = _publish(env, env["ref_a"], "r2-legacy-save")
        with env["store"].lock:
            env["store"].db.execute("DELETE FROM save_targets")
            env["store"].db.commit()
        assert _evidence(env) == []
        model_b = env["worker"].models["b"]
        ref_b = _daemon_bind(env, "b", env["project_id"])
        model_b.payload = b"another model has no lineage here"
        _configure(env, MAIN_RELATIVE, "r2-legacy-configure-b")
        before = (model_b.counts("raw_save"), model_b.counts("label"))
        refused = _commit(env, ref_b, "r2-legacy-commit-b")
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", text
        _no_side_effect(model_b, before, env["root"])
        assert _sha(env["root"] / MAIN_RELATIVE) == saved["data"]["sha256"], text
        _configure(env, MAIN_RELATIVE, "r2-legacy-configure")
        env["model_a"].payload = b"committed through the legacy lineage proof"
        result = _commit(env, env["ref_a"], "r2-legacy-commit")
        assert result["success"] is True, _text(result)
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"committed through the legacy lineage proof"
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_ordinary_file_and_new_destination_keep_their_legal_lane(tmp_path, monkeypatch):
    """Positive: lanes the commit entry always had stay writable, and now prove themselves.

    An ordinary project file inside the admitted root and a destination that does not
    exist yet were always legal for this project's commit.  What changed is that the
    write now goes through the publication that re-checks the target object instead of
    a raw save that left no proof, so the destination records exist afterwards and the
    project owns them.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        target = env["root"] / MAIN_RELATIVE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(mph_bytes(b"a project file outside any managed save"))
        assert env["store"].get_metadata("artifacts", _sha(target)) is None
        before_object = _object_of(target)
        _configure(env, MAIN_RELATIVE, "r2-ordinary-configure")
        env["model_a"].payload = b"committed onto an ordinary project file"
        result = _commit(env, env["ref_a"], "r2-ordinary-commit")
        assert result["success"] is True, _text(result)
        assert zip_member(target) == b"committed onto an ordinary project file", _text(result)
        assert _object_of(target) != before_object, "a safe publication replaces the object"
        rows = _evidence(env)
        assert len(_evidence_of(env, "target")) == 1, _text(rows)
        assert len(_evidence_of(env, "object")) == 1, _text(rows)
        assert len(_evidence_of(env, "publish")) == 1, _text(rows)
        scoped_rows = [row for row in rows if row["kind"] != "publish"]
        assert {str(row["project_id"]) for row in scoped_rows} == {str(env["project_id"])}, _text(rows)
        assert {row["operation"] for row in scoped_rows} == {"commit_current_main_model"}, _text(rows)
        assert all("project_id" not in row for row in _evidence_of(env, "publish")), _text(rows)
        (env["root"] / "fresh").mkdir(parents=True, exist_ok=True)
        _configure(env, "fresh/first.mph", "r2-new-destination-configure")
        env["model_a"].payload = b"first commit onto a new destination"
        result = _commit(env, env["ref_a"], "r2-new-destination-commit")
        assert result["success"] is True, _text(result)
        assert (zip_member(env["root"] / "fresh" / "first.mph")
                == b"first commit onto a new destination"), _text(result)
        assert len(_evidence_of(env, "target")) == 2, _text(_evidence(env))
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_bridged_commit_leaves_its_own_provable_publication(tmp_path, monkeypatch):
    """The commit's own output is now a proven publication with a durable receipt.

    A precheck-only change left a commit's bytes unprovable, so the next commit fell
    back to the ordinary-file lane with no identity behind it.  Here the first commit
    publishes through the safe route, its durable terminal receipt carries the
    publication, and the next commit by the same ModelRef is answered by that receipt.
    Another ModelRef of the same project is still refused.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "r2-parity-save")
        _configure(env, MAIN_RELATIVE, "r2-parity-configure-one")
        env["model_a"].payload = b"first commit output"
        one = _commit(env, env["ref_a"], "r2-parity-commit-one")
        assert one["success"] is True, _text(one)
        publication = one["data"].get("main_publication")
        assert isinstance(publication, dict) and publication["status"] == "SAVED", _text(one)
        assert publication["destination"] == MAIN_RELATIVE, _text(one)
        assert publication["overwrite_policy"] == "MANAGED_COMMIT_ADMISSION_TARGET_ATOMIC_EXCHANGE", \
            _text(one)
        assert len(_evidence_of(env, "target")) == 2, _text(_evidence(env))
        record = env["store"].get_operation(str(one["execution"]["operation_id"]))
        assert record["operation"] == "commit_current_main_model", _text(record)
        assert record["status"] == "SUCCEEDED", _text(record)
        stored = record["result"]["data"]["main_publication"]
        assert stored["sha256"] == publication["sha256"], _text(stored)
        assert stored["destination"] == MAIN_RELATIVE, _text(stored)
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"first commit output", _text(one)
        _configure(env, MAIN_RELATIVE, "r2-parity-configure-two")
        env["model_a"].payload = b"second commit output"
        two = _commit(env, env["ref_a"], "r2-parity-commit-two")
        assert two["success"] is True, _text(two)
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"second commit output", _text(two)
        ref_b = _daemon_bind(env, "b", env["project_id"])
        model_b = env["worker"].models["b"]
        model_b.payload = b"another model must not take the committed file"
        _configure(env, MAIN_RELATIVE, "r2-parity-configure-three")
        snaps = sorted(path.name for path in (env["root"] / "snapshot-tree").glob("*.mph"))
        before = (model_b.counts("raw_save"), model_b.counts("label"))
        refused = _commit(env, ref_b, "r2-parity-commit-b")
        text = _refused(refused)
        assert refused["error"]["code"] == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", text
        assert (model_b.counts("raw_save"), model_b.counts("label")) == before, text
        assert sorted(path.name for path in
                      (env["root"] / "snapshot-tree").glob("*.mph")) == snaps, text
        assert zip_member(env["root"] / MAIN_RELATIVE) == b"second commit output", text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def _failing_rows(env, monkeypatch):
    """Install a store that cannot take the atomic destination record."""
    def failing(table, rows):
        raise RuntimeError("simulated ledger write failure")

    monkeypatch.setattr(env["store"], "put_metadata_rows", failing)


def _rolled_back_publication(env, result, text):
    """The save route's terminal state for a publication it undid, with the reason kept."""
    assert result["success"] is False, text
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN", text
    details = result["error"]["details"]
    assert details["accounting_code"] == "SAVE_ACCOUNTING_ROLLED_BACK", text
    assert details["save_stage"] == "target_evidence", text
    assert details["destination_side_effect"] == "rolled_back", text
    assert details["partial_change"] is False, text


def _model_is_fenced(env, request: str) -> None:
    """A dispatched failure fences the ModelRef; it may not be quietly retried."""
    later = _daemon_invoke(env, "model.save",
                           {"destination": MAIN_RELATIVE, "overwrite": True,
                            "include_solution": True},
                           request=request, ref=env["ref_a"])
    text = _text(later)
    assert later["success"] is False, text
    assert later["error"]["code"] == "EXECUTION_STATE_UNKNOWN", text


def test_a_first_publication_the_ledger_cannot_record_keeps_its_destination(tmp_path, monkeypatch):
    """Reversed control: an unrecordable first publication is kept, never removed.

    The expectation here used to be that the save route withdraws the file it had just
    created.  That withdrawal was an unlink by name after separate checks, so a same-bytes
    replacement landing between those checks and the unlink was the thing removed; the window
    control below reproduces it.  Nothing in this route can prove, at the moment of an unlink,
    that the name still resolves to the object it published, so the scene is kept: the bytes
    stay, their digest and object are read back into the durable failure record, the state is
    reported as unproven, and the ModelRef stays fenced.  No destination record stands, so the
    kept file authorizes nothing, while the content-addressed registration this save really
    made stays in the ledger as real history.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        target = env["root"] / MAIN_RELATIVE
        artifacts_before = len(env["store"].list_metadata("artifacts"))
        removals = _watch_removal_calls(monkeypatch)
        _failing_rows(env, monkeypatch)
        env["model_a"].payload = b"published but not recordable"
        one = _daemon_invoke(env, "model.save",
                             {"destination": MAIN_RELATIVE, "overwrite": False,
                              "include_solution": True},
                             request="r2-firstkeep-save", ref=env["ref_a"])
        monkeypatch.undo()
        text = _text(one)
        assert one["success"] is False, text
        details = one["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["undo"] == "not_attempted_first_publication", text
        assert details["file_restored"] is False, text
        assert details["partial_change"] is True, text
        assert details["destination_side_effect"] == "published_unproven", text
        assert details["save_stage"] == "target_evidence", text
        expected = hashlib.sha256(mph_bytes(b"published but not recordable")).hexdigest()
        assert target.is_file() and _sha(target) == expected, text
        published_object = _object_of(target)
        assert [call for call in removals if str(target) in call[1]] == [], _text(removals)
        assert _evidence(env) == [], "a failed record write must leave nothing authorizable"
        receipt = Path(details["failure_receipt"])
        assert receipt.is_file(), text
        recorded = json.loads(receipt.read_text())
        readback = recorded["destination_readback"]
        assert readback["state"] == "VERIFIED" and readback["sha256"] == expected, _text(recorded)
        assert _baseline_row(env)["state"] == "UNSAVED", _text(_baseline_row(env))
        assert len(env["store"].list_metadata("artifacts")) == artifacts_before + 1, text
        _model_is_fenced(env, "r2-firstkeep-after")
        assert target.is_file() and _object_of(target) == published_object, text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_record_write_failure_rolls_the_publication_back(tmp_path, monkeypatch):
    """Negative: an overwrite the ledger cannot record ends with the previous object."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish_destination(env, env["ref_a"], MAIN_RELATIVE, "r2-writefail-save-one")
        target = env["root"] / MAIN_RELATIVE
        keep_bytes, keep_object = _sha(target), _object_of(target)
        rows_before = _evidence(env)
        _failing_rows(env, monkeypatch)
        env["model_a"].payload = b"must not survive a failed record write"
        two = _daemon_invoke(env, "model.save",
                             {"destination": MAIN_RELATIVE, "overwrite": True,
                              "include_solution": True},
                             request="r2-writefail-save-two", ref=env["ref_a"])
        monkeypatch.undo()
        text = _text(two)
        _rolled_back_publication(env, two, text)
        assert _sha(target) == keep_bytes, text
        assert _object_of(target) == keep_object, text
        assert _evidence(env) == rows_before, text
        _model_is_fenced(env, "r2-writefail-after")
        assert _sha(target) == keep_bytes, text
        assert _evidence(env) == rows_before, text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_commit_record_write_failure_keeps_the_previous_bytes(tmp_path, monkeypatch):
    """Negative: a bridged commit whose record cannot be written republishes nothing.

    The snapshot copy the commit entry makes before its main-file publication stays
    (that is the entry's own pre-existing step), but the main model keeps the bytes it
    had, no new destination record stands, and the commit is reported as failed.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "r2-commitfail-save")
        _configure(env, MAIN_RELATIVE, "r2-commitfail-configure-one")
        env["model_a"].payload = b"first committed bytes"
        one = _commit(env, env["ref_a"], "r2-commitfail-commit-one")
        assert one["success"] is True, _text(one)
        target = env["root"] / MAIN_RELATIVE
        keep_bytes, keep_object = _sha(target), _object_of(target)
        rows_before = _evidence(env)
        _configure(env, MAIN_RELATIVE, "r2-commitfail-configure-two")
        env["model_a"].payload = b"commit that cannot record its publication"
        _failing_rows(env, monkeypatch)
        commit = _commit(env, env["ref_a"], "r2-commitfail-commit-two")
        monkeypatch.undo()
        text = _text(commit)
        assert commit["success"] is False, text
        assert "EXECUTION_STATE_UNKNOWN" in text, text
        assert "SAVE_ACCOUNTING_ROLLED_BACK" in text, text
        assert _sha(target) == keep_bytes, text
        assert _object_of(target) == keep_object, text
        assert _evidence(env) == rows_before, text
        assert zip_member(target) == b"first committed bytes", text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_main_model_path_changed_after_the_check_publishes_nothing(tmp_path, monkeypatch):
    """Negative: the publication may not follow a name the admission never checked."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        import comsol_mcp._tools_snapshot as snapshot_module
        saved = _publish(env, env["ref_a"], "r2-path-swap-save")
        assert saved["data"]["save_target_evidence"] == "WRITTEN", _text(saved)
        admitted = env["root"] / MAIN_RELATIVE
        other = env["root"] / "swapped" / "other.mph"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(mph_bytes(b"another project-local name"))
        _configure(env, MAIN_RELATIVE, "r2-path-swap-configure")
        admitted_state = (_object_of(admitted), _sha(admitted))
        other_state = (_object_of(other), _sha(other))
        staged_before = env["model_a"].counts("saveModelPackage")
        real_read = snapshot_module._read_workflow_state

        def rerouted(*args, **kwargs):
            return dict(real_read(*args, **kwargs), current_main_model_path=str(other))

        monkeypatch.setattr(snapshot_module, "_read_workflow_state", rerouted)
        env["model_a"].payload = b"must be published nowhere"
        result = _commit(env, env["ref_a"], "r2-path-swap-commit")
        monkeypatch.undo()
        text = _text(result)
        assert result["success"] is False, text
        assert result["error"].startswith("TARGET_CHANGED_AFTER_CHECK"), text
        assert (_object_of(admitted), _sha(admitted)) == admitted_state, text
        assert (_object_of(other), _sha(other)) == other_state, text
        assert env["model_a"].counts("saveModelPackage") == staged_before, text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_replaced_destination_during_the_commit_is_refused_before_staging(tmp_path,
                                                                           monkeypatch):
    """Negative: a target that became a different object publishes nothing, not even staged bytes."""
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "r2-object-swap-save")
        target = env["root"] / MAIN_RELATIVE
        _configure(env, MAIN_RELATIVE, "r2-object-swap-configure")
        model = env["model_a"]
        rows_before = _evidence(env)
        staged_before = model.counts("saveModelPackage")
        injected = mph_bytes(b"a different object at the same name")
        real_label = model.label

        def swap_then_label(*args):
            outcome = real_label(*args)
            replacement = target.parent / "swapped-in.mph"
            replacement.write_bytes(injected)
            os.replace(replacement, target)
            return outcome

        monkeypatch.setattr(model, "label", swap_then_label)
        model.payload = b"must not overwrite the new object"
        result = _commit(env, env["ref_a"], "r2-object-swap-commit")
        monkeypatch.undo()
        text = _text(result)
        assert result["success"] is False, text
        assert result["error"].startswith("TARGET_CHANGED_AFTER_CHECK"), text
        assert target.read_bytes() == injected, text
        assert model.counts("saveModelPackage") == staged_before, text
        assert _evidence(env) == rows_before, text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_the_destination_record_set_lands_all_rows_or_none(tmp_path):
    """The store writes a record set in one transaction, never a part of it.

    A reader must not be able to answer a nested project from a half-written set, so the
    three keyed rows of one publication either all land or none does, and a rejected row
    leaves the rows that were already there untouched.
    """
    store = OperationStore(tmp_path / "ledger.sqlite3")
    scope = {"project_id": "p-one", "project_root_identity": "r-one"}
    keys = [
        _save_target_key(**scope, relative_path="main/a.mph", sha256="a" * 64),
        _save_object_key(**scope, device=1, inode=2, sha256="a" * 64),
        _save_publish_key(device=1, inode=2, sha256="a" * 64),
    ]
    store.put_metadata_rows("save_targets",
                            [(key, {"kind": key[:1], "marker": "first"}) for key in keys])
    assert all(store.get_metadata("save_targets", key) is not None for key in keys)
    with pytest.raises(ValueError):
        store.put_metadata_rows("save_targets", [(keys[0], {"marker": "second"}),
                                                 (keys[1],)])
    real_execute = store.db.execute
    attempted = {"count": 0}

    def failing_execute(statement, parameters=None):
        attempted["count"] += 1
        if attempted["count"] == 3:
            raise RuntimeError("simulated write failure inside the transaction")
        if parameters is None:
            return real_execute(statement)
        return real_execute(statement, parameters)

    store.db.execute = failing_execute
    try:
        with pytest.raises(RuntimeError):
            store.put_metadata_rows("save_targets",
                                    [(key, {"marker": "second"}) for key in keys])
    finally:
        store.db.execute = real_execute
    assert attempted["count"] == 3, "the failure came after the first row was written"
    assert [store.get_metadata("save_targets", key)["marker"] for key in keys] == \
        ["first", "first", "first"], "a rejected row may not rewrite part of the set"
    with store.lock:
        assert store.db.execute("SELECT COUNT(*) FROM save_targets").fetchone()[0] == 3
    store.close()


def test_historical_ledger_gains_the_table_without_moving_a_legacy_row(tmp_path):
    """Durable-data compatibility on the extended v1 ledger."""
    import sqlite3
    from comsol_mcp._operation_store import OperationStore
    from tests.test_operation_store_migrations import _make_head_v1_database

    path = tmp_path / "historical-v1.sqlite"
    _make_head_v1_database(path)
    legacy = ("operations", "jobs", "job_events", "sessions", "runtimes", "revisions",
              "artifacts", "checkpoints")

    def rows():
        db = sqlite3.connect(path)
        try:
            return {table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                    for table in legacy}
        finally:
            db.close()

    before = rows()
    store = OperationStore(path)
    try:
        assert store.get_metadata("save_targets", "unused-key") is None
        store.put_metadata("save_targets", "destination-key",
                           {"schema": SAVE_TARGET_EVIDENCE_SCHEMA, "kind": "target",
                            "sha256": "0" * 64})
        assert store.get_metadata("save_targets", "destination-key")["kind"] == "target"
        assert rows() == before, "a legacy ledger row must never move"
    finally:
        store.close()

# ---------------------------------------------------------------------------------
# save4: a managed save is reported only while the destination still reads back as this
# publication.  The faults below are injected in the durable store writes and in the
# file system only; no save-route step and no visible-main lock is replaced or stubbed,
# and every entry stays a public dispatch.
# ---------------------------------------------------------------------------------


def _baseline_row(env, ref=None):
    return env["store"].get_metadata("revisions", _saved_baseline_key(dict(ref or env["ref_a"])))


def _overwrite_save(env, request):
    return _daemon_invoke(env, "model.save",
                          {"destination": MAIN_RELATIVE, "overwrite": True,
                           "include_solution": True},
                          request=request, ref=env["ref_a"])


def _arm_after_baseline_write(env, monkeypatch, surgery):
    """Run one file-system fault right after the save route's saved-baseline write.

    That write is the durable step immediately before the route reads the destination back
    in order to record it, so the fault lands after the publication committed and before
    the destination record is decided.  The write itself is delegated unchanged.
    """
    store = env["store"]
    real = store.put_metadata
    baseline_key = str(_saved_baseline_key(dict(env["ref_a"])))
    state = {"done": False}

    def armed(table, row_key, metadata):
        outcome = real(table, row_key, metadata)
        if not state["done"] and str(table) == "revisions" and str(row_key) == baseline_key:
            state["done"] = True
            surgery()
        return outcome

    monkeypatch.setattr(store, "put_metadata", armed)


def test_changed_bytes_at_the_published_object_are_restored_not_saved(tmp_path, monkeypatch):
    """Negative: a destination that no longer holds these bytes cannot end the call SAVED.

    The file is rewritten in place after the publication committed, so a content digest
    alone would still describe the destination while its bytes no longer do.  The save
    refuses, keeps the reason, adds no destination record, puts the durable saved baseline
    row back to the one this call read, and keeps the content-addressed registration this
    save really made.  It does not claim a clean rollback either: with the destination
    bytes changed, the retained backup is named instead of vouched for.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish_destination(env, env["ref_a"], MAIN_RELATIVE, "s4-changed-save-one")
        target = env["root"] / MAIN_RELATIVE
        keep_bytes, keep_object = _sha(target), _object_of(target)
        rows_before, baseline_before = _evidence(env), _baseline_row(env)
        artifacts_before = len(env["store"].list_metadata("artifacts"))
        _arm_after_baseline_write(
            env, monkeypatch, lambda: target.write_bytes(b"changed after the publication"))
        env["model_a"].payload = b"second save output"
        two = _overwrite_save(env, "s4-changed-save-two")
        monkeypatch.undo()
        text = _text(two)
        assert two["success"] is False, text
        assert two["error"]["code"] != "SAVED", text
        details = two["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["save_stage"] == "target_evidence", text
        assert details["save_target_evidence"] == "REFUSED_TARGET_READBACK_MISMATCH", text
        assert details["destination_side_effect"] == "published_unproven", text
        assert details["partial_change"] is True, text
        assert details["engine_save_calls"] == 1, text
        assert details["baseline_restore_state"] == "restored", text
        assert isinstance(details.get("recovery_path"), str), text
        assert (env["root"] / details["recovery_path"]).is_file(), text
        assert _sha(target) == keep_bytes, "the injected bytes are never reported as published"
        assert _object_of(target) == keep_object, text
        assert _evidence(env) == rows_before, text
        assert _baseline_row(env) == baseline_before, text
        assert len(env["store"].list_metadata("artifacts")) == artifacts_before + 1, text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_equal_bytes_at_an_unproven_object_are_kept_and_never_recorded(tmp_path, monkeypatch):
    """Negative: a replacement object this call cannot prove is never cleaned up.

    A byte-identical replacement lands after the publication, so a content digest alone
    would still match while the file object no longer does.  The route reports the open
    state, keeps that object at the name together with the retained backup it names for
    recovery, adds no destination record, and puts the saved baseline row back.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish_destination(env, env["ref_a"], MAIN_RELATIVE, "s4-swap-save-one")
        target = env["root"] / MAIN_RELATIVE
        published_bytes = hashlib.sha256(mph_bytes(b"second save output")).hexdigest()
        rows_before, baseline_before = _evidence(env), _baseline_row(env)
        swapped = {}

        def swap_equal_bytes():
            staging = target.parent / "s4-injected-equal.mph"
            staging.write_bytes(target.read_bytes())
            swapped["object"] = _object_of(staging)
            os.replace(staging, target)

        _arm_after_baseline_write(env, monkeypatch, swap_equal_bytes)
        env["model_a"].payload = b"second save output"
        two = _overwrite_save(env, "s4-swap-save-two")
        monkeypatch.undo()
        text = _text(two)
        assert two["success"] is False, text
        details = two["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["save_target_evidence"] == "REFUSED_TARGET_IDENTITY_MISMATCH", text
        assert details["destination_side_effect"] == "published_unproven", text
        assert details["partial_change"] is True, text
        assert details["baseline_restore_state"] == "restored", text
        assert isinstance(details.get("recovery_path"), str), text
        assert _object_of(target) == swapped["object"], "the unproven object stays at the name"
        assert _sha(target) == published_bytes, "the replacement stays exactly as it was"
        assert (env["root"] / details["recovery_path"]).is_file(), text
        assert _evidence(env) == rows_before, text
        assert _baseline_row(env) == baseline_before, text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_record_write_failure_after_a_replacement_keeps_every_file(tmp_path, monkeypatch):
    """Negative: the record write may not delete a file whose owner it cannot prove.

    The ledger fails exactly when the destination record set is written, and a different
    object with different bytes stands at the name by then.  Nothing is removed: the
    foreign object stays, the retained backup stays, no row lands, and the saved baseline
    row returns to what this call read.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish_destination(env, env["ref_a"], MAIN_RELATIVE, "s4-storefail-save-one")
        target = env["root"] / MAIN_RELATIVE
        previous_bytes, previous_object = _sha(target), _object_of(target)
        foreign = mph_bytes(b"foreign bytes this call never published")
        rows_before, baseline_before = _evidence(env), _baseline_row(env)
        injected = {}

        def swap_then_fail(table, rows):
            staging = target.parent / "s4-injected-foreign.mph"
            staging.write_bytes(foreign)
            injected["object"] = _object_of(staging)
            os.replace(staging, target)
            raise RuntimeError("simulated ledger write failure after a replacement")

        monkeypatch.setattr(env["store"], "put_metadata_rows", swap_then_fail)
        env["model_a"].payload = b"second save output"
        two = _overwrite_save(env, "s4-storefail-save-two")
        monkeypatch.undo()
        text = _text(two)
        assert two["success"] is False, text
        details = two["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["save_target_evidence"] == "NOT_RECORDED", text
        assert details["destination_side_effect"] == "published_unproven", text
        assert target.read_bytes() == foreign, "a foreign file is never removed by this route"
        assert _object_of(target) == injected["object"], text
        assert isinstance(details.get("recovery_path"), str), text
        backup = env["root"] / details["recovery_path"]
        assert backup.is_file(), text
        assert _sha(backup) == previous_bytes and _object_of(backup) == previous_object,             "the previous object stays intact under the retained name"
        assert _evidence(env) == rows_before, text
        assert _baseline_row(env) == baseline_before, text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_first_publication_is_never_withdrawn_by_name(tmp_path, monkeypatch):
    """Negative: no removal is attempted at all, so a replacement is safe by construction.

    The rejected round tried to make the withdrawal conditional on the published object.  That
    condition is not decidable across a separate unlink, so the route keeps whatever stands at
    the destination and reports that it withdrew nothing.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        target = env["root"] / MAIN_RELATIVE
        swapped = {}

        def swap_equal_bytes():
            staging = target.parent / "s4-injected-first.mph"
            staging.write_bytes(target.read_bytes())
            swapped["object"] = _object_of(staging)
            os.replace(staging, target)

        _arm_after_baseline_write(env, monkeypatch, swap_equal_bytes)
        one = _daemon_invoke(env, "model.save",
                             {"destination": MAIN_RELATIVE, "overwrite": False,
                              "include_solution": True},
                             request="s4-first-swap-save", ref=env["ref_a"])
        monkeypatch.undo()
        text = _text(one)
        assert one["success"] is False, text
        details = one["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["save_target_evidence"] == "REFUSED_TARGET_IDENTITY_MISMATCH", text
        assert details["undo"] == "not_attempted_first_publication", text
        assert details["file_restored"] is False, text
        assert details["baseline_restore_state"] == "restored", text
        assert target.is_file() and _object_of(target) == swapped["object"], text
        assert _evidence(env) == [], _text(_evidence(env))
        assert _baseline_row(env)["state"] == "UNSAVED", _text(_baseline_row(env))
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_target_that_disappeared_after_admission_publishes_nothing(tmp_path, monkeypatch):
    """Negative: existence is part of what the commit admission checked.

    Removing the persisted name between the admission and the publication would otherwise
    turn an overwrite into a new-file publication, which carries different guarantees and
    skips the old-object check entirely.  The publication refuses and does not re-create
    the name it was not told to create.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "s4-vanish-save")
        target = env["root"] / MAIN_RELATIVE
        _configure(env, MAIN_RELATIVE, "s4-vanish-configure")
        model = env["model_a"]
        rows_before, baseline_before = _evidence(env), _baseline_row(env)
        staged_before = model.counts("saveModelPackage")
        real_label = model.label

        def remove_after_label(*args):
            outcome = real_label(*args)
            if args:
                # Only the commit's own label write is the moment between the admission
                # and the publication; label() with no arguments is a read.
                target.unlink()
            return outcome

        monkeypatch.setattr(model, "label", remove_after_label)
        model.payload = b"must not create a destination"
        result = _commit(env, env["ref_a"], "s4-vanish-commit")
        monkeypatch.undo()
        text = _text(result)
        assert result["success"] is False, text
        assert result["error"].startswith("TARGET_CHANGED_AFTER_CHECK"), text
        assert not target.exists(), "the publication may not create the name it refused"
        assert model.counts("saveModelPackage") == staged_before, text
        assert _evidence(env) == rows_before, text
        assert _baseline_row(env) == baseline_before, text
        _no_commit(env)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_second_commit_without_releasing_the_lock_stops_before_any_work(tmp_path, monkeypatch):
    """Negative control: the bridged commit stays behind the strict visible-main lock.

    A successful commit leaves the workflow locked.  The next commit must be refused by
    that lock before the snapshot copy, the label write, the engine save, the destination
    record and the workflow advance, so the bridge adds no way around the existing guard.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "s4-lock-save")
        _configure(env, MAIN_RELATIVE, "s4-lock-configure")
        one = _commit(env, env["ref_a"], "s4-lock-commit-one")
        assert one["success"] is True, _text(one)
        model = env["model_a"]
        target = env["root"] / MAIN_RELATIVE
        target_state = (_object_of(target), _sha(target))
        snaps = sorted(path.name for path in (env["root"] / "snapshot-tree").glob("*.mph"))
        rows = _evidence(env)
        with project_workflow_state_scope(env["root"]):
            committed = _read_workflow_state()
        # label() with no arguments is a read the status path performs, so the two writes
        # the commit entry can make are the ones this control holds still.
        counts = (model.counts("raw_save"), model.counts("saveModelPackage"))
        model.payload = b"must not be published"
        second = _commit(env, env["ref_a"], "s4-lock-commit-two")
        text = _text(second)
        assert second["success"] is False, text
        assert "visible_main_locked=true" in text and "guard_level=strict" in text, text
        assert (model.counts("raw_save"), model.counts("saveModelPackage")) == counts, text
        assert sorted(path.name for path in
                      (env["root"] / "snapshot-tree").glob("*.mph")) == snaps, text
        assert _evidence(env) == rows, text
        assert (_object_of(target), _sha(target)) == target_state, text
        with project_workflow_state_scope(env["root"]):
            after = _read_workflow_state()
        assert after["last_commit_at"] == committed["last_commit_at"], text
        assert after["last_action"] == committed["last_action"], text
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_publication_failure_publishes_only_codes_not_private_paths(tmp_path, monkeypatch):
    """The commit entry reports a failed publication by code, never by route internals.

    A legacy tool callback failure is published as its message, and that message also
    lands in the durable operation record, so a failure text naming host-private staging
    must not travel.  The codes stay, because they are the judgement.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish(env, env["ref_a"], "s4-privacy-save")
        _configure(env, MAIN_RELATIVE, "s4-privacy-configure")
        sentinel = "/private/tmp/s4-SENTINEL-4f9b/staging/model.mph"

        def leaking_save(worker, model_tag, arguments):
            raise ExecutionContractError(
                "MAIN_PUBLICATION_UNPROVEN",
                f"simulated route failure referencing {sentinel}",
                stage="post_dispatch", safe_retry=False,
                details={"engine_save_calls": 1, "staged_path": sentinel,
                         "accounting_code": "SAVE_ACCOUNTING_FAILED"})

        monkeypatch.setattr(g3_module, "save_model", leaking_save)
        result = _commit(env, env["ref_a"], "s4-privacy-commit")
        monkeypatch.undo()
        text = _text(result)
        assert result["success"] is False, text
        assert "MAIN_PUBLICATION_UNPROVEN" in text, text
        assert "SAVE_ACCOUNTING_FAILED" in text, text
        assert "SENTINEL" not in text, text
        record = env["store"].get_operation(str(result["execution"]["operation_id"]))
        assert isinstance(record, dict), _text(record)
        assert "SENTINEL" not in _text(record), _text(record)
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_sibling_project_reusing_identical_output_bytes_is_refused_blindly(tmp_path,
                                                                            monkeypatch):
    """Negative control for the global registration gate: equal output bytes are no licence.

    Project A saved these exact bytes.  Project B, admitted through its own root, produces
    the same bytes and is refused before its destination name is created, without learning
    anything about A: not its project, not its root, not its records.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        shared = b"byte-identical output produced by two different projects"
        env["model_a"].payload = shared
        saved_a = _publish(env, env["ref_a"], "s4-output-save-a")
        assert saved_a["data"]["save_target_evidence"] == "WRITTEN", _text(saved_a)
        other_project, other_root = _daemon_project(env, "other-workspace", "s4-output-project-b")
        (other_root / "main").mkdir(parents=True, exist_ok=True)
        ref_b = _daemon_bind(env, "b", other_project)
        model_b = env["worker"].models["b"]
        model_b.payload = shared
        own_digest = _sha(env["root"] / MAIN_RELATIVE)
        calls = _foreign_authorizer_guard(env, other_project)
        seen, _recorder = _watch(env, monkeypatch)
        mark = (len(seen["metadata"]), len(seen["scoped"]))
        refused = _daemon_invoke(env, "model.save",
                                 {"destination": MAIN_RELATIVE, "overwrite": False,
                                  "include_solution": True},
                                 request="s4-output-save-b", ref=ref_b, project=other_project)
        monkeypatch.undo()
        text = _text(refused)
        assert refused["success"] is False, text
        assert "ARTIFACT_REGISTRATION_CONFLICT" in text, text
        assert not (other_root / MAIN_RELATIVE).exists(), text
        assert _scope_of(env, other_project) == [], _text(_evidence(env))
        assert env["project_id"] not in text, text
        assert str(env["root"]) not in text, text
        assert _foreign_projects(calls, other_project) == [], text
        assert seen["listed"] == [], _text(seen["listed"])
        _only_own_ledger_reads(seen["metadata"][mark[0]:], ref_b, own_digests={own_digest})
        assert all(scope.get("project_id") == str(other_project)
                   for _id, scope in seen["scoped"][mark[1]:]), _text(seen["scoped"][mark[1]:])
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_the_batch_row_write_is_limited_to_the_save_target_table(tmp_path):
    """Negative: a batch write must not become a way around another table's own rules."""
    store = OperationStore(tmp_path / "ledger.sqlite3")
    try:
        for table in ("artifacts", "revisions", "checkpoints", "sessions", "runtimes"):
            with pytest.raises(ValueError):
                store.put_metadata_rows(table, [("any-key", {"marker": "bypass attempt"})])
        key = _save_target_key(project_id="p-one", project_root_identity="r-one",
                               relative_path="main/a.mph", sha256="a" * 64)
        store.put_metadata_rows("save_targets", [(key, {"kind": "target", "marker": "kept"})])
        assert store.get_metadata("save_targets", key)["marker"] == "kept"
    finally:
        store.close()



def _watch_removal_calls(monkeypatch):
    """Record every name-level removal the save route asks the OS to perform.

    Only unlink and remove are wrapped, because those are the calls that destroy a name, and
    the artifact store's capability probes rely on the remaining os callables being the
    interpreter's own.  The record is the guard on the claim that this route never withdraws
    a destination whose ownership it cannot prove.
    """
    calls = []
    for name in ("unlink", "remove"):
        real = getattr(os, name)

        def spy(*args, _name=name, _real=real, **kwargs):
            calls.append((_name, " ".join(str(arg) for arg in args)))
            return _real(*args, **kwargs)

        monkeypatch.setattr(g3_module.os, name, spy)
    return calls


def test_a_late_replacement_in_the_withdrawal_window_survives(tmp_path, monkeypatch):
    """Negative control for the window the rejected round left open.

    A replacement is offered twice: once just before the destination record write fails, and
    once to the hashing step the rejected withdrawal used between its own checks and its
    unlink.  Nothing reaches that step now, no removal is ever asked for the destination, and
    the object standing at the name keeps both its bytes and its identity.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        (env["root"] / "out").mkdir(parents=True, exist_ok=True)
        target = env["root"] / "out" / "first.mph"
        foreign = mph_bytes(b"foreign bytes this call never published")
        removals = _watch_removal_calls(monkeypatch)
        window = {"hash_calls": 0, "object": None}
        real_hash = g3_module._hash_named_in_directory

        def hash_then_replace(directory_fd, name):
            window["hash_calls"] += 1
            outcome = real_hash(directory_fd, name)
            if target.is_file() and window["object"] is None:
                staging = target.parent / "late-replacement.mph"
                staging.write_bytes(target.read_bytes())
                window["object"] = _object_of(staging)
                os.replace(staging, target)
            return outcome

        monkeypatch.setattr(g3_module, "_hash_named_in_directory", hash_then_replace)

        def replace_then_fail(table, rows):
            staging = target.parent / "store-boundary-replacement.mph"
            staging.write_bytes(foreign)
            window["object"] = _object_of(staging)
            os.replace(staging, target)
            raise RuntimeError("simulated ledger write failure after a replacement")

        monkeypatch.setattr(env["store"], "put_metadata_rows", replace_then_fail)
        env["model_a"].payload = b"first publication at a new name"
        result = _daemon_invoke(env, "model.save",
                                {"destination": "out/first.mph", "overwrite": False,
                                 "include_solution": True},
                                request="s5-window-save", ref=env["ref_a"])
        monkeypatch.undo()
        text = _text(result)
        assert result["success"] is False, text
        details = result["error"]["details"]
        assert details["undo"] == "not_attempted_first_publication", text
        assert details["save_target_evidence"] == "NOT_RECORDED", text
        assert details["destination_side_effect"] == "published_unproven", text
        assert window["hash_calls"] == 0, "the withdrawal step must never be reached"
        assert [call for call in removals if str(target) in call[1]] == [], _text(removals)
        assert target.is_file() and target.read_bytes() == foreign, text
        assert _object_of(target) == window["object"], text
        assert _evidence(env) == [], _text(_evidence(env))
    finally:
        _restore_server_globals(env)
        env["daemon"].close()


def test_a_restored_destination_with_a_failed_baseline_is_no_clean_rollback(tmp_path, monkeypatch):
    """Negative: recovering the file alone is not a complete rollback.

    The destination record cannot be written, the destination is exchanged back, and the
    ledger now also refuses the saved-baseline restore.  The route reports a partial change
    that names the failed ledger write rather than a clean rollback; the recovered object
    stays at the name, no destination row lands, and the ledger is shown holding the row this
    call advanced instead of pretending it came back.
    """
    env = _daemon_lane(tmp_path, monkeypatch)
    try:
        _publish_destination(env, env["ref_a"], MAIN_RELATIVE, "s5-double-save-one")
        target = env["root"] / MAIN_RELATIVE
        keep_bytes, keep_object = _sha(target), _object_of(target)
        rows_before, baseline_before = _evidence(env), _baseline_row(env)
        baseline_key = str(_saved_baseline_key(dict(env["ref_a"])))
        store = env["store"]
        real_put = store.put_metadata
        state = {"writes": 0}

        def failing_restore(table, key, metadata):
            if str(table) == "revisions" and str(key) == baseline_key:
                state["writes"] += 1
                if state["writes"] >= 2:
                    raise RuntimeError("simulated ledger failure during the baseline restore")
            return real_put(table, key, metadata)

        monkeypatch.setattr(store, "put_metadata", failing_restore)

        def failing_rows(table, rows):
            raise RuntimeError("simulated record write failure")

        monkeypatch.setattr(store, "put_metadata_rows", failing_rows)
        env["model_a"].payload = b"second save that cannot be recorded"
        two = _overwrite_save(env, "s5-double-save-two")
        monkeypatch.undo()
        text = _text(two)
        assert two["success"] is False, text
        details = two["error"]["details"]
        assert details["accounting_code"] == "SAVE_ACCOUNTING_FAILED", text
        assert details["file_restored"] is True, text
        assert details["undo"] == "registered_target_exchanged_back", text
        assert details["baseline_restore_state"].startswith("failed"), text
        assert details["partial_change"] is True, text
        assert details["destination_side_effect"] == "destination_restored_baseline_unproven", text
        assert "recovery_path" not in details, _text(details)
        assert _sha(target) == keep_bytes and _object_of(target) == keep_object, text
        assert _evidence(env) == rows_before, text
        assert _baseline_row(env) != baseline_before, "the ledger kept the row this call advanced"
        assert _baseline_row(env)["state"] == "SAVED", _text(_baseline_row(env))
    finally:
        _restore_server_globals(env)
        env["daemon"].close()
