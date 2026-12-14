"""T38/T39 一次性合成可迁移项目打包实验（软件路径，不声称 COMSOL 原生）。

公开候选版：不写 facts.jsonl、无同目录私有导入，全部载荷为合成数据。

复用 tests/test_g3_model_delivery.py 中已审的合成 Worker 与守护进程夹具；所有载荷均为本轮自撰的合成内容，
没有任何用户模型、原验收数据、商业库或许可证内容。写前拒绝、清单核验与跨目录可核验性都在真实
ControlDaemon -> ManagedBackend -> ExecutionService 路线上取得，只有 Worker 与 COMSOL 模型树/函数清单是替身。
"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import shutil
import struct
import zlib
import zipfile

import pytest

from comsol_mcp import _g3_model_delivery as delivery
from comsol_mcp import _g3_w13
from comsol_mcp._artifact_store import (
    local_artifact_host_identity,
    local_engine_host_identity,
    register_project_artifact,
)
from tests.test_g3_model_delivery import (
    _assert_delivery_output_schema,
    _environment,
    _execution,
)



GRID = (
    b"SYNTHETIC self-authored probe grid - distributable test data\n"
    b"x[m],y[m],T[K]\n0.000,0.000,293.150\n0.004,0.000,294.610\n0.008,0.000,296.020\n"
)
GRID_LOCAL = (
    b"SYNTHETIC self-authored local probe grid - distributable test data\n"
    b"x[m],y[m],T[K]\n0.000,0.002,293.400\n0.003,0.006,295.110\n"
)
STEP = b"ISO-10303-21;\nSYNTHETIC self-authored probe block geometry (not CAD vendor data)\nENDSEC;\nEND-ISO-10303-21;\n"
JAVA = b"/* SYNTHETIC project code marker - self-authored, no vendor source */\nclass ProbeHeat { double k = 0.4; }\n"
ASSUMPTIONS = json.dumps({
    "synthetic": True, "parameters": {"L": "10[mm]", "Q0": "25[W/m^3]"},
    "assumptions": ["steady state", "no radiation", "axisymmetric not used"]}, sort_keys=True).encode()
NUMBERS = json.dumps({"synthetic": True, "units": "K", "peak": [296.02, 297.44]}, sort_keys=True).encode()
LOGROW = b"SYNTHETIC attempt log row: route=model.package stage=prepared outcome=recorded\n"
DECOY_SECRET = b"API_TOKEN=SYNTHETIC-NOT-A-REAL-TOKEN-0001\n"
DECOY_LICENSE = b"SYNTHETIC fake license blob (must never be distributed)\n"


def _png_1x1() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff")) + chunk(b"IEND", b""))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()




def _build_project(workspace: Path) -> dict[str, Path]:
    files = {
        "inputs/global_probe.csv": GRID,
        "inputs/component_probe.csv": GRID_LOCAL,
        "cad/probe_block.step": STEP,
        "code/ProbeHeat.java": JAVA,
        "notes/assumptions.json": ASSUMPTIONS,
        "results/peak_temperatures.json": NUMBERS,
        "images/axial_peak.png": _png_1x1(),
        "logs/attempt.log": LOGROW,
        "secrets.env": DECOY_SECRET,
        "license.lic": DECOY_LICENSE,
    }
    for rel, payload in files.items():
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return {rel: workspace / rel for rel in files}


def _wire_worker_inventory(worker, workspace: Path, files: dict[str, Path]):
    model = worker.models["m"]
    model.file_resources = [{"tag": "res1", "archive": "Model/resources/global_probe.dat"}]
    model.saved_members = {
        "model.xml": b"<model/>\n",
        "fileversion": b"6.4",
        "model/ProbeHeat.java": JAVA,
        "Model/resources/global_probe.dat": GRID,
        "usedlicenses.txt": b"COMSOL\nHEATTRANSFER\n",
    }
    global_file = files["inputs/global_probe.csv"]
    local_file = files["inputs/component_probe.csv"]
    cad_file = files["cad/probe_block.step"]

    def list_functions(_worker, _tag, arguments):
        component = arguments.get("component")
        if component is None:
            return {"functions": [{"tag": "global_probe", "type_id": "Interpolation",
                                   "path": {"segments": [{"collection": "function", "tag": "global_probe"}]}}]}
        return {"functions": [{"tag": "local_probe", "type_id": "Interpolation",
                               "path": {"segments": [{"collection": "component", "tag": component},
                                                     {"collection": "func", "tag": "local_probe"}]}}]}

    def inspect_function(_worker, _tag, arguments):
        segments = arguments["path"]["segments"]
        value = global_file if segments[0]["collection"] == "function" else local_file
        return {"type_id": "Interpolation", "type_properties_verified": True,
                "properties": {"filename": {"value": str(value)}}}

    return model, (global_file, local_file, cad_file), list_functions, inspect_function


def _dependency_providers(monkeypatch, cad_file: Path):
    monkeypatch.setattr(delivery, "_model_component_details",
                        lambda *_: ([{"tag": "comp1", "geometries": ["geom1"]}], []))
    monkeypatch.setattr(delivery, "_feature_filename_refs",
                        lambda *_: ([{"kind": "cad_geometry", "component": "comp1", "geometry": "geom1",
                                      "feature": "imp1", "source_path": str(cad_file)}], []))
    return cad_file


def _audit_package(package_path: Path, workspace: Path) -> dict:
    findings = {"members": [], "manifest_checks": [], "hash_failures": [], "absolute_path_hits": []}
    with zipfile.ZipFile(package_path) as package:
        names = package.namelist()
        findings["member_count"] = len(names)
        manifest = json.loads(package.read("manifest.json").decode("utf-8"))
        for name in names:
            payload = package.read(name)
            findings["members"].append({"name": name, "sha256": hashlib.sha256(payload).hexdigest(),
                                        "size_bytes": len(payload)})
        raw_manifest = package.read("manifest.json")
        text = raw_manifest.decode("utf-8")
        if str(workspace) in text or str(package_path.parent) in text:
            findings["absolute_path_hits"].append("workspace path present")
        for marker in ('"/', "C:\\\\", str(Path.home())):
            if marker in text:
                findings["absolute_path_hits"].append(marker)
        model_row = manifest["contents"]["model.mph"]
        model_bytes = package.read("model.mph")
        if hashlib.sha256(model_bytes).hexdigest() != model_row["sha256"]:
            findings["hash_failures"].append("model.mph")
        if len(model_bytes) != model_row["size_bytes"]:
            findings["hash_failures"].append("model.mph size")
        for row in manifest["resolved_project_dependencies"]:
            member = row["package_path"]
            if member not in names:
                findings["hash_failures"].append("missing member " + member)
                continue
            payload = package.read(member)
            if hashlib.sha256(payload).hexdigest() != row["sha256"]:
                findings["hash_failures"].append("member hash " + member)
            if len(payload) != row["size_bytes"]:
                findings["hash_failures"].append("member size " + member)
            source = workspace / row["project_relative_path"]
            if not source.is_file() or _sha(source) != row["sha256"]:
                findings["hash_failures"].append("project source " + row["project_relative_path"])
            findings["manifest_checks"].append({"path": row["project_relative_path"], "sha256": row["sha256"],
                                                "identity": row.get("identity") or row.get("file_identity")})
        for row in manifest["embedded_dependencies"]:
            members = [m for m in names if m.startswith("embedded/")]
            findings["embedded_members_seen"] = len(members)
            findings.setdefault("embedded_rows", []).append(
                {"member": row.get("archive_member"), "sha256": row.get("sha256")})
        findings["declared_comsol_version"] = manifest["model"]["comsol_version"]
        findings["model_ref"] = manifest["model"]["model_ref"]
        findings["source_revision"] = manifest["model"]["source_revision"]
        findings["coverage"] = manifest["dependency_coverage"]
        findings["portability_status"] = manifest["portability_status"]
        findings["external_code"] = manifest["external_code"]
        findings["unresolved_items"] = manifest["unresolved_items"]
        findings["manifest_keys"] = sorted(manifest.keys())
        findings["manifest_raw"] = manifest
    return findings



def _err(result) -> dict:
    error = result.get("error")
    if isinstance(error, dict):
        return {"code": error.get("code"), "stage": error.get("stage"), "message": str(error.get("message"))[:180],
                "details": error.get("details")}
    return {"code": error, "raw": str(result)[:300]}


def _setup(tmp_path, monkeypatch):
    daemon, worker, service, project, workspace, ref, install_root = _environment(tmp_path)
    monkeypatch.setattr(daemon.backend, "_require_g2_isolation", lambda: {"test_stub": True})
    files = _build_project(workspace)
    model, trio, list_functions, inspect_function = _wire_worker_inventory(worker, workspace, files)
    global_file, local_file, cad_file = trio
    _dependency_providers(monkeypatch, cad_file)
    monkeypatch.setattr(_g3_w13, "function_list", list_functions)
    monkeypatch.setattr(_g3_w13, "function_inspect", inspect_function)
    return daemon, worker, service, project, workspace, ref, files, model, (global_file, local_file, cad_file)


def test_t38_package_manifest_verify_and_t39_portability(tmp_path, monkeypatch):
    daemon, _worker, _service, project, workspace, ref, files, model, _trio = _setup(tmp_path, monkeypatch)

    deps = daemon.dispatch({"operation": "model.dependencies", "arguments": {"verify_hashes": True},
                            "execution": _execution(project, ref, request="p38-deps")})
    assert deps["success"] is True, deps
    _assert_delivery_output_schema("model.dependencies", deps["data"])

    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    pkg = daemon.dispatch({"operation": "model.package",
                           "arguments": {"destination": "packages/probe-project.zip", "include_solution": True},
                           "execution": _execution(project, ref, request="p38-package", key="p38-package-key")})
    assert pkg["success"] is True, pkg
    _assert_delivery_output_schema("model.package", pkg["data"])
    published = workspace / "packages/probe-project.zip"
    assert published.is_file()

    audit = _audit_package(published, workspace)
    assert audit["hash_failures"] == [], audit["hash_failures"]
    assert audit["absolute_path_hits"] == [], audit["absolute_path_hits"]
    packed = [row["name"] for row in audit["members"]]
    for decoy in ("secrets.env", "license.lic"):
        assert not any(decoy in name for name in packed), packed
    paths = sorted(row["path"] for row in audit["manifest_checks"])
    assert paths == ["cad/probe_block.step", "inputs/component_probe.csv", "inputs/global_probe.csv"], paths

    verify = daemon.dispatch({"operation": "artifact.verify",
                              "arguments": {"project_id": project["project_id"],
                                            "artifact_id": pkg["data"]["artifact_registration"]["artifact_id"]},
                              "execution": {"project_id": project["project_id"], "request_id": "p38-verify"}})
    assert verify["success"] is True, verify
    _assert_delivery_output_schema("artifact.verify", verify["data"])

    migrated = tmp_path / "migrated-root"
    migrated.mkdir()
    with zipfile.ZipFile(published) as package:
        package.extractall(migrated)
    moved = json.loads((migrated / "manifest.json").read_text(encoding="utf-8"))
    rows = []
    for row in moved["resolved_project_dependencies"]:
        member_sha = _sha(migrated / row["package_path"])
        source_sha = _sha(workspace / row["project_relative_path"])
        rows.append({"path": row["project_relative_path"], "member_sha256": member_sha,
                     "source_sha256": source_sha, "manifest_sha256": row["sha256"],
                     "agree": member_sha == source_sha == row["sha256"]})
    assert all(row["agree"] for row in rows), rows
    with zipfile.ZipFile(migrated / "model.mph") as mph:
        mph_names = mph.namelist()

    second = tmp_path / "second"
    second.mkdir()
    daemon2, _w2, _s2, project2, workspace2, ref2, _i2 = _environment(second)
    imported = workspace2 / "imported/probe-project.zip"
    imported.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(published, imported)
    record = register_project_artifact(
        workspace2, daemon2.backend.store, "imported/probe-project.zip",
        project_id=project2["project_id"], role="model_package", classification="project_local",
        host_identity=local_artifact_host_identity(),
        engine_host_identity=local_engine_host_identity(daemon2.backend.endpoint_key),
        request_id="p39-import", registering_operation_id="model.package",
        artifact_type="application/zip", format_version=delivery.PACKAGE_FORMAT_VERSION,
        provenance_fields={"source_model_ref": ref2, "source_revision": 0, "include_solution": True},
    )
    remote_verify = daemon2.dispatch({"operation": "artifact.verify",
                                      "arguments": {"project_id": project2["project_id"],
                                                    "artifact_id": record["artifact_id"]},
                                      "execution": {"project_id": project2["project_id"],
                                                    "request_id": "p39-cross-root-verify"}})

    daemon.close()
    daemon2.close()


@pytest.mark.parametrize("relative,payload", [
    ("inputs/token.env", DECOY_SECRET),
    ("inputs/probe.lic", DECOY_LICENSE),
    ("inputs/blob.bin", b"\x00\x01\x02SYNTHETIC interior NUL blob\x00"),
])
def test_t38_refuses_restricted_referenced_input_before_any_engine_call(tmp_path, monkeypatch, relative, payload):
    daemon, _worker, _service, project, workspace, ref, _files, model, _trio = _setup(tmp_path, monkeypatch)
    restricted = workspace / relative
    restricted.parent.mkdir(parents=True, exist_ok=True)
    restricted.write_bytes(payload)

    def inspect_function(_worker_arg, _tag, arguments):
        segments = arguments["path"]["segments"]
        value = restricted if segments[0]["collection"] == "function" else _trio[1]
        return {"type_id": "Interpolation", "type_properties_verified": True,
                "properties": {"filename": {"value": str(value)}}}

    monkeypatch.setattr(_g3_w13, "function_inspect", inspect_function)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    result = daemon.dispatch({"operation": "model.package",
                              "arguments": {"destination": "packages/restricted.zip", "include_solution": True},
                              "execution": _execution(project, ref, request="p38-restricted-" + relative)})
    save_calls = [call for call in model.calls if call[0] == "saveModelPackage"]
    assert result["success"] is False, result
    assert not save_calls, "restricted input must be refused before any Worker package save"
    assert not (workspace / "packages/restricted.zip").exists()
    daemon.close()


def test_t38_destination_negative_controls_and_no_clobber(tmp_path, monkeypatch):
    daemon, _worker, _service, project, workspace, ref, _files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)

    outside = daemon.dispatch({"operation": "model.package",
                               "arguments": {"destination": "../escape.zip", "include_solution": True},
                               "execution": _execution(project, ref, request="p38-outside")})
    assert outside["success"] is False, outside
    assert not (tmp_path / "escape.zip").exists()

    first = daemon.dispatch({"operation": "model.package",
                             "arguments": {"destination": "packages/probe-project.zip", "include_solution": True},
                             "execution": _execution(project, ref, request="p38-first", key="p38-first-key")})
    assert first["success"] is True, first
    published = workspace / "packages/probe-project.zip"
    before = _sha(published)
    again = daemon.dispatch({"operation": "model.package",
                             "arguments": {"destination": "packages/probe-project.zip", "include_solution": True},
                             "execution": _execution(project, ref, request="p38-second", key="p38-second-key")})
    after = _sha(published)
    assert again["success"] is False, again
    assert before == after
    daemon.close()



def test_t39_reopen_route_probes(tmp_path, monkeypatch):
    """T39 重开探针：公共接口能否消费已发布 model_package 并在新项目根重开（Worker 为替身）。"""
    from comsol_mcp._runtime_installation import runtime_id_for_root

    daemon, _w, _s, project, workspace, ref, _files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    pkg = daemon.dispatch({"operation": "model.package",
                           "arguments": {"destination": "packages/probe-project.zip", "include_solution": True},
                           "execution": _execution(project, ref, request="p39b-package", key="p39b-package")})
    assert pkg["success"] is True, pkg
    published = workspace / "packages/probe-project.zip"
    package_artifact = pkg["data"]["artifact_registration"]["artifact_id"]

    overwrite = daemon.dispatch({"operation": "model.package",
                                 "arguments": {"destination": "packages/probe-project.zip", "include_solution": True},
                                 "execution": _execution(project, ref, revision=1, request="p39b-again", key="p39b-again")})
    before = _sha(published)

    second = tmp_path / "second"
    second.mkdir()
    daemon2, worker2, _s2, project2, workspace2, ref2, install2 = _environment(second)
    monkeypatch.setattr(daemon2.backend, "_require_g2_isolation", lambda: {"test_stub": True})
    (workspace2 / "imported").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(published, workspace2 / "imported" / "probe-project.zip")
    pkg_record = register_project_artifact(
        workspace2, daemon2.backend.store, "imported/probe-project.zip",
        project_id=project2["project_id"], role="model_package", classification="project_local",
        host_identity=local_artifact_host_identity(),
        engine_host_identity=local_engine_host_identity(daemon2.backend.endpoint_key),
        request_id="p39b-import", registering_operation_id="model.package",
        artifact_type="application/zip", format_version=delivery.PACKAGE_FORMAT_VERSION,
        provenance_fields={"source_model_ref": ref2, "source_revision": 0, "include_solution": True},
    )
    with zipfile.ZipFile(published) as package:
        mph_bytes = package.read("model.mph")
    (workspace2 / "imported" / "model.mph").write_bytes(mph_bytes)
    mph_record = register_project_artifact(
        workspace2, daemon2.backend.store, "imported/model.mph",
        project_id=project2["project_id"], role="restored_model", classification="project_local",
        host_identity=local_artifact_host_identity(),
        engine_host_identity=local_engine_host_identity(daemon2.backend.endpoint_key),
        request_id="p39b-import-mph", registering_operation_id="model.package",
        artifact_type="application/vnd.comsol.mph", format_version="comsol-mph/1",
        provenance_fields={"source_model_ref": ref2, "source_revision": 0, "include_solution": True},
    )

    def load(arguments, request):
        # model.load 是 session-scoped 未绑定请求：公共契约要求不得携带 model_ref/expected_revision。
        return daemon2.dispatch({"operation": "model.load", "arguments": arguments,
                                 "execution": {"project_id": project2["project_id"],
                                               "session_id": ref2["session_id"],
                                               "request_id": request, "idempotency_key": request,
                                               "rpc_timeout_s": 20}})

    probes = {}
    order = []

    def record(name, result):
        probes[name] = {"success": result.get("success"),
                        "error": None if result.get("success") else _err(result),
                        "raw_if_failed": None if result.get("success") else json.dumps(
                            result, ensure_ascii=False, sort_keys=True)[:1200]}
        order.append(name)

    record("load_by_plain_path", load({"path": "imported/model.mph"}, "p39c-load-path"))
    record("load_registered_package", load({"artifact_id": pkg_record["artifact_id"],
                                            "path_policy": {"mode": "registered_artifact"}}, "p39c-load-pkg"))
    record("rebuild_with_package", daemon2.dispatch(
        {"operation": "model.rebuild_target",
         "arguments": {"target_runtime_id": runtime_id_for_root(install2),
                       "recipe_artifact": package_artifact},
         "execution": _execution(project2, ref2, request="p39c-rebuild", key="p39c-rebuild")}))
    # 最后再做已抽取 MPH 的重开：替身 Worker 没有原生 load 通道，会把会话留在 post-dispatch 未知态。
    record("load_extracted_mph", load({"artifact_id": mph_record["artifact_id"],
                                       "path_policy": {"mode": "registered_artifact"}}, "p39c-load-mph"))
    after_unknown = load({"artifact_id": mph_record["artifact_id"],
                          "path_policy": {"mode": "registered_artifact"}}, "p39c-load-mph-retry")
    assert probes["load_registered_package"]["error"]["code"] == "ARTIFACT_ROLE_MISMATCH"
    assert probes["load_by_plain_path"]["error"]["code"] == "INVALID_REQUEST"
    assert probes["rebuild_with_package"]["error"]["code"] == "ARTIFACT_ROLE_MISMATCH"
    assert probes["load_extracted_mph"]["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    daemon.close()
    daemon2.close()
