"""T37 load lineage observed through the public control-daemon envelope.

Every call here goes through the real ControlDaemon dispatcher, the serialized
project queue, the durable OperationStore and the ArtifactStore resolver.  The
Worker is synthetic software evidence; COMSOL is never started and no native
solver behavior is claimed.  Expectations are written against the published
envelope and durable records, never against source internals.
"""
from __future__ import annotations

import hashlib
import io
import zipfile

import pytest

from comsol_mcp import _g2_engine
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._runtime_installation import runtime_id_for_root

from tests.test_g3_managed_models import (
    _Client,
    _Java,
    _Worker,
    _dispatch_managed,
    _runtime_root,
)

BASELINE_V1 = "comsol-mcp.model-saved-baseline/1"
BASELINE_V2 = "comsol-mcp.model-saved-baseline/2"
ZIP_STAMP = (2024, 5, 1, 12, 0, 0)
MPH_MEDIA = "application/vnd.comsol.mph"
MPH_FORMAT = "comsol-mph-savecopy/1"


class _FixedZipJava(_Java):
    """Synthetic saveCopy whose ZIP stamp is frozen, so equal payloads are equal bytes."""

    def _call(self, method, *args):
        if method != "saveModelPackage":
            return super()._call(method, *args)
        self.calls.append((method, args))
        target, _include_solution = args
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr(zipfile.ZipInfo("model/fixture.txt", date_time=ZIP_STAMP), self._save_payload)
        return {"saved": True, "live_filepath_preserved": True}


class _FixedZipClient(_Client):
    def create(self, label):
        tag = self.uniquetag("mcp")
        value = _FixedZipJava(tag)
        value.label(label)
        self.worker.models[tag] = value
        return value

    def load(self, path):
        tag = self.uniquetag("mcp_load")
        self.worker.models[tag] = _FixedZipJava(tag, path)
        return self.worker.models[tag]


class _FixedZipWorker(_Worker):
    def __init__(self, install_root, endpoint):
        super().__init__(install_root, endpoint)
        self._client = _FixedZipClient(self)
        self.models = {"m": _FixedZipJava("m", "/server/source.mph"), "foreign": _FixedZipJava("foreign")}


@pytest.fixture
def dmn(tmp_path, monkeypatch, request):
    monkeypatch.setenv("COMSOL_MCP_TRUSTED_CODE", "1")
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    projects = tmp_path / "projects"
    projects.mkdir()
    install_root = _runtime_root(tmp_path / "comsol")
    endpoint = "127.0.0.1:25432"
    worker = _FixedZipWorker(install_root, endpoint)
    service = ExecutionService(SessionLedger("session-t37", "server-t37", permissions={
        "inspect", "project_write", "compute", "trusted_code", "host_control"}), worker, project_root=projects)
    daemon = ControlDaemon(tmp_path / "control", service=service, worker=worker, project_root=projects)
    request.addfinalizer(daemon.close)
    daemon.backend.endpoint_key = endpoint
    daemon.backend.worker_identity = {
        "runtime_id": runtime_id_for_root(install_root), "worker_instance_id": "worker-1",
        "connection_epoch": 1, "server_instance_id": "server-t37", "endpoint": endpoint,
    }
    daemon.backend._bind_runtime_observation_context(
        installation_root=install_root, runtime_id=runtime_id_for_root(install_root),
        worker_instance_id="worker-1", connection_epoch=1,
        server_instance_id="server-t37", endpoint=endpoint, legacy=False)
    daemon.backend.persist()
    monkeypatch.setattr(daemon.backend, "_require_g2_isolation", lambda: {"software_fixture": True})
    monkeypatch.setattr(_g2_engine, "find_nodes", lambda *_args, **_kwargs: {
        "status": "SUCCEEDED", "results": [{"path": {"segments": []}, "tag": "root"}],
        "complete": True, "truncated": False, "next_cursor": None, "errors": [],
    })
    created = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "lineage", "workspace": "lineage",
                      "policy": {"permissions": ["inspect", "project_write", "compute",
                                                    "trusted_code", "host_control"]}},
        "execution": {"request_id": "create-project", "idempotency_key": "create-project"},
    })
    assert created["success"] is True, created
    yield {
        "daemon": daemon, "service": service, "worker": worker, "store": daemon.store,
        "project_id": created["data"]["project"]["project_id"], "session_id": service.ledger.session_id,
        "projects": projects, "root": projects / "lineage",
    }


