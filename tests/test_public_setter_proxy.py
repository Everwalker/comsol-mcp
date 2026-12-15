"""In-process proxies only. Exercise the public policy and the real write ticket."""
from contextlib import contextmanager, nullcontext
import sys
from types import SimpleNamespace as NS

import pytest

from comsol_mcp import _g2_public_api as api
from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._session_context import (SessionEndpointIdentity, SessionRuntimeConfig,
                                         SessionRuntimeContext, use_session_context)


class Proxy:
    def __init__(self, worker, path, role):
        self._worker, self._generation, self.path, self.role = worker, worker.generation, path, role
        self._handle = str(id(self))
        worker.handles.append(self)

    def tag(self):
        if self.path == "/":
            return "other" if self.role == "returned" and self._worker.fault == "model" else "bound"
        return self.path.split("/")[-1]

    def feature(self, tag=None):
        if tag is None:
            return NS(tags=lambda: ["unit"])
        w = self._worker
        role = "fresh" if w.calls else "original"
        return Proxy(w, "/feature/" + tag, role)

    def comments(self, *args):
        w = self._worker
        if not args:
            if w.calls and w.fault != "same":
                assert w.depth > 0
            return "old" if self.role == w.fault else w.value
        w.calls += 1
        w.value = args[0]["data"]
        if w.fault == "same":
            return self
        other = Proxy(w, "/branch/feature/unit" if w.fault == "parent" else self.path, "returned")
        if w.fault == "generation":
            other._generation -= 1
        if w.fault == "worker":
            other._worker = object()
        return other

    label = active = isActive = comments


class Synthetic:
    generation = 7

    def __init__(self, fault):
        self.fault, self.handles, self.calls, self.reads = fault, [], 0, 0
        self.entries, self.attempts, self.released = [], [], []
        self.depth, self.quarantined = 0, False

    @contextmanager
    def lease(self):
        start = len(self.handles)
        self.entries.append(start)
        self.depth += 1
        try:
            yield
        except Exception:
            self.quarantined = True
            raise
        finally:
            self.depth -= 1
            if not self.depth and not self.quarantined:
                batch = [obj for obj in self.handles[start:] if obj.path != "/"]
                self.attempts.append(batch)
                if self.fault == "release":
                    raise RuntimeError("release failed")
                self.released.extend(batch)

    def client(self):
        return NS(model=lambda tag: Proxy(self, "/", "model"))

    def entity_identity(self, left, right):
        return 0 if self.fault == "nonbool" else left is right

    def backend_snapshot(self, tag):
        return dict(instance_id="instance", worker_instance_id="instance", model_tag=tag, generation=7,
                    server_instance_id="endpoint", external_event_counter=0)

    def describe_public(self, node):
        interfaces = [api.MODEL_ENTITY, "com.comsol.model.PrimitiveModelEntity"]
        if node.path == "/" and not (self.fault == "root" and node.role == "returned"):
            interfaces.append("com.comsol.model.Model")
        version = api.VERSION
        if node.role == "returned":
            if self.fault == "interface":
                interfaces.remove(api.MODEL_ENTITY)
            if self.fault == "version":
                version = "6.3.0.290"
        return dict(runtime_version=version, interfaces=interfaces, metadata_complete=True, methods=[
            dict(interface=c.receiver, method=c.method, parameters=list(c.parameters), returns=c.returns)
            for c in api.CAPABILITIES if c.receiver == api.MODEL_ENTITY])

    def read_nodegroup(self, node, method):
        self.reads += 1
        if method == "resolveModelPath":
            return "" if self.fault == "empty" and node.role == "returned" else node.path
        assert method == "getContainer"
        if self.fault == "cycle" and node.role == "returned":
            return node
        if self.fault == "timeout" and node.role == "returned":
            raise TimeoutError
        if node.path != "/":
            return Proxy(self, node.path.rsplit("/", 1)[0] or "/", node.role)


