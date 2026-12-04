"""Local and simulated Worker routes for the exact 14.9C probe exceptions.

R44-1 (2026-12-05): the refusing Worker double below now answers with the
*real* compiled ``PersistentComsolWorker`` pre-invocation refusal envelope
instead of a bare ``{"code": "METHOD_REJECTED"}`` mapping.  The old double
omitted ``execution_state_unknown``/``post_dispatch``, so it could never have
exposed the finding: the live Worker reports a name its allow-list does not
carry as ``ENGINE_CALL_FAILED`` with ``execution_state_unknown=true``, which
latched the whole operation UNKNOWN and blocked every later Worker call.
"""

import uuid

import pytest

from comsol_mcp import _g2_contract, _g2_engine, _g3_model_domains, _g3_results, _g3_w15, _g3_w16, _probe_manage
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from comsol_mcp._java_worker import RemoteJava


#: Verbatim reply the compiled ``PersistentComsolWorker`` produces when its own
#: pre-invocation ``METHODS`` gate refuses a name: nothing was dispatched, so
#: the engine execution state is observed and unchanged.  Captured from a
#: Corretto 11 build of ``comsol_mcp/worker_java/PersistentComsolWorker.java``.
PRE_INVOCATION_REFUSAL_FAILURE = {
    "ok": False,
    "code": "METHOD_REJECTED",
    "message": "SecurityException: METHOD_REJECTED",
    "execution_state_unknown": False,
    "post_dispatch": False,
    "safe_retry": False,
    "allowlist_rejected": True,
    "pre_invocation_refusal": True,
    "cause_chain": [{
        "type": "comsol_mcp.worker_java.PersistentComsolWorker$WorkerGateRejection",
        "message": "METHOD_REJECTED",
    }],
}

#: Verbatim reply for a ``SecurityException`` raised from *inside*
#: ``Method.invoke(...)`` whose message happens to read ``METHOD_REJECTED``.
#: It is a plain JDK throwable, never the Worker's private gate type, so it
#: must keep the conservative UNKNOWN boundary.
POST_INVOCATION_UNKNOWN_FAILURE = {
    "ok": False,
    "code": "ENGINE_CALL_FAILED",
    "message": "SecurityException: METHOD_REJECTED",
    "execution_state_unknown": True,
    "cause_chain": [{"type": "java.lang.SecurityException", "message": "METHOD_REJECTED"}],
}

#: Mesh-feature accessors ``_g3_w16._MESH_FEATURE_READBACK`` probes that the
#: Java ``METHODS`` allow-list deliberately does not carry.
MISSING_ALLOWLIST_METHODS = ("errors", "isBuilt", "message", "status", "warnings")


def _failed_reply(body, failure):
    return {"ok": False, "request_id": body["request_id"], "type": body["type"],
            "status": "FAILED", "queued_at_ms": "1", "started_at_ms": "2",
            "completed_at_ms": "3", "failure": dict(failure)}


class LocalReceiver:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def invoke(*args):
            self.calls.append((name, args))
            return LocalContainer() if name in {"feature", "field", "prop"} else "local-value"
        return invoke


class LocalContainer:
    def tags(self):
        return []


class RejectingWorker:
    generation = 1

    def __init__(self, failure=None):
        self.calls = []
        self.failure = PRE_INVOCATION_REFUSAL_FAILURE if failure is None else failure

    def submit(self, command, payload, **kwargs):
        self.calls.append((command, payload))
        body = dict(payload)
        body["request_id"] = kwargs.get("request_id") or "r44-synthetic"
        body["type"] = command
        return _failed_reply(body, self.failure)


def worker_receiver(failure=None):
    worker = RejectingWorker(failure)
    return RemoteJava(worker, "handle", worker.generation), worker


def test_node_paths_reject_spoofed_strings_and_revalidate_locally_constructed_paths():
    class SpoofedAccessor(str):
        def __hash__(self):
            return hash("geometry")

        def __eq__(self, other):
            return other == "geometry"

    spoofed = SpoofedAccessor("arbitrary")
    assert spoofed in {"geometry"}
    for segment in ({"accessor": spoofed}, {"collection": spoofed, "tag": "item"}):
        with pytest.raises(ExecutionContractError):
            _g2_contract.NodePath.from_wire({"segments": [segment]})
    with pytest.raises(ExecutionContractError):
        _g2_engine.validate_node_action("node.create", {
            "parent": {"segments": []}, "collection": spoofed, "tag": "item", "type_id": "type",
        })
    local = LocalReceiver()
    forged = _g2_contract.NodePath((_g2_contract.NodeSegment(accessor="arbitrary"),))
    with pytest.raises(ExecutionContractError):
        _g2_contract.resolve_node_path(local, forged)
    assert local.calls == []


@pytest.mark.parametrize("method", ["geometry", "plotGroup"])
def test_legacy_node_accessors_validate_locally_and_propagate_worker_refusal(monkeypatch, method):
    path = {"segments": [{"collection": method, "tag": "item"}]}
    local = LocalReceiver()
    monkeypatch.setattr(_g2_engine, "_model", lambda *_: local)
    _parent, container, leaf = _g2_engine._entity_parent(None, "model", path)
    assert container == "local-value" and leaf.collection == method
    assert local.calls == [(method, ())]

    remote, worker = worker_receiver()
    monkeypatch.setattr(_g2_engine, "_model", lambda *_: remote)
    with pytest.raises(ExecutionContractError, match="METHOD_REJECTED"):
        _g2_engine._entity_parent(None, "model", path)
    assert [payload["method"] for _command, payload in worker.calls] == [method]

    with pytest.raises(ExecutionContractError):
        _g2_engine._entity_parent(None, "model", {"segments": [{"collection": "arbitrary", "tag": "item"}]})
    assert len(worker.calls) == 1


