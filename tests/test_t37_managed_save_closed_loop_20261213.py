"""T37: a managed public save_model must reach the real G3 model.save route.

Every case enters through ManagedBackend.invoke, i.e. the same legacy fallback
dispatch the control daemon uses, so the production admission gates, the
ExecutionService write ticket, the durable OperationStore, the ArtifactStore
registration and the real G3 model.save implementation run together.  Only the
Worker is a synthetic double: no COMSOL engine, no user model, no Windows
kernel route.  Software evidence only, and the receipts asserted here are the
ones the route itself writes (published bytes, content-addressed artifact row,
saved-state baseline row, ledger revision).

The visible-main-lock controls never stub the guard away: the strict lock is set
by the real production commit_current_main_model dispatch, and the save under
test goes through the same ManagedBackend.invoke entry the control daemon uses.
The path-shape controls assert that a non-string path is refused before any
engine call even when the live model path is itself a registered, authorized
overwrite target, so an invalid argument can never be downgraded into an
in-place save.  The save4 controls add the blank-versus-empty distinction: only
an omitted argument or the exact empty string is the agreed no-path spelling,
while a whitespace-only argument and an explicit argument that normalizes to no
path component are both refused before any engine call, including while a strict
visible-main lock covers a registered live path, where the agreed empty string
still performs the in-place save that was always authorized.

G2 isolation is emptied for these software-only runs, mirroring the established
offline pattern (tests/test_function_evaluate_contract.py and others set
_g3_ops.REQUIRES_ISOLATION to an empty frozenset); owned-server isolation
remains native-verified evidence elsewhere.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import zipfile

import pytest

from comsol_mcp import _g3_ops
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import (
    ExecutionContractError,
    SessionLedger,
    canonical_request_hash,
    model_ref_from_mapping,
)
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._g3_managed_models import MODEL_SAVED_BASELINE_SCHEMA, _saved_baseline_key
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

PROJECT = "project-t37-s2"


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
    """Worker-shaped handle recording every engine call by kind."""

    def __init__(self, tag: str, *, file_path: str = "/server/source.mph"):
        self._tag = tag
        self._label = tag
        self._path = file_path
        self.payload = b"model bytes v1"
        self.engine_error = ""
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

    # The legacy raw save surface.  A managed save_model must never reach it.
    def save(self, target, *flags):
        self.calls.append(("raw_save", (str(target),)))
        if self.engine_error:
            raise RuntimeError(self.engine_error)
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

    def remove(self, tag):
        del self.worker.models[tag]


class FakeWorker:
    generation = 1

    def __init__(self, *, model_path: str = "/server/source.mph"):
        self.models = {"m": FakeModelJava("m", file_path=model_path)}
        self.instance_id = "worker-t37-s2"
        self.worker_generation = 1
        self._client = FakeClient(self)
        self._active_operation_id = ""

    def client(self):
        return self._client

    @contextmanager
    def operation_context(self, operation_id, on_request_event=None):
        previous = self._active_operation_id
        self._active_operation_id = operation_id
        try:
            yield
        finally:
            self._active_operation_id = previous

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


@contextmanager
def _lane_environment(tmp_path, *, model_path: str = "/server/source.mph"):
    """Real backend invoke + real stores + synthetic Worker, one project root."""
    root = tmp_path / "project"
    root.mkdir()
    worker = FakeWorker(model_path=model_path)
    store = OperationStore(tmp_path / "operations.sqlite3")
    service = ExecutionService(
        SessionLedger("t37-s2-session", "t37-s2-server",
                      permissions={"inspect", "project_write", "compute"}),
        worker, project_root=root)
    backend = ManagedBackend(tmp_path / "home", store, service=service,
                             worker=worker, project_root=root)
    backend.endpoint_key = "127.0.0.1:2039"
    ref = service.bind_model("m", ownership="mcp_owned")["execution"]["model_ref"]
    backend._bind_model_project(ref, PROJECT)
    # The durable attribution row that model_project_binding reads is written by
    # the backend's own persist path, exactly as in production dispatch.
    backend.worker_identity = {"worker_instance_id": worker.instance_id,
                               "runtime_id": worker.instance_id, "connection_epoch": 1}
    backend.persist()
    assert backend.model_project_binding(ref)["attribution"] == "PROJECT_BOUND"
    previous = (srv._client, srv._client_connected, srv._current_model,
                srv._current_model_path, srv._current_model_origin)
    srv._client = worker.client()
    srv._client_connected = True
    try:
        yield {"root": root, "store": store, "service": service, "tmp": tmp_path,
               "backend": backend, "worker": worker, "ref": ref,
               "model": worker.models["m"]}
    finally:
        (srv._client, srv._client_connected, srv._current_model,
         srv._current_model_path, srv._current_model_origin) = previous
        store.close()
        backend.close()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    with _lane_environment(tmp_path) as environment:
        yield environment


def _set_main_identity(lane, path: str) -> None:
    """Point the synthetic model at one project path and re-observe it.

    reconcile() is the production readback path: after the (test-side) model
    path changes, the ledger re-reads the Worker fingerprint instead of being
    hand-edited.
    """
    lane["model"]._path = str(path)
    lane["service"].reconcile(model_ref_from_mapping(dict(lane["ref"])))


def _session_context(lane):
    config = SessionRuntimeConfig("fixture", "6.4.0.293", lane["tmp"],
                                  lane["tmp"] / "NOT_EXECUTED-java",
                                  (lane["tmp"] / "NOT_LOADED.jar",),
                                  lane["tmp"], lane["tmp"])
    ctx = SessionRuntimeContext(PROJECT, "t37-s2-session", lane["root"], config,
                                SessionEndpointIdentity("127.0.0.1", 2039, 1),
                                backend=lane["backend"],
                                worker_instance_id=lane["worker"].instance_id,
                                worker=lane["worker"], service=lane["service"],
                                client=lane["worker"].client(), client_connected=True)
    ctx.current_model = lane["model"]
    return ctx


def _revision(lane) -> int:
    return lane["service"].ledger.revision(model_ref_from_mapping(dict(lane["ref"])))


def _invoke(lane, operation: str, arguments: dict, *, request: str,
            bound: bool = True, project: str | None = PROJECT, cas: bool = True,
            model_ref=None, persist_save=False):
    execution = {"request_id": request, "idempotency_key": request,
                 "session_id": lane["service"].ledger.session_id}
    if bound:
        execution["model_ref"] = dict(lane["ref"]) if model_ref is None else dict(model_ref)
        if cas:
            execution["expected_revision"] = _revision(lane)
    if project is not None:
        execution["project_id"] = project
    def invoke(operation_id):
        with lane["backend"].project_root_scope(lane["root"]):
            return lane["backend"].invoke(operation, arguments, execution, operation_id, None)

    if not persist_save:
        return invoke(request)
    assert operation == "save_model"
    db = lane["store"]
    digest = canonical_request_hash(operation, arguments, execution.get("model_ref"),
                                    execution.get("expected_revision"), project_id=project,
                                    session_id=execution["session_id"])
    record, reused = db.begin(request_id=request, idempotency_key=request, request_hash=digest,
                              operation=operation, metadata={"operation": operation,
                              "arguments": arguments, "execution": execution})
    assert not reused
    oid = record["operation_id"]

    def finish(reply):
        reply.setdefault("execution", {}).update({k: record[k] for k in
            ("request_id", "operation_id", "request_hash", "idempotency_key", "job_id")})
        error = reply.get("error") or {}
        unknown = (error.get("code") in {"EXECUTION_STATE_UNKNOWN", "UNKNOWN", "SAVED_STATE_UNKNOWN"}
                   or any(part.get(k) for part in (reply, reply.get("data") or {})
                          for k in ("execution_state_unknown", "cleanup_failed")))
        status = "UNKNOWN" if unknown else ("SUCCEEDED" if reply["success"] else "FAILED")
        accepted = db.finish(oid, status=status, result=reply)
        assert accepted == (True, status)

    try:
        result = invoke(oid)
    except ExecutionContractError as exc:
        finish(ControlDaemon._exception(exc))
        raise
    finish(result)
    return result


def _save(lane, *, path=None, request: str, **kwargs):
    return _invoke(lane, "save_model", {} if path is None else {"path": path},
                   request=request, persist_save=True, **kwargs)


def _text(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _artifact_rows(store) -> list:
    return [row for row in store.list_metadata("artifacts")]


def _saved_baseline(lane):
    return lane["store"].get_metadata(
        "revisions", _saved_baseline_key(model_ref_from_mapping(dict(lane["ref"])).as_dict()))


def test_new_destination_save_runs_real_g3_route(lane):
    (lane["root"] / "out").mkdir()
    before_revision = _revision(lane)
    result = _save(lane, path="out/main.mph", request="t37-s2-new")
    assert result["success"] is True, _text(result)
    target = lane["root"] / "out" / "main.mph"
    assert zip_member(target) == b"model bytes v1"
    sha = hashlib.sha256(target.read_bytes()).hexdigest()
    data = result["data"]
    assert data["saved_path"] == str(target)
    assert data["artifact_id"] == sha
    assert data["sha256"] == sha
    assert data["status"] == "SAVED"
    row = lane["store"].get_metadata("artifacts", sha)
    assert row is not None, "the managed save must leave a durable saved_model row"
    assert row["schema_version"] == 2
    assert row["role"] == "saved_model"
    assert row["project_id"] == PROJECT
    assert row["provenance"]["source_project_relative_path"] == "out/main.mph"
    baseline = _saved_baseline(lane)
    assert baseline["schema"] == MODEL_SAVED_BASELINE_SCHEMA
    assert baseline["state"] == "SAVED"
    assert baseline["artifact_id"] == sha
    assert lane["model"].counts("saveModelPackage") == 1
    assert lane["model"].counts("raw_save") == 0, "managed save_model must not reach the raw save surface"
    assert _revision(lane) == before_revision + 1, "the route's own revision accounting must advance"


def test_saved_model_row_survives_the_invocation_tail(lane):
    (lane["root"] / "out").mkdir()
    result = _save(lane, path="out/keep.mph", request="t37-s2-row")
    assert result["success"] is True, _text(result)
    sha = result["data"]["artifact_id"]
    row = lane["store"].get_metadata("artifacts", sha)
    # The legacy thin artifact row shares the digest key; writing it afterwards
    # would erase the role, project scope and provenance that later authorized
    # overwrites depend on.
    assert row.get("role") == "saved_model", _text(row)
    assert row.get("schema_version") == 2, _text(row)
    assert row.get("provenance", {}).get("source_project_relative_path") == "out/keep.mph"
    same = [item for item in _artifact_rows(lane["store"]) if item.get("sha256") == sha]
    assert len(same) == 1, _text(same)


def test_repeated_saves_to_one_target_stay_authorized(lane):
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "loop.mph"
    digests = []
    for index, payload in enumerate((b"loop v1", b"loop v2", b"loop v3"), start=1):
        lane["model"].payload = payload
        result = _save(lane, path="out/loop.mph", request="t37-s2-loop-" + str(index))
        assert result["success"] is True, _text(result)
        assert result["data"]["overwrite"] is (index > 1), _text(result)
        assert zip_member(target) == payload
        digests.append(result["data"]["artifact_id"])
    assert len(set(digests)) == 3
    for digest in digests:
        row = lane["store"].get_metadata("artifacts", digest)
        assert row is not None and row["role"] == "saved_model", digest
        assert row["provenance"]["source_project_relative_path"] == "out/loop.mph"
    baseline = _saved_baseline(lane)
    assert baseline["artifact_id"] == digests[-1]
    assert lane["model"].counts("raw_save") == 0
    assert lane["model"].counts("saveModelPackage") == 3


def test_direct_backend_missing_project_envelope_uses_durable_attribution(lane):
    """Direct-backend sample only.

    The public control plane refuses a save_model whose envelope carries no
    project_id and opens no project root scope for it, so this success is a
    property of the backend lane (whose test-supplied root scope is already
    open), not evidence that the public entry accepts the same shape.  The
    public route's own refusal is asserted separately in
    test_public_daemon_refuses_non_string_path_and_missing_project.
    """
    (lane["root"] / "out").mkdir()
    result = _save(lane, path="out/attributed.mph", request="t37-s2-attrib", project=None)
    assert result["success"] is True, _text(result)
    sha = result["data"]["artifact_id"]
    row = lane["store"].get_metadata("artifacts", sha)
    assert row["project_id"] == PROJECT, "the project id comes from the durable server-side attribution"
    assert row["provenance"]["source_project_relative_path"] == "out/attributed.mph"
    assert lane["model"].counts("raw_save") == 0


def test_wrong_project_envelope_refused_before_engine(lane):
    target = lane["root"] / "out" / "other.mph"
    target.parent.mkdir()
    competitor = mph_bytes(b"another project file")
    target.write_bytes(competitor)
    with pytest.raises(ExecutionContractError) as refused:
        _save(lane, path="out/other.mph", request="t37-s2-wrongproj", project="project-other")
    assert refused.value.code == "PROJECT_IDENTITY_MISMATCH"
    assert refused.value.stage == "pre_dispatch"
    assert target.read_bytes() == competitor
    assert lane["model"].counts("saveModelPackage") == 0
    assert lane["model"].counts("raw_save") == 0


def test_unbound_request_refused_without_side_effect(lane):
    (lane["root"] / "out").mkdir()
    srv._current_model = None
    with pytest.raises(ExecutionContractError) as refused:
        _save(lane, path="out/unbound.mph", request="t37-s2-unbound", bound=False)
    assert refused.value.code == "MODEL_IDENTITY_REQUIRED"
    assert refused.value.stage == "pre_dispatch"
    assert not (lane["root"] / "out" / "unbound.mph").exists()
    assert lane["model"].counts("raw_save") == 0
    assert lane["model"].counts("saveModelPackage") == 0


def test_missing_cas_uses_trusted_ledger_revision(lane):
    (lane["root"] / "out").mkdir()
    before_revision = _revision(lane)
    result = _save(lane, path="out/nocas.mph", request="t37-s2-nocas", cas=False)
    assert result["success"] is True, _text(result)
    assert result["data"]["source_revision"] == before_revision
    assert lane["model"].counts("raw_save") == 0
    assert _revision(lane) == before_revision + 1
    row = lane["store"].get_metadata("artifacts", result["data"]["artifact_id"])
    assert row["role"] == "saved_model"


def test_dirty_model_is_refused_before_engine(lane):
    (lane["root"] / "out").mkdir()
    state = lane["service"].ledger._state_for(model_ref_from_mapping(dict(lane["ref"])))
    state.dirty = True
    with pytest.raises(ExecutionContractError) as refused:
        _save(lane, path="out/dirty.mph", request="t37-s2-dirty", cas=False)
    assert refused.value.code == "REVISION_CONFLICT"
    assert not (lane["root"] / "out" / "dirty.mph").exists()
    assert lane["model"].counts("raw_save") == 0
    assert lane["model"].counts("saveModelPackage") == 0


def test_unregistered_existing_target_kept_byte_identical(lane):
    target = lane["root"] / "out" / "foreign.mph"
    target.parent.mkdir()
    competitor = mph_bytes(b"someone elses file")
    target.write_bytes(competitor)
    result = _save(lane, path="out/foreign.mph", request="t37-s2-foreign")
    assert result["success"] is False, _text(result)
    assert target.read_bytes() == competitor
    assert lane["model"].counts("saveModelPackage") == 0
    assert lane["model"].counts("raw_save") == 0
    assert "OVERWRITE_UNSAFE" in _text(result)
    assert "saved_path" not in _text(result), "a refused save may not report a destination"


def test_destination_outside_admitted_root_refused_before_engine(lane):
    outside = lane["tmp"] / "escape.mph"
    with pytest.raises(ExecutionContractError) as refused:
        _save(lane, path=str(outside), request="t37-s2-escape")
    assert refused.value.code == "PERMISSION_DENIED"
    assert not outside.exists()
    assert lane["model"].counts("raw_save") == 0
    assert lane["model"].counts("saveModelPackage") == 0


def test_unknown_argument_refused_before_engine(lane):
    (lane["root"] / "out").mkdir()
    with pytest.raises(ExecutionContractError) as refused:
        _invoke(lane, "save_model", {"path": "out/x.mph", "overwrite": True},
                request="t37-s2-unknown-arg")
    assert refused.value.code == "INVALID_REQUEST"
    assert refused.value.stage == "pre_dispatch"
    assert not (lane["root"] / "out" / "x.mph").exists()
    assert lane["model"].counts("raw_save") == 0


def test_engine_failure_keeps_original_failure_without_destination(lane):
    (lane["root"] / "out").mkdir()
    lane["model"].engine_error = "synthetic engine refusal"
    outcome = {}
    try:
        outcome["result"] = _save(lane, path="out/fail.mph", request="t37-s2-engfail")
    except ExecutionContractError as exc:
        outcome["error"] = {"code": exc.code, "stage": exc.stage, "details": exc.details}
    text = _text(outcome)
    assert not (lane["root"] / "out" / "fail.mph").exists(), text
    if "result" in outcome:
        assert outcome["result"]["success"] is False, text
    assert lane["model"].counts("saveModelPackage") == 1, text
    assert lane["model"].counts("raw_save") == 0, text
    assert "saved_path" not in text, "a failed save may not project a published destination"
    assert not [row for row in _artifact_rows(lane["store"]) if row.get("role") == "saved_model"], text


def test_pathless_save_in_place_stays_authorized(lane):
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "live.mph"
    # First publish through the managed route so the in-place overwrite is a
    # registered saved_model target, then save without any path argument.
    _set_main_identity(lane, target)
    first = _save(lane, path="out/live.mph", request="t37-s2-inplace-1")
    assert first["success"] is True, _text(first)
    lane["model"].payload = b"in place v2"
    second = _save(lane, path=None, request="t37-s2-inplace-2")
    assert second["success"] is True, _text(second)
    assert second["data"]["overwrite"] is True
    assert second["data"]["saved_path"] == str(target)
    assert zip_member(target) == b"in place v2"
    row = lane["store"].get_metadata("artifacts", second["data"]["artifact_id"])
    assert row["role"] == "saved_model"
    assert row["provenance"]["source_project_relative_path"] == "out/live.mph"
    assert lane["model"].counts("raw_save") == 0


def test_pathless_live_path_outside_root_refused_without_write(lane):
    outside = lane["tmp"] / "outside" / "model.mph"
    outside.parent.mkdir()
    original = mph_bytes(b"original server-side bytes")
    outside.write_bytes(original)
    _set_main_identity(lane, outside)
    with pytest.raises(ExecutionContractError) as refused:
        _save(lane, path=None, request="t37-s2-outside")
    assert refused.value.code == "PERMISSION_DENIED"
    assert refused.value.stage == "pre_dispatch"
    assert outside.read_bytes() == original, "the baseline lane wrote the file before failing"
    assert lane["model"].counts("raw_save") == 0
    assert lane["model"].counts("saveModelPackage") == 0


def test_snapshot_entry_keeps_baseline_route_under_managed_session(lane):
    ctx = _session_context(lane)
    # The synthetic model really is the configured visible main model, so the
    # baseline visible-main identity guard stays satisfied.
    _set_main_identity(lane, lane["root"] / "main" / "main_model.mph")
    with use_session_context(ctx):
        configured = _invoke(lane, "configure_single_main_workflow",
                             {"current_main_model_path": "main/main_model.mph",
                              "snapshot_dir": "snapshot-tree"},
                             request="t37-s2-configure-snap", bound=False)
        assert configured["success"] is True, _text(configured)
        result = _invoke(lane, "save_main_model_snapshot", {"snapshot_label": "keep"},
                         request="t37-s2-snapshot")
    assert result["success"] is True, _text(result)
    snaps = sorted((lane["root"] / "snapshot-tree").glob("*.mph"))
    assert len(snaps) == 1, _text(result)
    assert zip_member(snaps[0]) == b"model bytes v1"
    # Baseline behaviour is preserved: this entry keeps its own documented copy
    # route.  It is neither blocked nor silently turned into a managed save.
    assert lane["model"].counts("raw_save") == 1, _text(result)
    assert lane["model"].counts("saveModelPackage") == 0
    assert not [row for row in _artifact_rows(lane["store"]) if row.get("role") == "saved_model"], _text(result)


def test_commit_entry_publishes_its_main_file_through_the_safe_route(lane):
    """This round's decision changes what this entry's main write is.

    An earlier round pinned the commit entry to its baseline raw route, to prove the
    save bridge neither blocked it nor silently rewrote it.  That expectation is now
    deliberately replaced: the managed commit's main-file publication is bridged into
    the existing safe publication route.  The entry is still not blocked, still writes
    the same bytes at the same persisted target, and still makes its own snapshot copy
    with a raw save; what is added is the registration and destination record that make
    its output provable afterwards.
    """
    ctx = _session_context(lane)
    main = lane["root"] / "main" / "main_model.mph"
    _set_main_identity(lane, main)
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_bytes(mph_bytes(b"stale main model"))
    with use_session_context(ctx):
        configured = _invoke(lane, "configure_single_main_workflow",
                             {"current_main_model_path": "main/main_model.mph",
                              "snapshot_dir": "snapshot-tree"},
                             request="t37-s2-configure-commit", bound=False)
        assert configured["success"] is True, _text(configured)
        result = _invoke(lane, "commit_current_main_model", {"snapshot_label": "update"},
                         request="t37-s2-commit")
    assert result["success"] is True, _text(result)
    assert zip_member(main) == b"model bytes v1"
    assert sorted((lane["root"] / "snapshot-tree").glob("*.mph")), _text(result)
    assert lane["model"].counts("raw_save") == 1, _text(result)
    assert lane["model"].counts("saveModelPackage") == 1, _text(result)
    publication = result["data"]["main_publication"]
    assert publication["status"] == "SAVED", _text(result)
    assert publication["save_target_evidence"] == "WRITTEN", _text(result)
    registered = [row["sha256"] for row in _artifact_rows(lane["store"])
                  if row.get("role") == "saved_model"]
    assert registered == [publication["sha256"]], _text(registered)


def test_public_daemon_dispatch_saves_and_refuses_with_real_receipts(tmp_path, monkeypatch):
    """Public control-plane route: ControlDaemon.dispatch -> backend.invoke.

    The admitted project root here comes from the daemon's own project record
    workspace binding, not from a test-supplied scope, so the save runs exactly
    the production identity chain: project record, workspace binding, ledger
    ModelRef, durable attribution, G3 model.save, durable registration row.
    """
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    workspace = tmp_path / "workspace"
    # project.create owns workspace creation; the test only names it.
    worker = FakeWorker()
    service = ExecutionService(
        SessionLedger("t37-s2-daemon", "t37-s2-server",
                      permissions={"inspect", "project_write", "compute"}),
        worker, project_root=workspace)
    daemon = ControlDaemon(tmp_path / "control", service=service, worker=worker,
                           project_root=tmp_path)
        # The connected endpoint identity the production backend binds after a
        # successful connect; the engine-host proof for artifact registration
        # depends on it.
    daemon.backend.endpoint_key = "127.0.0.1:2039"
    try:
        created = daemon.dispatch({"operation": "project.create", "arguments": {
            "label": "t37 save2", "workspace": "workspace",
            "policy": {"permissions": ["inspect", "project_write", "compute"]},
        }, "execution": {"request_id": "t37-s2-project", "idempotency_key": "t37-s2-project"}})
        assert created["success"] is True, _text(created)
        project_id = created["data"]["project"]["project_id"]
        # G3 model.save requires an existing project-local destination
        # directory; it never creates one (that was the rejected directory
        # ownership route in an earlier round).
        (workspace / "out").mkdir(parents=True, exist_ok=True)
        ref = service.bind_model("m", ownership="mcp_owned")["execution"]["model_ref"]
        daemon.backend._bind_model_project(ref, project_id)
        daemon.backend.worker_identity = {"worker_instance_id": worker.instance_id,
                                          "runtime_id": worker.instance_id, "connection_epoch": 1}
        daemon.backend.persist()
        request = {"operation": "save_model", "arguments": {"path": "out/public.mph"},
                   "execution": {"project_id": project_id, "model_ref": ref,
                                 "expected_revision": 0,
                                 "request_id": "t37-s2-public", "idempotency_key": "t37-s2-public"}}
        result = daemon.dispatch(request)
        assert result["success"] is True, _text(result)
        target = workspace / "out" / "public.mph"
        assert zip_member(target) == b"model bytes v1"
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        row = daemon.store.get_metadata("artifacts", sha)
        assert row is not None and row["role"] == "saved_model", _text(row)
        assert row["project_id"] == project_id
        assert worker.models["m"].counts("raw_save") == 0
        assert worker.models["m"].counts("saveModelPackage") == 1

        other = daemon.dispatch({"operation": "project.create", "arguments": {
            "label": "t37 save2 other", "workspace": "other",
            "policy": {"permissions": ["inspect", "project_write", "compute"]},
        }, "execution": {"request_id": "t37-s2-project-2", "idempotency_key": "t37-s2-project-2"}})
        assert other["success"] is True, _text(other)
        wrong = dict(request)
        wrong_execution = dict(request["execution"])
        wrong_execution["project_id"] = other["data"]["project"]["project_id"]
        wrong_execution["request_id"] = "t37-s2-public-wrong"
        wrong_execution["idempotency_key"] = "t37-s2-public-wrong"
        wrong["execution"] = wrong_execution
        refused = daemon.dispatch(wrong)
        text = _text(refused)
        assert refused["success"] is False, text
        assert refused["data"].get("saved_path") is None, text
        assert zip_member(target) == b"model bytes v1", text
        assert "PROJECT_IDENTITY_MISMATCH" in text, text
        assert worker.models["m"].counts("raw_save") == 0
        assert worker.models["m"].counts("saveModelPackage") == 1, "the refusal must not reach the engine"

        # The same public request shape has no separate session_id. The
        # persisted first save must prove the project before a second write.
        receipt = daemon.store.get_operation(result["execution"]["operation_id"])
        assert receipt["result"]["execution"]["project_id"] == project_id
        assert receipt["result"]["execution"]["model_ref"] == ref
        worker.models["m"].payload = b"public v2"
        second = daemon.dispatch(dict(request, execution=dict(request["execution"],
            expected_revision=result["execution"]["revision"],
            request_id="t37-public-again", idempotency_key="t37-public-again")))
        assert second["success"] and second["data"]["overwrite"] is True, _text(second)
        assert second["execution"]["project_id"] == project_id
        assert zip_member(target) == b"public v2"
        assert worker.models["m"].counts("saveModelPackage") == 2
    finally:
        daemon.close()


def _lock_visible_main(lane, *, main_relative: str, request_prefix: str) -> dict:
    """Put the managed session under a real strict visible-main lock.

    Nothing is hand-written or stubbed: configure_single_main_workflow and
    commit_current_main_model run as ordinary managed dispatches, and the commit
    callback is the production entry that persists visible_main_locked=true with
    guard_level=strict plus the exact model tag/label/path identity.  The commit
    writes its own main-model file, so the live model path that the save
    controls use is left untouched, and a bound commit must not rebind the
    ModelRef generation.
    """
    ctx = _session_context(lane)
    main = lane["root"] / main_relative
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_bytes(mph_bytes(b"stale main model"))
    # Commit writes different bytes than any managed saved_model row, so its
    # legacy artifact tail cannot collide with a registered schema-v2 digest.
    lane["model"].payload = b"committed main model bytes"
    generation = model_ref_from_mapping(dict(lane["ref"])).generation
    with use_session_context(ctx):
        configured = _invoke(lane, "configure_single_main_workflow",
                             {"current_main_model_path": main_relative,
                              "snapshot_dir": "snapshot-tree"},
                             request=request_prefix + "-configure", bound=False)
        assert configured["success"] is True, _text(configured)
        committed = _invoke(lane, "commit_current_main_model",
                            {"snapshot_label": "lock"},
                            request=request_prefix + "-commit")
        assert committed["success"] is True, _text(committed)
        with project_workflow_state_scope(lane["root"]):
            workflow = _read_workflow_state()
    assert workflow["visible_main_locked"] is True, _text(workflow)
    assert workflow["guard_level"] == "strict", _text(workflow)
    assert workflow["main_model_path"] == lane["model"].getFilePath(), _text(workflow)
    assert model_ref_from_mapping(dict(lane["ref"])).generation == generation, (
        "a bound commit must not rebind the ModelRef generation")
    return workflow


def test_locked_visible_main_blocks_explicit_destination(lane):
    """Baseline rule kept: a strict visible-main lock blocks save_model(path)."""
    main = lane["root"] / "main" / "main_model.mph"
    _set_main_identity(lane, main)
    _lock_visible_main(lane, main_relative="main/main_model.mph",
                       request_prefix="t37-s3-lock-block")
    ctx = _session_context(lane)
    target = lane["root"] / "out" / "blocked.mph"
    target.parent.mkdir(parents=True, exist_ok=True)
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    with use_session_context(ctx):
        with pytest.raises(ExecutionContractError) as refused:
            _save(lane, path="out/blocked.mph", request="t37-s3-lock-block-save")
    refused_dict = refused.value.as_dict()
    assert refused.value.code == "PERMISSION_DENIED", _text(refused_dict)
    assert refused.value.stage == "pre_dispatch", _text(refused_dict)
    assert refused.value.safe_retry is False
    assert refused.value.details.get("engine_save_calls") == 0
    assert "visible main model is locked" in _text(refused_dict), _text(refused_dict)
    assert not target.exists(), "a blocked save_model may not create its destination"
    after = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    assert after == before, "the strict lock must stop the save before the engine"


def test_locked_visible_main_keeps_pathless_save_authorized(lane):
    """The lock may not erase the authorized in-place save it always allowed."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "live.mph"
    first = _save(lane, path="out/live.mph", request="t37-s3-lock-publish")
    assert first["success"] is True, _text(first)
    digest = first["data"]["artifact_id"]
    # The live model file is that same registered destination, which is exactly
    # what a pathless save reads and rewrites.
    _set_main_identity(lane, target)
    _lock_visible_main(lane, main_relative="main/main_model.mph",
                       request_prefix="t37-s3-lock-keep")
    ctx = _session_context(lane)
    with use_session_context(ctx):
        with project_workflow_state_scope(lane["root"]):
            workflow = _read_workflow_state()
        assert workflow["main_model_path"] == str(target), _text(workflow)
        lane["model"].payload = b"in place under lock v3"
        second = _save(lane, path=None, request="t37-s3-lock-keep-save")
    assert second["success"] is True, _text(second)
    assert second["data"]["saved_path"] == str(target)
    assert zip_member(target) == b"in place under lock v3"
    row = lane["store"].get_metadata("artifacts", second["data"]["artifact_id"])
    assert row is not None and row["role"] == "saved_model", _text(row)
    assert row["provenance"]["source_project_relative_path"] == "out/live.mph"
    # The pre-lock published digest is still on record.  The lock step's own commit now
    # publishes its main file through the safe route, so that step stages with one
    # saveModelPackage instead of a raw in-place save; the two managed saves themselves
    # are unchanged, and the strict lock still stopped the blocked save before the engine.
    assert lane["store"].get_metadata("artifacts", digest)["role"] == "saved_model"
    assert lane["model"].counts("raw_save") == 1, _text(second)
    assert lane["model"].counts("saveModelPackage") == 3, _text(second)


