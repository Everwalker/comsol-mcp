"""T37 durable-record controls at the managed-handler boundary.

The handlers run against the real durable OperationStore, ArtifactStore and
session ledger, with the synthetic Worker keeping the engine boundary software
only.  Forged saved-baseline rows and operation records are seeded deliberately:
these controls exist to show exactly which durable evidence authorizes a rewrite
and which does not, so every expectation is fixed in advance.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from comsol_mcp import _g3_managed_models as models
from tests.test_g3_managed_models import _args, env

BASELINE_V1 = "comsol-mcp.model-saved-baseline/1"
BASELINE_V2 = "comsol-mcp.model-saved-baseline/2"
MISSING_OPERATION_ID = "00000000-0000-4000-8000-000000000000"
UNSET = object()


def baseline_key(model_ref):
    return models._saved_baseline_key(model_ref)


def publish_target(env, payload=b"owner saved bytes"):
    (env["root"] / "exports").mkdir()
    env["worker"].models["m"]._save_payload = payload
    saved = models.save_model(env["worker"], "m",
                              _args(env["context"], destination="exports/model.mph", overwrite=False))
    assert saved["status"] == "SAVED"
    return saved


def other_model(env, label):
    created = models.create_model(env["worker"], "", _args(env["context"], label=label, dimension=None))
    ref = created["model_ref"]
    tag = created["model_tag"]
    context = {**env["context"], "model_ref": ref,
               "_model_ref_object": env["service"].ledger._models[tag].ref,
               "operation_id": "op-" + label, "request_id": "request-" + label,
               "idempotency_key": "key-" + label}
    return ref, tag, context


def seed_load_receipt(env, *, load_ref, artifact_id, sha256, size_bytes, status="SUCCEEDED",
                      success=True, bind_model_ref=True, bind_artifact=True, operation="model.load",
                      data_project_id=UNSET, metadata_project_id=UNSET,
                      result_execution_project_id=UNSET):
    """Write one durable operation record shaped like a public model.load receipt.

    The visible project fields keep the shape a public model.load leaves unless a caller
    asks otherwise: a different string makes a visible project value disagree with the
    calling project, and metadata_project_id=None removes that field.  A public model.load
    also puts its project into the persisted result execution envelope, which a caller can
    add here or leave absent the way an older receipt left it.
    """
    project = env["context"]["project_id"]
    envelope_project = project if metadata_project_id is UNSET else metadata_project_id
    execution_envelope = {} if envelope_project is None else {"project_id": envelope_project}
    row, _ = env["store"].begin(request_id="seeded-load-request", idempotency_key="seeded-load-key",
                                request_hash="d" * 64, operation=operation,
                                metadata={"operation": operation, "arguments": {},
                                          "execution": execution_envelope})
    operation_id = row["operation_id"]
    foreign_ref = {"schema_version": 1, "session_id": "other-session", "server_instance_id": "other-server",
                   "model_tag": "other-model", "generation": 7}
    data = {"model_ref": dict(load_ref) if bind_model_ref else dict(foreign_ref),
            "artifact_id": artifact_id if bind_artifact else "0" * 64,
            "sha256": sha256 if bind_artifact else "0" * 64,
            "size_bytes": size_bytes}
    if data_project_id is not UNSET and data_project_id is not None:
        data["project_id"] = data_project_id
    result_execution = {"operation_id": operation_id}
    if result_execution_project_id is not UNSET and result_execution_project_id is not None:
        result_execution["project_id"] = result_execution_project_id
    env["store"].finish(operation_id, status=status, result={
        "success": success,
        "execution": result_execution,
        "data": data,
    })
    return operation_id


def seed_baseline(env, *, model_ref, operation_id, artifact_id, sha256, size_bytes):
    row = {"schema": BASELINE_V2, "state": "SAVED", "model_ref": dict(model_ref),
           "project_id": env["context"]["project_id"], "revision": 1, "saved_revision": 1,
           "source_model_revision": 0, "artifact_id": artifact_id, "sha256": sha256,
           "size_bytes": size_bytes, "operation": "model.save", "operation_id": operation_id,
           "load_lineage": {"load_operation": "model.load", "load_operation_id": operation_id,
                            "load_artifact_id": artifact_id, "load_sha256": sha256,
                            "load_size_bytes": size_bytes}}
    env["store"].put_metadata("revisions", baseline_key(model_ref), row)
    return row


RECEIPT_VARIANTS = {
    "intact": {},
    "failed_status": {"status": "FAILED"},
    "unknown_status": {"status": "UNKNOWN"},
    "unsuccessful_result": {"success": False},
    "foreign_model_ref": {"bind_model_ref": False},
    "foreign_artifact": {"bind_artifact": False},
    "producer_is_not_load": {"operation": "model.save"},
}


@pytest.mark.parametrize("variant", ["no_row", "missing_operation"] + sorted(RECEIPT_VARIANTS))
def test_saved_baseline_lineage_is_only_as_good_as_its_producer_receipt(env, variant):
    saved = publish_target(env)
    digest = saved["artifact_id"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Stranger")
    if variant != "no_row":
        if variant == "missing_operation":
            operation_id = MISSING_OPERATION_ID
        else:
            operation_id = seed_load_receipt(env, load_ref=stranger_ref, artifact_id=digest, sha256=digest,
                                             size_bytes=saved["size_bytes"], **RECEIPT_VARIANTS[variant])
        seeded = seed_baseline(env, model_ref=stranger_ref, operation_id=operation_id, artifact_id=digest,
                               sha256=digest, size_bytes=saved["size_bytes"])

    target = env["root"] / "exports" / "model.mph"
    original = target.read_bytes()
    artifact_row = env["store"].get_metadata("artifacts", digest)
    calls_before = list(env["worker"].models[stranger_tag].calls)
    env["worker"].models[stranger_tag]._save_payload = b"stranger replacement bytes"

    if variant == "intact":
        saved_again = models.save_model(env["worker"], stranger_tag,
                                        _args(stranger_context, destination="exports/model.mph", overwrite=True))
        assert saved_again["status"] == "SAVED"
        assert hashlib.sha256(target.read_bytes()).hexdigest() == saved_again["sha256"]
        assert env["store"].get_metadata("artifacts", digest) == artifact_row
        row = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
        assert row["schema"] == BASELINE_V2
        assert row["load_lineage"] == seeded["load_lineage"]
        return

    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], stranger_tag,
                          _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", variant
    assert env["worker"].models[stranger_tag].calls == calls_before
    assert target.read_bytes() == original
    assert env["store"].get_metadata("artifacts", digest) == artifact_row
    if variant != "no_row":
        assert env["store"].get_metadata("revisions", baseline_key(stranger_ref)) == seeded


def test_replayed_lineage_is_not_inherited_by_an_unrelated_save(env):
    saved = publish_target(env)
    digest = saved["artifact_id"]
    owner_ref = env["context"]["model_ref"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Replay")
    operation_id = seed_load_receipt(env, load_ref=owner_ref, artifact_id=digest, sha256=digest,
                                     size_bytes=saved["size_bytes"])
    seed_baseline(env, model_ref=stranger_ref, operation_id=operation_id, artifact_id=digest,
                  sha256=digest, size_bytes=saved["size_bytes"])

    env["worker"].models[stranger_tag]._save_payload = b"replay model own bytes"
    fresh = models.save_model(env["worker"], stranger_tag,
                              _args(stranger_context, destination="exports/own.mph", overwrite=False))
    assert fresh["status"] == "SAVED"
    row = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert row["schema"] == BASELINE_V1
    assert "load_lineage" not in row

    target = env["root"] / "exports" / "model.mph"
    calls_before = list(env["worker"].models[stranger_tag].calls)
    env["worker"].models[stranger_tag]._save_payload = b"replay over a foreign target"
    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], stranger_tag,
                          _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "OVERWRITE_MODEL_LINEAGE_UNPROVEN"
    assert env["worker"].models[stranger_tag].calls == calls_before
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest



@pytest.mark.parametrize("damage", ["extra_field", "unknown_schema", "lineage_extra_field", "lineage_sha_mismatch"])
def test_malformed_saved_baseline_row_refuses_the_save_before_the_engine(env, damage):
    saved = publish_target(env)
    digest = saved["artifact_id"]
    key = baseline_key(env["context"]["model_ref"])
    damaged = dict(env["store"].get_metadata("revisions", key))
    if damage == "extra_field":
        damaged["unexpected_field"] = "tampered"
    elif damage == "unknown_schema":
        damaged["schema"] = "comsol-mcp.model-saved-baseline/9"
    elif damage == "lineage_extra_field":
        damaged["schema"] = BASELINE_V2
        damaged["load_lineage"] = {"load_operation": "model.load", "load_operation_id": "seeded-operation",
                                   "load_artifact_id": digest, "load_sha256": digest,
                                   "load_size_bytes": saved["size_bytes"], "unexpected_field": 1}
    else:
        damaged["schema"] = BASELINE_V2
        damaged["load_lineage"] = {"load_operation": "model.load", "load_operation_id": "seeded-operation",
                                   "load_artifact_id": digest, "load_sha256": "1" * 64,
                                   "load_size_bytes": saved["size_bytes"]}
    env["store"].put_metadata("revisions", key, damaged)

    target = env["root"] / "exports" / "model.mph"
    calls_before = list(env["worker"].models["m"].calls)
    env["worker"].models["m"]._save_payload = b"write over a damaged baseline"
    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], "m", _args(env["context"], destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "SAVED_STATE_UNKNOWN", damage
    assert env["worker"].models["m"].calls == calls_before
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest


def test_rolled_back_save_keeps_the_verified_lineage_for_the_retry(env, monkeypatch):
    saved = publish_target(env)
    digest = saved["artifact_id"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Retry")
    operation_id = seed_load_receipt(env, load_ref=stranger_ref, artifact_id=digest, sha256=digest,
                                     size_bytes=saved["size_bytes"])
    seeded = seed_baseline(env, model_ref=stranger_ref, operation_id=operation_id, artifact_id=digest,
                           sha256=digest, size_bytes=saved["size_bytes"])

    target = env["root"] / "exports" / "model.mph"
    original = target.read_bytes()
    real_register = models._register_saved_model
    state = {"fail_once": True}

    def flaky_register(*register_args, **register_kwargs):
        if state["fail_once"]:
            state["fail_once"] = False
            raise RuntimeError("injected registration failure")
        return real_register(*register_args, **register_kwargs)

    monkeypatch.setattr(models, "_register_saved_model", flaky_register)
    env["worker"].models[stranger_tag]._save_payload = b"attempt that rolls back"
    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], stranger_tag,
                          _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "EXECUTION_STATE_UNKNOWN"
    assert target.read_bytes() == original
    assert env["store"].get_metadata("artifacts", digest) is not None
    rolled_back = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert rolled_back == seeded
    receipt = json.loads(Path(raised.value.details["failure_receipt"]).read_text())
    assert receipt["stage"] == "register"
    assert receipt["destination_readback"]["state"] == "VERIFIED"
    assert receipt["destination_readback"]["sha256"] == digest
    assert "overwrite_recovery" not in receipt

    env["worker"].models[stranger_tag]._save_payload = b"retry that registers"
    retried = models.save_model(env["worker"], stranger_tag,
                                _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert retried["status"] == "SAVED"
    after = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert after["schema"] == BASELINE_V2
    assert after["load_lineage"] == seeded["load_lineage"]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == retried["sha256"]



def test_real_v1_load_row_is_verified_before_the_first_v2_upgrade(env):
    """Mixed-version control: an older v1 row written by a successful model.load.

    A previous build recorded the load in the v1 row itself, with no append-only
    field.  The rewrite revalidates that row and its producer operation before the
    origin is carried forward, so this model may save back to the registered target
    and the row then becomes v2 with the same origin.
    """
    saved = publish_target(env)
    digest = saved["artifact_id"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Legacy")
    operation_id = seed_load_receipt(env, load_ref=stranger_ref, artifact_id=digest, sha256=digest,
                                     size_bytes=saved["size_bytes"])
    legacy_row = {"schema": BASELINE_V1, "state": "SAVED", "model_ref": dict(stranger_ref),
                  "project_id": env["context"]["project_id"], "revision": 1, "saved_revision": 1,
                  "source_model_revision": 0, "artifact_id": digest, "sha256": digest,
                  "size_bytes": saved["size_bytes"], "operation": "model.load", "operation_id": operation_id}
    env["store"].put_metadata("revisions", baseline_key(stranger_ref), legacy_row)

    target = env["root"] / "exports" / "model.mph"
    env["worker"].models[stranger_tag]._save_payload = b"legacy row first save"
    saved_again = models.save_model(env["worker"], stranger_tag,
                                    _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert saved_again["status"] == "SAVED"
    upgraded = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert upgraded["schema"] == BASELINE_V2
    assert upgraded["load_lineage"] == {"load_operation": "model.load", "load_operation_id": operation_id,
                                        "load_artifact_id": digest, "load_sha256": digest,
                                        "load_size_bytes": saved["size_bytes"]}
    assert hashlib.sha256(target.read_bytes()).hexdigest() == saved_again["sha256"]

    env["worker"].models[stranger_tag]._save_payload = b"legacy row second save"
    again = models.save_model(env["worker"], stranger_tag,
                              _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert again["status"] == "SAVED"
    after = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert after["schema"] == BASELINE_V2 and after["load_lineage"] == upgraded["load_lineage"]



PROJECT_VARIANTS = {
    "attribution_foreign_project": {"metadata_project_id": None},
    "data_project_conflict": {"data_project_id": "project-2"},
    "metadata_project_conflict": {"metadata_project_id": "project-2"},
    "no_project_backend_attributed": {"metadata_project_id": None},
    "no_project_no_attribution": {"metadata_project_id": None},
    "projects_contradict": {"metadata_project_id": "project-1", "data_project_id": "project-2"},
    "result_execution_conflict": {"result_execution_project_id": "project-2"},
    "result_execution_only_match": {"metadata_project_id": None,
                                    "result_execution_project_id": "project-1"},
}
PROJECT_POSITIVE = ("no_project_backend_attributed", "result_execution_only_match")


@pytest.mark.parametrize("variant", sorted(PROJECT_VARIANTS))
def test_load_receipt_project_binding_must_be_closed(env, variant):
    """A load receipt either proves its project or proves nothing that authorizes a save.

    The visible project values of the durable producer record are checked against each
    other and against the calling project.  A record with no visible project value stays
    unproven unless the durable backend attribution of this exact ModelRef binds it,
    which is the equivalent trusted binding a legitimate older record can still carry.
    """
    saved = publish_target(env)
    digest = saved["artifact_id"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Project")
    binding_key = env["backend"]._model_project_key(stranger_ref)
    if variant == "no_project_no_attribution":
        del env["backend"].bindings[binding_key]
    if variant == "attribution_foreign_project":
        env["backend"].bindings[binding_key] = "project-2"
    operation_id = seed_load_receipt(env, load_ref=stranger_ref, artifact_id=digest, sha256=digest,
                                     size_bytes=saved["size_bytes"], **PROJECT_VARIANTS[variant])
    seeded = seed_baseline(env, model_ref=stranger_ref, operation_id=operation_id, artifact_id=digest,
                           sha256=digest, size_bytes=saved["size_bytes"])

    target = env["root"] / "exports" / "model.mph"
    original = target.read_bytes()
    artifact_row = env["store"].get_metadata("artifacts", digest)
    calls_before = list(env["worker"].models[stranger_tag].calls)
    env["worker"].models[stranger_tag]._save_payload = b"save attempt under project doubt"

    if variant in PROJECT_POSITIVE:
        saved_again = models.save_model(env["worker"], stranger_tag,
                                        _args(stranger_context, destination="exports/model.mph", overwrite=True))
        assert saved_again["status"] == "SAVED", variant
        row = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
        assert row["schema"] == BASELINE_V2
        assert row["load_lineage"] == seeded["load_lineage"]
        assert hashlib.sha256(target.read_bytes()).hexdigest() == saved_again["sha256"]
        return

    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], stranger_tag,
                          _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "OVERWRITE_MODEL_LINEAGE_UNPROVEN", variant
    assert env["worker"].models[stranger_tag].calls == calls_before
    assert target.read_bytes() == original
    assert env["store"].get_metadata("artifacts", digest) == artifact_row
    assert env["store"].get_metadata("revisions", baseline_key(stranger_ref)) == seeded


def test_unreadable_prior_baseline_value_refuses_the_save(env, monkeypatch):
    """A stored saved-baseline value that is not a row is unknown state, not a missing row.

    The durable row for this exact live ModelRef is read back as a non-mapping.  The save
    must stop before the engine rather than treat the corrupted value as no prior row and
    publish over it.
    """
    saved = publish_target(env)
    digest = saved["artifact_id"]
    key = baseline_key(env["context"]["model_ref"])
    target = env["root"] / "exports" / "model.mph"
    real_get_metadata = env["store"].get_metadata

    def corrupted_get_metadata(kind, metadata_key, *extra):
        if kind == "revisions" and metadata_key == key:
            return ["not a saved baseline row"]
        return real_get_metadata(kind, metadata_key, *extra)

    monkeypatch.setattr(env["store"], "get_metadata", corrupted_get_metadata)

    calls_before = list(env["worker"].models["m"].calls)
    env["worker"].models["m"]._save_payload = b"attempt over a corrupted baseline"
    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], "m",
                          _args(env["context"], destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "SAVED_STATE_UNKNOWN"
    assert env["worker"].models["m"].calls == calls_before
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    assert env["store"].get_metadata("artifacts", digest) is not None


def test_unreadable_project_attribution_keeps_the_load_origin(env, monkeypatch):
    """A project attribution that cannot be read is not a proven absence.

    The seeded load receipt is the shape an older record legitimately leaves: no visible
    project value anywhere, so the durable attribution of this exact ModelRef is the only
    project evidence.  While that attribution read fails, the unreadable state must not
    authorize a replacement and must not silently drop the recorded origin either.  The
    injected read point is the backend attribution, not the producer operation read.
    """
    saved = publish_target(env)
    digest = saved["artifact_id"]
    stranger_ref, stranger_tag, stranger_context = other_model(env, "Attribution")
    operation_id = seed_load_receipt(env, load_ref=stranger_ref, artifact_id=digest, sha256=digest,
                                     size_bytes=saved["size_bytes"], metadata_project_id=None)
    seeded = seed_baseline(env, model_ref=stranger_ref, operation_id=operation_id, artifact_id=digest,
                           sha256=digest, size_bytes=saved["size_bytes"])
    assert seeded["schema"] == BASELINE_V2

    real_binding = env["backend"].model_project_binding
    state = {"fail": False}

    def flaky_binding(ref, *extra):
        if state["fail"]:
            raise RuntimeError("injected project attribution read failure")
        return real_binding(ref, *extra)

    monkeypatch.setattr(env["backend"], "model_project_binding", flaky_binding)

    target = env["root"] / "exports" / "model.mph"
    original = target.read_bytes()
    artifact_row = env["store"].get_metadata("artifacts", digest)
    calls_before = list(env["worker"].models[stranger_tag].calls)

    state["fail"] = True
    with pytest.raises(Exception) as raised:
        models.save_model(env["worker"], stranger_tag,
                          _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert getattr(raised.value, "code", None) == "OVERWRITE_MODEL_LINEAGE_UNPROVEN"
    assert env["worker"].models[stranger_tag].calls == calls_before
    assert target.read_bytes() == original
    assert env["store"].get_metadata("revisions", baseline_key(stranger_ref)) == seeded

    fresh = models.save_model(env["worker"], stranger_tag,
                              _args(stranger_context, destination="exports/fresh.mph", overwrite=False))
    assert fresh["status"] == "SAVED"
    after = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert after["schema"] == BASELINE_V2
    assert after["load_lineage"] == seeded["load_lineage"], after
    assert after["artifact_id"] == fresh["artifact_id"]
    assert env["store"].get_metadata("artifacts", digest) == artifact_row

    state["fail"] = False
    resumed = models.save_model(env["worker"], stranger_tag,
                                _args(stranger_context, destination="exports/model.mph", overwrite=True))
    assert resumed["status"] == "SAVED"
    final = env["store"].get_metadata("revisions", baseline_key(stranger_ref))
    assert final["schema"] == BASELINE_V2
    assert final["load_lineage"] == seeded["load_lineage"]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == resumed["sha256"]
