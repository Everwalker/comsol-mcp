"""Synthetic managed checkpoints. No daemon, native session or engine."""
from zipfile import ZipFile, ZipInfo
from types import SimpleNamespace
from uuid import uuid4

import pytest

from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger, model_ref_from_mapping
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._operation_store import OperationStore
from test_unit_c_checkpoint_diff import PureWorker


@pytest.fixture
def case(tmp_path):
    worker = PureWorker()

    def save(path):
        with ZipFile(path, "x") as out:
            out.writestr(ZipInfo("model.xml"), b"synthetic checkpoint")

    worker.model_node.save = save
    store = OperationStore(tmp_path / "ledger.sqlite")
    service = ExecutionService(SessionLedger("s", "server"), worker, project_root=tmp_path)
    backend = ManagedBackend(tmp_path, store, service=service, worker=worker, registry={}, project_root=tmp_path)
    backend.worker_identity = dict(runtime_id="runtime", worker_instance_id="worker", connection_epoch=1)
    backend._require_g2_isolation = lambda: {"scope": "synthetic"}
    ref = service.bind_model("m", ownership="mcp_owned")["execution"]["model_ref"]
    backend._bind_model_project(ref, "p")
    backend.persist()

    def call(operation, body, **changes):
        execution = dict(model_ref=ref, project_id="p", session_id="s", request_id=uuid4().hex,
                         idempotency_key=uuid4().hex)
        if operation != "checkpoint.diff":
            execution["expected_revision"] = service.ledger.revision(model_ref_from_mapping(ref))
        execution.update(changes)
        return backend._invoke_g2_model(operation, body, execution, uuid4().hex, None)

    try:
        yield SimpleNamespace(b=backend, w=worker, ref=ref, call=call)
    finally:
        backend.close()
        store.close()


def create(case):
    result = case.call("checkpoint.create", {"label": "baseline"})
    assert result["success"], result
    row = result["data"]
    assert row["project_id"] == "p"
    assert row["source_binding"]["model_ref"] == case.ref
    assert row["isolation_proof"] == {"scope": "synthetic"}
    stored = case.b.store.get_metadata("checkpoints", row["sha256"])
    assert stored == {k: v for k, v in row.items() if k != "isolation_proof"}
    return stored


@pytest.fixture
def isolated_pointer(monkeypatch):
    import sys
    from types import ModuleType
    server = ModuleType("comsol_mcp._server")
    server.session_server = SimpleNamespace()
    model = ModuleType("comsol_mcp._model")
    model._set_current_model = lambda *a, **kw: None
    monkeypatch.setitem(sys.modules, server.__name__, server)
    monkeypatch.setitem(sys.modules, model.__name__, model)


def test_create_diff_restore(case, isolated_pointer):
    row = create(case)
    case.w.model_node.children["param"].expr["length"] = ("3[mm]", "length", "mm")
    diff = case.call("checkpoint.diff", {"left": "current", "right": row["checkpoint_id"]})
    assert diff["success"] and diff["data"]["comparison"]["status"] == "DIFFERENT", diff
    assert diff["data"]["changes"] and diff["data"]["cleanup"]["complete"]
    args = {"checkpoint_id": row["checkpoint_id"]}
    with pytest.raises(ExecutionContractError) as error:
        case.call("checkpoint.restore", args, expected_revision=row["source_revision"] + 1)
    assert error.value.code == "REVISION_CONFLICT"
    result = case.call("checkpoint.restore", args)
    new = result["data"]["model_ref"]
    assert result["success"] and result["data"]["old_model_ref"] == case.ref != new
    assert case.b.model_project_binding(new)["project_id"] == "p"
    assert case.b.service.ledger._models["m"].retired
    assert case.w.models[new["model_tag"]].children["param"].expr["length"][0] == "1[mm]"


def test_creation_requires_authority(case):
    for body, changes in [({"project_id": "q"}, {}), ({}, {"project_id": "q"}),
                          ({}, {"project_id": None}), ({}, {"model_ref": None})]:
        with pytest.raises(ExecutionContractError):
            case.call("checkpoint.create", {"label": "cp", **body}, **changes)
    key = case.b._model_project_key(case.ref)
    case.b.store.put_metadata("revisions", key, {"revision": 0, "model_ref": case.ref})
    with pytest.raises(ExecutionContractError):
        case.call("checkpoint.create", {"label": "cp"})
    assert not case.b.store.list_metadata("checkpoints")
    assert not list(case.b.project_root.rglob("*.mph"))