def test_locked_visible_main_identity_mismatch_refused_before_engine(lane):
    """A model that is no longer the locked visible main model cannot save."""
    main = lane["root"] / "main" / "main_model.mph"
    _set_main_identity(lane, main)
    _lock_visible_main(lane, main_relative="main/main_model.mph",
                       request_prefix="t37-s3-lock-mismatch")
    ctx = _session_context(lane)
    lane["model"]._label = "another visible model"
    lane["service"].reconcile(model_ref_from_mapping(dict(lane["ref"])))
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    with use_session_context(ctx):
        for label, kwargs in (("pathless", {}), ("explicit", {"path": "main/main_model.mph"})):
            with pytest.raises(ExecutionContractError) as refused:
                _invoke(lane, "save_model", kwargs,
                        request="t37-s3-lock-mismatch-" + label)
            refused_dict = refused.value.as_dict()
            assert refused.value.code == "MODEL_IDENTITY_MISMATCH", _text(refused_dict)
            assert refused.value.stage == "pre_dispatch", _text(refused_dict)
            assert "label expected m" in _text(refused_dict), _text(refused_dict)
    assert lane["model"].counts("saveModelPackage") == before[0]
    assert lane["model"].counts("raw_save") == before[1]


def test_visible_main_selection_rebind_keeps_managed_overwrite_lineage_gate(lane):
    """Baseline lineage gate stays in force after a selection rebind.

    load_visible_main_model is a selection dispatch, so the ledger hands back a
    new ModelRef generation.  Overwriting a destination whose registered
    saved_model row came from the previous generation stays refused, which is
    pre-existing model.save behavior (no save is issued).  Recorded so this
    round's save_model bridge is not credited or blamed for it.
    """
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "lineage.mph"
    first = _save(lane, path="out/lineage.mph", request="t37-s3-lineage-publish")
    assert first["success"] is True, _text(first)
    original = target.read_bytes()
    _set_main_identity(lane, target)
    ctx = _session_context(lane)
    with use_session_context(ctx):
        configured = _invoke(lane, "configure_single_main_workflow",
                             {"current_main_model_path": "out/lineage.mph",
                              "snapshot_dir": "snapshot-tree"},
                             request="t37-s3-lineage-configure", bound=False)
        assert configured["success"] is True, _text(configured)
        loaded = _invoke(lane, "load_visible_main_model", {"path": "out/lineage.mph"},
                         request="t37-s3-lineage-load", bound=False)
        assert loaded["success"] is True, _text(loaded)
        fresh = loaded["execution"].get("model_ref")
        assert isinstance(fresh, dict), _text(loaded)
        assert fresh["generation"] != model_ref_from_mapping(dict(lane["ref"])).generation
        lane["ref"] = fresh
        lane["model"].payload = b"after selection rebind"
        result = _save(lane, path=None, request="t37-s3-lineage-save")
    text = _text(result)
    assert result["success"] is False, text
    assert "OVERWRITE_MODEL_LINEAGE_UNPROVEN" in text, text
    assert target.read_bytes() == original, text
    assert result["data"]["witness"]["engine_calls"] == 0, text
    assert lane["model"].counts("saveModelPackage") == 1, text
    assert lane["model"].counts("raw_save") == 0, text