def create_project(dmn, label, request_id):
    out = dmn["daemon"].dispatch({
        "operation": "project.create",
        "arguments": {"label": label, "workspace": label,
                      "policy": {"permissions": ["inspect", "project_write", "compute",
                                                    "trusted_code", "host_control"]}},
        "execution": {"request_id": request_id, "idempotency_key": request_id},
    })
    assert out["success"] is True, out
    return out["data"]["project"]["project_id"]


def create_model(dmn, label, request_id, project_id=None):
    out = _dispatch_managed(dmn["daemon"], "model.create", {"label": label, "dimension": 2},
                            project_id=project_id or dmn["project_id"], session_id=dmn["session_id"],
                            request_id=request_id, idempotency_key=request_id)
    assert out["success"] is True, out
    return out["execution"]["model_ref"]


def save_model(dmn, model_ref, destination, payload, overwrite, request_id, project_id=None):
    tag = model_ref["model_tag"]
    dmn["worker"].models[tag]._save_payload = payload
    return _dispatch_managed(dmn["daemon"], "model.save",
                             {"destination": destination, "overwrite": overwrite},
                             project_id=project_id or dmn["project_id"], session_id=dmn["session_id"],
                             model_ref=model_ref, revision=dmn["service"].ledger._models[tag].revision,
                             request_id=request_id, idempotency_key=request_id)


def load_model(dmn, artifact_id, request_id, project_id=None):
    return _dispatch_managed(dmn["daemon"], "model.load", {"artifact_id": artifact_id},
                             project_id=project_id or dmn["project_id"], session_id=dmn["session_id"],
                             request_id=request_id, idempotency_key=request_id)


def receipt(dmn, envelope):
    record = dmn["store"].get_operation(envelope["execution"]["operation_id"])
    assert record is not None, envelope
    return record


def baseline_row(dmn, model_ref):
    rows = [row for row in dmn["store"].list_metadata("revisions")
            if isinstance(row, dict) and row.get("model_ref") == dict(model_ref)
            and str(row.get("schema", "")).startswith("comsol-mcp.model-saved-baseline")]
    assert len(rows) == 1, rows
    return rows[0]


def failure_details(envelope):
    error = envelope["error"]
    assert isinstance(error, dict), envelope
    return error["code"], dict(error.get("details") or {})


def refusal_code(envelope):
    code, details = failure_details(envelope)
    if code == "EXECUTION_STATE_UNKNOWN":
        # The dispatcher keeps a post-dispatch refusal under the published unknown
        # envelope and names the refusal beneath cause_code.
        return details["cause_code"], details
    return code, details



def test_reopened_model_may_keep_saving_to_the_registered_target(dmn):
    """A model opened by model.load keeps its load receipt as its save authority."""
    (dmn["root"] / "exports").mkdir()
    owner = create_model(dmn, "Owner", "t37-owner-create")
    first = save_model(dmn, owner, "exports/model.mph", b"first saved bytes", False, "t37-save-1")
    assert first["success"] is True, first
    second = save_model(dmn, owner, "exports/model.mph", b"second saved bytes", True, "t37-save-2")
    assert second["success"] is True, second
    reopened_sha = second["data"]["sha256"]

    loaded = load_model(dmn, second["data"]["artifact_id"], "t37-load-1")
    assert loaded["success"] is True, loaded
    loaded_ref = loaded["execution"]["model_ref"]
    assert loaded["data"]["sha256"] == reopened_sha

    row = baseline_row(dmn, loaded_ref)
    assert row["schema"] == BASELINE_V2
    assert row["state"] == "SAVED"
    lineage = row["load_lineage"]
    assert lineage == {"load_operation": "model.load",
                       "load_operation_id": loaded["execution"]["operation_id"],
                       "load_artifact_id": reopened_sha, "load_sha256": reopened_sha,
                       "load_size_bytes": loaded["data"]["size_bytes"]}
    load_record = receipt(dmn, loaded)
    assert load_record["operation"] == "model.load"
    assert load_record["status"] == "SUCCEEDED"
    assert load_record["result"]["success"] is True
    assert load_record["result"]["data"]["model_ref"] == dict(loaded_ref)
    assert load_record["result"]["data"]["artifact_id"] == reopened_sha

    target = dmn["root"] / "exports" / "model.mph"
    before_bytes = target.read_bytes()
    same_bytes = save_model(dmn, loaded_ref, "exports/model.mph", b"second saved bytes", True, "t37-save-3")
    assert same_bytes["success"] is True, same_bytes
    assert same_bytes["data"]["sha256"] == reopened_sha
    assert target.read_bytes() == before_bytes

    changed = save_model(dmn, loaded_ref, "exports/model.mph", b"third saved bytes", True, "t37-save-4")
    assert changed["success"] is True, changed
    assert hashlib.sha256(target.read_bytes()).hexdigest() == changed["data"]["sha256"]
    after = baseline_row(dmn, loaded_ref)
    assert after["schema"] == BASELINE_V2
    assert after["load_lineage"] == lineage
    assert after["artifact_id"] == changed["data"]["artifact_id"]

    another = save_model(dmn, loaded_ref, "exports/model.mph", b"fourth saved bytes", True, "t37-save-5")
    assert another["success"] is True, another
    assert baseline_row(dmn, loaded_ref)["load_lineage"] == lineage


