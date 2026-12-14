"""Synthetic end-to-end checks of the seven remaining artifact callers.

Real filesystem bindings, publishers, registration and SQLite are exercised;
the model, Desktop and project-authority inputs are synthetic. No COMSOL or
real project is contacted. Each root swap occurs after admission.
"""
from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from comsol_mcp import _artifact_store as artifacts
from comsol_mcp import _g3_exports as exports
from comsol_mcp import _g3_model_domains as domains
from comsol_mcp import _g3_managed_models as models
from comsol_mcp import _g3_model_delivery as delivery
from comsol_mcp import _g3_parameter_io as parameters
from comsol_mcp._execution_contract import ExecutionContractError, ModelRef
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._project_root import close_binding_releasing, open_project_root_binding


PROJECT = "project-t37-batch2"
ENDPOINT = "127.0.0.1:24567"
ATTACKER = b"attacker-controlled bytes from a replacement project root"
ATTACKER_DIGEST = hashlib.sha256(ATTACKER).hexdigest()
PAYLOAD = b"legitimate synthetic project artifact"
REF = ModelRef("session-test", "server-test", "m", 1).as_dict()
CASES = ("exports", "domains", "saved_model", "recipe", "parameter", "backend", "desktop")
PUBLISH_CASES = ("exports", "domains", "recipe", "parameter", "desktop")
REFUSALS = {"ACCESS_VIOLATION", "PROJECT_WORKSPACE_IDENTITY_MISMATCH"}


def _context(root, store, binding):
    return {
        "project_root": str(root), "project_root_binding": binding,
        "project_id": PROJECT, "operation_store": store, "backend": object(),
        "host_identity": artifacts.local_artifact_host_identity(),
        "engine_host_identity": artifacts.local_engine_host_identity(ENDPOINT),
        "request_id": "request-b2c", "operation_id": "operation-b2c",
        "model_ref": REF, "source_revision": 0,
    }