@pytest.mark.parametrize("method", ["field", "prop"])
def test_physics_tree_optional_accessors_propagate_worker_refusal(method):
    local = LocalReceiver()
    result = _g3_w15._feature_tree(local, method, depth=1, remaining=[3],
                                   include_properties=False, include_selection=False)
    assert result["children"] == [] and result["child_error"] is None
    assert local.calls == [(method, ())]
    remote, worker = worker_receiver()
    result = _g3_w15._feature_tree(remote, method, depth=1, remaining=[3],
                                   include_properties=False, include_selection=False)
    assert result["child_error"]["allowlist_entry_required"] == method
    assert [payload["method"] for _command, payload in worker.calls] == [method]
    result = _g3_w15._feature_tree(local, "arbitrary", depth=1, remaining=[3],
                                   include_properties=False, include_selection=False)
    assert result["child_error"]["code"] == "API_UNSUPPORTED"
    assert local.calls == [(method, ())]


@pytest.mark.parametrize("method", ["errors", "isBuilt", "message", "status", "warnings"])
def test_diagnostic_snapshot_reports_worker_refusal(method):
    local = LocalReceiver()
    result = _g3_w16._probe_snapshot(local, [method])
    assert result["values"] == {method: "local-value"}
    remote, worker = worker_receiver()
    result = _g3_w16._probe_snapshot(remote, [method])
    assert result["values"] == {} and result["allowlist_entry_required"] == [method]
    assert [payload["method"] for _command, payload in worker.calls] == [method]


@pytest.mark.parametrize("method", ["getFrequencies", "getFrequency", "getFrequencyValues",
                                    "getParameterValues", "getParameters"])
def test_history_optional_readback_reports_worker_refusal(method):
    local = LocalReceiver()
    assert _probe_manage._optional_call(local, method) == (True, "local-value", None)
    remote, worker = worker_receiver()
    ok, value, error = _probe_manage._optional_call(remote, method)
    assert not ok and value is None and error["allowlist_entry_required"] == method
    assert [payload["method"] for _command, payload in worker.calls] == [method]
    ok, value, error = _probe_manage._optional_call(local, "arbitrary")
    assert not ok and value is None and error["code"] == "API_UNSUPPORTED"
    assert local.calls == [(method, ())]


def test_property_readback_rejects_untrusted_getters_before_dispatch(monkeypatch):
    node = LocalReceiver()
    with pytest.raises(PreWriteRefusal):
        _g3_model_domains._read_property_value(node, {"getter": "arbitrary"}, "p")
    monkeypatch.setattr(_g3_w15, "property_schema_from_engine", lambda *_: {
        "metadata_status": "KNOWN", "getter": "arbitrary"})
    result = _g3_w15._read_properties(node, ["p"])
    assert result["properties"][0]["error"]["code"] == "API_UNSUPPORTED"
    assert node.calls == []


def test_fenced_result_methods_block_arbitrary_local_dispatch_and_propagate_worker_rejection():
    local = LocalReceiver()
    with pytest.raises(ExecutionContractError) as error:
        _g3_results._FencedNativeMethod(local, "arbitrary")()
    assert error.value.code == "API_UNSUPPORTED" and local.calls == []
    remote, worker = worker_receiver()
    with pytest.raises(ExecutionContractError, match="METHOD_REJECTED"):
        _g3_results._FencedNativeMethod(remote, "getOuterSolnum")()
    assert [payload["method"] for _command, payload in worker.calls] == ["getOuterSolnum"]


def test_fenced_result_method_rejects_spoofed_string_subclass():
    class SpoofedMethod(str):
        def __hash__(self):
            return hash("getString")

        def __eq__(self, other):
            return other == "getString"

    method = SpoofedMethod("arbitrary")
    assert method in {"getString"}
    local = LocalReceiver()
    with pytest.raises(ExecutionContractError):
        _g3_results._FencedNativeMethod(local, method)()
    assert local.calls == []


def test_worker_solver_range_is_refused_before_dispatch(monkeypatch):
    remote, worker = worker_receiver()
    monkeypatch.setattr(_g3_w16, "_solver_context", lambda *_args, **_kwargs: ({"segments": []}, remote, "sol1"))
    monkeypatch.setattr(_g3_w16, "_feature_tags", lambda _node: ["st1"])
    with pytest.raises(PreWriteRefusal) as error:
        _g3_w16.solver_run(None, "model", {
            "path": {"segments": []}, "range": {"from": "st1", "to": "st1"},
        })
    assert error.value.code == "API_UNSUPPORTED"
    assert worker.calls == []

# ---------------------------------------------------------------------------
# R44-1: a pre-invocation Worker gate refusal must stay determinate end to end
# ---------------------------------------------------------------------------

_GENERATION = 71
_ROOT_TYPE = "com.comsol.model.Model"


class _SyntheticNode:
    def __init__(self, name):
        self.name = name