@pytest.mark.parametrize("case", [
    "comments", "active", "label", "same", "model", "parent", "cycle", "generation", "worker",
    "interface", "version", "empty", "root", "nonbool", "original", "returned", "fresh", "timeout",
    "project", "unbound", "epoch", "release", "nested", "nested_timeout",
])
def test_setter_identity(case, monkeypatch, tmp_path):
    nested = case in ("nested", "nested_timeout")
    worker = Synthetic("timeout" if case == "nested_timeout" else case)
    monkeypatch.setitem(sys.modules, "comsol_mcp._java_worker",
                        NS(PersistentJavaWorker=Synthetic, RemoteJava=Proxy, RemoteModel=Proxy,
                           handle_lease=Synthetic.lease))
    ledger = SessionLedger("session", "server")
    ref = ledger.bind_model("bound")
    service = NS(ledger=ledger)
    backend = NS(worker=worker, service=service, worker_identity=dict(
        worker_instance_id="instance", connection_epoch=7, remote_engine_version=api.VERSION,
        server_instance_id="server", endpoint="endpoint"),
        model_project_binding=lambda _: dict(attribution="PROJECT_BOUND",
                                             project_id="foreign" if case == "project" else "local"))
    runtime = SessionRuntimeConfig("runtime", api.VERSION, tmp_path, tmp_path, (tmp_path,), tmp_path, tmp_path)
    ctx = SessionRuntimeContext("local", "session", tmp_path, runtime,
                                SessionEndpointIdentity("127.0.0.1", 2036, 8 if case == "epoch" else 7),
                                backend=backend, worker=worker, service=service, worker_instance_id="instance",
                                client_connected=True)
    method = case if case in ("label", "active") else "comments"
    value = False if method == "active" else "updated"
    body = dict(path={"segments": [{"collection": "feature", "tag": "unit"}]}, method=method,
                declared_effect="WRITE", arguments=[dict(kind="boolean" if value is False else "string",
                                                         shape=[], data=value)])
    prepared = api.prepare_invoke(worker, "bound", body)
    prepared["model_ref"] = ref.as_dict()
    ticket = ledger.begin_write("api.invoke", body, ref, 0)
    with nullcontext() if case in ("same", "unbound") else use_session_context(ctx):
        with worker.lease() if nested else nullcontext():
            result = api.execute_prepared(worker, prepared)
            if nested:
                assert not worker.attempts
    assert worker.depth == 0
    if case in ("same", "nonbool"):
        assert not worker.entries
    else:
        assert len(worker.entries) == 1 + int(nested)
        assert worker.handles[worker.entries[-1] - 1].role == "returned"
    if case in ("comments", "active", "label", "nested", "release"):
        temps = [obj for obj in worker.handles[worker.entries[0]:] if obj.path != "/"]
        assert [obj.path for obj in temps[int(nested):]] == [
            "/feature", "/feature", "/feature/unit", "/feature",
        ]
        assert prepared["node"] not in temps and worker.attempts == [temps]
        assert worker.released == ([] if case == "release" else temps)
    else:
        assert not worker.attempts and not worker.released
        if worker.entries:
            assert worker.quarantined
    assert worker.calls == 1 and worker.value == value
    if case in ("active", "label", "comments", "same", "nested"):
        assert result["success"] and result["data"]["readback"] == value
        assert result["data"]["typed_return"]["model_ref"] == ref.as_dict()
        if case == "same":
            assert worker.reads == 0
        else:
            assert result["data"]["evidence"]["receiver_identity"]["matching_receivers"] == 3
    else:
        assert not result["success"] and result["execution_state_unknown"] is True
        assert result["error"]["safe_retry"] is False
        assert "typed_return" not in result["data"] and result["data"]["status"] == "UNKNOWN"
    ledger.finish(ticket, outcome="succeeded" if result["success"] else "unknown", changed=True)
