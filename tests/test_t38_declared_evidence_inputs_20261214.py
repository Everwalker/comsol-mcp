"""T38 declared-evidence hardening suite (batch3 blockers, public candidate).

Starts from the real gap review N/review/batch3.md: packager and archive
verifier share one admission for registered artifact identity, role/category
mapping, numeric size budgets and row counts; declared metadata fields are
bounded screened tokens; file-mode inputs are strictly project-relative;
an input that grows or changes identity after pre-check is never published.
Every payload is SYNTHETIC (self-authored); no COMSOL engine, no user data,
no network.  Registration in the positive control goes through the public
artifact.register producer.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from comsol_mcp import _g2_artifact_verify as verify_mod
from comsol_mcp import _g3_model_delivery as delivery
from comsol_mcp._g2_artifact_verify import _validate_model_package_manifest
from tests.test_g3_model_delivery import (
    _assert_delivery_output_schema,
    _environment,
    _execution,
)
from tests.test_t38_t39_synthetic_project_package_20261214 import _err, _setup, _sha

MIB = 1024 * 1024
ODD_BLOB = bytes([0, 1]) + b"SYNTH synthetic interior NUL blob"


def _member_path(category: str, sha_hex: str, origin_key: str) -> str:
    key16 = hashlib.sha256(origin_key.encode("utf-8")).hexdigest()[:16]
    return f"evidence/{category}/{sha_hex[:16]}/{key16}.bin"


def _origin_key(origin: dict) -> str:
    if origin["mode"] == "registered_artifact":
        return f"{origin['artifact_id']}|{origin['role']}"
    return f"{origin['project_relative_path']}|{origin['origin_version_identity']}"


def _register_public(daemon, project_id: str, rel: str, role: str, request: str,
                     artifact_type: str | None = None, format_version: str | None = None) -> dict:
    arguments = {"project_id": project_id, "idempotency_key": request, "request_id": request,
                 "path": rel, "role": role, "classification": "project_local"}
    if artifact_type is not None:
        arguments["artifact_type"] = artifact_type
    if format_version is not None:
        arguments["format_version"] = format_version
    result = daemon.dispatch({
        "operation": "artifact.register", "arguments": arguments,
        "execution": {"project_id": project_id, "idempotency_key": request, "request_id": request},
    })
    assert result["success"] is True, _err(result)
    return result["data"]


def _package(daemon, project, ref, request, key=None, evidence=None,
             destination="packages/ev.zip", revision=0):
    arguments = {"destination": destination, "include_solution": True}
    if evidence is not None:
        arguments["declared_evidence_inputs"] = evidence
    return daemon.dispatch({"operation": "model.package", "arguments": arguments,
                            "execution": _execution(project, ref, revision=revision, request=request, key=key)})


def _verify(daemon, project, artifact_id, request):
    return daemon.dispatch({"operation": "artifact.verify",
                            "arguments": {"project_id": project["project_id"], "artifact_id": artifact_id},
                            "execution": {"project_id": project["project_id"], "request_id": request}})


def _manifest_of(package_path: Path) -> dict:
    with zipfile.ZipFile(package_path) as zf:
        return json.loads(zf.read("manifest.json").decode("utf-8"))


def _file_row(category: str, rel: str, path: Path, version: str = "synthetic-probe/1") -> dict:
    return {"category": category, "project_relative_path": rel, "expected_sha256": _sha(path),
            "expected_size_bytes": path.stat().st_size, "origin_version_identity": version}


def _evidence_package(tmp_path, monkeypatch, evidence, request="t38h-pkg"):
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    pkg = _package(daemon, project, ref, request, key=request, evidence=evidence)
    return daemon, project, workspace, ref, files, pkg


def test_public_registration_positive_control_and_declared_evidence(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    pid = project["project_id"]
    reg_json = _register_public(daemon, pid, "notes/assumptions.json", "parameter_source", "t38r-json", "application/json")
    reg_log = _register_public(daemon, pid, "logs/attempt.log", "job_log", "t38r-log", "text/plain")
    reg_png = _register_public(daemon, pid, "images/axial_peak.png", "image_export", "t38r-png", "image/png")
    # The public producer issues digest-bound schema-v2 identities.
    assert reg_json["artifact_id"] == _sha(workspace / "notes/assumptions.json") == reg_json["sha256"]
    assert reg_png["artifact_id"] == _sha(workspace / "images/axial_peak.png")
    evidence = [
        {"category": "parameters_assumptions", "artifact_id": reg_json["artifact_id"], "role": "parameter_source"},
        {"category": "log", "artifact_id": reg_log["artifact_id"], "role": "job_log"},
        {"category": "image", "artifact_id": reg_png["artifact_id"], "role": "image_export"},
        _file_row("raw_numeric_data", "results/peak_temperatures.json", files["results/peak_temperatures.json"]),
        _file_row("source", "code/ProbeHeat.java", files["code/ProbeHeat.java"]),
    ]
    pkg = _package(daemon, project, ref, "t38h-pkg", key="t38h-pkg", evidence=evidence)
    assert pkg["success"] is True, _err(pkg)
    _assert_delivery_output_schema("model.package", pkg["data"])
    rows = pkg["data"]["declared_evidence_inputs"]
    assert len(rows) == 5
    for row in rows:
        origin = row["origin"]
        if origin["mode"] == "registered_artifact":
            assert origin["artifact_id"] == row["sha256"]
        if row["package_path"] != _member_path(row["category"], row["sha256"], _origin_key(origin)):
            raise AssertionError(("path identity", row))
    published = workspace / "packages/ev.zip"
    with zipfile.ZipFile(published) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["declared_evidence_inputs"] == rows
        for row in rows:
            payload = zf.read(row["package_path"])
            assert hashlib.sha256(payload).hexdigest() == row["sha256"]
            assert len(payload) == row["size_bytes"]
    verify = _verify(daemon, project, pkg["data"]["artifact_registration"]["artifact_id"], "t38h-verify")
    assert verify["success"] is True and verify["data"]["member_integrity"] == "PASS", _err(verify)
    extracted = tmp_path / "extracted-new-directory"
    extracted.mkdir()
    with zipfile.ZipFile(published) as zf:
        zf.extractall(extracted)
    for row in rows:
        member_sha = _sha(extracted / row["package_path"])
        assert member_sha == row["sha256"]
        if row["origin"]["mode"] == "project_file":
            assert member_sha == _sha(workspace / row["origin"]["project_relative_path"])
    second = tmp_path / "second-root"
    second.mkdir()
    d2, _w2, _s2, p2, ws2, _r2, _i2 = _environment(second)
    shutil.copyfile(published, ws2 / "imported-ev.zip")
    reg2 = _register_public(d2, p2["project_id"], "imported-ev.zip", "model_package", "t38h-cross-reg",
                            "application/zip", delivery.PACKAGE_FORMAT_VERSION)
    v2 = _verify(d2, p2, reg2["artifact_id"], "t38h-cross-verify")
    assert v2["success"] is True and v2["data"]["member_integrity"] == "PASS", _err(v2)
    plain = _package(daemon, project, ref, "t38h-plain", key="t38h-plain", revision=1,
                     destination="packages/plain.zip")
    assert plain["success"] is True, _err(plain)
    assert "declared_evidence_inputs" not in _manifest_of(workspace / "packages/plain.zip")
    verify_plain = _verify(daemon, project, plain["data"]["artifact_registration"]["artifact_id"], "t38h-verify-plain")
    assert verify_plain["success"] is True and verify_plain["data"]["member_integrity"] == "PASS"
    daemon.close()
    d2.close()


def _tampered_cases(manifest: dict) -> list[tuple[str, dict, str]]:
    import copy
    base = copy.deepcopy(manifest)
    rows = base["declared_evidence_inputs"]
    case_empty = copy.deepcopy(base)
    case_empty["declared_evidence_inputs"] = []
    case_rows = copy.deepcopy(base)
    extra = []
    for index in range(len(rows), 33):
        origin_key = f"notes/filler-{index:02d}.txt|b/1"
        digest = hashlib.sha256(f"filler-{index}".encode()).hexdigest()
        extra.append({"category": "log", "origin": {"mode": "project_file",
                                                    "project_relative_path": f"notes/filler-{index:02d}.txt",
                                                    "origin_version_identity": "b/1"},
                      "sha256": digest, "size_bytes": 1,
                      "package_path": _member_path("log", digest, origin_key)})
    case_rows["declared_evidence_inputs"] = rows + extra
    case_row_bytes = copy.deepcopy(base)
    case_row_bytes["declared_evidence_inputs"][0]["size_bytes"] = 16 * MIB + 1
    case_total = copy.deepcopy(base)
    for row in case_total["declared_evidence_inputs"]:
        row["size_bytes"] = 13 * MIB
    case_category = copy.deepcopy(base)
    case_category["declared_evidence_inputs"][0]["category"] = {}
    png_index = next(i for i, row in enumerate(rows) if row["category"] == "image")
    case_role = copy.deepcopy(base)
    row = case_role["declared_evidence_inputs"][png_index]
    row["category"] = "log"
    row["package_path"] = _member_path("log", row["sha256"], _origin_key(row["origin"]))
    case_wrong_id = copy.deepcopy(base)
    row = case_wrong_id["declared_evidence_inputs"][png_index]
    origin = row["origin"]
    origin["artifact_id"] = "a" * 64
    row["package_path"] = _member_path(row["category"], row["sha256"], _origin_key(origin))
    file_index = next(i for i, row in enumerate(rows) if row["origin"]["mode"] == "project_file")
    def _token_case(token: str, tag: str) -> tuple[str, dict, str]:
        case = copy.deepcopy(base)
        row = case["declared_evidence_inputs"][file_index]
        row["origin"]["origin_version_identity"] = token
        row["package_path"] = _member_path(row["category"], row["sha256"], _origin_key(row["origin"]))
        return (tag, case, "token")
    return [
        ("empty_section", case_empty, "1..32"),
        ("row_count_33", case_rows, "1..32"),
        ("row_bytes_16mib_plus_1", case_row_bytes, "per-row"),
        ("total_64mib_exceeded", case_total, "total"),
        ("non_string_category", case_category, "category"),
        ("role_outside_category_map", case_role, "role"),
        ("registered_id_not_member_sha", case_wrong_id, "artifact"),
        _token_case("/etc/passwd", "token_absolute_path"),
        _token_case("v1" + chr(10) + "x", "token_control_char"),
        _token_case("API_TOKEN_v2", "token_sensitive_label"),
    ]


def test_verifier_shares_packager_admission(tmp_path, monkeypatch):
    evidence = [
        {"category": "log", "project_relative_path": "logs/attempt.log",
         "expected_sha256": "placeholder"},
    ]
    # Build one real evidence package, then exercise the shared manifest admission.
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    pid = project["project_id"]
    reg_log = _register_public(daemon, pid, "logs/attempt.log", "job_log", "t38u-reg", "text/plain")
    reg_png = _register_public(daemon, pid, "images/axial_peak.png", "image_export", "t38u-png", "image/png")
    evidence = [
        {"category": "log", "artifact_id": reg_log["artifact_id"], "role": "job_log"},
        {"category": "image", "artifact_id": reg_png["artifact_id"], "role": "image_export"},
        _file_row("parameters_assumptions", "notes/assumptions.json", files["notes/assumptions.json"]),
        _file_row("raw_numeric_data", "results/peak_temperatures.json", files["results/peak_temperatures.json"]),
        _file_row("source", "code/ProbeHeat.java", files["code/ProbeHeat.java"]),
    ]
    pkg = _package(daemon, project, ref, "t38u-pkg", key="t38u-pkg", evidence=evidence)
    assert pkg["success"] is True, _err(pkg)
    manifest = _manifest_of(workspace / "packages/ev.zip")
    reason, expected_files = _validate_model_package_manifest(manifest)
    assert reason is None and len(expected_files) == 1 + len(manifest["resolved_project_dependencies"]) + 5, reason
    failures = []
    for tag, case, expect in _tampered_cases(manifest):
        try:
            case_reason, _files = _validate_model_package_manifest(case)
        except Exception as exc:  # noqa: BLE001
            failures.append((tag, f"exception {type(exc).__name__}"))
            continue
        if case_reason is None or expect not in case_reason:
            failures.append((tag, case_reason))
    assert failures == [], failures
    daemon.close()


@pytest.mark.parametrize("case,rel,category,expect", [
    ("grid_text_as_image", "inputs/global_probe.csv", "image", "DECLARED_EVIDENCE_CATEGORY_MISMATCH"),
    ("java_source_as_image", "code/ProbeHeat.java", "image", "DECLARED_EVIDENCE_CATEGORY_MISMATCH"),
    ("grid_text_as_source", "inputs/global_probe.csv", "source", None),
])
def test_image_category_requires_supported_image_bytes(tmp_path, monkeypatch, case, rel, category, expect):
    daemon, _w, _s, project, workspace, ref, files, model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    result = _package(daemon, project, ref, "t38img-" + case, key="t38img-" + case,
                      evidence=[_file_row(category, rel, files[rel])])
    saves = [c for c in model.calls if c[0] == "saveModelPackage"]
    if expect is None:
        assert result["success"] is True, _err(result)
    else:
        assert result["success"] is False
        assert _err(result)["code"] == expect, _err(result)
        assert not saves and not (workspace / "packages/ev.zip").exists()
    daemon.close()


@pytest.mark.parametrize("case,mutate,expect", [
    ("version_absolute", {"origin_version_identity": "/etc/passwd"}, "INVALID_REQUEST"),
    ("version_home_expand", {"origin_version_identity": "~/.ssh/id_ed25519"}, "INVALID_REQUEST"),
    ("version_traversal", {"origin_version_identity": ".."}, "INVALID_REQUEST"),
    ("version_over_length", {"origin_version_identity": "a" * 129}, "INVALID_REQUEST"),
    ("version_control_char", {"origin_version_identity": "v1" + chr(10) + "x"}, "INVALID_REQUEST"),
    ("version_sensitive_label", {"origin_version_identity": "API_TOKEN=x"}, "INVALID_REQUEST"),
    ("path_absolute_inside_root", {"project_relative_path": "@ROOT@"}, "DECLARED_EVIDENCE_NOT_AUTHORIZED"),
    ("path_home_expand", {"project_relative_path": "~/.gitconfig"}, "DECLARED_EVIDENCE_NOT_AUTHORIZED"),
    ("size_declared_over_row_budget", {"expected_size_bytes": 16 * MIB + 1}, "DECLARED_EVIDENCE_LIMIT"),
    ("size_declared_bool", {"expected_size_bytes": True}, "INVALID_REQUEST"),
])
def test_declared_metadata_tokens_and_path_strictness(tmp_path, monkeypatch, case, mutate, expect):
    daemon, _w, _s, project, workspace, ref, files, model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    source = files["results/peak_temperatures.json"]
    row = _file_row("raw_numeric_data", "results/peak_temperatures.json", source)
    for key, value in mutate.items():
        row[key] = str(workspace / "results/peak_temperatures.json") if value == "@ROOT@" else value
    result = _package(daemon, project, ref, "t38tok-" + case, key="t38tok-" + case, evidence=[row])
    saves = [c for c in model.calls if c[0] == "saveModelPackage"]
    assert result["success"] is False
    assert _err(result)["code"] == expect, _err(result)
    assert not saves and not (workspace / "packages/ev.zip").exists()
    daemon.close()


def test_growth_after_precheck_is_aborted_before_member_bytes(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    original = delivery._write_project_dependencies

    def growing(root, archive, deps):
        original(root, archive, deps)
        (root / "results/peak_temperatures.json").write_bytes(b"A" * (18 * MIB))

    monkeypatch.setattr(delivery, "_write_project_dependencies", growing)
    row = _file_row("raw_numeric_data", "results/peak_temperatures.json", files["results/peak_temperatures.json"])
    bad = _package(daemon, project, ref, "t38grow", key="t38grow", evidence=[row])
    assert bad["success"] is False
    error = _err(bad)
    assert error["code"] in {"ARTIFACT_CHANGED", "EXECUTION_STATE_UNKNOWN"}, error
    assert "ARTIFACT_CHANGED" in str(error.get("message") or "") + json.dumps(error.get("details") or {})
    assert not (workspace / "packages/ev.zip").exists()
    scratch = error["details"]["recovery_artifact"]["directory"]
    written = (workspace / scratch / "package.zip").stat().st_size
    assert written < MIB, written
    daemon.close()


def test_replace_after_precheck_same_size_detected(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    original = delivery._write_project_dependencies
    target = workspace / "results/peak_temperatures.json"
    original_bytes = target.read_bytes()

    def swapped(root, archive, deps):
        original(root, archive, deps)
        target.write_bytes(b"B" * len(original_bytes))

    monkeypatch.setattr(delivery, "_write_project_dependencies", swapped)
    row = _file_row("raw_numeric_data", "results/peak_temperatures.json", files["results/peak_temperatures.json"])
    bad = _package(daemon, project, ref, "t38swap", key="t38swap", evidence=[row])
    assert bad["success"] is False
    error = _err(bad)
    assert error["code"] in {"ARTIFACT_CHANGED", "EXECUTION_STATE_UNKNOWN"}, error
    assert "ARTIFACT_CHANGED" in str(error.get("message") or "") + json.dumps(error.get("details") or {})
    assert not (workspace / "packages/ev.zip").exists()
    daemon.close()


def test_row_count_boundary_32_accepted_33_rejected(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, _files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    (workspace / "notes" / "ev").mkdir(parents=True, exist_ok=True)
    rows = []
    for index in range(32):
        path = workspace / "notes" / "ev" / f"datum-{index:02d}.txt"
        path.write_bytes(b"SYNTH datum " + str(index).encode() + b"\n")
        rows.append(_file_row("raw_numeric_data", f"notes/ev/datum-{index:02d}.txt", path))
    pkg = _package(daemon, project, ref, "t38b32", key="t38b32", evidence=rows)
    assert pkg["success"] is True, _err(pkg)
    verify = _verify(daemon, project, pkg["data"]["artifact_registration"]["artifact_id"], "t38b32-verify")
    assert verify["success"] is True and verify["data"]["member_integrity"] == "PASS", _err(verify)
    over = rows + [dict(rows[0])]
    bad = _package(daemon, project, ref, "t38b33", key="t38b33", revision=1, evidence=over,
                   destination="packages/over.zip")
    assert bad["success"] is False and _err(bad)["code"] == "INVALID_REQUEST", _err(bad)
    daemon.close()


def test_single_row_16mib_boundary(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, _files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    path = workspace / "notes" / "big_synthetic.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"A" * (16 * MIB))
    good = _package(daemon, project, ref, "t38mib", key="t38mib",
                    evidence=[_file_row("raw_numeric_data", "notes/big_synthetic.txt", path)])
    assert good["success"] is True, _err(good)
    verify = _verify(daemon, project, good["data"]["artifact_registration"]["artifact_id"], "t38mib-verify")
    assert verify["success"] is True and verify["data"]["member_integrity"] == "PASS", _err(verify)
    row = _file_row("raw_numeric_data", "notes/big_synthetic.txt", path)
    row["expected_size_bytes"] = 16 * MIB + 1
    bad = _package(daemon, project, ref, "t38mib-over", key="t38mib-over", revision=1, evidence=[row],
                   destination="packages/over.zip")
    assert bad["success"] is False and _err(bad)["code"] == "DECLARED_EVIDENCE_LIMIT", _err(bad)
    daemon.close()


def test_manifest_budget_shared_with_verifier():
    assert getattr(delivery, "MAX_DECLARED_EVIDENCE_MANIFEST_BYTES") == verify_mod.MAX_METADATA_BYTES


@pytest.mark.parametrize("case,entry,expect", [
    ("wrong_sha", {"category": "raw_numeric_data", "project_relative_path": "results/peak_temperatures.json",
                   "expected_sha256": "0" * 64, "expected_size_bytes": 12, "origin_version_identity": "x-1"},
     "DECLARED_EVIDENCE_IDENTITY_MISMATCH"),
    ("escape", {"category": "source", "project_relative_path": "../outside_note.txt",
                "expected_sha256": "1" * 64, "expected_size_bytes": 3, "origin_version_identity": "x-1"},
     "DECLARED_EVIDENCE_NOT_AUTHORIZED"),
    ("sensitive_name", {"category": "log", "project_relative_path": "inputs/token.env",
                        "expected_sha256": "2" * 64, "expected_size_bytes": 3, "origin_version_identity": "x-1"},
     "ACCESS_VIOLATION"),
    ("sensitive_content", {"category": "log", "project_relative_path": "logs/odd.bin",
                           "expected_sha256": hashlib.sha256(ODD_BLOB).hexdigest(),
                           "expected_size_bytes": len(ODD_BLOB), "origin_version_identity": "x-1"},
     "ACCESS_VIOLATION"),
])
def test_prewrite_refusals_keep_engine_out(tmp_path, monkeypatch, case, entry, expect):
    daemon, _w, _s, project, workspace, ref, _files, model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "inputs").mkdir(parents=True, exist_ok=True)
    (workspace / "inputs" / "token.env").write_bytes(b"API_TOKEN=SYNTHETIC-NOT-REAL\n")
    (workspace / "logs" / "odd.bin").write_bytes(ODD_BLOB)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    result = _package(daemon, project, ref, "t38neg-" + case, evidence=[entry])
    saves = [c for c in model.calls if c[0] == "saveModelPackage"]
    assert result["success"] is False
    assert _err(result)["code"] == expect, _err(result)
    assert not saves and not (workspace / "packages/ev.zip").exists()
    daemon.close()


def test_registered_evidence_wrong_role_or_unknown(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, _files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    first = _package(daemon, project, ref, "t38role-first", key="t38role-first", destination="packages/first.zip")
    assert first["success"] is True, _err(first)
    pkg_id = first["data"]["artifact_registration"]["artifact_id"]
    wrong_role = _package(daemon, project, ref, "t38role", key="t38role", revision=1, evidence=[
        {"category": "log", "artifact_id": pkg_id, "role": "job_log"}])
    unknown = _package(daemon, project, ref, "t38unknown", key="t38unknown", revision=1, evidence=[
        {"category": "log", "artifact_id": "9" * 64, "role": "job_log"}])
    assert _err(wrong_role)["code"] == "ARTIFACT_ROLE_MISMATCH", _err(wrong_role)
    assert _err(unknown)["code"] in {"ARTIFACT_NOT_FOUND", "ARTIFACT_SCOPE_MISMATCH"}, _err(unknown)
    daemon.close()


def test_failed_evidence_package_leaves_previous_artifact_intact(tmp_path, monkeypatch):
    daemon, _w, _s, project, workspace, ref, files, _model, _trio = _setup(tmp_path, monkeypatch)
    (workspace / "packages").mkdir(parents=True, exist_ok=True)
    good = _package(daemon, project, ref, "t38i-good", key="t38i-good", evidence=[
        _file_row("raw_numeric_data", "results/peak_temperatures.json", files["results/peak_temperatures.json"])])
    assert good["success"] is True, _err(good)
    published = workspace / "packages/ev.zip"
    before = _sha(published)
    bad = _package(daemon, project, ref, "t38i-bad", key="t38i-bad", revision=1, evidence=[
        {"category": "log", "project_relative_path": "inputs/token.env",
         "expected_sha256": "3" * 64, "expected_size_bytes": 1, "origin_version_identity": "x-1"}])
    verify = _verify(daemon, project, good["data"]["artifact_registration"]["artifact_id"], "t38i-verify")
    assert bad["success"] is False
    assert before == _sha(published)
    assert verify["success"] is True and verify["data"]["member_integrity"] == "PASS"
    daemon.close()