class _PreInvocationTransport:
    """Worker-side object table answering with the real Java refusal shape."""

    def __init__(self, worker, *, failure=None, outer=None):
        self.worker = worker
        self.failure = PRE_INVOCATION_REFUSAL_FAILURE if failure is None else failure
        self.outer = dict(outer) if outer else {}
        self.live = {}
        self.requests = []
        self.root = _SyntheticNode("Model")

    def _refusal(self, body):
        """The gate refusal envelope, plus any outer-level marker echo."""
        reply = _failed_reply(body, self.failure)
        reply.update(self.outer)
        return reply

    def _handle(self, value, java_type):
        handle = f"h-{uuid.uuid4()}"
        self.live[handle] = (java_type, value)
        return {"$worker_handle": handle, "generation": _GENERATION, "java_type": java_type}

    @staticmethod
    def _succeeded(body, result):
        return {"ok": True, "request_id": body["request_id"], "type": body["type"],
                "status": "SUCCEEDED", "queued_at_ms": "1", "started_at_ms": "2",
                "completed_at_ms": "3", "result": result}

    def request(self, body, **_kwargs):
        kind = body.get("type")
        self.requests.append(dict(body))
        submitted = self.worker.__dict__.setdefault("_submitted_request_types", {})
        submitted.setdefault(body["request_id"], kind)
        if kind == "status":
            # A status reply echoes the original request type, exactly as the
            # compiled Worker answers a control poll.
            return self._refusal({"request_id": body["request_id"],
                                  "type": submitted[body["request_id"]]})
        if kind == "model":
            return self._succeeded(body, self._handle(self.root, _ROOT_TYPE))
        if kind == "g2_release_handles":
            return self._succeeded(body, {"generation": _GENERATION,
                                          "released_count": len(body.get("handles") or [])})
        if kind == "modelutil":
            method = body.get("method")
            if method == "tags":
                return self._succeeded(body, ["Model"])
            if method == "getComsolVersion":
                return self._succeeded(body, "synthetic")
            return _failed_reply(body, {"ok": False, "code": "API_UNSUPPORTED",
                                        "message": "unsupported modelutil method",
                                        "execution_state_unknown": False})
        if kind != "call":
            return _failed_reply(body, {"ok": False, "code": "API_UNSUPPORTED",
                                        "message": f"unsupported Worker command {kind!r}",
                                        "execution_state_unknown": False})
        method = body.get("method")
        args = body.get("args") or []
        if method in MISSING_ALLOWLIST_METHODS:
            return self._refusal(body)
        if method in {"component", "mesh", "feature", "get"}:
            if args:
                return self._succeeded(body, self._handle(
                    _SyntheticNode(f"{method}:{args[0]}"), "com.comsol.model.ModelEntity"))
            return self._succeeded(body, self._handle(
                _SyntheticNode(f"{method}-list"), "com.comsol.model.ModelEntityList"))
        if method == "tags":
            return self._succeeded(body, ["comp1", "mesh1", "ft1"])
        if method == "getType":
            return self._succeeded(body, "Size")
        if method == "label":
            return self._succeeded(body, "Size 1")
        if method == "properties":
            return self._succeeded(body, [])
        if method in {"hasError", "hasWarning", "isAutomatic", "isComplete", "isEmpty"}:
            return self._succeeded(body, False)
        if method == "problems":
            return self._succeeded(body, [])
        if method == "geom":
            return self._succeeded(body, "geom1")
        if method == "getSDim":
            return self._succeeded(body, 3)
        if method == "current":
            return self._succeeded(body, "ft1")
        if method == "getNumElem":
            return self._succeeded(body, 12)
        if method == "getTypes":
            return self._succeeded(body, ["tet"])
        if method == "lengthUnit":
            return self._succeeded(body, "m")
        return _failed_reply(body, {"ok": False, "code": "API_UNSUPPORTED",
                                    "message": f"unsupported method {method!r}",
                                    "execution_state_unknown": False})


class _StableSnapshot:
    def model_snapshot(self, tag):
        return {"model_tag": tag, "server_instance_id": "server",
                "external_event_counter": 0, "fingerprint": "stable"}


def _r44_worker(tmp_path, *, failure=None, outer=None):
    from comsol_mcp._java_worker import JavaWorkerPaths, PersistentJavaWorker

    worker = PersistentJavaWorker(
        JavaWorkerPaths(tmp_path / "no-comsol-runtime", tmp_path / "no-jdk",
                        project_root=tmp_path),
        state_dir=tmp_path / "worker-state",
    )
    worker._generation = _GENERATION
    worker._port = 32781
    transport = _PreInvocationTransport(worker, failure=failure, outer=outer)
    worker._request = transport.request
    worker.runtime_metadata = lambda **_kwargs: {
        "pid": 23998, "generation": _GENERATION, "connected": True,
        "server": "127.0.0.1:56388", "instance_id": "r44-deterministic-worker",
    }
    return worker, transport


def _r44_leased_feature_node(worker, transport):
    """Return a feature receiver whose handle is tracked by the active lease."""
    from comsol_mcp import _java_worker

    seed = transport._handle(_SyntheticNode("seed"), "com.comsol.model.MeshSequence")
    reply = worker.submit("call", {"handle": seed["$worker_handle"],
                                   "generation": _GENERATION,
                                   "method": "feature", "args": ["ft1"]})
    node = _java_worker._decode_reply(reply, worker)
    assert isinstance(node, RemoteJava)
    assert worker._leased_handle_owners.get(node._handle) is not None
    return node


def _latched_unknown_operations(worker):
    return {key: value for key, value in
            (worker.__dict__.get("_unknown_operations") or {}).items() if value is not None}


def _quarantined_leases(worker):
    return [state for state in worker._leased_handle_owners.values() if state.quarantined]


def test_r44_1_pre_invocation_refusal_classifier_requires_every_marker():
    from comsol_mcp import _java_worker

    reply = _failed_reply({"request_id": "r", "type": "call"}, PRE_INVOCATION_REFUSAL_FAILURE)
    assert _java_worker._pre_invocation_allowlist_refusal(reply) is True
    # A post-invocation SecurityException - even one whose message reads
    # METHOD_REJECTED - must never be classified as a pre-invocation refusal.
    post = _failed_reply({"request_id": "r", "type": "call"}, POST_INVOCATION_UNKNOWN_FAILURE)
    assert _java_worker._pre_invocation_allowlist_refusal(post) is False
    assert _java_worker._task_reply_unresolved(post, "r", "call") is True
    assert _java_worker._task_reply_unresolved(reply, "r", "call") is False

    for key, value in (("execution_state_unknown", True), ("execution_state_unknown", None),
                       ("execution_state_unknown", 0), ("execution_state_unknown", "false"),
                       ("post_dispatch", True), ("post_dispatch", 1)):
        mutated = _failed_reply({"request_id": "r", "type": "call"},
                                {**PRE_INVOCATION_REFUSAL_FAILURE, key: value})
        assert _java_worker._pre_invocation_allowlist_refusal(mutated) is False, (key, value)

    for dropped in ("execution_state_unknown", "post_dispatch",
                    "allowlist_rejected", "pre_invocation_refusal"):
        incomplete = {key: value for key, value in PRE_INVOCATION_REFUSAL_FAILURE.items()
                      if key != dropped}
        mutated = _failed_reply({"request_id": "r", "type": "call"}, incomplete)
        assert _java_worker._pre_invocation_allowlist_refusal(mutated) is False, dropped

    assert _java_worker._pre_invocation_allowlist_refusal(_failed_reply(
        {"request_id": "r", "type": "modelutil"},
        {**PRE_INVOCATION_REFUSAL_FAILURE, "code": "MODEL_UTIL_METHOD_REJECTED"})) is True

    for code in ("ENGINE_CALL_FAILED", "EXECUTION_STATE_UNKNOWN", "API_UNSUPPORTED"):
        other = _failed_reply({"request_id": "r", "type": "call"},
                              {**PRE_INVOCATION_REFUSAL_FAILURE, "code": code})
        assert _java_worker._pre_invocation_allowlist_refusal(other) is False, code