def test_unlocked_managed_save_needs_no_legacy_connection_global(lane):
    """The kept guard adds no new dependency while no strict lock is active."""
    (lane["root"] / "out").mkdir()
    srv._client = None
    srv._current_model = None
    result = _save(lane, path="out/no-legacy.mph", request="t37-s3-no-legacy")
    assert result["success"] is True, _text(result)
    assert zip_member(lane["root"] / "out" / "no-legacy.mph") == b"model bytes v1"
    assert lane["model"].counts("raw_save") == 0


def test_non_string_path_refused_even_on_authorized_in_place_target(lane):
    """An invalid path argument never becomes a pathless in-place save."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "keep.mph"
    first = _save(lane, path="out/keep.mph", request="t37-s3-badpath-publish")
    assert first["success"] is True, _text(first)
    original = target.read_bytes()
    # Make the live model path itself a registered, authorized overwrite
    # target, so the only thing standing between a bad argument and a real
    # in-place write is the argument check.
    _set_main_identity(lane, target)
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    for bad in (True, 3, ["out/keep.mph"], {"path": "out/keep.mph"}):
        with pytest.raises(ExecutionContractError) as refused:
            _save(lane, path=bad, request="t37-s3-badpath-" + type(bad).__name__)
        assert refused.value.code == "INVALID_REQUEST", _text(refused.value.as_dict())
        assert refused.value.stage == "pre_dispatch"
        assert refused.value.safe_retry is False
        assert refused.value.details.get("engine_save_calls") == 0, "no engine work is claimed"
    assert target.read_bytes() == original, "an invalid argument may not rewrite the model"
    assert lane["model"].counts("saveModelPackage") == before[0]
    assert lane["model"].counts("raw_save") == before[1]


def test_empty_string_path_keeps_authorized_in_place_save(lane):
    """save_model(path="") is the public tool's own no-path spelling."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "empty.mph"
    first = _save(lane, path="out/empty.mph", request="t37-s3-empty-publish")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    lane["model"].payload = b"empty string v2"
    second = _save(lane, path="", request="t37-s3-empty-save")
    assert second["success"] is True, _text(second)
    assert second["data"]["saved_path"] == str(target)
    assert zip_member(target) == b"empty string v2"
    assert lane["model"].counts("raw_save") == 0