def _run_case(case, root, store, binding, monkeypatch):
    context = _context(root, store, binding)
    source = root / "stage" / "source.bin"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(PAYLOAD)
    (root / "out").mkdir(exist_ok=True)

    if case == "exports":
        return exports._publish_and_register(context, source, "out/result.bin", role="test_export",
            artifact_type="application/octet-stream", format_version="test/1", provenance={})
    if case == "domains":
        return domains._publish_export(context, source.parent, source, "out/result.bin",
            role="test_export", artifact_type="application/octet-stream")
    if case == "saved_model":
        return models._register_saved_model(context, "stage/source.bin",
            sha256=hashlib.sha256(PAYLOAD).hexdigest(), size=len(PAYLOAD))
    if case == "recipe":
        monkeypatch.setattr(models, "_model_state", lambda *_: (None, None, None))
        monkeypatch.setattr(models, "_resolve_recipe_source", lambda *_: (
            {"sha256": "a" * 64, "artifact_id": "a" * 64, "relative_path": "src/Fixture.java"},
            {}, {"entrypoint": "Fixture"}, None))
        monkeypatch.setattr(delivery, "_current_version", lambda *_: "6.4.293")
        monkeypatch.setattr(models, "_validate_test_refs", lambda *_a, **_kw: [{"test_ref": "smoke"}])
        return models.recipe_register(None, "m", {
            "source_artifact": "a" * 64, "input_schema": {"type": "object"},
            "test_refs": ["smoke"], "_managed_context": context})
    if case == "parameter":
        monkeypatch.setattr(parameters, "_verified_projection", lambda *_: (["default"], []))
        return parameters._export_table(None, "m", {
            "format": "json", "destination": "out/parameters.json", "_managed_context": context})
    if case == "backend":
        from comsol_mcp._managed_backend import ManagedBackend
        service = SimpleNamespace(ledger=SimpleNamespace(permissions={"project_write"}, session_id="session-test"))
        backend = ManagedBackend(root.parent / "backend-home", store, service=service,
                                 registry={}, project_root=root)
        backend.endpoint_key = ENDPOINT
        args = {"project_id": PROJECT, "idempotency_key": "key-b2c", "path": "stage/source.bin",
                "role": "test_source", "classification": "project_local"}
        execution = {"project_id": PROJECT, "idempotency_key": "key-b2c", "request_id": "request-b2c"}
        try:
            if binding is None:
                return backend._register_project_artifact(args, execution, "operation-b2c")
            with backend.project_root_scope(binding, project_id=PROJECT):
                assert backend.project_root_binding is binding
                return backend._register_project_artifact(args, execution, "operation-b2c")
        finally:
            backend.close()
    if case == "desktop":
        from comsol_mcp._control_daemon import ControlDaemon
        from comsol_mcp._managed_backend import ManagedBackend
        ref = ModelRef("session-test", "server-test", "m", 1)
        ledger = SimpleNamespace(session_id="session-test", _state_for=lambda _: SimpleNamespace(dirty=False),
                                 model_ownership={"m": "mcp_owned"},
                                 permissions={"project_write", "host_control"})
        service = SimpleNamespace(ledger=ledger)
        with patch.dict(os.environ, {"COMSOL_MCP_HOST_CONTROL": "1"}):
            backend = ManagedBackend(root.parent / "desktop-backend-home", store, service=service,
                                     registry={}, project_root=root)
        backend.endpoint_key = ENDPOINT
        backend.model_project_binding = lambda _: {"attribution": "PROJECT_BOUND", "project_id": PROJECT}
        authority = ProjectAuthority(store, workspace_root=root.parent,
            permission_provider=lambda: {"project_write", "host_control"},
            grant_ceiling={"project_write", "host_control"})
        authority.admitted = None
        authority.authorize_operation = lambda project_id, permission: {
            "project_id": project_id, "workspace": str(root)}
        real_bind = authority.bind_project_workspace

        def bind(project):
            assert project == {"project_id": PROJECT, "workspace": str(root)}
            authority.admitted = real_bind(project)
            return authority.admitted

        authority.bind_project_workspace = bind
        daemon = SimpleNamespace(
            store=store, project_authority=authority,
            _default_backend=backend,
            _desktop_parent_claim=lambda _: {"operation": "desktop.capture", "metadata": {"project_id": PROJECT}},
            _desktop_capture_backend=lambda *_: {"service": service, "backend": backend},
            _desktop_pinned_capture_current=lambda *_: True,
        )
        daemon._desktop_host_grants = ControlDaemon._desktop_host_grants.__get__(daemon, SimpleNamespace)
        daemon._desktop_publish_authorization = ControlDaemon._desktop_publish_authorization.__get__(daemon, SimpleNamespace)
        value = {"image_bytes": PAYLOAD, "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
                 "model_ref": ref.as_dict(), "width": 1, "height": 1,
                 "target_identity_fingerprint": "target", "window_identity_fingerprint": "target",
                 "scope": "target_window", "region": "window", "format": "PNG"}
        try:
            return ControlDaemon._publish_desktop_capture(daemon, PROJECT,
                SimpleNamespace(operation_id="capture-op", request_id="capture-request"), value)
        finally:
            backend.close()
            assert authority.admitted is not None and authority.admitted._closed
    raise AssertionError(case)


