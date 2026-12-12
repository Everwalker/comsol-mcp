"""Offline identity checks using synthetic Host replies and a local source snapshot."""

import hashlib
import json
import sys
import zipfile

import pytest

from comsol_mcp._code_identity import LOADED_CODE_IDENTITY
from comsol_mcp._g2_registry import published_tool_names
from tests.test_registration import EXPECTED_TOOLS
from tools import verify_wheel_install as verify


@pytest.fixture(scope="module")
def wheel(tmp_path_factory):
    path = tmp_path_factory.mktemp("wheel") / "comsol_mcp-0.1.16-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("comsol_mcp-0.1.16.dist-info/METADATA", "Name: comsol-mcp\nVersion: 0.1.16\n")
        for source in (verify.ROOT / "comsol_mcp").rglob("*"):
            name = source.relative_to(verify.ROOT).as_posix()
            if (source.suffix in {".py", ".java", ".json"} and "__pycache__" not in source.parts
                    and not verify.member_is_protected(name) and source.is_file()):
                archive.write(source, name)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def check(wheel, tmp_path, monkeypatch, capsys):
    path, digest = wheel

    def run(*, candidate=path, pin=digest, profile=None, **receipts):
        args = ["verify_wheel_install.py", "identity", "--wheel", str(candidate), "--wheel-sha256", pin]
        if profile:
            args.extend(["--profile", profile])
        for key, value in receipts.items():
            file = tmp_path / (key + ".json")
            file.write_text(json.dumps(value), encoding="utf-8")
            args.extend(["--" + key.replace("_", "-"), str(file)])
        monkeypatch.setattr(sys, "argv", args)
        rc = verify.main()
        out, err = capsys.readouterr()
        assert not err and "PRIVATE" not in out
        result = json.loads(out)
        assert rc == {"MATCH": 0, "MISMATCH": 1, "UNKNOWN": 2}[result["status"]]
        return result

    return run


def health(**fields):
    return {"success": True, "data": {"code_identity": LOADED_CODE_IDENTITY, "status": "READY",
                                     "active_jobs": ["PRIVATE"], **fields}}


@pytest.mark.parametrize("profile", ["full", "domain", "expert"])
def test_wire_and_health(check, profile):
    names = published_tool_names(EXPECTED_TOOLS, profile=profile)
    tools = {"result": {"tools": [{"name": name, "description": "PRIVATE"} for name in names]}}
    reply = health(worker_connected=True,
                   worker={"instance_id": "PRIVATE", "connected": True, "source_binding_protocol": 2,
                           "worker_build_id": "persistent-comsol-worker/source-snapshot-v2"},
                   session={"connected": True, "worker": {"instance_id": "PRIVATE"},
                            "remote_engine_version": "COMSOL Multiphysics 6.4 (开发版本: 293)",
                            "remote_engine_build": None, "remote_engine_build_source": "NOT_REPORTED"})
    result = check(tools_list=tools, session_health={"result": {
        "structuredContent": reply, "content": [{"type": "text", "text": json.dumps(reply)}], "isError": False}},
        registry_manifest={"success": True, "data": {"profile": "full", "publication_profile": profile}},
        initialize={"result": {"protocolVersion": "2025-11-25", "serverInfo": {"version": "1.30.0"}}})
    assert result["status"] == "MATCH"
    assert result["wheel_version"] == "0.1.16" and result["server_version"] == "1.30.0"
    assert result["protocol_version"] == "2025-11-25"
    assert result["wheel_code_identity"] == result["host_code_identity"] == LOADED_CODE_IDENTITY
    assert result["publication_profile"] == result["tools_profile"] == profile
    assert result["remote_engine_version"] == "6.4.0.293"
    assert result["source_binding_protocol"] == 2 and result["worker_instance_sha256"]


def test_historical_wire_only_is_not_runtime_evidence(check):
    wire = {"tool_count": len(EXPECTED_TOOLS), "unique_count": len(EXPECTED_TOOLS),
            "tool_names": EXPECTED_TOOLS, "duplicates": [], "unique_116": True}
    result = check(tools_list={"wire_116_unique": wire, "session_connect": {"worker_instance_id": "PRIVATE"}})
    assert result["status"] == "UNKNOWN" and result["tools_profile"] == "full"
    assert result["remote_engine_version"] is None and result["publication_profile"] is None
    wire["tool_count"] += 1
    assert check(tools_list=wire, session_health=health())["status"] == "MISMATCH"


def test_same_version_different_package(check, wheel, tmp_path):
    original, _ = wheel
    other = tmp_path / original.name
    other.write_bytes(original.read_bytes())
    receipts = dict(tools_list={"tool_names": EXPECTED_TOOLS}, session_health=health())
    with zipfile.ZipFile(other, "a") as archive:
        archive.writestr("comsol_mcp/notes.txt", "outside the code identity")
    assert check(candidate=other, **receipts)["conflicts"] == ["wheel_sha256"]
    with zipfile.ZipFile(other, "a") as archive:
        archive.writestr("comsol_mcp/extra.py", "raise RuntimeError('must not import wheel')")
    result = check(candidate=other, pin=hashlib.sha256(other.read_bytes()).hexdigest(), **receipts)
    assert result["wheel_version"] == "0.1.16" and result["conflicts"] == ["code_identity"]


def test_paging_duplicates_and_disconnected_state(check):
    tools = {"tool_names": EXPECTED_TOOLS}
    reply = health(worker_connected=False, session={"connected": False, "comsol_version": "6.4.0.293"})
    call = {"content": [{"type": "text", "text": json.dumps(reply)}]}
    result = check(tools_list=tools, session_health=call)
    assert result["status"] == "MATCH" and result["remote_engine_version"] is None
    assert check(tools_list=dict(tools, nextCursor="PRIVATE"), session_health=call)["status"] == "UNKNOWN"
    duplicate = {"tool_names": EXPECTED_TOOLS + EXPECTED_TOOLS[:1]}
    assert check(tools_list=duplicate, session_health=call)["conflicts"] == ["tool_inventory"]


def test_pin_source_and_profile_are_independent(check):
    tools = {"tools": [{"name": name} for name in EXPECTED_TOOLS]}
    assert check(tools_list=tools, session_health=health(code_identity="sha256:" + "0" * 64))["status"] == "MISMATCH"
    assert check(tools_list=tools, session_health=health(code_identity=None))["status"] == "UNKNOWN"
    assert check(tools_list=tools, session_health=health(), profile="expert")["status"] == "MISMATCH"
    assert check(tools_list=tools, session_health=health(), registry_manifest={
        "success": True, "data": {"publication_profile": "domain"}})["status"] == "MISMATCH"
    tools["tools"][0]["name"] = "PRIVATE"
    result = check(tools_list=tools, session_health=health(), profile="full")
    assert result["status"] == "MISMATCH" and result["missing"] == [EXPECTED_TOOLS[0]]
    assert result["extra_count"] == 1


@pytest.mark.parametrize("reply", [
    {"isError": True, "structuredContent": health()},
    {"structuredContent": health(), "content": [{"type": "text", "text": json.dumps(health(status="PRIVATE"))}]},
    health(worker_connected=True, worker={"connected": False}),
    health(worker_connected=True, worker={"instance_id": "A"}, session={"worker": {"instance_id": "B"}}),
    health(worker_connected=True, session={"remote_engine_version": "6.4.0.293", "remote_engine_build": "294"}),
    health(worker={"source_binding_protocol": True}),
])
def test_contradictions_never_match(check, reply):
    assert check(tools_list={"tool_names": EXPECTED_TOOLS}, session_health=reply)["status"] != "MATCH"