def test_r44_1_mesh_feature_snapshot_reports_missing_entries_without_latching(tmp_path):
    from comsol_mcp._java_worker import handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r44-snapshot-op"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        snapshot = _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert snapshot["allowlist_entry_required"] == sorted(MISSING_ALLOWLIST_METHODS)
        assert sorted(snapshot["errors"]) == sorted(MISSING_ALLOWLIST_METHODS)
        for method in MISSING_ALLOWLIST_METHODS:
            error = snapshot["errors"][method]
            assert error["allowlist_entry_required"] == method
            assert error["execution_state_unknown"] is False
        # A refused read never becomes an empty success.
        assert set(snapshot["values"]) == {"hasError", "hasWarning", "problems"}
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []
        # A later Worker call proceeds normally.
        assert worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                      "method": "label", "args": []})["status"] == "SUCCEEDED"
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []


def test_r44_1_pre_invocation_refusal_raises_java_worker_error_with_the_refusal_code(tmp_path):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r44-raise-op"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        with pytest.raises(JavaWorkerError) as error:
            node.status()
        assert error.value.code == "METHOD_REJECTED"
        assert error.value.execution_state_unknown is False
        assert error.value.failure["allowlist_rejected"] is True
        assert error.value.failure["post_dispatch"] is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []


def test_r44_1_post_invocation_unknown_still_latches_and_blocks_later_calls(tmp_path):
    from comsol_mcp._java_worker import handle_lease

    worker, transport = _r44_worker(tmp_path, failure=POST_INVOCATION_UNKNOWN_FAILURE)
    with worker.operation_context("r44-unknown-op"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        with pytest.raises(ExecutionContractError) as error:
            _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert error.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) != []
        with pytest.raises(Exception):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})


# ---------------------------------------------------------------------------
# R46-1: an allow-list refusal claim without the exact pre-invocation proof is
# unresolved at every boundary, not a determinate FAILED reply
# ---------------------------------------------------------------------------

#: Every shape claims an allow-list gate - by code, by marker, or by both - but
#: fails the exact proof ``_pre_invocation_allowlist_refusal`` demands, so none
#: of them certifies that nothing reached ``Method.invoke(...)``.
R46_MALFORMED_REFUSALS = {
    "post_dispatch_omitted": {
        key: value for key, value in PRE_INVOCATION_REFUSAL_FAILURE.items()
        if key != "post_dispatch"},
    "pre_invocation_markers_omitted": {
        key: value for key, value in PRE_INVOCATION_REFUSAL_FAILURE.items()
        if key not in ("allowlist_rejected", "pre_invocation_refusal")},
    "post_dispatch_contradiction": {
        **PRE_INVOCATION_REFUSAL_FAILURE, "post_dispatch": True},
    "execution_state_unknown_not_false": {
        **PRE_INVOCATION_REFUSAL_FAILURE, "execution_state_unknown": "false"},
}

R46_MALFORMED_SHAPES = sorted(R46_MALFORMED_REFUSALS)


def test_r46_1_malformed_allowlist_refusal_shapes_are_all_incomplete():
    from comsol_mcp import _java_worker

    valid = _failed_reply({"request_id": "r", "type": "call"}, PRE_INVOCATION_REFUSAL_FAILURE)
    assert _java_worker._incomplete_allowlist_refusal(valid) is False
    for shape in R46_MALFORMED_SHAPES:
        reply = _failed_reply({"request_id": "r", "type": "call"},
                              R46_MALFORMED_REFUSALS[shape])
        assert _java_worker._pre_invocation_allowlist_refusal(reply) is False, shape
        assert _java_worker._incomplete_allowlist_refusal(reply) is True, shape
    # A reply that claims no allow-list gate at all is untouched.
    for failure in (POST_INVOCATION_UNKNOWN_FAILURE,
                    {"ok": False, "code": "API_UNSUPPORTED",
                     "execution_state_unknown": False}):
        plain = _failed_reply({"request_id": "r", "type": "call"}, failure)
        assert _java_worker._incomplete_allowlist_refusal(plain) is False


def test_r46_1_a_refusal_without_execution_state_unknown_false_fails_closed(tmp_path):
    """Dropping the determinate proof must latch UNKNOWN, not classify a miss."""
    from comsol_mcp._java_worker import handle_lease

    incomplete = {key: value for key, value in PRE_INVOCATION_REFUSAL_FAILURE.items()
                  if key != "execution_state_unknown"}
    worker, transport = _r44_worker(tmp_path, failure=incomplete)
    with worker.operation_context("r44-missing-unknown"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        with pytest.raises(ExecutionContractError) as error:
            _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert error.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) != []


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r44_1_a_refusal_without_post_dispatch_false_is_never_a_safe_refusal(tmp_path, shape):
    """Without the full pre-invocation proof the reply keeps the conservative path."""
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=R46_MALFORMED_REFUSALS[shape])
    with worker.operation_context(f"r46-node-{shape}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            node.status()
        assert _java_worker._pre_invocation_allowlist_refusal(error.value.reply) is False
        assert _java_worker._incomplete_allowlist_refusal(error.value.reply) is True
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _quarantined_leases(worker) != []
        assert _latched_unknown_operations(worker) != {}
        assert len(transport.requests) == before + 1
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


def test_r44_1_an_arbitrary_engine_call_failed_without_markers_latches_unknown(tmp_path):
    from comsol_mcp._java_worker import handle_lease

    worker, transport = _r44_worker(tmp_path, failure={
        "ok": False, "code": "ENGINE_CALL_FAILED", "message": "SecurityException: METHOD_REJECTED",
        "cause_chain": [{"type": "java.lang.SecurityException", "message": "METHOD_REJECTED"}],
    })
    with worker.operation_context("r44-arbitrary"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        with pytest.raises(ExecutionContractError) as error:
            _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert error.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _latched_unknown_operations(worker) != {}
        with pytest.raises(Exception):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})