def test_another_live_model_may_not_replace_another_model_target(dmn):
    (dmn["root"] / "exports").mkdir()
    owner = create_model(dmn, "Owner", "t37-other-owner-create")
    saved = save_model(dmn, owner, "exports/model.mph", b"owner saved bytes", False, "t37-other-save-1")
    assert saved["success"] is True, saved
    loaded = load_model(dmn, saved["data"]["artifact_id"], "t37-other-load")
    assert loaded["success"] is True, loaded
    stranger = create_model(dmn, "Stranger", "t37-stranger-create")
    stranger_calls = list(dmn["worker"].models[stranger["model_tag"]].calls)

    refused = save_model(dmn, stranger, "exports/model.mph", b"stranger bytes", True, "t37-stranger-save")
    assert refused["success"] is False
    code, details = refusal_code(refused)
    assert code == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", refused
    assert dmn["worker"].models[stranger["model_tag"]].calls == stranger_calls
    target = dmn["root"] / "exports" / "model.mph"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == saved["data"]["sha256"]
    stranger_row = baseline_row(dmn, stranger)
    assert stranger_row["state"] == "UNSAVED"
    assert "load_lineage" not in stranger_row

    reopened = loaded["execution"]["model_ref"]
    allowed = save_model(dmn, reopened, "exports/model.mph", b"reopened bytes", True, "t37-reopen-save")
    assert allowed["success"] is True, allowed


def test_identical_bytes_by_another_model_publish_at_a_new_path(dmn):
    """Content equality reuses the durable row; it grants no authority over other paths."""
    (dmn["root"] / "exports").mkdir()
    owner = create_model(dmn, "Owner", "t37-ident-owner-create")
    payload = b"shared saved bytes"
    original = save_model(dmn, owner, "exports/original.mph", payload, False, "t37-ident-save-1")
    assert original["success"] is True, original
    digest = original["data"]["sha256"]
    row_before = dmn["store"].get_metadata("artifacts", digest)
    assert row_before is not None and row_before["provenance"]["source_model_ref"] == dict(owner)

    publisher = create_model(dmn, "Publisher", "t37-ident-publisher-create")
    published = save_model(dmn, publisher, "exports/copy.mph", payload, False, "t37-ident-save-2")
    assert published["success"] is True, published
    assert published["data"]["sha256"] == digest
    row_after = dmn["store"].get_metadata("artifacts", digest)
    assert row_after == row_before
    assert row_after["provenance"]["source_model_ref"] == dict(owner)

    publish_record = receipt(dmn, published)
    assert publish_record["status"] == "SUCCEEDED"
    assert publish_record["result"]["data"]["model_ref"] == dict(publisher)
    assert publish_record["result"]["data"]["artifact_id"] == digest
    assert publish_record["result"]["data"]["sha256"] == digest

    root = dmn["root"]
    assert (root / "exports" / "copy.mph").read_bytes() == (root / "exports" / "original.mph").read_bytes()
    reloaded = load_model(dmn, digest, "t37-ident-load")
    assert reloaded["success"] is True, reloaded
    assert reloaded["data"]["artifact_id"] == digest

    foreign = save_model(dmn, publisher, "exports/original.mph", b"publisher changed bytes", True,
                         "t37-ident-foreign-overwrite")
    assert foreign["success"] is False
    code, _details = refusal_code(foreign)
    assert code == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", foreign
    assert hashlib.sha256((root / "exports" / "original.mph").read_bytes()).hexdigest() == digest



