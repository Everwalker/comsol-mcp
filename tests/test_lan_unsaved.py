from pathlib import Path
from types import SimpleNamespace

import pytest

from comsol_mcp._lan_unsaved import disconnect_blocker
from tests.test_g3_managed_models import env, _args, _seed_durable_create_baseline, models


@pytest.fixture
def check(env):
    lifecycle = dict(project_id="project-1", session_id="session-1",
                     server_instance_id="server-1", server_ownership="mcp_managed")
    runtime = SimpleNamespace(**lifecycle, service=env["service"], backend=env["backend"],
                              project_root=env["root"])
    return lambda **changes: disconnect_blocker(runtime, {**lifecycle, **changes})


def _produce(env, operation, **kwargs):
    store = env["store"]
    state = env["service"].ledger._models["m"]
    key = f"{operation}-{state.revision}"
    row, _ = store.begin(request_id=key, idempotency_key=key,
                         request_hash="d" * 64, operation=operation, metadata={})
    oid = row["operation_id"]
    ctx = dict(env["context"], operation_id=oid, source_revision=state.revision)
    if operation == "model.save":
        data = models.save_model(env["worker"], "m", _args(ctx, overwrite=False, **kwargs))
        state.revision += 1
    else:
        data = models.load_model(env["worker"], "", _args(ctx, **kwargs))
    store.finish(oid, status="SUCCEEDED", result={
        "success": True, "execution": {"operation_id": oid}, "data": data})
    return data


def test_save_reopen_and_edit_one_of_two_models(env, check):
    _seed_durable_create_baseline(env)
    assert check() == ("UNSAVED_CHANGES", env["ref"])
    saved = _produce(env, "model.save", destination="saved.mph")
    assert check() is None
    loaded = _produce(env, "model.load", artifact_id=saved["artifact_id"])
    ledger = env["service"].ledger
    state = ledger._models[loaded["model_tag"]]
    ledger.mark_external_observed(state.ref, fingerprint=state.fingerprint)
    assert check() is None
    state.revision += 1
    assert check() == ("UNSAVED_CHANGES", loaded["model_ref"])
    ledger.retire_model(state.ref)
    assert check() is None
    # The registered copy, not the user-facing export, backs model.load.
    Path(env["worker"].models[loaded["model_tag"]]._path).unlink()
    assert check() == ("SAVED_STATE_UNKNOWN", env["ref"])


def test_save_after_edit_advances_baseline(env, check):
    _produce(env, "model.save", destination="first.mph")
    state = env["service"].ledger._models["m"]
    state.revision += 1
    assert check() == ("UNSAVED_CHANGES", env["ref"])
    _produce(env, "model.save", destination="second.mph")
    assert check() is None


def test_unknown_busy_and_shared(env, check):
    assert check() == ("SAVED_STATE_UNKNOWN", env["ref"])
    state = env["service"].ledger._models["m"]
    state.dirty = True
    assert check() == ("MODEL_STATE_UNKNOWN", env["ref"])
    state.active_operation_id = "active"
    assert check() == ("SESSION_BUSY", env["ref"])
    assert check(server_ownership="shared") is None
    assert check(server_instance_id="other") == ("MODEL_STATE_UNKNOWN", None)


@pytest.mark.parametrize("alias", ["operation_call", "registry_call"])
def test_gateway_preserves_only_the_exact_producer(env, check, monkeypatch, alias):
    _produce(env, "model.save", destination="gateway.mph")
    store = env["store"]
    original = store.get_operation
    scope = {"project_id": "project-1", "session_id": "session-1"}
    inner = {"operation_id": "model.save", "arguments": {}}
    def wrapped(key):
        return {**original(key), "operation": alias, "metadata": {
            "operation": alias, "arguments": inner, "execution": scope}}
    monkeypatch.setattr(store, "get_operation", wrapped)
    assert check() is None
    inner["operation_id"] = "model.create"
    assert check()[0] == "SAVED_STATE_UNKNOWN"
    inner["operation_id"] = "model.save"
    scope["project_id"] = "foreign"
    assert check()[0] == "SAVED_STATE_UNKNOWN"
