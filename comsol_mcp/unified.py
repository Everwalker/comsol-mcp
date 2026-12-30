"""A single MCP surface over independent, version-pinned COMSOL services."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

import anyio
from mcp import types
from mcp.server import Server

from . import _unified_native as native
from ._code_identity import LOADED_CODE_IDENTITY
from ._mcp_gateway import mcp_result
from ._mcp_public_validation import run_stdio
from ._unified_nodes import command
from ._unified_routing import Router, RouteError
from ._unified_transfer import transfer
from ._unified_transport import StdioBackend

DEFAULT = "win2027"
VERSIONS = {"mac64": "6.4", "win64": "6.4", "win2027": "2027"}
INSTRUCTIONS = (
    "Default win2027. Prefer native_session(start) then native_get_agent_instructions "
    "and native_java_shell for interactive 2027 modeling in a dedicated official Desktop. "
    "Use managed tools for durable jobs, cross-host copies, unattended work and 6.4. "
    "These are separate models. Use compute_target on managed calls, always for cancellation, "
    "disconnect and stop. Never retry uncertain writes or silently switch machines."
)


def _checked(info, target):
    content = info.get("structuredContent") or {}
    data = content.get("data") or {}
    if (info.get("isError") or content.get("success") is not True or
            data.get("code_identity") != LOADED_CODE_IDENTITY or not data.get("lan_profile")
            or data.get("lan_target") != target or data.get("status") != "READY"):
        raise ConnectionError("Incompatible backend")


def _official_commands(actor, host, root):
    if actor not in ("mac", "codex", "hermes"):
        raise ValueError("invalid native client")
    cmd = command("win2027", "stdio", host, root)
    if sys.platform == "darwin":
        prefix = cmd[-1].removesuffix("comsol_mcp._lan_host 2027 stdio")
        if prefix == cmd[-1]:
            raise RuntimeError("Unexpected SSH command")
        base = cmd[:-1] + [prefix + "comsol_mcp._native_2027 " + actor]
    else:
        base = cmd[:-3] + ["comsol_mcp._native_2027", actor]
    return {action: [*base, action] for action in ("start", "status", "stop", "stdio")}


def _error(code, message, **extra):
    return mcp_result({"success": False, "error": {"code": code, "message": message,
                       "safe_retry": False}, "data": {}, **extra})


def _route_reply(reply, target):
    # Preserve binary MCP images. Their structured payload has already been redacted.
    result = types.CallToolResult.model_validate(reply)
    data = result.structuredContent
    if data is None:
        return _error("BACKEND_PROTOCOL_ERROR", "Missing receipt. Reconcile on the original node.",
                      compute_target=target)
    tagged = {**data, "compute_target": target}
    text = types.TextContent(type="text", text=json.dumps(tagged, ensure_ascii=False))
    return result.model_copy(update={"structuredContent": tagged,
                                     "content": [item for item in result.content if item.type != "text"] + [text]})


class Gateway:
    def __init__(self, host, win_root, actor, default=DEFAULT):
        self.host, self.win_root = host, win_root
        self.targets = ("win2027", "win64", "mac64") if sys.platform == "darwin" else ("win2027", "win64")
        self.default = default
        self.router = Router(self.targets, default)
        self.nodes = {}
        for target in self.targets:
            backend = StdioBackend(command(target, "stdio", host, win_root), dict(os.environ))
            backend.set_preflight(lambda info, t=target: _checked(info, t))
            self.nodes[target] = backend
        self.official = native.Native(_official_commands(actor, host, win_root), dict(os.environ))

    def close(self):
        self.official.close()
        for node in self.nodes.values():
            node.close()

    def _managed(self, name, args):
        try:
            target = self.router.select(name, args)
        except RouteError as exc:
            return _error(exc.code, str(exc))
        params = {key: value for key, value in args.items() if key != "compute_target"}
        try:
            result = _route_reply(self.nodes[target].call(name, params), target)
            self.router.record(target, result.structuredContent)
            return result
        except Exception:
            return _error("TARGET_UNAVAILABLE", "No fallback. Inspect the original job/session before retry.",
                          compute_target=target, execution_state_unknown=True)

    def _overview(self, target):
        try:
            raw = self.nodes[target].call("server_info", {}, timeout=100)
            _checked(raw, target)
            data = raw["structuredContent"]["data"]
            active = data.get("active_jobs", [])
            return {"target": target, "version": VERSIONS[target], "status": data["status"],
                    "active_jobs": active, "control_pid": data["control_pid"],
                    "worker_connected": data.get("worker_connected")}
        except Exception:
            return {"target": target, "status": "UNAVAILABLE", "active_jobs": None}

    def _transfer(self, args):
        src, dst = args.get("source"), args.get("destination")
        if (set(args) - {"source", "destination", "source_path", "destination_path", "allow_upgrade"}
                or src not in self.targets or dst not in self.targets
                or src == dst or "mac64" not in (src, dst)):
            return _error("INVALID_ROUTE", "Select Mac and one Windows project.")
        first, second = args.get("source_path"), args.get("destination_path")
        if (not isinstance(first, str) or not isinstance(second, str)
                or Path(first).suffix.lower() != Path(second).suffix.lower()):
            return _error("INVALID_PATH", "Use two project-relative paths with matching extensions.")
        if Path(first).suffix.lower() == ".mph":
            if src == "win2027":
                return _error("VERSION_DOWNGRADE", "A 2027 model cannot be handed off to 6.4.")
            if dst == "win2027" and args.get("allow_upgrade") is not True:
                return _error("UPGRADE_CONFIRMATION_REQUIRED", "Transfer an explicitly approved 6.4 copy only.")
        upload = src == "mac64"
        try:
            projects = Path(os.environ["COMSOL_PROJECT_ROOT"])
            if not projects.is_absolute() or not projects.is_dir():
                raise ValueError("Missing Mac project root")
            argv = command(dst if upload else src, "transfer", self.host, self.win_root)
            receipt = transfer(argv, "put" if upload else "get", projects,
                               first if upload else second, second if upload else first)
        except Exception:
            return _error("TRANSFER_UNCONFIRMED", "Check both project paths and digest before retrying.")
        return mcp_result({"success": True, "data": {
            **receipt, "source": src, "destination": dst, "destination_path": second,
            "registration_required": True}})

    async def call(self, name, args):
        if name in native.NAMES:
            return await asyncio.to_thread(self.official.call, name, args)
        if name == "compute_overview":
            chosen = args.get("targets", list(self.targets))
            if (set(args) - {"targets"} or not isinstance(chosen, list) or not chosen
                    or any(t not in self.targets for t in chosen) or len(set(chosen)) != len(chosen)):
                return _error("INVALID_TARGET", "Use unique configured targets.")
            rows = await asyncio.gather(*(asyncio.to_thread(self._overview, t) for t in chosen))
            return mcp_result({"success": True, "data": {"default": self.default, "targets": rows,
                               "partial": any(r["status"] == "UNAVAILABLE" for r in rows)}})
        if name == "project_transfer":
            return await asyncio.to_thread(self._transfer, args)
        return await asyncio.to_thread(self._managed, name, args)


def build_server(gateway):
    from .mcp_server import mcp
    server = Server("comsol", version="0.4.0", instructions=INSTRUCTIONS)
    published = set()
    target = {"type": "string", "enum": list(gateway.targets),
              "description": "Compute node. New work defaults to " + gateway.default +
              ". Explicit for stop, disconnect, cancel and handles from earlier connections."}

    @server.list_tools()
    async def listing():
        result = []
        for tool in await mcp.list_tools():
            properties = tool.inputSchema.get("properties", {})
            if "compute_target" in properties:
                raise ValueError("compute_target conflicts with tool")
            schema = {**tool.inputSchema, "properties": {**properties, "compute_target": target}}
            result.append(tool.model_copy(update={"inputSchema": schema}))
        result.append(types.Tool(name="compute_overview",
            description="Check independent services and active jobs, starting their controllers if needed.",
            inputSchema={"type": "object", "properties": {"targets": {"type": "array", "items": target,
                         "uniqueItems": True, "minItems": 1}}, "additionalProperties": False}))
        if "mac64" in gateway.targets:
            result.append(types.Tool(name="project_transfer", description=
                "Copy a saved Mac/Windows file over SSH. Use project/file paths under each project root. "
                "No overwrite. Register the copy in its destination project before loading.",
                inputSchema={"type": "object", "additionalProperties": False, "properties": {
                    "source": target, "destination": target, "source_path": {"type": "string"},
                    "destination_path": {"type": "string"}, "allow_upgrade": {"type": "boolean"}},
                    "required": ["source", "destination", "source_path", "destination_path"]}))
        result.extend(native.tools())
        published.update(tool.name for tool in result)
        return result

    @server.call_tool(validate_input=False)
    async def route(name, arguments):
        if not published:
            await listing()
        if name not in published:
            return _error("UNKNOWN_TOOL", "Use tools/list to inspect published operations.")
        return await gateway.call(name, arguments or {})

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=sys.platform == "darwin", default="")
    parser.add_argument("--win-root", required=sys.platform == "darwin", default=str(Path(sys.prefix).parent))
    parser.add_argument("--actor", choices=["mac"] if sys.platform == "darwin" else ["codex", "hermes"],
                        default="mac" if sys.platform == "darwin" else "codex")
    parser.add_argument("--default", choices=VERSIONS, default=DEFAULT)
    args = parser.parse_args()
    gateway = Gateway(args.host, args.win_root, args.actor, args.default)
    try:
        anyio.run(run_stdio, build_server(gateway))
    finally:
        gateway.close()


if __name__ == "__main__":
    main()