def test_public_registration_needs_a_verified_load_receipt_not_a_provenance_field(dmn):
    """A registration without source model provenance still authorizes via its load receipt."""
    restore = dmn["root"] / "restore"
    restore.mkdir()
    with zipfile.ZipFile(restore / "recovered.mph", "w") as archive:
        archive.writestr(zipfile.ZipInfo("model/fixture.txt", date_time=ZIP_STAMP), b"restored mph bytes")
    registered = _dispatch_managed(dmn["daemon"], "artifact.register", {
        "project_id": dmn["project_id"], "idempotency_key": "t37-register-recovered",
        "path": "restore/recovered.mph", "role": "saved_model", "classification": "project_local",
        "artifact_type": MPH_MEDIA, "format_version": MPH_FORMAT,
    }, project_id=dmn["project_id"], session_id=dmn["session_id"],
       request_id="t37-register-recovered", idempotency_key="t37-register-recovered")
    assert registered["success"] is True, registered
    artifact_id = registered["data"]["artifact_id"]
    row = dmn["store"].get_metadata("artifacts", artifact_id)
    assert "source_model_ref" not in row["provenance"]

    author = create_model(dmn, "Writer", "t37-register-writer")
    author_calls = list(dmn["worker"].models[author["model_tag"]].calls)
    refused = save_model(dmn, author, "restore/recovered.mph", b"written without a load receipt", True,
                         "t37-register-refused")
    assert refused["success"] is False
    code, _details = refusal_code(refused)
    assert code == "OVERWRITE_MODEL_PROVENANCE_ABSENT", refused
    assert dmn["worker"].models[author["model_tag"]].calls == author_calls
    original_bytes = (restore / "recovered.mph").read_bytes()
    assert hashlib.sha256(original_bytes).hexdigest() == artifact_id

    loaded = load_model(dmn, artifact_id, "t37-register-load")
    assert loaded["success"] is True, loaded
    saved = save_model(dmn, loaded["execution"]["model_ref"], "restore/recovered.mph",
                       b"written after a verified load", True, "t37-register-save")
    assert saved["success"] is True, saved
    assert hashlib.sha256((restore / "recovered.mph").read_bytes()).hexdigest() == saved["data"]["sha256"]
    assert baseline_row(dmn, loaded["execution"]["model_ref"])["load_lineage"]["load_artifact_id"] == artifact_id


def test_registration_from_another_project_is_refused_before_the_destination_exists(dmn):
    other_project = create_project(dmn, "second", "t37-second-project")
    (dmn["root"] / "exports").mkdir()
    (dmn["projects"] / "second" / "exports").mkdir()
    payload = b"bytes shared across projects"
    owner = create_model(dmn, "Owner", "t37-scope-owner-create")
    first = save_model(dmn, owner, "exports/one.mph", payload, False, "t37-scope-save-one")
    assert first["success"] is True, first
    digest = first["data"]["sha256"]
    row_before = dmn["store"].get_metadata("artifacts", digest)

    stranger = create_model(dmn, "Stranger", "t37-scope-stranger-create", project_id=other_project)
    refused = save_model(dmn, stranger, "exports/two.mph", payload, False, "t37-scope-save-two",
                         project_id=other_project)
    assert refused["success"] is False
    code, details = refusal_code(refused)
    assert code == "ARTIFACT_REGISTRATION_CONFLICT", refused
    assert details["conflict_reason"] == "registration_project_mismatch", refused
    assert details["save_stage"] == "registration_preflight", refused
    assert details["destination_side_effect"] == "none", refused
    assert details["engine_save_calls"] == 1, refused
    assert not (dmn["projects"] / "second" / "exports" / "two.mph").exists()
    assert dmn["store"].get_metadata("artifacts", digest) == row_before