def test_bridged_save_updates_reported_model_path_cache(lane):
    """The bridged route keeps the state cache the baseline route maintained."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "cache.mph"
    result = _save(lane, path="out/cache.mph", request="t37-s3-cache")
    assert result["success"] is True, _text(result)
    assert srv._current_model_path == str(target), "status must not keep reporting a stale path"
    assert lane["model"].getFilePath() == "/server/source.mph", (
        "the engine live filepath stays where it was")


def test_public_daemon_refuses_non_string_path_and_missing_project(tmp_path, monkeypatch):
    """Public control-plane refusals for the two shapes the lane cannot show."""
    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    workspace = tmp_path / "workspace"
    worker = FakeWorker()
    service = ExecutionService(
        SessionLedger("t37-s3-daemon", "t37-s3-server",
                      permissions={"inspect", "project_write", "compute"}),
        worker, project_root=workspace)
    daemon = ControlDaemon(tmp_path / "control", service=service, worker=worker,
                           project_root=tmp_path)
    daemon.backend.endpoint_key = "127.0.0.1:2039"
    try:
        created = daemon.dispatch({"operation": "project.create", "arguments": {
            "label": "t37 save3", "workspace": "workspace",
            "policy": {"permissions": ["inspect", "project_write", "compute"]},
        }, "execution": {"request_id": "t37-s3-project", "idempotency_key": "t37-s3-project"}})
        assert created["success"] is True, _text(created)
        project_id = created["data"]["project"]["project_id"]
        (workspace / "out").mkdir(parents=True, exist_ok=True)
        ref = service.bind_model("m", ownership="mcp_owned")["execution"]["model_ref"]
        daemon.backend._bind_model_project(ref, project_id)
        daemon.backend.worker_identity = {"worker_instance_id": worker.instance_id,
                                          "runtime_id": worker.instance_id,
                                          "connection_epoch": 1}
        daemon.backend.persist()
        model = worker.models["m"]
        base = (model.counts("saveModelPackage"), model.counts("raw_save"))

        def request(arguments, *, request_id, project=project_id):
            execution = {"model_ref": ref, "expected_revision": 0,
                         "request_id": request_id, "idempotency_key": request_id}
            if project is not None:
                execution["project_id"] = project
            return {"operation": "save_model", "arguments": arguments,
                    "execution": execution}

        bad = daemon.dispatch(request({"path": True}, request_id="t37-s3-public-badpath"))
        text = _text(bad)
        assert bad["success"] is False, text
        assert "INVALID_REQUEST" in text, text
        assert bad.get("data", {}).get("saved_path") is None, text
        assert not (workspace / "out" / "True.mph").exists(), text
        assert not [path.name for path in (workspace / "out").iterdir()], text

        unscoped = daemon.dispatch(request({"path": "out/no-project.mph"},
                                           request_id="t37-s3-public-noproject", project=None))
        text = _text(unscoped)
        assert unscoped["success"] is False, text
        assert unscoped.get("data", {}).get("saved_path") is None, text
        assert not (workspace / "out" / "no-project.mph").exists(), text

        assert (model.counts("saveModelPackage"), model.counts("raw_save")) == base, (
            "neither public refusal may reach the engine")
    finally:
        daemon.close()
BLANK_SHAPES = (" ", "  ", "\t", "\n", " \t\r\n", "\u00a0\u2003")
EMPTY_AFTER_NORMALIZE_SHAPES = (".", "./", "..", "../", "/", "//", "...", " . ")


def _assert_path_shape_refusal(refused, path_kind):
    record = refused.value.as_dict()
    assert refused.value.code == "INVALID_REQUEST", _text(record)
    assert refused.value.stage == "pre_dispatch", _text(record)
    assert refused.value.safe_retry is False, _text(record)
    assert record.get("details", {}).get("path_kind") == path_kind, _text(record)
    assert record.get("details", {}).get("engine_save_calls") == 0, _text(record)


def test_whitespace_only_path_refused_before_engine(lane):
    """save_model(path=" ") is not the agreed empty-string no-path spelling."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "blank.mph"
    first = _save(lane, path="out/blank.mph", request="t37-s4-blank-publish")
    assert first["success"] is True, _text(first)
    original = target.read_bytes()
    # The live model path is a registered overwrite target, so a blank argument
    # that fell into the no-path lane would really write here.
    _set_main_identity(lane, target)
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    for index, shape in enumerate(BLANK_SHAPES):
        with pytest.raises(ExecutionContractError) as refused:
            _save(lane, path=shape, request="t37-s4-blank-" + str(index))
        _assert_path_shape_refusal(refused, "whitespace_only")
    assert sorted(path.name for path in (lane["root"] / "out").iterdir()) == ["blank.mph"]
    assert target.read_bytes() == original, "a blank path may not rewrite the live model"
    assert (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save")) == before


def test_whitespace_only_refused_under_strict_lock_on_registered_live_path(lane):
    """Blank stays a refusal when an authorized in-place write really is open.

    The strict visible-main lock comes from the production commit dispatch, and
    the live path is a destination this route already published and registered,
    so the only thing between a blank argument and a real overwrite is the
    argument shape.  The agreed empty string keeps saving in place.
    """
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "locked-live.mph"
    first = _save(lane, path="out/locked-live.mph", request="t37-s4-lockblank-publish")
    assert first["success"] is True, _text(first)
    original = target.read_bytes()
    _set_main_identity(lane, target)
    workflow = _lock_visible_main(lane, main_relative="main/main_model.mph",
                                  request_prefix="t37-s4-lockblank")
    assert workflow["visible_main_locked"] is True, _text(workflow)
    assert workflow["guard_level"] == "strict", _text(workflow)
    assert workflow["main_model_path"] == str(target), _text(workflow)
    ctx = _session_context(lane)
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    with use_session_context(ctx):
        for index, shape in enumerate(BLANK_SHAPES[:3]):
            with pytest.raises(ExecutionContractError) as refused:
                _save(lane, path=shape, request="t37-s4-lockblank-" + str(index))
            _assert_path_shape_refusal(refused, "whitespace_only")
            assert target.read_bytes() == original, _text(refused.value.as_dict())
        lane["model"].payload = b"blank fix contrast v2"
        agreed = _save(lane, path="", request="t37-s4-lockblank-agreed-empty")
        omitted = _save(lane, path=None, request="t37-s4-lockblank-omitted")
    assert agreed["success"] is True, _text(agreed)
    assert agreed["data"]["saved_path"] == str(target), _text(agreed)
    assert zip_member(target) == b"blank fix contrast v2", _text(agreed)
    assert omitted["success"] is True, _text(omitted)
    assert omitted["data"]["saved_path"] == agreed["data"]["saved_path"], _text(omitted)
    assert lane["model"].counts("raw_save") == before[1], _text(omitted)
    assert lane["model"].counts("saveModelPackage") == before[0] + 2, _text(omitted)


def test_explicit_path_normalizing_to_empty_refused_before_engine(lane):
    """An explicit argument that names no file is refused, never relocated."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "named.mph"
    first = _save(lane, path="out/named.mph", request="t37-s4-norm-publish")
    assert first["success"] is True, _text(first)
    original = target.read_bytes()
    _set_main_identity(lane, target)
    before = (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save"))
    for index, shape in enumerate(EMPTY_AFTER_NORMALIZE_SHAPES):
        with pytest.raises(ExecutionContractError) as refused:
            _save(lane, path=shape, request="t37-s4-norm-" + str(index))
        _assert_path_shape_refusal(refused, "normalizes_to_empty")
    assert sorted(path.name for path in (lane["root"] / "out").iterdir()) == ["named.mph"]
    assert target.read_bytes() == original, "a path naming no file may not rewrite the model"
    assert (lane["model"].counts("saveModelPackage"), lane["model"].counts("raw_save")) == before


def test_unrecorded_direct_save_cannot_authorize_overwrite(lane):
    args = {"path": "orphan.mph"}
    first = _invoke(lane, "save_model", args, request="no-operation")
    assert first["success"] and lane["store"].get_operation("no-operation") is None
    refused = _save(lane, path=args["path"], request="verify-orphan")
    assert not refused["success"] and refused["error"]["code"] == "SAVE_RECEIPT_UNPROVEN"
    assert lane["model"].counts("saveModelPackage") == 1
