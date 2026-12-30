"""Exercise the unified MCP entry point without starting any local or SSH process."""
import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import types

from comsol_mcp import _unified_transport as transport, unified
from comsol_mcp.mcp_server import mcp
from tests.test_registration import EXPECTED_TOOLS


def receipt(**data):
    return {"content": [], "structuredContent": {"success": True, "data": data}}


def info(**changes):
    data = dict(code_identity=unified.LOADED_CODE_IDENTITY, lan_profile="profile",
                status="READY", control_pid=42, active_jobs=["j"])
    return receipt(**(data | changes))


@pytest.fixture
def gateway(monkeypatch):
    command = partial(unified.command, platform="darwin")
    monkeypatch.setattr(unified, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(unified, "command", command)
    channels = {}
    by_command = {}
    for target in ("mac64", "win64", "win2027"):
        channel = Mock()
        channel.closed.is_set.return_value = False
        channel.call.return_value = info(lan_target=target)
        channels[target] = channel
        by_command[tuple(command(target, "stdio", "win", "D:/lan"))] = channel
    factory = Mock(side_effect=lambda argv, env: by_command[tuple(argv)])
    monkeypatch.setattr(transport, "_Channel", factory)
    instance = unified.Gateway("win", "D:/lan", "mac")
    try:
        yield instance, channels, factory
    finally:
        instance.close()


def invoke(server, name, **args):
    request = types.CallToolRequest(method="tools/call", params={"name": name, "arguments": args})
    return asyncio.run(server.request_handlers[type(request)](request)).root


def test_full_schema_and_routing(gateway):
    instance, channels, _ = gateway
    server = unified.build_server(instance)
    request = types.ListToolsRequest(method="tools/list")
    tools = asyncio.run(server.request_handlers[type(request)](request)).root.tools
    schemas = {tool.name: tool.inputSchema for tool in tools}
    assert len(EXPECTED_TOOLS) == 116
    assert len(tools) == len(schemas) == 125
    assert set(schemas) == set(EXPECTED_TOOLS) | unified.native.NAMES | {
        "compute_overview", "project_transfer"}
    for tool in asyncio.run(mcp.list_tools()):
        schema = schemas[tool.name]
        props = schema["properties"].copy()
        assert props.pop("compute_target")["enum"] == ["win2027", "win64", "mac64"]
        assert "compute_target" not in schema.get("required", [])
        assert {**schema, "properties": props} == tool.inputSchema
    for name in unified.native.NAMES:
        assert "compute_target" not in schemas[name]["properties"]

    result = invoke(server, "server_info")
    assert not result.isError
    assert result.structuredContent["compute_target"] == "win2027"
    assert json.loads(result.content[-1].text) == result.structuredContent
    channels["win64"].call.side_effect = [info(lan_target="win64"), receipt(job_id="job"), receipt()]
    invoke(server, "model_create", compute_target="win64", label="demo")
    assert invoke(server, "job_status", job_id="job").structuredContent["compute_target"] == "win64"
    assert [c.args[:2] for c in channels["win64"].call.call_args_list] == [
        ("server_info", {}), ("model_create", {"label": "demo"}), ("job_status", {"job_id": "job"})]
    channels["mac64"].call.assert_not_called()


@pytest.mark.parametrize("name,args,code", [
    ("model_create", {"compute_target": "win63"}, "INVALID_TARGET"),
    ("compute_overview", {"targets": ["win64", "unknown"]}, "INVALID_TARGET"),
    ("unknown_tool", {}, "UNKNOWN_TOOL"),
])
def test_rejected_before_connect(gateway, name, args, code):
    instance, _, factory = gateway
    result = invoke(unified.build_server(instance), name, **args)
    assert result.isError and result.structuredContent["error"]["code"] == code
    factory.assert_not_called()


@pytest.mark.parametrize("bad", [{"code_identity": "stale"}, {"lan_profile": ""}, {"lan_target": "mac64"}])
def test_preflight_blocks_write(gateway, bad):
    instance, channels, factory = gateway
    node = channels["win2027"]
    node.call.return_value = info(**({"lan_target": "win2027"} | bad))
    result = asyncio.run(instance.call("model_create", {}))
    assert result.isError and result.structuredContent["error"]["code"] == "TARGET_UNAVAILABLE"
    factory.assert_called_once()
    node.call.assert_called_once()
    assert node.call.call_args.args[:2] == ("server_info", {})
    node.close.assert_called_once()


def test_lost_write_receipt_never_replayed(gateway):
    instance, channels, factory = gateway
    node = channels["mac64"]
    node.call.side_effect = [info(lan_target="mac64"), ConnectionError("private detail")]
    result = invoke(unified.build_server(instance), "model_create", compute_target="mac64")
    assert result.isError and "private detail" not in result.model_dump_json()
    body = result.structuredContent
    assert body["compute_target"] == "mac64" and body["execution_state_unknown"] is True
    assert body["error"]["code"] == "TARGET_UNAVAILABLE" and body["error"]["safe_retry"] is False
    factory.assert_called_once()
    assert [c.args[0] for c in node.call.call_args_list] == ["server_info", "model_create"]


def test_partial_overview(gateway):
    instance, channels, _ = gateway
    channels["win64"].call.side_effect = ConnectionError()
    result = asyncio.run(instance.call("compute_overview", {}))
    data = result.structuredContent["data"]
    assert not result.isError and data["partial"] is True and data["default"] == "win2027"
    first, failed, last = data["targets"]
    assert failed == {"target": "win64", "status": "UNAVAILABLE", "active_jobs": None}
    assert [(r["target"], r["active_jobs"]) for r in (first, last)] == [
        ("win2027", ["j"]), ("mac64", ["j"])]


@pytest.mark.parametrize("src,dst,allow,code", [
    ("win2027", "mac64", True, "VERSION_DOWNGRADE"),
    ("mac64", "win2027", "true", "UPGRADE_CONFIRMATION_REQUIRED"),
])
def test_version_guard_before_copy(gateway, monkeypatch, src, dst, allow, code):
    instance, _, factory = gateway
    copy = Mock()
    monkeypatch.setattr(unified, "transfer", copy)
    result = invoke(unified.build_server(instance), "project_transfer", source=src, destination=dst,
                    source_path="p/a.MPH", destination_path="q/b.mph", allow_upgrade=allow)
    assert result.isError and result.structuredContent["error"]["code"] == code
    copy.assert_not_called()
    factory.assert_not_called()


def test_native_owner_and_gateway_shutdown(gateway, monkeypatch):
    instance, channels, factory = gateway
    run, backend = Mock(), Mock()
    run.return_value.stdout = json.dumps(dict(success=True, status="READY", instance_id="a" * 32,
                                              code_identity=unified.LOADED_CODE_IDENTITY))
    backend.return_value.call.return_value = {"content": [{"type": "text", "text": "a.mph"}]}
    monkeypatch.setattr(unified.native.subprocess, "run", run)
    monkeypatch.setattr(unified.native, "StdioBackend", backend)
    server = unified.build_server(instance)
    assert not invoke(server, "native_session", action="start").isError
    owner, action = run.call_args.args[0][-2:]
    assert owner.endswith("comsol_mcp._native_2027 mac") and action == "start"
    assert backend.call_args.args[0][-3:] == [owner, "stdio", "a" * 32]
    factory.assert_not_called()
    invoke(server, "server_info")
    instance.close()
    factory.assert_called_once()
    channels["win2027"].close.assert_called_once()
    backend.return_value.close.assert_called_once()
    run.assert_called_once()


def test_manifest_sort_is_portable_and_binds_each_file(tmp_path):
    import hashlib
    from comsol_mcp._code_identity import package_code_identity

    expected = hashlib.sha256()
    for name in ("Z.java", "_file.py", "a.json"):
        (tmp_path / name).write_bytes(name.encode())
        expected.update(len(name).to_bytes(4, "big") + name.encode() + hashlib.sha256(name.encode()).digest())
    assert package_code_identity(tmp_path) == "sha256:" + expected.hexdigest()
    (tmp_path / "Z.java").write_bytes(b"new")
    assert package_code_identity(tmp_path) != "sha256:" + expected.hexdigest()


def test_native_stop_requires_explicit_discard_of_exact_ready_owner():
    from comsol_mcp._native_2027 import _stop_allowed

    owner = {"status": "READY", "instance_id": "f" * 32}
    request = {"discard": True, "instance_id": owner["instance_id"]}
    assert _stop_allowed(owner, request)
    assert not _stop_allowed(owner, dict(request, discard=1))
    assert not _stop_allowed(owner, dict(request, instance_id="a" * 32))
    assert not _stop_allowed(dict(owner, status="STARTING"), request)
    assert not _stop_allowed(owner, {})