def test_shared_bytes_cannot_be_republished_over_a_second_path(dmn):
    """Boundary of the existing one-row-per-digest registration, kept as-is.

    The durable artifacts table binds one content address to the single project path
    that registered it, so a second path holding shared bytes has no durable row of
    its own and stays refused for overwrite saves.  No new table or contract change
    is introduced here; this records the limit that the load lineage work keeps.
    """
    (dmn["root"] / "exports").mkdir()
    payload = b"shared across two paths"
    owner = create_model(dmn, "Owner", "t37-limit-owner-create")
    original = save_model(dmn, owner, "exports/original.mph", payload, False, "t37-limit-save-one")
    assert original["success"] is True, original
    publisher = create_model(dmn, "Publisher", "t37-limit-publisher-create")
    copy = save_model(dmn, publisher, "exports/copy.mph", payload, False, "t37-limit-save-two")
    assert copy["success"] is True, copy
    assert copy["data"]["sha256"] == original["data"]["sha256"]

    before = list(dmn["worker"].models[publisher["model_tag"]].calls)
    refused = save_model(dmn, publisher, "exports/copy.mph", b"a changed payload", True,
                         "t37-limit-refused")
    assert refused["success"] is False
    code, _details = refusal_code(refused)
    assert code == "OVERWRITE_UNSAFE", refused
    assert dmn["worker"].models[publisher["model_tag"]].calls == before
    assert hashlib.sha256((dmn["root"] / "exports" / "copy.mph").read_bytes()).hexdigest() == copy["data"]["sha256"]


def synthetic_mph_bytes(payload):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("model/fixture.txt", date_time=ZIP_STAMP), payload)
    return buffer.getvalue()


@pytest.mark.parametrize("axis", ["project_id", "host_identity", "engine_host_identity", "project_root_identity"])
def test_registration_outside_this_scope_is_refused_per_axis(dmn, axis):
    """A content row from another project, host, engine host or admitted root is unusable.

    The foreign registration is seeded as a durable row whose scope names something
    other than this project, host, engine host or admitted root.  Such a row may be
    neither reused nor replaced, so the save is refused while the destination is still
    absent and the row is left exactly as seeded.
    """
    (dmn["root"] / "exports").mkdir()
    owner = create_model(dmn, "Owner", "t37-axis-owner-create")
    probe = save_model(dmn, owner, "exports/probe.mph", b"probe saved bytes", False, "t37-axis-probe")
    assert probe["success"] is True, probe
    assert hashlib.sha256(synthetic_mph_bytes(b"probe saved bytes")).hexdigest() == probe["data"]["sha256"]
    real = dmn["store"].get_metadata("artifacts", probe["data"]["artifact_id"])

    payload = b"foreign scoped bytes"
    blob = synthetic_mph_bytes(payload)
    digest = hashlib.sha256(blob).hexdigest()
    row = {"schema_version": 2, "artifact_id": digest, "sha256": digest, "size": len(blob),
           "project_id": real["project_id"], "project_root_identity": real["project_root_identity"],
           "host_identity": real["host_identity"], "engine_host_identity": real["engine_host_identity"],
           "role": "saved_model", "classification": "project_local",
           "artifact_type": MPH_MEDIA, "format_version": MPH_FORMAT,
           "path": "g2_artifacts/registered/" + digest + ".mph",
           "provenance": {"source_project_relative_path": "exports/foreign.mph", "request_id": "seeded-request",
                          "registering_operation_id": "seeded-operation", "source_sha256": digest,
                          "source_model_ref": {"schema_version": 1, "session_id": "other-session",
                                               "server_instance_id": "other-server",
                                               "model_tag": "other-model", "generation": 3}}}
    if axis == "project_id":
        row["project_id"] = "another-project"
    elif axis == "host_identity":
        row["host_identity"] = "another-host"
    elif axis == "engine_host_identity":
        row["engine_host_identity"] = "127.0.0.1:1"
    else:
        row["project_root_identity"] = "0" * 64
    dmn["store"].put_metadata("artifacts", digest, row)

    publisher = create_model(dmn, "Publisher", "t37-axis-publisher-create")
    refused = save_model(dmn, publisher, "exports/second.mph", payload, False, "t37-axis-save-two")
    assert refused["success"] is False
    code, details = refusal_code(refused)
    assert code == "ARTIFACT_REGISTRATION_CONFLICT", refused
    expected = {"project_id": "registration_project_mismatch", "host_identity": "registration_host_mismatch",
                "engine_host_identity": "registration_engine_host_mismatch",
                "project_root_identity": "registration_project_root_mismatch"}[axis]
    assert details["conflict_reason"] == expected, refused
    assert details["destination_side_effect"] == "none", refused
    assert not (dmn["root"] / "exports" / "second.mph").exists()
    assert dmn["store"].get_metadata("artifacts", digest) == row
    assert hashlib.sha256((dmn["root"] / "exports" / "probe.mph").read_bytes()).hexdigest() == probe["data"]["sha256"]



