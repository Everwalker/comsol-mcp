"""T37 candidate: the reuse branch of pinned registration after a root swap.

Synthetic roots and a task-local sqlite store only. No engine, no native
Worker/daemon process, no network, no real project. The question under test is
whether the already-registered-record early return can hand back a path inside a
same-named directory that replaced the admitted project root.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from comsol_mcp import _artifact_store as artifacts
from comsol_mcp import _g3_model_delivery as delivery
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_root import close_binding_releasing, open_project_root_binding

PAYLOAD = b"registered artifact bytes that must only resolve under the admitted root"
PROJECT_ID = "project-t37-reuse-pin"
ENDPOINT = "127.0.0.1:24567"
REFUSAL_CODES = {"ACCESS_VIOLATION", "ARTIFACT_IDENTITY_MISMATCH", "ARTIFACT_HASH_MISMATCH",
                 "ARTIFACT_NOT_FOUND", "PROJECT_WORKSPACE_IDENTITY_MISMATCH"}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _register(store: OperationStore, root: Path, relative: str, binding) -> dict:
    return artifacts.register_project_artifact(
        root, store, relative,
        project_id=PROJECT_ID, role="model_package", classification="project_local",
        host_identity=artifacts.local_artifact_host_identity(),
        engine_host_identity=artifacts.local_engine_host_identity(ENDPOINT),
        request_id="req-t37-reuse-pin", registering_operation_id="model.package",
        artifact_type="application/zip", format_version=delivery.PACKAGE_FORMAT_VERSION,
        provenance_fields={"synthetic": "reuse window fixture"},
        project_root_binding=binding, expected_project_identity=tuple(binding.identity))


def _reuse_after_substitution(tmp_path: Path, monkeypatch, kind: str) -> dict:
    root = tmp_path / "workspace-root"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs" / "artifact.zip").write_bytes(PAYLOAD)
    alt = tmp_path / "substitute-root"
    alt.mkdir()
    store = OperationStore(tmp_path / "store.sqlite3")
    digest = _sha(PAYLOAD)
    binding = open_project_root_binding(root)
    try:
        first = _register(store, root, "inputs/artifact.zip", binding)
        assert first["reused"] is False
        admitted_dir = root / "g2_artifacts" / "registered"
        admitted_dir_identity = (int(admitted_dir.stat().st_dev), int(admitted_dir.stat().st_ino))
        state: dict = {}

        def substitute():
            retired = root.parent / "workspace-root-retired"
            os.rename(root, retired)
            os.rename(alt, root)
            substitute_dir = root / "g2_artifacts" / "registered"
            substitute_dir.mkdir(parents=True)
            retained = retired / "g2_artifacts" / "registered" / (digest + ".zip")
            if kind == "move":
                os.rename(retained, substitute_dir / (digest + ".zip"))
            elif kind == "hardlink":
                os.link(retained, substitute_dir / (digest + ".zip"))
            elif kind == "copy":
                (substitute_dir / (digest + ".zip")).write_bytes(retained.read_bytes())
            state["substitute_dir_identity"] = (int(substitute_dir.stat().st_dev),
                                                int(substitute_dir.stat().st_ino))
            state["retired_dir_identity"] = (int(retired.stat().st_dev), int(retired.stat().st_ino))

        real_capture = artifacts._capture_project_artifact_identity

        def capture_then_substitute(binding_arg, parts):
            outcome = real_capture(binding_arg, parts)
            if not state.get("substituted"):
                state["substituted"] = True
                substitute()
            return outcome

        monkeypatch.setattr(artifacts, "_capture_project_artifact_identity", capture_then_substitute)
        result: dict = {}
        try:
            result["value"] = _register(store, root, "inputs/artifact.zip", binding)
        except ExecutionContractError as exc:
            result["code"] = exc.code
        assert state.get("substituted"), "the root substitution was not reached"
        if "value" in result:
            returned = Path(result["value"]["resolved_path"])
            returned_dir_identity = (int(returned.parent.stat().st_dev), int(returned.parent.stat().st_ino))
            assert returned_dir_identity == admitted_dir_identity, (
                "reuse resolved inside the substitute root: path=" + str(returned)
                + " returned_dir=" + repr(returned_dir_identity)
                + " admitted_dir=" + repr(admitted_dir_identity)
                + " reused=" + repr(result["value"]["reused"]))
        else:
            assert result["code"] in REFUSAL_CODES, result["code"]
        return result
    finally:
        close_binding_releasing(binding, None)


@pytest.mark.parametrize("kind", ["move", "hardlink", "copy"])
def test_pinned_reuse_never_resolves_inside_a_substituted_root(tmp_path, monkeypatch, kind):
    _reuse_after_substitution(tmp_path, monkeypatch, kind)


def test_pinned_reuse_without_substitution_returns_the_admitted_path(tmp_path):
    root = tmp_path / "workspace-root"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs" / "artifact.zip").write_bytes(PAYLOAD)
    store = OperationStore(tmp_path / "store.sqlite3")
    binding = open_project_root_binding(root)
    try:
        first = _register(store, root, "inputs/artifact.zip", binding)
        second = _register(store, root, "inputs/artifact.zip", binding)
    finally:
        close_binding_releasing(binding, None)
    assert first["reused"] is False and second["reused"] is True
    expected = root / "g2_artifacts" / "registered" / (_sha(PAYLOAD) + ".zip")
    assert Path(second["resolved_path"]) == expected
    assert Path(second["resolved_path"]).stat().st_ino == expected.stat().st_ino