def _r44_managed(tmp_path, monkeypatch, *, failure=None, outer=None):
    from comsol_mcp import _g3_ops
    from comsol_mcp._execution_contract import SessionLedger, model_ref_from_mapping
    from comsol_mcp._execution_service import ExecutionService
    from comsol_mcp._managed_backend import ManagedBackend
    from comsol_mcp._operation_store import OperationStore

    monkeypatch.setattr(_g3_ops, "REQUIRES_ISOLATION", frozenset())
    worker, transport = _r44_worker(tmp_path, failure=failure, outer=outer)
    service = ExecutionService(SessionLedger("session", "server"), _StableSnapshot(),
                               project_root=tmp_path)
    bound = service.bind_model("Model")
    ref = model_ref_from_mapping(bound["execution"]["model_ref"])
    store = OperationStore(tmp_path / "operations.sqlite3")
    backend = ManagedBackend(tmp_path / "managed-home", store, service=service,
                             worker=worker, registry={}, project_root=tmp_path)
    return worker, transport, service, ref, store, backend


def _r44_mesh_inspect(store, backend, service, ref, *, request_id, operation_id):
    record, _reused = store.begin(
        request_id=request_id, idempotency_key=operation_id,
        request_hash=operation_id, operation="mesh.inspect",
        metadata={"project_id": "r44-project"},
    )
    state = service.ledger._state_for(ref)
    try:
        response = backend.invoke(
            "mesh.inspect",
            {"path": {"segments": [{"collection": "component", "tag": "comp1"},
                                   {"collection": "mesh", "tag": "mesh1"}]}},
            {"project_id": "r44-project", "session_id": ref.session_id,
             "model_ref": ref.as_dict(), "expected_revision": state.revision,
             "request_id": request_id},
            record["operation_id"], lambda _event: None,
        )
    except ExecutionContractError as exc:
        store.finish(record["operation_id"], status="UNKNOWN",
                     result={"code": exc.code, "safe_retry": False})
        raise
    store.finish(record["operation_id"], status="SUCCEEDED",
                 result={"success": True, "safe_retry": False})
    return response


def test_r44_1_mesh_inspect_records_no_unknown_job_and_keeps_the_worker_usable(tmp_path, monkeypatch):
    worker, transport, service, ref, store, backend = _r44_managed(tmp_path, monkeypatch)

    response = _r44_mesh_inspect(store, backend, service, ref,
                                 request_id="r44-mesh-inspect-1",
                                 operation_id="r44-mesh-inspect-op-1")
    assert response["success"] is True
    features = response["data"]["features"]
    assert features and all(
        row["allowlist_entry_required"] == sorted(MISSING_ALLOWLIST_METHODS)
        for row in features
    )
    assert store.list_jobs(status="UNKNOWN") == []
    assert {job["status"] for job in store.list_jobs()} == {"SUCCEEDED"}
    assert _latched_unknown_operations(worker) == {}
    assert _quarantined_leases(worker) == []

    # The Worker keeps serving: a second operation completes normally.
    second = _r44_mesh_inspect(store, backend, service, ref,
                               request_id="r44-mesh-inspect-2",
                               operation_id="r44-mesh-inspect-op-2")
    assert second["success"] is True
    assert store.list_jobs(status="UNKNOWN") == []
    assert _latched_unknown_operations(worker) == {}


def test_r44_1_mesh_inspect_with_a_post_invocation_unknown_records_an_unknown_job(tmp_path, monkeypatch):
    worker, transport, service, ref, store, backend = _r44_managed(
        tmp_path, monkeypatch, failure=POST_INVOCATION_UNKNOWN_FAILURE)
    with pytest.raises(ExecutionContractError) as error:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id="r44-unknown-1", operation_id="r44-unknown-op-1")
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert [job["status"] for job in store.list_jobs(status="UNKNOWN")] == ["UNKNOWN"]
    assert _latched_unknown_operations(worker) != {}


# ---------------------------------------------------------------------------
# R46-1 boundary 1: PersistentJavaWorker.submit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r46_1_submit_publishes_unknown_and_blocks_later_dispatch_before_transport(tmp_path, shape):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=R46_MALFORMED_REFUSALS[shape])
    with worker.operation_context(f"r46-submit-{shape}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        reply = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                       "method": "status", "args": []})
        assert reply["execution_state_unknown"] is True
        assert reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert len(transport.requests) == before + 1
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


def test_r46_1_submit_keeps_a_valid_pre_invocation_refusal_determinate(tmp_path):
    from comsol_mcp._java_worker import handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r46-submit-valid"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        reply = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                       "method": "status", "args": []})
        assert reply["status"] == "FAILED"
        assert reply["failure"]["execution_state_unknown"] is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []
        assert worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                      "method": "label", "args": []})["status"] == "SUCCEEDED"
        assert len(transport.requests) == before + 2


def test_r46_1_submit_publishes_unknown_for_an_explicit_unknown_reply(tmp_path):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=POST_INVOCATION_UNKNOWN_FAILURE)
    with worker.operation_context("r46-submit-explicit-unknown"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        reply = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                       "method": "status", "args": []})
        assert reply["execution_state_unknown"] is True
        assert reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