@pytest.mark.parametrize("operation,swap_when", [
    ("save", "before_call"), ("save", "during_save"), ("save", "before_registration"),
    ("clone", "before_call"), ("clone", "during_save"),
])
def test_model_save_and_clone_never_stage_into_replaced_workspace(operation, swap_when, tmp_path, monkeypatch):
    # The engine double writes a readable MPH archive: with arbitrary bytes the save-side container
    # gate refuses before the registration step this case injects its workspace swap into, so the
    # swap would never run and the case would stop covering what it is about.
    def archive_bytes(payload: bytes) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("model/state.xml", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, payload)
        return buffer.getvalue()

    saved_bytes = archive_bytes(b"SYNTHETIC MODEL BYTES")
    root = tmp_path / "workspace"
    replacement = tmp_path / "replacement"
    root.mkdir()
    replacement.mkdir()
    (root / "out").mkdir()
    (replacement / "out").mkdir()
    (replacement / "sentinel.txt").write_bytes(ATTACKER)
    binding = open_project_root_binding(root)
    context = _context(root, SimpleNamespace(get_metadata=lambda *_: None), binding)
    context.update(execution_service=object(), backend=object())
    monkeypatch.setattr(models, "_model_state", lambda *_: (None, None, None))
    moved = tmp_path / "admitted-workspace"
    dispatched = []

    def swap():
        os.rename(root, moved)
        os.rename(replacement, root)

    class Model:
        java = None

        def __init__(self):
            self.java = self

        def _call(self, method, *args):
            if method == "getFilePath":
                return ""
            assert method == "saveModelPackage"
            dispatched.append(Path(args[0]))
            if swap_when == "during_save":
                swap()
            Path(args[0]).write_bytes(saved_bytes)
            return {"saved": True}

    model = Model()
    client = SimpleNamespace(model=lambda _: model, tags=lambda: ["m"])
    worker = SimpleNamespace(client=lambda: client, backend_snapshot=lambda _: {"source": "unchanged"})
    if swap_when == "before_call":
        swap()
    elif swap_when == "before_registration":
        real_register = models._register_saved_model

        def swap_then_register(*args, **kwargs):
            swap()
            return real_register(*args, **kwargs)

        monkeypatch.setattr(models, "_register_saved_model", swap_then_register)
    try:
        with pytest.raises(ExecutionContractError) as error:
            if operation == "save":
                models.save_model(worker, "m", {"destination": "out/example.mph", "overwrite": False,
                                               "_managed_context": context})
            else:
                models.clone_model(worker, "m", {"label": "copy", "_managed_context": context})
        assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == ["out", "sentinel.txt"]
        assert (root / "sentinel.txt").read_bytes() == ATTACKER
        if swap_when == "before_call":
            assert not dispatched
            assert error.value.code == "PROJECT_WORKSPACE_IDENTITY_MISMATCH"
        else:
            assert len(dispatched) == 1
            assert error.value.code == "EXECUTION_STATE_UNKNOWN"
            assert error.value.details["safe_retry"] is False
            receipt = Path(error.value.details["failure_receipt"])
            assert not receipt.is_relative_to(root)
            assert json.loads(receipt.read_text())["retained_mph"]["sha256"] == hashlib.sha256(saved_bytes).hexdigest()
            assert dispatched[0].read_bytes() == saved_bytes
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("swap_when", ["before_call", "before_directory_creation"])
def test_recipe_never_creates_or_reads_in_replaced_workspace(swap_when, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    replacement = tmp_path / "replacement"
    root.mkdir()
    replacement.mkdir()
    (replacement / "sentinel.txt").write_bytes(ATTACKER)
    binding = open_project_root_binding(root)
    moved = tmp_path / "admitted-workspace"
    context = _context(root, SimpleNamespace(), binding)
    monkeypatch.setattr(models, "_model_state", lambda *_: (None, None, None))
    monkeypatch.setattr(models, "_resolve_recipe_source", lambda *_: (
        {"sha256": "a" * 64, "artifact_id": "a" * 64, "relative_path": "src/Fixture.java"},
        {}, {"entrypoint": "Fixture"}, None))
    monkeypatch.setattr(delivery, "_current_version", lambda *_: "6.4.293")
    monkeypatch.setattr(models, "_validate_test_refs", lambda *_a, **_kw: [{"test_ref": "smoke"}])

    def swap():
        os.rename(root, moved)
        os.rename(replacement, root)

    if swap_when == "before_call":
        swap()
    else:
        real_ensure = artifacts._ensure_pinned_registered_directory

        def swap_then_ensure(*args):
            swap()
            return real_ensure(*args)

        monkeypatch.setattr(artifacts, "_ensure_pinned_registered_directory", swap_then_ensure)
    try:
        with pytest.raises(ExecutionContractError):
            models.recipe_register(None, "m", {"source_artifact": "a" * 64,
                "input_schema": {"type": "object"}, "test_refs": ["smoke"], "_managed_context": context})
        assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == ["sentinel.txt"]
        assert (root / "sentinel.txt").read_bytes() == ATTACKER
    finally:
        close_binding_releasing(binding, None)


def _swap(root, replacement):
    os.rename(root, root.parent / "admitted-root")
    os.rename(replacement, root)


def _monitor_replacement_reads(monkeypatch, root):
    """Record read-capable opens of regular files beneath the swapped-in root."""
    state = {"active": False, "reads": []}
    real_os_open, real_open, real_io_open = os.open, builtins.open, io.open

    def observe(fd):
        if not state["active"] or not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        if sys.platform == "darwin":
            import fcntl
            path = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0])
        elif sys.platform.startswith("linux"):
            path = os.readlink(f"/proc/self/fd/{fd}")
        else:
            pytest.fail("replacement read monitoring requires fd path discovery")
        if os.path.commonpath((str(root), path)) == str(root):
            state["reads"].append(path)

    def os_open(path, flags, *args, **kwargs):
        fd = real_os_open(path, flags, *args, **kwargs)
        if flags & os.O_ACCMODE != os.O_WRONLY:
            observe(fd)
        return fd

    def wrap_open(original):
        def open_file(file, mode="r", *args, **kwargs):
            handle = original(file, mode, *args, **kwargs)
            if "r" in mode or "+" in mode:
                observe(handle.fileno())
            return handle
        return open_file

    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {os_open})
    monkeypatch.setattr(builtins, "open", wrap_open(real_open))
    monkeypatch.setattr(io, "open", wrap_open(real_io_open))
    return state