def test_producer_receipt_read_failure_keeps_the_load_origin(dmn, monkeypatch):
    """A transient producer read failure cannot erase an already recorded load origin.

    Fault injection for the receipt-scope item 1 condition: the load receipt is a
    durable successful record produced through the public dispatcher, the producer
    read alone fails while later storage writes still succeed, and the save targets
    are an independent new authorized path and the registered target.  An unreadable
    producer never authorizes a replacement, and it must not silently drop the inline
    origin that a later legitimate save still needs.
    """
    (dmn["root"] / "exports").mkdir()
    owner = create_model(dmn, "Owner", "t37-outage-owner-create")
    registered = save_model(dmn, owner, "exports/model.mph", b"owner registered bytes", False,
                            "t37-outage-save-1")
    assert registered["success"] is True, registered
    digest = registered["data"]["artifact_id"]

    loaded = load_model(dmn, digest, "t37-outage-load")
    assert loaded["success"] is True, loaded
    reopened = loaded["execution"]["model_ref"]
    tag = reopened["model_tag"]
    load_operation_id = loaded["execution"]["operation_id"]
    before = baseline_row(dmn, reopened)
    assert before["schema"] == BASELINE_V2
    lineage = before["load_lineage"]
    assert lineage["load_operation_id"] == load_operation_id
    artifact_row = dmn["store"].get_metadata("artifacts", digest)

    state = {"fail": False}
    real_get_operation = dmn["store"].get_operation

    def flaky_get_operation(operation_id, *extra):
        if state["fail"] and operation_id == load_operation_id:
            raise RuntimeError("injected producer read failure")
        return real_get_operation(operation_id, *extra)

    monkeypatch.setattr(dmn["store"], "get_operation", flaky_get_operation)

    target = dmn["root"] / "exports" / "model.mph"
    original_bytes = target.read_bytes()
    calls_before = list(dmn["worker"].models[tag].calls)

    state["fail"] = True
    refused = save_model(dmn, reopened, "exports/model.mph", b"changed during the outage", True,
                         "t37-outage-refused")
    assert refused["success"] is False
    code, _details = refusal_code(refused)
    assert code == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", refused
    assert dmn["worker"].models[tag].calls == calls_before
    assert target.read_bytes() == original_bytes

    fresh = save_model(dmn, reopened, "exports/fresh.mph", b"fresh path during the outage", False,
                       "t37-outage-fresh")
    assert fresh["success"] is True, fresh
    after = baseline_row(dmn, reopened)
    assert after["schema"] == BASELINE_V2
    assert after["load_lineage"] == lineage, after
    assert after["artifact_id"] == fresh["data"]["artifact_id"]
    assert dmn["store"].get_metadata("artifacts", digest) == artifact_row

    state["fail"] = False
    resumed = save_model(dmn, reopened, "exports/model.mph", b"changed after the outage", True,
                         "t37-outage-resumed")
    assert resumed["success"] is True, resumed
    assert hashlib.sha256(target.read_bytes()).hexdigest() == resumed["data"]["sha256"]
    assert baseline_row(dmn, reopened)["load_lineage"] == lineage

    stranger = create_model(dmn, "Stranger", "t37-outage-stranger-create")
    stranger_calls = list(dmn["worker"].models[stranger["model_tag"]].calls)
    escaped = save_model(dmn, stranger, "exports/model.mph", b"stranger bytes", True, "t37-outage-stranger")
    assert escaped["success"] is False
    code, _details = refusal_code(escaped)
    assert code == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", escaped
    assert dmn["worker"].models[stranger["model_tag"]].calls == stranger_calls
    assert hashlib.sha256(target.read_bytes()).hexdigest() == resumed["data"]["sha256"]