# ---------------------------------------------------------------------------
# R46-1 boundary 2: PersistentJavaWorker.status / _control_request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r46_1_status_control_request_raises_unknown_and_blocks_later_dispatch(tmp_path, shape):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=R46_MALFORMED_REFUSALS[shape])
    with worker.operation_context(f"r46-status-{shape}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        tracked = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                         "method": "label", "args": []},
                                request_id=f"r46-status-target-{shape}")["request_id"]
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            worker.status(tracked)
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert len(transport.requests) == before + 1
        for blocked in (lambda: worker.status(tracked),
                        lambda: worker.submit("call", {"handle": node._handle,
                                                       "generation": _GENERATION,
                                                       "method": "label", "args": []})):
            with pytest.raises(JavaWorkerError):
                blocked()
        assert len(transport.requests) == before + 1


def test_r46_1_status_control_request_keeps_a_valid_pre_invocation_refusal_determinate(tmp_path):
    from comsol_mcp._java_worker import handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r46-status-valid"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        tracked = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                         "method": "label", "args": []},
                                request_id="r46-status-valid-target")["request_id"]
        before = len(transport.requests)
        reply = worker.status(tracked)
        assert reply["status"] == "FAILED"
        assert reply["failure"]["execution_state_unknown"] is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []
        assert len(transport.requests) == before + 1


def test_r46_1_status_control_request_raises_unknown_for_an_explicit_unknown_reply(tmp_path):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=POST_INVOCATION_UNKNOWN_FAILURE)
    with worker.operation_context("r46-status-explicit-unknown"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        tracked = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                         "method": "label", "args": []},
                                request_id="r46-status-unknown-target")["request_id"]
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            worker.status(tracked)
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        with pytest.raises(JavaWorkerError):
            worker.status(tracked)
        assert len(transport.requests) == before + 1


# ---------------------------------------------------------------------------
# R46-1 boundary 3: RemoteJava / _g3_w16._probe_snapshot
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r46_1_probe_snapshot_raises_execution_state_unknown_and_blocks_later_dispatch(tmp_path, shape):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path, failure=R46_MALFORMED_REFUSALS[shape])
    with worker.operation_context(f"r46-probe-{shape}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        with pytest.raises(ExecutionContractError) as error:
            _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert error.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) != []
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


def test_r46_1_decode_reply_publishes_unknown_without_submit(tmp_path):
    """A malformed refusal reaching _decode_reply directly must still be unresolved."""
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r46-direct-decode"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        for shape in R46_MALFORMED_SHAPES:
            reply = _failed_reply({"request_id": f"r46-direct-{shape}", "type": "call"},
                                  R46_MALFORMED_REFUSALS[shape])
            with pytest.raises(JavaWorkerError) as error:
                _java_worker._decode_reply(reply, worker)
            assert error.value.reply["execution_state_unknown"] is True
            assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) != []


# ---------------------------------------------------------------------------
# R46-1 boundary 4: ExecutionService / ManagedBackend / SQLite OperationStore
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r46_1_mesh_inspect_records_an_unknown_job_and_refuses_later_work(tmp_path, monkeypatch, shape):
    worker, transport, service, ref, store, backend = _r44_managed(
        tmp_path, monkeypatch, failure=R46_MALFORMED_REFUSALS[shape])
    with pytest.raises(ExecutionContractError) as error:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id=f"r46-{shape}-1", operation_id=f"r46-{shape}-op-1")
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert [job["status"] for job in store.unresolved_jobs()] == ["UNKNOWN"]
    assert _latched_unknown_operations(worker) != {}

    # A replay of the latched operation is refused before any transport call.
    before = len(transport.requests)
    with pytest.raises(ExecutionContractError) as replayed:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id=f"r46-{shape}-1", operation_id=f"r46-{shape}-op-1")
    assert replayed.value.code == "EXECUTION_STATE_UNKNOWN"
    assert len(transport.requests) == before

    # A fresh operation is refused too; it never yields a determinate miss.
    with pytest.raises(ExecutionContractError) as later:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id=f"r46-{shape}-2", operation_id=f"r46-{shape}-op-2")
    assert later.value.code == "EXECUTION_STATE_UNKNOWN"
    assert [job["status"] for job in store.unresolved_jobs()] == ["UNKNOWN", "UNKNOWN"]


def test_r46_1_mesh_inspect_with_a_valid_refusal_records_no_unknown_job(tmp_path, monkeypatch):
    worker, transport, service, ref, store, backend = _r44_managed(tmp_path, monkeypatch)
    response = _r44_mesh_inspect(store, backend, service, ref,
                                 request_id="r46-valid-1", operation_id="r46-valid-op-1")
    assert response["success"] is True
    assert store.unresolved_jobs() == []
    assert _latched_unknown_operations(worker) == {}


def test_r46_1_mesh_inspect_with_an_explicit_unknown_records_an_unknown_job(tmp_path, monkeypatch):
    worker, transport, service, ref, store, backend = _r44_managed(
        tmp_path, monkeypatch, failure=POST_INVOCATION_UNKNOWN_FAILURE)
    with pytest.raises(ExecutionContractError) as error:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id="r46-unknown-1", operation_id="r46-unknown-op-1")
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert [job["status"] for job in store.unresolved_jobs()] == ["UNKNOWN"]
    assert _latched_unknown_operations(worker) != {}
    before = len(transport.requests)
    with pytest.raises(ExecutionContractError) as replayed:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id="r46-unknown-1", operation_id="r46-unknown-op-1")
    assert replayed.value.code == "EXECUTION_STATE_UNKNOWN"
    assert len(transport.requests) == before


# ---------------------------------------------------------------------------
# R47-1: an outer echo of a positive pre-invocation marker that is anything
# other than exactly True contradicts the nested proof
# ---------------------------------------------------------------------------

