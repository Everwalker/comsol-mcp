"""T29 public registry call through the managed write ticket, with no engine."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import json

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._g2_tools import register
from comsol_mcp._java_worker import RemoteClient
from comsol_mcp._mcp_gateway import GatewayRegistry
from comsol_mcp._mcp_public_validation import create_public_server
from tests.test_g3_w18_plot import MockModel
from tests.test_t29_admission import _daemon


class ViewWorker:
    """Synthetic transport for the real RemoteClient / RemoteJava facade."""
    generation = 1

    def __init__(self):
        model = MockModel()
        view = model.view("view1")
        self.nodes = {"model": model, "views": model.view(), "view": view, "camera": view.camera()}
        self.calls = []

    def client(self):
        return RemoteClient(self)

    def operation_context(self, *args, **kwargs):
        return nullcontext()

    def model_snapshot(self, tag):
        return {"model_tag": tag, "external_event_counter": 0,
                "fingerprint": json.dumps(self.nodes["camera"].props, sort_keys=True)}

    def submit(self, command, payload, **kwargs):
        if command == "model":
            assert payload["tag"] == "m1"
            value = self.nodes["model"]
        else:
            assert command == "call" and payload["generation"] == self.generation
            receiver, method, args = payload["handle"], payload["method"], payload["args"]
            self.calls.append((receiver, method, args))
            value = getattr(self.nodes[receiver], method)(*args)
        for handle, node in self.nodes.items():
            if value is node:
                value = {"$worker_handle": handle, "generation": self.generation, "java_type": type(node).__name__}
                break
        return {"ok": True, "status": "SUCCEEDED", "result": value}


def test_registry_camera_update_readback_and_idempotent_replay(tmp_path):
    daemon, project = _daemon(tmp_path, ["inspect", "project_write"])
    try:
        worker = ViewWorker()
        ledger = SessionLedger("test-session", "test-server", server_ownership="mcp_managed")
        service = ExecutionService(ledger, worker, project_root=tmp_path)
        identity = service.bind_model("m1", ownership="mcp_owned")["execution"]
        ref = identity["model_ref"]
        daemon.backend.worker = worker
        daemon.backend.service = service
        daemon.backend._require_g2_isolation = lambda: {"synthetic": True}
        daemon.store.put_metadata("revisions", daemon.backend._model_project_key(ref),
                                  {**identity, "project_id": project})
        server = FastMCP("t29-view")
        gateway = GatewayRegistry(server, dispatcher=lambda op, args, execution: daemon.dispatch(
            {"operation": op, "arguments": args, "execution": execution}))
        register(gateway)
        protocol = create_public_server(server, gateway.dispatcher)
        camera = {"position": [3, 2, 1], "projection": "orthographic", "zoomanglefull": 47}
        body = {"action": "update", "path": {"segments": [{"collection": "view", "tag": "view1"}]},
                "definition": {"camera": camera}}
        execution = {"project_id": project, "session_id": ledger.session_id, "model_ref": ref,
                     "expected_revision": identity["revision"], "request_id": "cam1", "idempotency_key": "cam1"}
        request = {"operation_id": "plot.view_manage", "arguments": body, "execution": execution}

        async def run():
            async with create_connected_server_and_client_session(protocol) as client:
                result = (await client.call_tool("registry_call", arguments=request)).structuredContent
                assert result["success"] is True, result
                assert result["data"]["readback_match"] is True
                assert result["data"]["camera"] == camera
                assert result["execution"]["revision"] == identity["revision"] + 1
                before = list(worker.calls)
                replay = (await client.call_tool("registry_call", arguments=request)).structuredContent
                assert replay["data"]["camera"] == camera and worker.calls == before
                inspect = {**request, "arguments": {"action": "inspect", "path": body["path"]},
                           "execution": {**execution, "request_id": "cam2", "idempotency_key": "cam2",
                                         "expected_revision": result["execution"]["revision"]}}
                read = (await client.call_tool("operation_call", arguments=inspect)).structuredContent
                assert read["success"] is True, read
                assert read["data"]["camera"] == worker.nodes["camera"].props
                assert not any(method in {"set", "setEntry"} for _, method, _ in worker.calls[len(before):])

        asyncio.run(run())
        assert ("view", "getSDim", []) in worker.calls and ("view", "camera", []) in worker.calls
        assert [(node, args) for node, method, args in worker.calls if method == "set"] == [
            ("camera", [key, value]) for key, value in camera.items()]
        assert ("camera", "getDoubleArray", ["position"]) in worker.calls
        assert ("camera", "getString", ["projection"]) in worker.calls
        assert ("camera", "getDouble", ["zoomanglefull"]) in worker.calls
    finally:
        daemon.close()