def test_replacement_read_monitor_detects_file_open(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "attack.bin").write_bytes(ATTACKER)
    monitor = _monitor_replacement_reads(monkeypatch, root)
    _swap(root, replacement)
    monitor["active"] = True
    try:
        assert (root / "attack.bin").read_bytes() == ATTACKER
    finally:
        monitor["active"] = False
    assert monitor["reads"] == [str(root / "attack.bin")]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("mode", ["pinned", "swap_registration"])
def test_registration_uses_admitted_root(case, mode, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    seen = {}
    read_monitor = _monitor_replacement_reads(monkeypatch, root)
    real_register = artifacts.register_project_artifact

    def register(*args, **kwargs):
        seen["binding"] = kwargs.get("project_root_binding")
        seen["identity"] = kwargs.get("expected_project_identity")
        assert seen["binding"] is not None
        assert tuple(seen["identity"]) == tuple(binding.identity)
        if mode == "swap_registration":
            path = replacement / args[2]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(ATTACKER)
            _swap(root, replacement)
            seen["swapped"] = True
            read_monitor["active"] = True
        result = real_register(*args, **kwargs)
        seen["result"] = result
        return result

    monkeypatch.setattr(artifacts, "register_project_artifact", register)
    try:
        if mode == "pinned":
            result = _run_case(case, root, store, binding, monkeypatch)
            assert result
            registered = seen["result"]
            row = store.get_metadata("artifacts", registered["sha256"])
            assert row is not None and row["project_id"] == PROJECT
            assert (root / row["path"]).read_bytes() != ATTACKER
        elif case == "parameter":
            result = _run_case(case, root, store, binding, monkeypatch)
            assert result["status"] == "PARTIAL_FAILURE"
            assert result["failed"][0]["code"] in REFUSALS
        else:
            with pytest.raises(ExecutionContractError) as raised:
                _run_case(case, root, store, binding, monkeypatch)
            assert raised.value.code in REFUSALS
        if mode == "swap_registration":
            assert seen.get("swapped")
            read_monitor["active"] = False
            assert read_monitor["reads"] == []
            assert not (root / "g2_artifacts" / "registered").exists()
        assert store.get_metadata("artifacts", ATTACKER_DIGEST) is None
    finally:
        read_monitor["active"] = False
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("case", PUBLISH_CASES)
def test_publication_refuses_root_replaced_after_admission(case, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    name = "publish_project_file_no_clobber" if case in {"exports", "domains"} else "publish_parameter_table_bytes_no_clobber"
    real_publish = getattr(artifacts, name)
    seen = {}

    def publish(*args, **kwargs):
        assert tuple(kwargs["expected_project_identity"]) == tuple(binding.identity)
        # The attacker recreates the expected directory structure so ordinary
        # destination validation cannot hide a missing root-identity check.
        (replacement / args[1]).parent.mkdir(parents=True, exist_ok=True)
        if name == "publish_project_file_no_clobber":
            source = Path(args[2])
            copy = replacement / source.relative_to(root)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(source.read_bytes())
        _swap(root, replacement)
        seen["swapped"] = True
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(artifacts, name, publish)
    try:
        with pytest.raises(ExecutionContractError) as raised:
            _run_case(case, root, store, binding, monkeypatch)
        assert raised.value.code in REFUSALS
        assert seen.get("swapped")
        assert store.get_metadata("artifacts", ATTACKER_DIGEST) is None
        assert not (root / "g2_artifacts" / "registered").exists()
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("case", CASES)
def test_legacy_caller_without_binding_remains_compatible(case, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    real_register = artifacts.register_project_artifact
    seen = {}

    def register(*args, **kwargs):
        if case == "desktop":
            # Desktop admits its own workspace even when the outer caller has
            # no existing binding; there is no unpinned Desktop route.
            assert kwargs.get("project_root_binding") is not None
            assert kwargs.get("expected_project_identity") is not None
        else:
            assert kwargs.get("project_root_binding") is None
            assert kwargs.get("expected_project_identity") is None
        result = real_register(*args, **kwargs)
        seen["result"] = result
        return result

    monkeypatch.setattr(artifacts, "register_project_artifact", register)
    assert _run_case(case, root, store, None, monkeypatch)
    assert store.get_metadata("artifacts", seen["result"]["sha256"]) is not None


def test_saved_model_existing_registration_refuses_moved_registered_file(tmp_path):
    """A reused SQLite row must not authorize the same inode under a new root."""
    root = tmp_path / "workspace"
    (root / "stage").mkdir(parents=True)
    (root / "stage" / "source.mph").write_bytes(PAYLOAD)
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    context = _context(root, store, binding)
    context["backend"] = SimpleNamespace(endpoint_key=ENDPOINT)
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    try:
        first = models._register_saved_model(context, "stage/source.mph", sha256=digest, size=len(PAYLOAD))
        reused = models._register_saved_model(context, "stage/source.mph", sha256=digest, size=len(PAYLOAD))
        assert first["sha256"] == reused["sha256"] == digest
        registered = Path(first["path"])
        (replacement / registered.parent).mkdir(parents=True)
        _swap(root, replacement)
        os.rename(root.parent / "admitted-root" / registered, root / registered)
        with pytest.raises(ExecutionContractError) as raised:
            models._register_saved_model(context, "stage/source.mph", sha256=digest, size=len(PAYLOAD))
        assert raised.value.code in REFUSALS
        assert store.get_metadata("artifacts", ATTACKER_DIGEST) is None
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("case", ["saved_model", "recipe"])
def test_reuse_refuses_swap_before_bound_read_without_reading_replacement(case, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    context = _context(root, store, binding)
    context["backend"] = SimpleNamespace(endpoint_key=ENDPOINT)
    try:
        result = _run_case(case, root, store, binding, monkeypatch)
        digest = result["sha256"] if case == "saved_model" else result["recipe_id"]
        record = store.get_metadata("artifacts", digest)

        def reuse():
            if case == "saved_model":
                return models._register_saved_model(context, "stage/source.bin", sha256=digest, size=len(PAYLOAD))
            return models._read_code_recipe(context, digest)

        assert reuse()  # The admitted binding reads the original artifact.
        context["project_root_binding"] = None
        assert reuse()  # Legacy callers without a binding remain supported.
        context["project_root_binding"] = binding

        attack_file = replacement / record["path"]
        attack_file.parent.mkdir(parents=True)
        attack_file.write_bytes(ATTACKER)
        read_monitor = _monitor_replacement_reads(monkeypatch, root)
        get_metadata = store.get_metadata
        swapped = False

        def swap_after_lookup(table, key):
            nonlocal swapped
            row = get_metadata(table, key)
            if table == "artifacts" and key == digest and not swapped:
                _swap(root, replacement)
                swapped = True
                read_monitor["active"] = True
            return row

        monkeypatch.setattr(store, "get_metadata", swap_after_lookup)
        try:
            with pytest.raises(ExecutionContractError) as raised:
                reuse()
        finally:
            read_monitor["active"] = False
        assert swapped
        assert raised.value.code in REFUSALS
        assert read_monitor["reads"] == []
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("field", ["project_id", "project_root_identity", "host_identity", "path", "file_identity"])
def test_bound_recipe_reuse_preserves_scope_and_identity_checks(field, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    store = OperationStore(tmp_path / "operations.sqlite3")
    binding = open_project_root_binding(root)
    context = _context(root, store, binding)
    context["backend"] = SimpleNamespace(endpoint_key=ENDPOINT)
    try:
        result = _run_case("recipe", root, store, binding, monkeypatch)
        digest = result["recipe_id"]
        get_metadata = store.get_metadata

        def altered(table, key):
            row = get_metadata(table, key)
            if table == "artifacts" and key == digest:
                row = dict(row)
                row[field] = {"device": -1} if field == "file_identity" else "wrong"
            return row

        monkeypatch.setattr(store, "get_metadata", altered)
        with pytest.raises(ExecutionContractError) as raised:
            models._read_code_recipe(context, digest)
        assert raised.value.code in {"ARTIFACT_SCOPE_MISMATCH", "ARTIFACT_IDENTITY_MISMATCH", "ARTIFACT_CHANGED"}
    finally:
        close_binding_releasing(binding, None)


def test_overwrite_refuses_replacement_before_directory_open(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "out").mkdir(parents=True)
    (root / "stage").mkdir()
    target = root / "out" / "result.mph"
    source = root / "stage" / "new.mph"
    target.write_bytes(PAYLOAD)
    source.write_bytes(b"new model bytes")
    old = target.stat()
    replacement = tmp_path / "replacement"
    (replacement / "out").mkdir(parents=True)
    (replacement / "stage").mkdir()
    (replacement / "stage" / source.name).write_bytes(ATTACKER)
    binding = open_project_root_binding(root)
    read_monitor = _monitor_replacement_reads(monkeypatch, root)
    swapped = False
    # The original inode in the replacement defeats a check that only
    # compares the destination file identity after reopening the root.
    os.link(target, replacement / "out" / target.name)
    real_open = artifacts._open_directory_binding

    def open_after_swap(*args):
        nonlocal swapped
        _swap(root, replacement)
        swapped = True
        read_monitor["active"] = True
        return real_open(*args)

    monkeypatch.setattr(artifacts, "_open_directory_binding", open_after_swap)
    try:
        with pytest.raises(ExecutionContractError) as raised:
            models._atomic_exchange_publish(
                root, "out/result.mph", source,
                expected_sha256=hashlib.sha256(b"new model bytes").hexdigest(),
                expected_size=len(b"new model bytes"),
                old_sha256=hashlib.sha256(PAYLOAD).hexdigest(),
                old_identity={"device": old.st_dev, "inode": old.st_ino, "size": old.st_size},
                expected_project_identity=binding.identity,
            )
        assert raised.value.code == "PROJECT_WORKSPACE_IDENTITY_MISMATCH"
        assert swapped and read_monitor["reads"] == []
    finally:
        read_monitor["active"] = False
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("swap_during", ["publish", "rollback"])
def test_overwrite_readback_stays_on_open_directory_after_swap(swap_during, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    replacement = tmp_path / "replacement"
    (root / "out").mkdir(parents=True)
    (replacement / "out").mkdir(parents=True)
    target = root / "out" / "model.mph"
    target.write_bytes(b"admitted old model")
    (replacement / "out" / "model.mph").write_bytes(ATTACKER)
    source = tmp_path / "source.mph"
    source.write_bytes(b"admitted new model")
    old = target.stat()
    binding = open_project_root_binding(root)
    original_exchange = models._exchange_names
    original_hash = models._hash_named_in_directory
    reads = []

    def swap():
        os.rename(root, tmp_path / "admitted")
        os.rename(replacement, root)

    def exchange_then_swap(fd, first, second):
        original_exchange(fd, first, second)
        swap()

    def verify_read_parent(fd, name):
        admitted_out = (tmp_path / "admitted" / "out") if (tmp_path / "admitted").exists() else root / "out"
        assert os.fstat(fd).st_ino == admitted_out.stat().st_ino
        reads.append(name)
        return original_hash(fd, name)

    monkeypatch.setattr(models, "_hash_named_in_directory", verify_read_parent)
    try:
        args = dict(expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    expected_size=source.stat().st_size, old_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                    old_identity={"device": old.st_dev, "inode": old.st_ino, "size": old.st_size},
                    expected_project_identity=binding.identity)
        if swap_during == "publish":
            monkeypatch.setattr(models, "_exchange_names", exchange_then_swap)
            with pytest.raises(ExecutionContractError) as error:
                models._atomic_exchange_publish(root, "out/model.mph", source, **args)
            assert error.value.code == "OVERWRITE_STATE_UNKNOWN"
        else:
            receipt = models._atomic_exchange_publish(root, "out/model.mph", source, **args)
            monkeypatch.setattr(models, "_exchange_names", exchange_then_swap)
            assert models._rollback_registered_overwrite(root, receipt) is False
        assert reads
        assert (root / "out" / "model.mph").read_bytes() == ATTACKER
        assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == ["out", "out/model.mph"]
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("swap", [False, True])
def test_overwrite_cleanup_uses_verified_directory_for_backup_read(swap, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    parent = root / "out"
    parent.mkdir(parents=True)
    backup = parent / ".model-save-backup.partial"
    backup.write_bytes(PAYLOAD)
    old = backup.stat()
    descriptors, directory_identity = artifacts._open_directory_binding(root, ("out",))
    for fd in reversed(descriptors):
        os.close(fd)
    receipt = {"relative_path": "out/result.mph", "parent_parts": ["out"],
               "directory_identity": directory_identity, "backup_name": backup.name,
               "backup_relative_path": f"out/{backup.name}",
               "old_identity": {"device": old.st_dev, "inode": old.st_ino},
               "old_sha256": hashlib.sha256(PAYLOAD).hexdigest(), "old_size_bytes": len(PAYLOAD)}
    if not swap:
        models._finalize_overwrite(root, receipt)
        assert not backup.exists()
        return

    replacement = tmp_path / "replacement"
    (replacement / "out").mkdir(parents=True)
    (replacement / "out" / backup.name).write_bytes(ATTACKER)
    read_monitor = _monitor_replacement_reads(monkeypatch, root)
    real_matches = artifacts._directory_binding_matches
    swapped = False

    def swap_after_binding_check(*args):
        nonlocal swapped
        matches = real_matches(*args)
        if matches and not swapped:
            _swap(root, replacement)
            swapped = True
            read_monitor["active"] = True
        return matches

    monkeypatch.setattr(artifacts, "_directory_binding_matches", swap_after_binding_check)
    try:
        with pytest.raises(ExecutionContractError) as raised:
            models._finalize_overwrite(root, receipt)
    finally:
        read_monitor["active"] = False
    assert swapped and raised.value.code == "OVERWRITE_STATE_UNKNOWN"
    assert read_monitor["reads"] == []
    assert (tmp_path / "admitted-root" / "out" / backup.name).read_bytes() == PAYLOAD


def test_desktop_capture_public_route_with_a_real_project(tmp_path, monkeypatch):
    from comsol_mcp._control_daemon import ControlDaemon
    """Exercise the public synthetic Desktop route with an admitted workspace."""
    import json
    import struct
    import zlib

    from comsol_mcp._desktop_service import (
        AVAILABLE, DesktopModelObservation, MetadataOnlyDesktopAdapter,
        WindowIdentity, WindowObservation,
    )
    from comsol_mcp._execution_contract import SessionLedger
    from comsol_mcp._execution_service import ExecutionService

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)

    image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
             + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff")) + chunk(b"IEND", b""))

    class Snapshot:
        def model_snapshot(self, tag):
            return {"model_tag": tag, "server_instance_id": "server", "fingerprint": "f" * 64,
                    "external_event_counter": 0}

    class Window(MetadataOnlyDesktopAdapter):
        def __init__(self):
            self.window = WindowObservation(WindowIdentity(
                platform="fixture", native_window_id="WINDOW:1", process_id=4321,
                process_birth="birth:4321", login_id="uid:test", desktop_session_id="session:1",
                comsol_version="6.4.0.293"), title="COMSOL fixture", control_status=AVAILABLE)

        def status(self, runtime_id=None):
            return {"platform": "fixture", "permission_status": AVAILABLE,
                    "control_status": AVAILABLE, "metadata_status": AVAILABLE}

        def enumerate_windows(self, runtime_id=None):
            return [self.window]

        def revalidate_window(self, identity):
            return self.window if self.window.identity == identity else None

        def observe_model(self, identity):
            return DesktopModelObservation("SERVER", ENDPOINT, "m", fingerprint="f" * 64)

        def capture(self, identity, region):
            return {"verified": True, "region": region, "scope": "target_window", "format": "PNG",
                    "width": 1, "height": 1, "size": len(image), "sha256": hashlib.sha256(image).hexdigest(),
                    "image_bytes": image, "target_identity_fingerprint": identity.fingerprint(),
                    "profile_id": "synthetic"}

    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    projects = tmp_path / "projects"
    projects.mkdir()
    service = ExecutionService(SessionLedger("session-a", "server"), Snapshot(), project_root=projects)
    service.ledger.permissions.add("host_control")
    ref = service.bind_model("m")["execution"]["model_ref"]
    service.ledger.model_ownership["m"] = "mcp_owned"
    daemon = ControlDaemon(tmp_path / "control", service=service, registry={}, project_root=projects)
    daemon.backend.endpoint_key = ENDPOINT
    daemon.desktop.adapter = Window()
    try:
        created = daemon.dispatch({"operation": "project.create", "arguments": {
            "label": "capture project", "workspace": "capture-project",
            "policy": {"permissions": ["inspect", "project_write", "host_control"]}},
            "execution": {"request_id": "create-project", "idempotency_key": "create-project"}})
        assert created["success"], created
        project = created["data"]["project"]
        project_id = project["project_id"]
        daemon.backend._bind_model_project(ref, project_id)
        daemon.store.put_metadata("revisions", daemon.backend._model_project_key(ref),
                                  {"model_ref": ref, "project_id": project_id, "revision": 0})
        status = daemon.dispatch({"operation": "desktop.status", "arguments": {"project_id": project_id}, "execution": {}})
        window_ref = status["data"]["windows"][0]["window_ref"]
        bound = daemon.dispatch({"operation": "desktop.bind", "arguments": {
            "project_id": project_id, "idempotency_key": "capture-bind", "window_ref": window_ref,
            "model_ref": json.dumps(ref)}, "execution": {}})
        assert bound["success"], bound
        captured = daemon.dispatch({"operation": "desktop.capture", "arguments": {
            "project_id": project_id, "idempotency_key": "capture-run", "window_ref": window_ref,
            "region": "window"}, "execution": {}})
        assert captured["success"], captured
        digest = hashlib.sha256(image).hexdigest()
        assert captured["data"]["artifact_id"] == digest
        row = daemon.store.get_metadata("artifacts", digest)
        assert row["project_id"] == project_id and row["role"] == "desktop_capture"
        assert (Path(project["workspace"]) / row["path"]).read_bytes() == image
    finally:
        daemon.close()