#: Every pair claims the pre-invocation gate at the outer envelope level with a
#: value that is not exactly ``True``, so the outer echo contradicts the nested
#: proof and nothing certifies that the engine was spared.
R47_OUTER_CONTRADICTIONS = (
    ("allowlist_rejected", False),
    ("pre_invocation_refusal", False),
    ("allowlist_rejected", "false"),
    ("pre_invocation_refusal", "false"),
    ("allowlist_rejected", None),
    ("pre_invocation_refusal", 0),
)
R47_ALLOWLIST_CODES = ("METHOD_REJECTED", "MODEL_UTIL_METHOD_REJECTED")
R47_OUTER_CASES = tuple(
    (code, key, value) for code in R47_ALLOWLIST_CODES for key, value in R47_OUTER_CONTRADICTIONS
)
#: An outer echo that is exactly ``True`` agrees with the nested proof.
R47_OUTER_AGREEMENTS = (("allowlist_rejected", True), ("pre_invocation_refusal", True))


def _r47_refusal_failure(code):
    return {**PRE_INVOCATION_REFUSAL_FAILURE, "code": code}


def _r47_outer_reply(body, code, key, value):
    reply = _failed_reply(body, _r47_refusal_failure(code))
    reply[key] = value
    return reply


def _r47_case_id(case):
    code, key, value = case
    return f"{code}-{key}-{value!r}"


def test_r47_1_outer_contradictory_positive_markers_are_incomplete():
    from comsol_mcp import _java_worker

    body = {"request_id": "r", "type": "call"}
    # Control: nested-only markers stay a determinate pre-invocation refusal.
    for code in R47_ALLOWLIST_CODES:
        nested = _failed_reply(body, _r47_refusal_failure(code))
        assert _java_worker._pre_invocation_allowlist_refusal(nested) is True, code
        assert _java_worker._incomplete_allowlist_refusal(nested) is False, code
        assert _java_worker._task_reply_unresolved(nested, "r", "call") is False, code
    # Control: an outer echo of exactly True agrees with the nested proof.
    for key, value in R47_OUTER_AGREEMENTS:
        agreed = _r47_outer_reply(body, "METHOD_REJECTED", key, value)
        assert _java_worker._pre_invocation_allowlist_refusal(agreed) is True, key
        assert _java_worker._incomplete_allowlist_refusal(agreed) is False, key
    for code, key, value in R47_OUTER_CASES:
        reply = _r47_outer_reply(body, code, key, value)
        assert _java_worker._pre_invocation_allowlist_refusal(reply) is False, (code, key, value)
        assert _java_worker._incomplete_allowlist_refusal(reply) is True, (code, key, value)
        assert _java_worker._task_reply_unresolved(reply, "r", "call") is True, (code, key, value)


@pytest.mark.parametrize("case", R47_OUTER_CASES, ids=_r47_case_id)
def test_r47_1_submit_publishes_unknown_for_an_outer_contradiction(tmp_path, case):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    code, key, value = case
    worker, transport = _r44_worker(tmp_path, failure=_r47_refusal_failure(code),
                                    outer={key: value})
    with worker.operation_context(f"r47-submit-{code}-{key}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        reply = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                       "method": "status", "args": []})
        assert reply["execution_state_unknown"] is True
        assert reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert len(transport.requests) == before + 1
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


@pytest.mark.parametrize("case", R47_OUTER_CASES, ids=_r47_case_id)
def test_r47_1_status_control_request_raises_unknown_for_an_outer_contradiction(tmp_path, case):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    code, key, value = case
    worker, transport = _r44_worker(tmp_path, failure=_r47_refusal_failure(code),
                                    outer={key: value})
    with worker.operation_context(f"r47-status-{code}-{key}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        tracked = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                         "method": "label", "args": []},
                                request_id=f"r47-status-target-{code}-{key}")["request_id"]
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            worker.status(tracked)
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert len(transport.requests) == before + 1
        with pytest.raises(JavaWorkerError):
            worker.status(tracked)
        assert len(transport.requests) == before + 1


@pytest.mark.parametrize("case", R47_OUTER_CASES, ids=_r47_case_id)
def test_r47_1_probe_snapshot_raises_unknown_for_an_outer_contradiction(tmp_path, case):
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    code, key, value = case
    worker, transport = _r44_worker(tmp_path, failure=_r47_refusal_failure(code),
                                    outer={key: value})
    with worker.operation_context(f"r47-probe-{code}-{key}"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        with pytest.raises(ExecutionContractError) as error:
            _g3_w16._probe_snapshot(node, _g3_w16._MESH_FEATURE_READBACK)
        assert error.value.code == "EXECUTION_STATE_UNKNOWN"
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) != []
        with pytest.raises(JavaWorkerError):
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert len(transport.requests) == before + 1


@pytest.mark.parametrize("case", R47_OUTER_CASES, ids=_r47_case_id)
def test_r47_1_decode_reply_publishes_unknown_for_an_outer_contradiction(tmp_path, case):
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError

    code, key, value = case
    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context(f"r47-decode-{code}-{key}"):
        before = len(transport.requests)
        reply = _r47_outer_reply({"request_id": f"r47-decode-{code}-{key}", "type": "call"},
                                 code, key, value)
        with pytest.raises(JavaWorkerError) as error:
            _java_worker._decode_reply(reply, worker)
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) != {}
        assert _quarantined_leases(worker) == []
        with pytest.raises(JavaWorkerError) as blocked:
            worker.submit("call", {"handle": "h", "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert blocked.value is error.value
        assert len(transport.requests) == before


@pytest.mark.parametrize("case", R47_OUTER_CASES, ids=_r47_case_id)
def test_r47_1_mesh_inspect_records_an_unknown_job_for_an_outer_contradiction(
    tmp_path, monkeypatch, case,
):
    code, key, value = case
    worker, transport, service, ref, store, backend = _r44_managed(
        tmp_path, monkeypatch, failure=_r47_refusal_failure(code), outer={key: value})
    with pytest.raises(ExecutionContractError) as error:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id=f"r47-{code}-{key}-1",
                          operation_id=f"r47-{code}-{key}-op-1")
    assert error.value.code == "EXECUTION_STATE_UNKNOWN"
    assert [job["status"] for job in store.unresolved_jobs()] == ["UNKNOWN"]
    assert _latched_unknown_operations(worker) != {}
    before = len(transport.requests)
    with pytest.raises(ExecutionContractError) as replayed:
        _r44_mesh_inspect(store, backend, service, ref,
                          request_id=f"r47-{code}-{key}-1",
                          operation_id=f"r47-{code}-{key}-op-1")
    assert replayed.value.code == "EXECUTION_STATE_UNKNOWN"
    assert len(transport.requests) == before


def test_r47_1_nested_only_refusal_stays_determinate_at_every_boundary(tmp_path, monkeypatch):
    """The nested-only envelope is the control: nothing latches anywhere."""
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r47-nested-only"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        assert _latched_unknown_operations(worker) == {}
        submitted = worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                           "method": "status", "args": []})
        assert submitted["status"] == "FAILED"
        assert submitted["failure"]["execution_state_unknown"] is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []
        nested = _failed_reply({"request_id": "r47-nested-only-direct", "type": "call"},
                               PRE_INVOCATION_REFUSAL_FAILURE)
        with pytest.raises(JavaWorkerError) as refusal:
            _java_worker._decode_reply(nested, worker)
        assert refusal.value.code == "METHOD_REJECTED"
        assert refusal.value.execution_state_unknown is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []

    worker, transport, service, ref, store, backend = _r44_managed(tmp_path, monkeypatch)
    response = _r44_mesh_inspect(store, backend, service, ref,
                                 request_id="r47-nested-only-1",
                                 operation_id="r47-nested-only-op-1")
    assert response["success"] is True
    assert store.unresolved_jobs() == []
    assert _latched_unknown_operations(worker) == {}


