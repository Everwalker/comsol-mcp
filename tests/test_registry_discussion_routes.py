"""Offline fallback behaviour with real checkpoint metadata and a recording Worker."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from comsol_mcp import _g3_ops
from comsol_mcp._execution_contract import ExecutionContractError, model_ref_from_mapping
from tests.test_g2_security_guards import (  # noqa: F401
    _authorized_checkpoint, _execution, _install_trial_checkpoint, backend_context,
)


def _call(backend, operation, arguments, execution=None, *, via="operation_call"):
    payload = {"operation_id": operation, "arguments": arguments}
    return backend.invoke(via, payload, execution or {}, f"test-{operation}", None)


def test_checkpoint_queries_read_metadata_and_recheck_the_file(backend_context):
    backend, worker, _, ref = backend_context
    checkpoint = _install_trial_checkpoint(backend, ref)
    execution = {"project_id": "project-1"}
    with pytest.raises(ExecutionContractError) as missing:
        _call(backend, "checkpoint.list", {})
    assert missing.value.code == "INVALID_REQUEST"

    listed = _call(backend, "checkpoint.list", {}, execution)
    assert listed["success"] is True
    assert listed["data"] == {"status": "SUCCEEDED", "checkpoints": [checkpoint]}

    def inspect(identifier):
        return _call(backend, "checkpoint.inspect", {"checkpoint_id": identifier}, execution, via="registry_call")

    assert inspect(checkpoint["checkpoint_id"])["data"] == {
        "status": "SUCCEEDED", "checkpoint": checkpoint, "hash_verified": True,
    }
    Path(checkpoint["path"]).write_bytes(b"changed after registration")
    changed = inspect(checkpoint["sha256"])
    assert changed["success"] is True
    assert changed["data"] == {"status": "FAILED", "checkpoint": checkpoint, "hash_verified": False}
    unknown = inspect("unknown")
    assert unknown["success"] is False and unknown["error"]["code"] == "NODE_NOT_FOUND"
    assert unknown["error"]["safe_retry"] is False
    assert worker.calls == []


@pytest.mark.parametrize("has_checkpoint,code", [
    (False, "CHECKPOINT_RESTORE_REQUIRES_REBIND"),
    (True, "ARTIFACT_MISSING"),
])
def test_recover_refuses_absent_or_changed_checkpoint(backend_context, monkeypatch, has_checkpoint, code):
    backend, worker, service, ref = backend_context
    # Only the owned-server proof is simulated. Use the real transaction lookup and restore checks.
    isolation = Mock(return_value={"scope": "recording-worker"})
    monkeypatch.setattr(backend, "_require_g2_isolation", isolation)
    record = {"transaction_id": "txn", "model_ref": ref}
    if has_checkpoint:
        checkpoint = _authorized_checkpoint(backend_context, monkeypatch)
        project_id = checkpoint["project_id"]
        revision = checkpoint["source_revision"]
        record["checkpoint_id"] = checkpoint["checkpoint_id"]
        Path(checkpoint["path"]).write_bytes(b"changed before recovery")
        isolation.reset_mock()
    else:
        project_id, revision = "project-1", 0
        backend._bind_model_project(ref, project_id)
    backend.transactions.put(record)
    execution = _execution(ref, project_id=project_id, expected_revision=revision, idempotency_key="recover-1")
    with pytest.raises(ExecutionContractError) as refused:
        _call(backend, "transaction.recover", {"transaction_id": "txn", "strategy": "restore"}, execution)
    assert refused.value.code == code
    isolation.assert_called()
    assert not any(call[0] in {"load", "remove", "save"} for call in worker.calls)
    assert service.ledger.revision(model_ref_from_mapping(ref)) == revision


def test_registry_fallback_discovers_recovery_and_respects_domain_and_profile(backend_context):
    backend, worker, _, _ = backend_context
    target = "transaction.recover"
    listed = _call(backend, "registry.list", {"domain": "transaction"})["data"]["operations"]
    assert {row["domain"] for row in listed} == {"transaction"}
    described = _call(backend, "registry.describe", {"operation_id": target})["data"]
    assert described in listed and described["effect"] == "WRITE"
    assert {"transaction_id", "strategy", "expected_revision"} <= set(described["input_schema"]["required"])

    query = {"query": target.upper(), "domain": "transaction"}
    hits = _call(backend, "registry.search", query, via="registry_call")["data"]["operations"]
    assert hits[0] == {**described, "score": 3}
    assert _call(backend, "registry.search", {**query, "domain": "mesh"})["data"]["operations"] == []
    manifest = _call(backend, "registry.manifest", {"profile": "expert"})["data"]
    assert manifest["profile"] == "expert" and described in manifest["operations"]
    assert "mesh.import" not in {row["operation_id"] for row in manifest["operations"]}
    assert worker.calls == []


def test_geometry_render_refuses_existing_destination_before_model_access(tmp_path):
    target = tmp_path / "existing.png"
    target.write_bytes(b"keep this file")
    with pytest.raises(ExecutionContractError) as refused:
        _g3_ops.dispatch("plot.geometry_render", SimpleNamespace(project_root=tmp_path), "m", {
            "geometry": {"segments": [{"collection": "geom", "tag": "geom1"}]},
            "mode": "geometry", "options": {"destination": target.name},
        })
    assert refused.value.code == "DESTINATION_EXISTS"
    assert target.read_bytes() == b"keep this file"
