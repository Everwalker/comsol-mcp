"""T37 candidate evidence: project-root substitution inside model.package registration.

Synthetic roots, a synthetic Worker and a task-local sqlite store only.  No
COMSOL engine, no native Worker/daemon process, no network and no real project
is touched.  The window under test is the gap between the pinned publication and
artifact registration in model.package: registration resolves both its source
and its destination by pathname, so a project root that was replaced by a
same-named directory after admission can be registered instead of the admitted
root object.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import zipfile

import pytest

from comsol_mcp import _artifact_store as artifacts
from comsol_mcp import _g3_model_delivery as delivery
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_root import (ProjectRootBinding, close_binding_releasing,
                                      open_project_root_binding)

SUBSTITUTE_BYTES = b"substitute-root bytes registered in place of the published package"
PROJECT_ID = "project-t37-root-pin"
ENDPOINT = "127.0.0.1:24567"
DESTINATION = "packages/model-package.zip"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class _SyntheticModel:
    def __init__(self) -> None:
        self.java = self

    def _call(self, method, path, include_solution):
        if method != "saveModelPackage":
            raise AssertionError("unexpected typed Worker method: " + str(method))
        with zipfile.ZipFile(path, "w") as mph:
            mph.writestr("model/fixture.txt", "synthetic saved MPH bytes")
        return {"saved": True, "live_path_preserved": True}


class _SyntheticWorker:
    def __init__(self) -> None:
        self._model = _SyntheticModel()

    def client(self):
        return self

    def model(self, tag):
        return self._model

    def getComsolVersion(self):
        return "COMSOL Multiphysics 6.4 (build 293)"


def _empty_report(context):
    return {
        "operation": "model.dependencies", "status": "COMPLETE", "verify_hashes": True,
        "model_ref": context["model_ref"], "source_revision": context["source_revision"],
        "coverage": {"model_file_resource_api": "PASS_SCOPED", "functions": "PASS_SCOPED",
                     "geometry_import_features": "PASS_SCOPED", "external_code": "UNVERIFIED",
                     "external_libraries_services": "UNVERIFIED"},
        "file_resources": [], "file_references": [], "unresolved_items": [], "inventory_errors": [],
    }


def _synthetic_roots(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "workspace-root"
    (root / "packages").mkdir(parents=True)
    substitute = tmp_path / "substitute-root"
    (substitute / "packages").mkdir(parents=True)
    (substitute / "packages" / "model-package.zip").write_bytes(SUBSTITUTE_BYTES)
    return root, substitute


def _swap_roots(root: Path) -> Path:
    original = root.parent / "workspace-root-original"
    os.rename(root, original)
    os.rename(root.parent / "substitute-root", root)
    return original


def _run_package_chain(tmp_path: Path, monkeypatch, root: Path, *, binding=None, swap=None):
    """Drive the real model.package handler with a server-shaped managed context."""
    store = OperationStore(tmp_path / "store.sqlite3")
    context = {
        "project_root": str(root), "project_id": PROJECT_ID,
        "operation_id": "op-t37-root-pin", "request_id": "req-t37-root-pin",
        "model_ref": {"model_tag": "m", "session_id": "session-t37"}, "source_revision": 0,
        "host_identity": artifacts.local_artifact_host_identity(),
        "engine_host_identity": artifacts.local_engine_host_identity(ENDPOINT),
        "operation_store": store,
    }
    if binding is not None:
        context["project_root_binding"] = binding
    monkeypatch.setattr(delivery, "_dependencies_report",
                        lambda _worker, _tag, ctx, *, verify_hashes: _empty_report(ctx))
    observed: dict = {}
    real_publish = artifacts.publish_project_file_no_clobber

    def publishing(*args, **kwargs):
        receipt = real_publish(*args, **kwargs)
        observed["published_sha256"] = receipt["sha256"]
        if swap is not None:
            swap()
        return receipt

    monkeypatch.setattr(artifacts, "publish_project_file_no_clobber", publishing)
    result = delivery.package(_SyntheticWorker(), "m",
                              {"destination": DESTINATION, "_managed_context": context})
    return result, store, observed


def _direct_register(store: OperationStore, root: Path, relative: str, **kwargs):
    return artifacts.register_project_artifact(
        root, store, relative,
        project_id=PROJECT_ID, role="model_package", classification="project_local",
        host_identity=artifacts.local_artifact_host_identity(),
        engine_host_identity=artifacts.local_engine_host_identity(ENDPOINT),
        request_id="req-t37-direct", registering_operation_id="model.package",
        artifact_type="application/zip", format_version=delivery.PACKAGE_FORMAT_VERSION,
        provenance_fields={"synthetic": "direct registration fixture"}, **kwargs)


def test_unpinned_model_package_registration_adopts_substituted_root_bytes(tmp_path, monkeypatch):
    """The HEAD counterexample: the public chain registers substitute-root bytes."""
    root, _substitute = _synthetic_roots(tmp_path)
    swapped: dict = {}

    def swap():
        swapped["original"] = _swap_roots(root)

    result, store, observed = _run_package_chain(tmp_path, monkeypatch, root, swap=swap)
    assert result["status"] == "APPLIED" and result["ok"] is True, result
    assert swapped, "the root swap did not happen inside the publication/registration window"
    registration = result["artifact_registration"]
    assert registration["sha256"] == _sha(SUBSTITUTE_BYTES), registration
    assert registration["sha256"] != observed["published_sha256"]
    row = store.get_metadata("artifacts", _sha(SUBSTITUTE_BYTES))
    assert row is not None
    assert row["project_id"] == PROJECT_ID
    assert row["role"] == "model_package"
    assert row["provenance"]["registering_operation_id"] == "model.package"
    assert row["provenance"]["source_project_relative_path"] == DESTINATION
    # The record still claims the admitted (lexical) root identity, so the
    # substituted bytes are indistinguishable from the admitted root's bytes.
    assert row["project_root_identity"] == artifacts.project_root_identity(root)
    # Side effect of the path-based destination mkdir: the artifact tree is
    # created inside the directory that now occupies the admitted root path,
    # and the adopted bytes live there.
    landed = root / "g2_artifacts" / "registered" / (_sha(SUBSTITUTE_BYTES) + ".zip")
    assert landed.is_file()
    assert landed.read_bytes() == SUBSTITUTE_BYTES
    assert not (swapped["original"] / "g2_artifacts").exists()


def test_pinned_model_package_registration_refuses_substituted_root(tmp_path, monkeypatch):
    """Same chain and same swap, with the admitted root object carried to registration."""
    root, _substitute = _synthetic_roots(tmp_path)
    binding = open_project_root_binding(root)
    swapped: dict = {}
    try:
        with pytest.raises(ExecutionContractError) as raised:
            _run_package_chain(tmp_path, monkeypatch, root, binding=binding,
                               swap=lambda: swapped.setdefault("original", _swap_roots(root)))
    finally:
        close_binding_releasing(binding, None)
    assert swapped, "the root swap did not happen inside the publication/registration window"
    assert raised.value.code in {"ACCESS_VIOLATION", "PROJECT_WORKSPACE_IDENTITY_MISMATCH"}, raised.value.as_dict()
    assert store_has_no_rows(tmp_path, (_sha(SUBSTITUTE_BYTES),))
    assert not (root / "g2_artifacts").exists()
    assert not (swapped["original"] / "g2_artifacts").exists()


def store_has_no_rows(tmp_path: Path, digests) -> bool:
    store = OperationStore(tmp_path / "store.sqlite3")
    return all(store.get_metadata("artifacts", digest) is None for digest in digests)


def test_pinned_registration_records_bound_bytes_and_reuses_the_row(tmp_path):
    root, _substitute = _synthetic_roots(tmp_path)
    payload = b"synthetic single-link project artifact bytes"
    (root / "inputs").mkdir()
    (root / "inputs" / "artifact.zip").write_bytes(payload)
    store = OperationStore(tmp_path / "store.sqlite3")
    binding = open_project_root_binding(root)
    try:
        first = _direct_register(store, root, "inputs/artifact.zip",
                                 project_root_binding=binding,
                                 expected_project_identity=tuple(binding.identity))
        second = _direct_register(store, root, "inputs/artifact.zip",
                                  project_root_binding=binding,
                                  expected_project_identity=tuple(binding.identity))
    finally:
        close_binding_releasing(binding, None)
    assert first["sha256"] == _sha(payload) and first["reused"] is False
    assert second["reused"] is True
    landed = root / "g2_artifacts" / "registered" / (_sha(payload) + ".zip")
    assert landed.is_file() and landed.read_bytes() == payload
    assert first["file_identity"]["size"] == len(payload)
    assert first["file_identity"]["inode"] == landed.stat().st_ino
    row = store.get_metadata("artifacts", _sha(payload))
    assert row["file_identity"]["size"] == len(payload)
    assert row["file_identity"]["mtime_ns"] == landed.stat().st_mtime_ns


def test_pinned_registration_refuses_a_stale_admitted_identity(tmp_path):
    root, _substitute = _synthetic_roots(tmp_path)
    payload = b"synthetic artifact refused before any byte is read"
    (root / "inputs").mkdir()
    (root / "inputs" / "artifact.zip").write_bytes(payload)
    store = OperationStore(tmp_path / "store.sqlite3")
    binding = open_project_root_binding(root)
    try:
        with pytest.raises(ExecutionContractError) as raised:
            _direct_register(store, root, "inputs/artifact.zip",
                             project_root_binding=binding,
                             expected_project_identity=(int(binding.identity[0]), int(binding.identity[1]) + 1))
    finally:
        close_binding_releasing(binding, None)
    assert raised.value.code == "PROJECT_WORKSPACE_IDENTITY_MISMATCH"
    assert store.get_metadata("artifacts", _sha(payload)) is None
    assert not (root / "g2_artifacts").exists()


def test_pinned_refusals_do_not_leak_descriptors(tmp_path):
    root, _substitute = _synthetic_roots(tmp_path)
    payload = b"synthetic bytes used only to count descriptors"
    (root / "inputs").mkdir()
    (root / "inputs" / "artifact.zip").write_bytes(payload)
    store = OperationStore(tmp_path / "store.sqlite3")
    digest = _sha(payload)
    binding = open_project_root_binding(root)

    def descriptors():
        return {int(name) for name in os.listdir("/dev/fd")}

    def no_new_descriptor(before, label):
        leaked = descriptors() - before
        assert not leaked, "descriptors left open by " + label + ": " + repr(sorted(leaked))

    try:
        cases = [
            ("stale admitted identity", "inputs/artifact.zip",
             dict(project_root_binding=binding,
                  expected_project_identity=(int(binding.identity[0]), int(binding.identity[1]) + 1))),
            ("missing bound root", "inputs/artifact.zip",
             dict(project_root_binding=None, expected_project_identity=tuple(binding.identity))),
            ("missing admitted identity", "inputs/artifact.zip",
             dict(project_root_binding=binding, expected_project_identity=())),
            ("partial pinning", "inputs/artifact.zip",
             dict(project_root_binding=None, expected_project_identity=())),
        ]
        for label, relative, kwargs in cases:
            before = descriptors()
            with pytest.raises(ExecutionContractError):
                _direct_register(store, root, relative, **kwargs)
            no_new_descriptor(before, label)
        before = descriptors()
        _direct_register(store, root, "inputs/artifact.zip",
                         project_root_binding=binding,
                         expected_project_identity=tuple(binding.identity))
        no_new_descriptor(before, "successful pinned registration")
        # Already-registered digest: the early return must not leave handles open.
        before = descriptors()
        _direct_register(store, root, "inputs/artifact.zip",
                         project_root_binding=binding,
                         expected_project_identity=tuple(binding.identity))
        no_new_descriptor(before, "reused early return")
    finally:
        close_binding_releasing(binding, None)
    assert store.get_metadata("artifacts", digest) is not None


class _FakeWindowsApi:
    """Handle-shaped stand-in for the native no-reparse Windows API layer."""

    def __init__(self, root: Path, identity: tuple[int, int]) -> None:
        self.root = root
        self.identity = identity
        self.calls: list[str] = []
        self.handles: list[dict] = []
        self.created: list[dict] = []
        self.closed: list[dict] = []

    def _handle(self, path, *, delete=False, add_directory=False, file=None):
        handle = {"path": path, "delete": delete, "add_directory": add_directory,
                  "closed": False, "file": file}
        self.handles.append(handle)
        return handle

    def _path(self, handle) -> Path:
        return handle["path"]

    def info(self, handle, *, directory=False):
        self.calls.append("info")
        stat_result = self._path(handle).stat()
        return ((int(stat_result.st_dev), int(stat_result.st_ino)), int(stat_result.st_size))

    def full_fingerprint(self, handle, *, directory=False):
        self.calls.append("full_fingerprint")
        stat_result = self._path(handle).stat()
        return ((int(stat_result.st_dev), int(stat_result.st_ino)), int(stat_result.st_size),
                0, 0, int(stat_result.st_mtime_ns), int(stat_result.st_nlink))

    def full_identity(self, handle, *, directory=False):
        self.calls.append("full_identity")
        stat_result = self._path(handle).stat()
        return (int(stat_result.st_dev), int(stat_result.st_ino))

    def relative_full_identity(self, parent, leaf, *, directory=False):
        self.calls.append("relative_full_identity")
        stat_result = (self._path(parent) / leaf).stat()
        return (int(stat_result.st_dev), int(stat_result.st_ino))

    def open_child_directory(self, parent, leaf, *, add_directory=False):
        self.calls.append("open_child_directory")
        child = self._path(parent) / leaf
        if not child.is_dir():
            raise FileNotFoundError(leaf)
        # Ordinary directory opens share read/write, but not DELETE.  A live
        # FILE_CREATE handle requested DELETE, so a second share-3 open of the
        # same object is incompatible even when it comes from this process.
        if any(h["path"] == child and h["delete"] and not h["closed"] for h in self.handles):
            raise PermissionError(32, "sharing violation")
        return self._handle(child, add_directory=add_directory)

    def create_child_directory(self, parent, leaf, *, add_directory=False):
        self.calls.append("create_child_directory")
        if self._path(parent) != self.root and not parent.get("add_directory", False):
            raise PermissionError(5, "parent lacks FILE_ADD_SUBDIRECTORY")
        child = self._path(parent) / leaf
        child.mkdir()
        handle = self._handle(child, delete=True, add_directory=add_directory)
        self.created.append(handle)
        return handle

    def open_source_for_snapshot(self, parent, leaf):
        self.calls.append("open_source_for_snapshot")
        child = self._path(parent) / leaf
        return self._handle(child, file=child.open("rb"))

    def read_chunk(self, handle, size):
        self.calls.append("read_chunk")
        return handle["file"].read(size)

    def close(self, handle):
        self.calls.append("close")
        if handle in self.handles:
            assert not handle["closed"], "a native handle was closed twice"
            handle["closed"] = True
            self.closed.append(handle)
        handle.get("file", None) and handle["file"].close()


@pytest.mark.parametrize("existing", ["none", "parent", "both"])
def test_windows_shaped_binding_uses_only_handle_api_and_keeps_the_identity_gate(tmp_path, monkeypatch, existing):
    root, _substitute = _synthetic_roots(tmp_path)
    payload = b"windows-shaped pinned registration bytes"
    (root / "inputs").mkdir()
    (root / "inputs" / "artifact.zip").write_bytes(payload)
    if existing in {"parent", "both"}:
        (root / "g2_artifacts").mkdir()
    if existing == "both":
        (root / "g2_artifacts" / "registered").mkdir()
    stat_result = root.stat()
    identity = (int(stat_result.st_dev), int(stat_result.st_ino))
    api = _FakeWindowsApi(root, identity)
    binding = ProjectRootBinding(root, identity, api=api, handles=[{"path": root}])
    published: dict = {}

    def fake_publish(project_root, relative_destination, chunks, *, expected_sha256,
                     expected_size, expected_project_identity=None):
        published["expected_project_identity"] = (None if expected_project_identity is None
                                                  else tuple(expected_project_identity))
        payload_written = b"".join(chunks)
        destination = Path(project_root) / relative_destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload_written)
        return {"relative_path": relative_destination, "sha256": _sha(payload_written),
                "size_bytes": len(payload_written), "file_identity": {"device": 1, "inode": 1}}

    monkeypatch.setattr(artifacts, "_publish_project_chunks_no_clobber", fake_publish)
    for forbidden in ("_open_bound_project_artifact", "_open_pinned_artifact", "_hash_regular_artifact"):
        def _blocked(*_args, _name=forbidden, **_kwargs):
            raise AssertionError("POSIX pathname/path-descriptor helper used on a Windows binding: " + _name)
        monkeypatch.setattr(artifacts, forbidden, _blocked)
    store = OperationStore(tmp_path / "store.sqlite3")
    record = _direct_register(store, root, "inputs/artifact.zip",
                              project_root_binding=binding,
                              expected_project_identity=identity)
    assert record["sha256"] == _sha(payload)
    assert published["expected_project_identity"] == identity
    assert len(api.created) == {"none": 2, "parent": 1, "both": 0}[existing]
    assert all(handle["closed"] for handle in api.handles)
    assert [handle for handle in api.closed if handle in api.created] == list(reversed(api.created))
    assert "open_child_directory" in api.calls
    assert "open_source_for_snapshot" in api.calls and "read_chunk" in api.calls
    landed = root / "g2_artifacts" / "registered" / (_sha(payload) + ".zip")
    assert landed.is_file() and landed.read_bytes() == payload
    assert record["file_identity"]["size"] == len(payload)
    assert store.get_metadata("artifacts", _sha(payload))["sha256"] == _sha(payload)
    reused = _direct_register(store, root, "inputs/artifact.zip", project_root_binding=binding,
                              expected_project_identity=identity)
    assert reused["reused"] is True
    assert all(handle["closed"] for handle in api.handles)


@pytest.mark.parametrize("failure", ["create", "open", "identity"])
def test_windows_directory_failure_releases_created_handles(tmp_path, monkeypatch, failure):
    root = tmp_path / "project"
    root.mkdir()
    st = root.stat()
    identity = (int(st.st_dev), int(st.st_ino))
    api = _FakeWindowsApi(root, identity)
    binding = ProjectRootBinding(root, identity, api=api, handles=[{"path": root}])
    if failure == "create":
        original = api.create_child_directory
        def fail_create(parent, leaf, **kwargs):
            if leaf == "registered":
                raise PermissionError(5, "injected create failure")
            return original(parent, leaf, **kwargs)
        monkeypatch.setattr(api, "create_child_directory", fail_create)
    elif failure == "open":
        original = api.open_child_directory
        def fail_open(parent, leaf, **kwargs):
            if leaf == "registered":
                raise PermissionError(32, "injected open failure")
            return original(parent, leaf, **kwargs)
        monkeypatch.setattr(api, "open_child_directory", fail_open)
    else:
        original = api.relative_full_identity
        def fail_identity(parent, leaf, **kwargs):
            if leaf == "registered":
                raise RuntimeError("injected identity failure")
            return original(parent, leaf, **kwargs)
        monkeypatch.setattr(api, "relative_full_identity", fail_identity)
    with pytest.raises((artifacts._RegisteredDirectoryFailure, RuntimeError)):
        artifacts._ensure_pinned_registered_directory(binding, ("g2_artifacts", "registered"))
    assert api.created
    assert all(handle["closed"] for handle in api.created)
    assert api.closed == list(reversed(api.created))


def test_windows_directory_close_failure_stays_unknown_and_attempts_all_closes(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    st = root.stat()
    identity = (int(st.st_dev), int(st.st_ino))
    api = _FakeWindowsApi(root, identity)
    binding = ProjectRootBinding(root, identity, api=api, handles=[{"path": root}])
    close = api.close

    def fail_close(handle):
        close(handle)
        if handle["path"].name == "registered":
            raise OSError("injected unconfirmed close")

    monkeypatch.setattr(api, "close", fail_close)
    with pytest.raises(ExecutionContractError) as raised:
        artifacts._ensure_pinned_registered_directory(binding, ("g2_artifacts", "registered"))
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["cleanup_status"] == "UNCONFIRMED"
    assert api.closed == list(reversed(api.created))


FILETIME_UNIX_EPOCH_100NS = 116_444_736_000_000_000  # 1970-01-01 in FILETIME ticks
WRITE_FILETIME_2026_11_30 = (31_293_533 << 32) | 3_188_703_232  # 134404704000000000
WRITE_UNIX_NS_2026_11_30 = 1_795_996_800_000_000_000            # 2026-11-30T00:00:00Z


def test_pinned_record_identity_converts_a_windows_filetime_to_unix_nanoseconds(tmp_path):
    """Regression guard for the FILETIME epoch offset in the Windows branch.

    full_fingerprint carries the write time as raw 100 ns ticks since 1601-01-01,
    the value a native (dwLowDateTime, dwHighDateTime) FILETIME recombines to.
    The record must hold Unix nanoseconds, the unit the POSIX branch and every
    unpinned record use, so an identity written on one route still matches when it
    is verified on another.
    """
    assert WRITE_FILETIME_2026_11_30 == 134_404_704_000_000_000
    api = _FakeWindowsApi(tmp_path, (7, 4242))
    binding = ProjectRootBinding(tmp_path, (7, 4242), api=api, handles=[{"path": tmp_path}])
    written = artifacts._pinned_record_identity(
        binding, (7, 4242, 1024, 1, 1, WRITE_FILETIME_2026_11_30, 1))
    assert written == {"device": 7, "inode": 4242, "size": 1024,
                       "mtime_ns": WRITE_UNIX_NS_2026_11_30}
    # The 1970-01-01 FILETIME is exactly Unix zero; a tenth-scale offset gives a
    # 1.05e19 ns timestamp instead.
    epoch = artifacts._pinned_record_identity(
        binding, (7, 4242, 1024, 1, 1, FILETIME_UNIX_EPOCH_100NS, 1))
    assert epoch["mtime_ns"] == 0


def test_closed_or_api_less_binding_fails_closed(tmp_path):
    root, _substitute = _synthetic_roots(tmp_path)
    payload = b"refused because the admitted root object is not live"
    (root / "inputs").mkdir()
    (root / "inputs" / "artifact.zip").write_bytes(payload)
    stat_result = root.stat()
    identity = (int(stat_result.st_dev), int(stat_result.st_ino))
    api = _FakeWindowsApi(root, identity)
    closed = ProjectRootBinding(root, identity, api=api, handles=[{"path": root}])
    closed.close()
    no_api = ProjectRootBinding(root, identity)
    store = OperationStore(tmp_path / "store.sqlite3")
    for binding in (closed, no_api):
        with pytest.raises(ExecutionContractError) as raised:
            _direct_register(store, root, "inputs/artifact.zip",
                             project_root_binding=binding, expected_project_identity=identity)
        assert raised.value.code == "ACCESS_VIOLATION"
    assert store.get_metadata("artifacts", _sha(payload)) is None
    assert not (root / "g2_artifacts").exists()


def test_model_package_call_site_carries_the_admitted_root_binding():
    source = Path(delivery.__file__).read_text(encoding="utf-8")
    call = source.split("registration = register_project_artifact(", 1)[1]
    call = call.split("\n        )", 1)[0]
    assert "project_root_binding=admitted_root_binding" in call
    assert "expected_project_identity=expected_project_identity" in call