# ---------------------------------------------------------------------------
# R47-2: a raw failure reply reaching _decode_reply directly must latch
# ---------------------------------------------------------------------------

#: Verbatim raw Worker reply captured before submit() normalization: the only
#: ``execution_state_unknown`` lives inside the nested failure mapping.
R47_RAW_NESTED_UNKNOWN_REPLY = {
    "ok": False,
    "request_id": "r47-raw-nested-unknown",
    "type": "call",
    "status": "FAILED",
    "queued_at_ms": "1",
    "started_at_ms": "2",
    "completed_at_ms": "3",
    "failure": {
        "ok": False,
        "code": "ENGINE_CALL_FAILED",
        "message": "SecurityException: METHOD_REJECTED",
        "execution_state_unknown": True,
        "cause_chain": [{"type": "java.lang.SecurityException", "message": "METHOD_REJECTED"}],
    },
}


def test_r47_2_decode_reply_latches_a_raw_nested_unknown_without_a_lease(tmp_path):
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r47-raw-no-lease"):
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            _java_worker._decode_reply(dict(R47_RAW_NESTED_UNKNOWN_REPLY), worker)
        assert error.value.execution_state_unknown is True
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) == {"r47-raw-no-lease": error.value}
        assert _quarantined_leases(worker) == []
        assert len(transport.requests) == before
        # Every later request in this operation is refused before transport.
        with pytest.raises(JavaWorkerError) as blocked:
            worker.submit("call", {"handle": "h", "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert blocked.value is error.value
        with pytest.raises(JavaWorkerError) as blocked_control:
            worker._control_request("status", request_id="r47-raw-no-lease-target", timeout_s=1)
        assert blocked_control.value is error.value
        assert len(transport.requests) == before


def test_r47_2_decode_reply_latches_a_raw_nested_unknown_and_quarantines_the_lease(tmp_path):
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r47-raw-lease"), handle_lease(worker):
        node = _r44_leased_feature_node(worker, transport)
        before = len(transport.requests)
        with pytest.raises(JavaWorkerError) as error:
            _java_worker._decode_reply(dict(R47_RAW_NESTED_UNKNOWN_REPLY), worker)
        assert error.value.execution_state_unknown is True
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) == {"r47-raw-lease": error.value}
        assert _quarantined_leases(worker) != []
        with pytest.raises(JavaWorkerError) as blocked:
            worker.submit("call", {"handle": node._handle, "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert blocked.value is error.value
        assert len(transport.requests) == before


@pytest.mark.parametrize("shape", R46_MALFORMED_SHAPES)
def test_r47_2_decode_reply_latches_a_malformed_allowlist_claim_on_a_fresh_worker(tmp_path, shape):
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context(f"r47-raw-{shape}"):
        before = len(transport.requests)
        reply = _failed_reply({"request_id": f"r47-raw-{shape}", "type": "call"},
                              R46_MALFORMED_REFUSALS[shape])
        with pytest.raises(JavaWorkerError) as error:
            _java_worker._decode_reply(reply, worker)
        assert error.value.reply["execution_state_unknown"] is True
        assert error.value.reply["safe_retry"] is False
        assert _latched_unknown_operations(worker) == {f"r47-raw-{shape}": error.value}
        with pytest.raises(JavaWorkerError) as blocked:
            worker.submit("call", {"handle": "h", "generation": _GENERATION,
                                   "method": "label", "args": []})
        assert blocked.value is error.value
        assert len(transport.requests) == before


def test_r47_2_decode_reply_keeps_a_valid_pre_invocation_gate_determinate_on_a_fresh_worker(tmp_path):
    from comsol_mcp import _java_worker
    from comsol_mcp._java_worker import JavaWorkerError

    worker, transport = _r44_worker(tmp_path)
    with worker.operation_context("r47-raw-valid"):
        reply = _failed_reply({"request_id": "r47-raw-valid", "type": "call"},
                              PRE_INVOCATION_REFUSAL_FAILURE)
        with pytest.raises(JavaWorkerError) as refusal:
            _java_worker._decode_reply(reply, worker)
        assert refusal.value.code == "METHOD_REJECTED"
        assert refusal.value.execution_state_unknown is False
        assert _latched_unknown_operations(worker) == {}
        assert _quarantined_leases(worker) == []
        # The Worker keeps serving this operation.
        assert worker.submit("call", {"handle": "h", "generation": _GENERATION,
                                      "method": "label", "args": []})["status"] == "SUCCEEDED"