def test_restore_rejects_unproven_sources(case):
    row = create(case)
    other = dict(case.ref, generation=case.ref["generation"] + 1)
    for change in [{"project_id": None}, {"project_id": "q"}, {"source_binding": None},
                   {"source_model_ref": other}, {"source_binding": dict(row["source_binding"], model_ref=other)},
                   {"source_model_ref": dict(case.ref, generation=True)},
                   {"source_binding": {"model_ref": case.ref}}, {"source_revision": -1}, {"sha256": None}]:
        edited = {k: v for k, v in {**row, **change}.items() if v is not None}
        case.b.store.put_metadata("checkpoints", row["sha256"], edited)
        with pytest.raises(ExecutionContractError):
            case.call("checkpoint.restore", {"checkpoint_id": row["checkpoint_id"], "authorization_ref": "consent"})
    case.b.store.persist_checkpoint(row["sha256"], row)
    with pytest.raises(ExecutionContractError):
        case.call("checkpoint.restore", {"checkpoint_id": row["sha256"]}, project_id="q")
    case.b.store.persist_checkpoint("duplicate", dict(row, project_id="q"))
    with pytest.raises(ExecutionContractError) as error:
        case.call("checkpoint.restore", {"checkpoint_id": row["checkpoint_id"]})
    assert error.value.code == "CHECKPOINT_CONFLICT"
    assert not any(c[0] in {"load", "remove"} for c in case.w.calls)


def test_same_bytes_never_replace_foreign_checkpoint(case):
    row = create(case)
    foreign = dict(row, project_id="q")
    case.b.store.persist_checkpoint(row["sha256"], foreign)
    with pytest.raises(ExecutionContractError) as error:
        case.call("checkpoint.create", {"label": "next"})
    assert error.value.code == "CHECKPOINT_CONFLICT"
    assert case.b.store.list_metadata("checkpoints") == [foreign]

    case.b._artifacts({"data": {"path": row["path"]}}, "save_main_model_snapshot")
    assert case.b.store.list_metadata("checkpoints") == [foreign]


def test_transaction_recovery_keeps_exact_source(case, isolated_pointer):
    result = case.call("transaction.apply", {"actions": [], "checkpoint_policy": "before"})
    assert result["success"], result
    [row] = case.b.store.list_metadata("checkpoints")
    assert row["recovery_only"] and row["source_model_ref"] == case.ref
    assert "source_binding" not in row and row["project_id"] == "p"
    body = {"transaction_id": result["data"]["transaction_id"], "strategy": "restore"}
    restored = case.call("transaction.recover", body)
    assert restored["success"] and restored["data"]["old_model_ref"] == case.ref


def test_sessionless_transaction_is_not_a_project_checkpoint(case):
    key = case.b._model_project_key(case.ref)
    case.b._model_project_bindings.clear()
    case.b.store.put_metadata("revisions", key, dict(revision=0, model_ref=case.ref, attribution="UNATTRIBUTED"))
    result = case.call("transaction.apply", {"actions": [], "checkpoint_policy": "before"}, project_id=None)
    assert result["success"]
    [row] = case.b.store.list_metadata("checkpoints")
    assert row["recovery_only"] and "project_id" not in row
    with pytest.raises(ExecutionContractError):
        case.call("checkpoint.restore", {"checkpoint_id": row["checkpoint_id"]})
    assert not any(c[0] == "load" for c in case.w.calls)


@pytest.mark.parametrize("route", ["checkpoint.restore", "transaction.recover"])
@pytest.mark.parametrize("origin", ["unattributed", "foreign"])
def test_checkpoint_authority_before_read(case, monkeypatch, route, origin):
    from pathlib import Path

    row = create(case)
    path = Path(row["path"])
    if origin == "unattributed":
        del row["project_id"]
    else:
        row["project_id"] = "other-project"
    case.b.store.persist_checkpoint(row["sha256"], row)
    args = {"checkpoint_id": row["checkpoint_id"]}
    if route == "transaction.recover":
        case.b.transactions.put(dict(transaction_id="tx", model_ref=case.ref, **args))
        args = {"transaction_id": "tx", "strategy": "restore"}

    opened = []
    original_open = Path.open

    def observe_open(self, *a, **kw):
        if self == path:
            opened.append(self)
        return original_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", observe_open)
    with pytest.raises(ExecutionContractError) as exc:
        case.call(route, args)
    assert exc.value.code == "PROJECT_IDENTITY_MISMATCH"
    assert not opened
    assert not any(c[0] in {"load", "remove"} for c in case.w.calls)
    assert case.b.store.get_metadata("checkpoints", row["sha256"]) == row
    assert case.b.service.ledger.revision(model_ref_from_mapping(case.ref)) == row["source_revision"]
