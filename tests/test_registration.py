"""Tests to verify all MCP tools are registered correctly."""

import threading
from types import MappingProxyType

import pytest

EXPECTED_TOOLS = [
    "server_info",
    "check_server_port",
    "workflow_info",
    "configure_single_main_workflow",
    "load_visible_main_model",
    "start_visible_main_workflow",
    "start_visible_main_workflow_async",
    "visible_main_workflow_status",
    "verify_visible_main_session",
    "unlock_visible_main",
    "mcp_tool_audit",
    "run_visible_main_iteration",
    "load_current_main_model",
    "save_main_model_snapshot",
    "commit_current_main_model",
    "prune_loaded_models",
    "server_start",
    "server_connect",
    "server_disconnect",
    "model_create",
    "model_load",
    "model_tree",
    "get_parameters",
    "evaluate_expressions",
    "get_core_metrics",
    "set_parameters",
    "ensure_component",
    "ensure_geometry",
    "ensure_mesh",
    "create_feature",
    "update_feature",
    "delete_feature",
    "run_feature",
    "run_study",
    "save_model",
    "list_physics",
    "create_physics",
    "remove_physics",
    "list_physics_features",
    "create_physics_feature",
    "update_physics_feature",
    "remove_physics_feature",
    "set_physics_selection",
    "manage_variables",
    "list_solver_config",
    "create_solver_config",
    "list_solver_features",
    "configure_solver",
    "run_study_async",
    "run_study_status",
    "runtime_poc_v64",
    "session_health",
    "model_inspect",
    "model_adopt",
    "job_status",
    "job_log",
    "job_log_event_read",
    "job_result",
    "job_result_read",
    "job_reconcile",
    "job_list",
    "job_cancel",
    "job_wait",
    "registry_list",
    "registry_describe",
    "registry_search",
    "registry_manifest",
    "registry_call",
    "operation_describe",
    "operation_call",
    "plot.render",
    "plot_render",
    "validate.preflight",
    "validate_preflight",
    "validate.structure",
    "validate_structure",
    "validate.boundary_conditions",
    "validate_boundary_conditions",
    "validate.expressions",
    "validate_expressions",
    "validate.solution",
    "validate_solution",
    "validate.conservation",
    "validate_conservation",
    "validate.convergence",
    "validate_convergence",
    "validate.report",
    "validate_report",
    "parameter.case_manage",
    "parameter_case_manage",
    "study.sweep_manage",
    "study_sweep_manage",
    "optimization.bounded_run",
    "optimization_bounded_run",
    "stage.checkpoint_create",
    "stage_checkpoint_create",
    "stage.state_transfer",
    "stage_state_transfer",
    # Current desktop and experiment gateway surface (added after the original
    # 96-tool baseline); registration is kept exact so accidental removals are
    # still detected.
    "desktop_action",
    "desktop_bind",
    "desktop_capture",
    "desktop_launch_session1_gui",
    "desktop_migrate_standalone",
    "desktop_release_session1_gui",
    "desktop_select_node",
    "desktop_shell_execute",
    "desktop_show_model",
    "desktop_status",
    "experiment_design",
    "experiment_run",
    "experiment_inspect",
    "experiment_case_result",
    "experiment_stage_define",
    "experiment_stage_run",
    "experiment_state_map",
    "solver_solution_transfer",
]


def test_all_tools_registered():
    import comsol_mcp.mcp_server
    from comsol_mcp._server import mcp

    registered = set(mcp._tool_manager._tools.keys())
    expected = set(EXPECTED_TOOLS)
    assert registered == expected, (
        f"Missing: {expected - registered}, "
        f"Extra: {registered - expected}"
    )


def test_tool_count():
    import comsol_mcp.mcp_server
    from comsol_mcp._server import mcp

    assert len(mcp._tool_manager._tools) == len(EXPECTED_TOOLS)


def test_every_public_tool_uses_the_execution_gateway():
    import comsol_mcp.mcp_server as entry
    import inspect
    for tool in entry.mcp._tool_manager._tools.values():
        assert inspect.iscoroutinefunction(tool.fn)
        assert "execution" in tool.parameters["properties"]


# Wave 14.5D: result values and their provenance must come from one stable
# dataset/solution binding.  These fakes expose only methods admitted by the
# persistent Worker METHODS allowlist; they deliberately have no isValid or
# getSolutioninfo method.
class _EvalDataset:
    def __init__(self, model, tag, solution):
        self.model, self.tag, self.solution = model, tag, solution

    def getType(self):
        self.model._record("getType", self.tag)
        return "Solution"

    def getString(self, name):
        self.model._record("getString", "dataset", self.tag, name)
        return self.solution if name == "solution" else ""


class _EvalSolution:
    def __init__(self, model, tag):
        self.model, self.tag = model, tag

    def isInitialized(self):
        self.model._record("isInitialized", self.tag)
        return True


class _EvalCollection:
    def __init__(self, model, mapping):
        self.model, self.mapping = model, mapping

    def tags(self):
        self.model._record("tags", "collection")
        return list(self.mapping())

    def get(self, tag):
        self.model._record("get", "collection", tag)
        return self.mapping().get(tag)


class _EvalNumericalCollection:
    def __init__(self, model):
        self.model = model
        self.features = {}
        self.created_features = {}
        self._cas_lock = threading.RLock()
        self._cas_sequence = 0
        self.cas_receipts = []
        self.remove_calls = []
        self.before_remove = None

    def tags(self):
        self.model._record("tags", "numerical")
        with self._cas_lock:
            return list(self.features)

    def create(self, tag, feature_type):
        self.model._record("create", tag, feature_type)
        feature = _EvalFeature(self.model, feature_type)
        with self._cas_lock:
            self.features[tag] = feature
            self.created_features[tag] = feature
        return feature

    def replace_for_test(self, tag, feature):
        """Model a competing actor mutating the shared fake collection."""
        with self._cas_lock:
            self.features[tag] = feature

    def _run_before_remove_hook(self, tag, expected_feature):
        hook = self.before_remove
        if hook is not None:
            self.before_remove = None
            hook(tag, expected_feature)

    def remove(self, tag):
        self.model._record("remove", tag)
        self.remove_calls.append(tag)
        with self._cas_lock:
            expected_feature = self.features.get(tag)
        self._run_before_remove_hook(tag, expected_feature)
        with self._cas_lock:
            del self.features[tag]

    def remove_if_same_entity(self, tag, expected_feature):
        """Atomic in-process CAS fake; all competing fake actors share this lock."""
        self._run_before_remove_hook(tag, expected_feature)
        with self._cas_lock:
            current = self.features.get(tag)
            matched = tag in self.features and current is expected_feature
            if matched:
                del self.features[tag]
                status = "removed"
            elif tag not in self.features:
                status = "missing"
            else:
                status = "identity_mismatch"
            self._cas_sequence += 1
            receipt = {
                "tag": tag,
                "status": status,
                "authoritative": True,
                "atomic": True,
                "matched_expected": matched,
                "verified_removed": status == "removed",
                "actor_scope": "all_competing_server_actors",
                "authority_id": "synthetic-eval-collection-authority",
                "fence_token": f"synthetic-eval-fence-{self._cas_sequence}",
            }
            self.cas_receipts.append(receipt)
            return receipt


class _EvalRemoveOnlyNumericalCollection:
    """Raw remove-only control: deliberately exposes no conditional-remove API."""

    def __init__(self, collection):
        self.collection = collection
        self.remove_calls = []

    def __getattr__(self, name):
        if name in {"remove_if_same_entity", "remove"}:
            raise AttributeError(name)
        return getattr(self.collection, name)

    def remove(self, tag):
        self.remove_calls.append(tag)
        return self.collection.remove(tag)


class _EvalCreateWithoutHandleNumericalCollection(_EvalNumericalCollection):
    """Create a node but deliberately lose its returned object handle."""

    def create(self, tag, feature_type):
        super().create(tag, feature_type)
        return None


class _EvalCreateThenReplaceNumericalCollection(_EvalNumericalCollection):
    """Return the created object, then model a competing same-tag replacement."""

    def __init__(self, model):
        super().__init__(model)
        self.creation_replacements = {}

    def create(self, tag, feature_type):
        created = super().create(tag, feature_type)
        replacement = _EvalFeature(self.model, feature_type)
        self.replace_for_test(tag, replacement)
        self.creation_replacements[tag] = (created, replacement)
        return created


class _EvalFeature:
    def __init__(self, model, feature_type):
        self.model, self.feature_type = model, feature_type
        self.behavior = model.behaviors.get(feature_type, {})
        self.data = None

    def set(self, name, value):
        self.model._record("set", self.feature_type, name, value)
        if name == "data":
            self.data = value

    def getString(self, name):
        self.model._record("getString", self.feature_type, name, self.data)
        if name != "data":
            return ""
        return self.behavior.get("readback_data", self.data)

    def run(self):
        self.model._record("run", self.feature_type, self.data)
        hook = self.behavior.get("run_hook")
        if hook:
            hook(self)
        error = self.behavior.get("run_error")
        if error:
            raise RuntimeError(error)

    def isComplex(self):
        self.model._record("isComplex", self.feature_type)
        return bool(self.behavior.get("complex", False))

    def _value(self, method, key, fallback_key=None):
        self.model._record(method, self.feature_type, self.data)
        error = self.behavior.get(f"{method}_error")
        if error is not None:
            raise error
        values = self.behavior.get(key, {})
        if not isinstance(values, dict) and fallback_key:
            values = self.behavior.get(fallback_key, {})
        if isinstance(values, dict):
            return values.get(self.data, self.behavior.get("default_value", ((3.0,),)))
        return self.behavior.get("default_value", ((3.0,),))

    def getReal(self):
        value = self._value("getReal", "real_by_data")
        hook = self.behavior.get("after_real")
        if hook:
            hook(self)
        return value

    def getImag(self):
        return self._value("getImag", "imag_by_data")

    def getData(self):
        value = self._value("getData", "data_by_data", fallback_key="real_by_data")
        hook = self.behavior.get("after_data")
        if hook:
            hook(self)
        return value

    def getImagData(self):
        return self._value("getImagData", "imag_by_data")


class _EvalResult:
    def __init__(self, model):
        self.model = model

    def dataset(self, tag=None):
        self.model._record("dataset", tag)
        self.model._sync_identity_nodes()
        collection = _EvalCollection(
            self.model,
            lambda: self.model.dataset_nodes,
        )
        return collection if tag is None else collection.get(tag)

    def numerical(self, tag=None):
        self.model._record("numerical", tag)
        return self.model.numerical if tag is None else self.model.numerical.features[tag]


class _EvalJava:
    def __init__(self, model):
        self.model = model
        self.result_node = _EvalResult(model)

    def result(self):
        self.model._record("result")
        return self.result_node

    def sol(self, tag=None):
        self.model._record("sol", tag)
        self.model._sync_identity_nodes()
        if tag is None:
            return _EvalCollection(
                self.model,
                lambda: {name: self.model.solution_nodes[name]
                         for name in self.model.solutions if name in self.model.solution_nodes},
            )
        return self.model.solution_nodes.get(tag) if tag in self.model.solutions else None


class _EvalModel:
    def __init__(self, *, datasets=None, solutions=None, behaviors=None):
        self.datasets = dict(datasets or {"dsetA": "solA"})
        self.solutions = list(solutions or dict.fromkeys(self.datasets.values()))
        self.behaviors = dict(behaviors or {})
        self.calls = []
        self.trace = []
        self.dataset_nodes = {}
        self.solution_nodes = {}
        self.numerical = _EvalNumericalCollection(self)
        self.java = _EvalJava(self)
        self._sync_identity_nodes()

    def _sync_identity_nodes(self):
        current_datasets = {}
        for tag, solution in self.datasets.items():
            node = self.dataset_nodes.get(tag)
            if node is None or node.solution != solution:
                node = _EvalDataset(self, tag, solution)
            current_datasets[tag] = node
        self.dataset_nodes = current_datasets
        for tag in self.solutions:
            self.solution_nodes.setdefault(tag, _EvalSolution(self, tag))
        self.solution_nodes = {
            tag: self.solution_nodes[tag]
            for tag in self.solutions if tag in self.solution_nodes
        }

    def _record(self, method, *args):
        self.calls.append(method)
        self.trace.append((method, *args))


def _public_eval(monkeypatch, model, entries):
    import json
    from comsol_mcp import _state, _tools_params

    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _name: model)
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "wave-14.5d")
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_status_payload", lambda: {})
    return json.loads(_tools_params.evaluate_expressions(json.dumps(entries)))


def _public_metrics(monkeypatch, model, entries):
    import json
    from comsol_mcp import _state, _tools_params

    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda _name: model)
    monkeypatch.setattr(_tools_params, "_safe_model_label", lambda _model: "wave-14.5d")
    monkeypatch.setattr(_state, "_setup_logging", lambda: None)
    monkeypatch.setattr(_state, "_append_operation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_write_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_state, "_status_payload", lambda: {})
    return json.loads(_tools_params.get_core_metrics(json.dumps(entries)))


def _assert_worker_eval_methods_only(model):
    allowed = {
        "create", "dataset", "get", "getData", "getImag", "getImagData",
        "getReal", "getString", "getType", "isComplex", "isInitialized", "numerical",
        "remove", "result", "run", "set", "sol", "tags",
    }
    assert set(model.calls) <= allowed
    assert "isValid" not in model.calls
    assert "getSolutioninfo" not in model.calls


def _walk_mappings(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _assert_eval_cas_receipt(receipt, *, status, matched_expected, verified_removed):
    assert receipt["status"] == status
    assert receipt["authoritative"] is True
    assert receipt["atomic"] is True
    assert receipt["matched_expected"] is matched_expected
    assert receipt["verified_removed"] is verified_removed
    assert receipt["actor_scope"] == "all_competing_server_actors"
    assert isinstance(receipt["authority_id"], str) and receipt["authority_id"].strip()
    assert isinstance(receipt["fence_token"], str) and receipt["fence_token"].strip()


def _install_strict_worker_cas(worker):
    """Install a Worker-lock receipt without claiming cross-client atomicity."""
    worker._cas_sequence = 0
    worker.cas_events = []
    if "_conditional_remove_gate" not in worker.__dict__:
        worker._conditional_remove_gate = threading.RLock()

    def resolve(value):
        handle = getattr(value, "_handle", None)
        if handle is None:
            return value, f"local:{id(value)}"
        return worker.handles[handle], f"handle:{handle}"

    def remove_if_same_entity(collection, tag, expected_feature):
        raw_collection, _collection_key = resolve(collection)
        raw_feature, _feature_key = resolve(expected_feature)
        raw_collection._run_before_remove_hook(tag, raw_feature)
        with worker._conditional_remove_gate:
            with raw_collection._cas_lock:
                current = raw_collection.features.get(tag)
                if tag in raw_collection.features and current is raw_feature:
                    del raw_collection.features[tag]
                    removed, tag_absent, replaced = True, True, False
                elif tag in raw_collection.features:
                    removed, tag_absent, replaced = False, False, True
                else:
                    # A missing tag is not a confirmed post-remove absence.
                    removed, tag_absent, replaced = False, False, False
        receipt = MappingProxyType({
            "removed": removed,
            "tag_absent_after_remove": tag_absent,
            "generation": worker.generation,
            "replaced": replaced,
            "exclusion_scope": "worker_request_admission_lock",
            "cross_client_cas": False,
        })
        raw_collection.cas_receipts.append(dict(receipt))
        worker.cas_events.append({"phase": "remove", "tag": tag, **receipt})
        return receipt

    # The actual Worker helper is direct and statically discoverable. This fake
    # returns the same exact Mapping shape without claiming an external fence.
    worker.remove_if_same_entity = remove_if_same_entity


def _actual_worker_cas_fixture(result):
    """Exercise production PersistentJavaWorker validation with an isolated submit stub."""
    from comsol_mcp._java_worker import PersistentJavaWorker, RemoteJava

    worker = object.__new__(PersistentJavaWorker)
    worker._generation = 71
    worker._lock = threading.RLock()
    worker._conditional_remove_gate = threading.RLock()
    worker.runtime_metadata = lambda: {
        "pid": 6102,
        "generation": 71,
        "server": "127.0.0.1:56389",
        "connected": True,
    }
    calls = []

    def submit(command, payload, **kwargs):
        calls.append((command, dict(payload), dict(kwargs)))
        return {
            "ok": True,
            "request_id": "isolated-worker-cas",
            "type": command,
            "status": "SUCCEEDED",
            "queued_at_ms": "1",
            "started_at_ms": "2",
            "completed_at_ms": "3",
            "result": result,
        }

    worker.submit = submit
    collection = RemoteJava(worker, "isolated-collection", worker.generation, "ModelEntityList")
    expected = RemoteJava(worker, "isolated-expected", worker.generation, "NumericalFeature")
    return worker, collection, expected, calls


def _install_isolated_owned_server_proof(monkeypatch, *, configured=True):
    """Stub receipt and ownership proof without disk, process, or socket access."""
    from comsol_mcp import _g2_isolation

    receipt = {"test_only_receipt": True}
    proof_calls = []
    monkeypatch.setattr(
        _g2_isolation, "configured_receipt",
        lambda: receipt if configured else None,
    )

    def verify_owned_server(actual_receipt, *, endpoint, worker_pid):
        proof_calls.append((actual_receipt, endpoint, worker_pid))
        assert actual_receipt is receipt
        return {
            "verified": True,
            "pid": 6101,
            "endpoint": endpoint,
            "worker_pid": worker_pid,
            "established_client_pids": [worker_pid],
            "proof_scope": "isolated test stub with connected-client observation",
        }

    monkeypatch.setattr(_g2_isolation, "verify_owned_server", verify_owned_server)
    return proof_calls


def _make_owned_strict_remote_worker(monkeypatch, strict, model, allowed_methods, *, configured=True):
    """Give the isolated strict fake the production Worker type gate and proof stubs."""
    from comsol_mcp._java_worker import PersistentJavaWorker

    worker_type = type(
        "_Fix145CStrictRemoteJavaWorkerWithOwnedProof",
        (strict._Fix145CStrictRemoteJavaWorker, PersistentJavaWorker),
        {},
    )
    worker = worker_type(model.java, allowed_methods)
    worker.runtime_metadata = lambda: {
        "pid": 6102,
        "generation": worker.generation,
        "server": "127.0.0.1:56389",
        "connected": True,
    }
    _install_strict_worker_cas(worker)
    proof_calls = _install_isolated_owned_server_proof(monkeypatch, configured=configured)
    return worker, proof_calls


def _assert_strict_worker_cas_events(worker, tag):
    assert [event["phase"] for event in worker.cas_events] == ["remove"]
    receipt = worker.cas_events[0]
    assert set(receipt) == {
        "phase", "tag", "removed", "tag_absent_after_remove", "generation",
        "replaced", "exclusion_scope", "cross_client_cas",
    }
    assert receipt["tag"] == tag
    assert type(receipt["generation"]) is int and receipt["generation"] == worker.generation
    assert receipt["removed"] is True and receipt["tag_absent_after_remove"] is True
    assert receipt["replaced"] is False
    assert receipt["exclusion_scope"] == "worker_request_admission_lock"
    assert receipt["cross_client_cas"] is False


def _install_late_batch_source_replacement(monkeypatch, model, operation, replaced):
    from comsol_mcp import _tools_params

    replacements = []
    item_calls = 0

    def replace_source():
        if replaced == "dataset":
            original = model.dataset_nodes["dsetA"]
            replacement = _EvalDataset(model, "dsetA", "solA")
            model.dataset_nodes["dsetA"] = replacement
        else:
            original = model.solution_nodes["solA"]
            replacement = _EvalSolution(model, "solA")
            model.solution_nodes["solA"] = replacement
        for behavior in model.behaviors.values():
            behavior.setdefault("real_by_data", {})["dsetA"] = ((200.0,),)
        replacements.append((original, replacement))

    def wrap(original):
        def evaluate_one(model_arg, *args, **kwargs):
            nonlocal item_calls
            item_calls += 1
            if item_calls == 2:
                replace_source()
            return original(model_arg, *args, **kwargs)
        return evaluate_one

    if operation == "evaluate_expressions":
        monkeypatch.setattr(_tools_params, "_evaluate_expression_safely",
                            wrap(_tools_params._evaluate_expression_safely))
        monkeypatch.setattr(_tools_params, "_evaluate_aggregate",
                            wrap(_tools_params._evaluate_aggregate))
    else:
        monkeypatch.setattr(_tools_params, "_evaluate_aggregate",
                            wrap(_tools_params._evaluate_aggregate))
    return replacements


def test_wave146d_public_eval_rejects_same_tag_dataset_and_solution_replacements(monkeypatch):
    for replaced in ("dataset", "solution"):
        def replace_after_real(feature, kind=replaced):
            model = feature.model
            if kind == "dataset":
                model.dataset_nodes["dsetA"] = _EvalDataset(model, "dsetA", "solA")
            else:
                model.solution_nodes["solA"] = object()
            feature.behavior["imag_by_data"]["dsetA"] = ((200.0,),)

        model = _EvalModel(behaviors={"EvalGlobal": {
            "complex": True,
            "real_by_data": {"dsetA": ((1.25,),)},
            "imag_by_data": {"dsetA": ((-0.5,),)},
            "after_real": replace_after_real,
        }})
        envelope = _public_eval(monkeypatch, model, [
            {"name": "same_tag", "expression": "T"},
        ])
        assert envelope["success"] is False
        row = envelope["data"]["results"][0]
        assert row["ok"] is False and "value" not in row
        assert "getImag" not in model.calls
        assert not any(item.get("value") == {"real": [[1.25]], "imag": [[200.0]]}
                       for item in _walk_mappings(envelope))
        _assert_worker_eval_methods_only(model)

    stable = _EvalModel(behaviors={"EvalGlobal": {
        "complex": True,
        "real_by_data": {"dsetA": ((1.25,),)},
        "imag_by_data": {"dsetA": ((-0.5,),)},
    }})
    accepted = _public_eval(monkeypatch, stable, [
        {"name": "same_tag_control", "expression": "T"},
    ])
    assert accepted["success"] is True
    row = accepted["data"]["results"][0]
    assert row["value"] == {"real": [[1.25]], "imag": [[-0.5]]}
    assert row["dataset"] == "dsetA" and row["solution"] == "solA"
    receipt = stable.numerical.cas_receipts[-1]
    assert receipt["tag"] == accepted["data"]["temporary_nodes"][0]["tag"]
    _assert_eval_cas_receipt(
        receipt, status="removed", matched_expected=True, verified_removed=True,
    )
    _assert_worker_eval_methods_only(stable)


def test_wave39_cleanup_cas_preserves_a_replacement_at_the_remove_boundary(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    replacements = []

    def replace_at_remove_boundary(tag, expected_feature):
        assert model.numerical.features[tag] is expected_feature
        replacement = _EvalFeature(model, expected_feature.feature_type)
        model.numerical.replace_for_test(tag, replacement)
        replacements.append((tag, replacement))

    model.numerical.before_remove = replace_at_remove_boundary
    envelope = _public_eval(monkeypatch, model, [
        {"name": "cas_race", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in row for row in data.get("results", []))
    assert len(replacements) == 1
    tag, replacement = replacements[0]
    assert model.numerical.features[tag] is replacement
    assert model.numerical.remove_calls == []
    receipt = model.numerical.cas_receipts[-1]
    assert receipt["tag"] == tag
    _assert_eval_cas_receipt(
        receipt, status="identity_mismatch", matched_expected=False,
        verified_removed=False,
    )
    record = next(row for row in data["temporary_nodes"] if row["tag"] == tag)
    assert record["cleanup_status"] == "SKIPPED_AFTER_REPLACEMENT"
    assert record["cleanup_error"]["code"] == "TEMPORARY_FEATURE_REPLACED"
    assert record["verified_removed"] is None
    assert record["replacement_preserved"] is True
    _assert_worker_eval_methods_only(model)


def test_wave147d_authoritative_missing_cas_receipt_remains_a_known_cleanup_outcome(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})

    def remove_before_cas(tag, expected_feature):
        assert model.numerical.features[tag] is expected_feature
        del model.numerical.features[tag]

    model.numerical.before_remove = remove_before_cas
    envelope = _public_eval(monkeypatch, model, [
        {"name": "cas_missing", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in item for item in _walk_mappings(envelope))
    node = data["temporary_nodes"][0]
    assert model.numerical.cas_receipts[-1]["status"] == "missing"
    _assert_eval_cas_receipt(
        model.numerical.cas_receipts[-1], status="missing",
        matched_expected=False, verified_removed=False,
    )
    assert node["cleanup_status"] == "SKIPPED_AFTER_CAS_MISSING"
    assert node["cleanup_error"]["code"] == "TEMPORARY_FEATURE_MISSING"
    assert node["removed"] is False
    assert node["verified_removed"] is None


def test_wave39_remove_only_collection_fails_closed_without_removing_or_claiming_verified(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    raw_collection = model.numerical
    remove_only = _EvalRemoveOnlyNumericalCollection(raw_collection)
    model.numerical = remove_only
    assert not hasattr(remove_only, "remove_if_same_entity")

    envelope = _public_eval(monkeypatch, model, [
        {"name": "remove_only_control", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in row for row in data.get("results", []))
    assert len(data["temporary_nodes"]) == 1
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "NONATOMIC_CLEANUP_UNVERIFIED"
    assert node["cleanup_error"]["code"] == "NONATOMIC_CLEANUP_UNVERIFIED"
    assert node["verified_removed"] is not True
    assert node["tag"] in raw_collection.features
    assert remove_only.remove_calls == []
    assert raw_collection.remove_calls == []
    _assert_worker_eval_methods_only(model)


def test_wave39_instance_cas_helper_is_discovered_and_used(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_helper = model.numerical.remove_if_same_entity
    instance_calls = []

    def instance_helper(tag, expected_feature):
        instance_calls.append((tag, expected_feature))
        return original_helper(tag, expected_feature)

    model.numerical.remove_if_same_entity = instance_helper
    envelope = _public_eval(monkeypatch, model, [
        {"name": "instance_cas", "expression": "T"},
    ])

    assert envelope["success"] is True
    assert len(instance_calls) == 1
    assert instance_calls[0][0] == envelope["data"]["temporary_nodes"][0]["tag"]
    assert instance_calls[0][1] is model.numerical.created_features[instance_calls[0][0]]
    receipt = model.numerical.cas_receipts[-1]
    _assert_eval_cas_receipt(
        receipt, status="removed", matched_expected=True, verified_removed=True,
    )


def test_wave39_instance_none_shadow_disables_class_cas_helper(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    model.numerical.remove_if_same_entity = None
    envelope = _public_eval(monkeypatch, model, [
        {"name": "shadowed_cas", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in row for row in data.get("results", []))
    assert len(data["temporary_nodes"]) == 1
    node = data["temporary_nodes"][0]
    assert node["verified_removed"] is not True
    assert node["tag"] in model.numerical.features
    assert model.numerical.cas_receipts == []
    assert model.numerical.remove_calls == []


def test_wave39_create_without_returned_handle_fails_closed_before_cleanup(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    no_handle = _EvalCreateWithoutHandleNumericalCollection(model)
    model.numerical = no_handle
    envelope = _public_eval(monkeypatch, model, [
        {"name": "missing_created_handle", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in row for row in data.get("results", []))
    assert len(data["temporary_nodes"]) == 1
    node = data["temporary_nodes"][0]
    assert node["verified_removed"] is not True
    assert node["tag"] in no_handle.features
    assert no_handle.created_features[node["tag"]] is no_handle.features[node["tag"]]
    assert no_handle.cas_receipts == []
    assert no_handle.remove_calls == []


def test_wave39_creation_handle_must_match_tag_resolved_feature(monkeypatch):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    create_then_replace = _EvalCreateThenReplaceNumericalCollection(model)
    model.numerical = create_then_replace
    envelope = _public_eval(monkeypatch, model, [
        {"name": "creation_identity_drift", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in row for row in data.get("results", []))
    assert len(create_then_replace.creation_replacements) == 1
    tag, (created, replacement) = next(iter(create_then_replace.creation_replacements.items()))
    assert created is not replacement
    assert create_then_replace.created_features[tag] is created
    assert create_then_replace.features[tag] is replacement
    assert tag in create_then_replace.features
    assert create_then_replace.cas_receipts == []
    assert create_then_replace.remove_calls == []
    assert not any(event[0] == "run" for event in model.trace)
    record = next(row for row in data["temporary_nodes"] if row["tag"] == tag)
    assert record["verified_removed"] is not True
    assert record["replacement_preserved"] is True


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
@pytest.mark.parametrize("replaced", ["dataset", "solution"])
@pytest.mark.parametrize("aggregate", ["none", "max", "min", "avg", "integral"])
def test_wave39_batch_fails_when_later_item_rebinds_same_tag_source(
    monkeypatch, operation, replaced, aggregate,
):
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    feature_types = ("EvalGlobal", "MaxSurface", "MinSurface", "IntSurface")
    behaviors = {
        feature_type: {"real_by_data": {"dsetA": ((1.25,),)}}
        for feature_type in feature_types
    }
    model = _EvalModel(behaviors=behaviors)
    replacements = _install_late_batch_source_replacement(
        monkeypatch, model, operation, replaced,
    )
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": aggregate},
        {"name": "second", "expression": "T_second", "aggregate": aggregate},
    ]

    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert replacements and replacements[0][0] is not replacements[0][1]
    assert envelope["success"] is False
    rows = envelope["data"].get("results", [])
    assert rows and rows[0].get("ok") is True
    if operation == "evaluate_expressions":
        assert rows[0].get("dataset") == "dsetA"
        assert rows[0].get("solution") == "solA"
    else:
        assert envelope["data"].get("solution_tag") == "solA"

    def contains_number(value, expected):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value == expected
        if isinstance(value, dict):
            return any(contains_number(child, expected) for child in value.values())
        if isinstance(value, (list, tuple)):
            return any(contains_number(child, expected) for child in value)
        return False

    assert contains_number(rows[0].get("value"), 1.25)
    assert not contains_number(envelope["data"], 200.0)
    if len(rows) > 1:
        assert rows[1].get("ok") is False
        assert "value" not in rows[1]
    _assert_worker_eval_methods_only(model)


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
@pytest.mark.parametrize("aggregate", ["none", "max", "min", "avg", "integral"])
@pytest.mark.parametrize("replaced", ["dataset", "solution", None])
def test_wave39_post_cleanup_batch_guard_rejects_same_tag_source_replacements(
    monkeypatch, operation, aggregate, replaced,
):
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    feature_type = {
        "none": "EvalGlobal", "max": "MaxSurface", "min": "MinSurface",
        "avg": "EvalGlobal", "integral": "IntSurface",
    }[aggregate]
    model = _EvalModel(behaviors={feature_type: {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    cleanup_calls = 0
    replacements = []

    def cleanup_then_replace(tag, expected_feature):
        nonlocal cleanup_calls
        receipt = original_remove(tag, expected_feature)
        cleanup_calls += 1
        if cleanup_calls == 2 and replaced == "dataset":
            original = model.dataset_nodes["dsetA"]
            replacement = _EvalDataset(model, "dsetA", "solA")
            model.dataset_nodes["dsetA"] = replacement
            replacements.append((original, replacement))
        elif cleanup_calls == 2 and replaced == "solution":
            original = model.solution_nodes["solA"]
            replacement = _EvalSolution(model, "solA")
            model.solution_nodes["solA"] = replacement
            replacements.append((original, replacement))
        return receipt

    model.numerical.remove_if_same_entity = cleanup_then_replace
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": aggregate},
        {"name": "second", "expression": "T_second", "aggregate": aggregate},
    ]
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert cleanup_calls == 2
    rows = envelope["data"].get("results", [])
    assert len(rows) == 2
    if replaced is None:
        assert envelope["success"] is True
        assert all(row.get("ok") is True for row in rows)
    else:
        assert replacements and replacements[0][0] is not replacements[0][1]
        assert envelope["success"] is False
        assert rows[0].get("ok") is True
        assert rows[1].get("ok") is False
        assert rows[1].get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
        assert "value" not in rows[1]
    _assert_worker_eval_methods_only(model)


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
@pytest.mark.parametrize("unknown", [False, True])
def test_wave39_post_cleanup_source_readback_failure_preserves_drift_or_unknown(
    monkeypatch, operation, unknown,
):
    from comsol_mcp._java_worker import JavaWorkerError

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    unavailable = (
        JavaWorkerError("source readback unresolved", reply={
            "ok": False,
            "status": "UNKNOWN",
            "execution_state_unknown": True,
            "safe_retry": False,
            "failure": {"code": "EXECUTION_STATE_UNKNOWN",
                        "execution_state_unknown": True, "safe_retry": False},
        }) if unknown else RuntimeError("solution collection unavailable")
    )
    original_remove = model.numerical.remove_if_same_entity
    cleanup_calls = 0

    def cleanup_then_make_solution_unreadable(tag, expected_feature):
        nonlocal cleanup_calls
        receipt = original_remove(tag, expected_feature)
        cleanup_calls += 1
        if cleanup_calls == 2:
            def unreadable(*_args):
                raise unavailable
            model.java.sol = unreadable
        return receipt

    model.numerical.remove_if_same_entity = cleanup_then_make_solution_unreadable
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": "none"},
        {"name": "second", "expression": "T_second", "aggregate": "none"},
    ]
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert cleanup_calls == 2
    assert envelope["success"] is False
    data = envelope["data"]
    if unknown:
        assert data.get("engine_state_unknown") is True
        assert data.get("execution_state_unknown") is True
        assert data.get("safe_retry") is False
        assert data.get("error_code") == "EXECUTION_STATE_UNKNOWN"
        assert not any(row.get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
                       for row in data.get("results", []))
    else:
        rows = data.get("results", [])
        assert rows[-1].get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
        assert "value" not in rows[-1]


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_wave39_final_batch_source_guard_runs_before_payload_publication(monkeypatch, operation):
    from comsol_mcp import _tools_params

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_guard = _tools_params._guard_evaluation_operation_source
    checks = 0

    def guard_then_replace_after_second_item(model_arg, *args, **kwargs):
        nonlocal checks
        checks += 1
        binding = original_guard(model_arg, *args, **kwargs)
        if checks == 2:
            model.dataset_nodes["dsetA"] = _EvalDataset(model, "dsetA", "solA")
        return binding

    monkeypatch.setattr(
        _tools_params, "_guard_evaluation_operation_source", guard_then_replace_after_second_item
    )
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": "none"},
        {"name": "second", "expression": "T_second", "aggregate": "none"},
    ]
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert checks == 3
    assert envelope["success"] is False
    rows = envelope["data"]["results"]
    assert rows[0].get("ok") is True
    assert rows[1].get("ok") is False
    assert rows[1].get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
    assert "value" not in rows[1]


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_wave39_post_cleanup_guard_checks_dataset_solution_tags(monkeypatch, operation):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    cleanup_calls = 0

    def cleanup_then_rebind_dataset(tag, expected_feature):
        nonlocal cleanup_calls
        receipt = original_remove(tag, expected_feature)
        cleanup_calls += 1
        if cleanup_calls == 2:
            model.datasets["dsetA"] = "solB"
            model.solutions.append("solB")
            model.dataset_nodes["dsetA"].solution = "solB"
        return receipt

    model.numerical.remove_if_same_entity = cleanup_then_rebind_dataset
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": "none"},
        {"name": "second", "expression": "T_second", "aggregate": "none"},
    ]
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert cleanup_calls == 2
    assert envelope["success"] is False
    row = envelope["data"]["results"][-1]
    assert row.get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
    assert "value" not in row


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_wave39_post_cleanup_guard_rechecks_retained_dataset_solution_link(monkeypatch, operation):
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    cleanup_calls = 0

    def cleanup_then_change_link_readback(tag, expected_feature):
        nonlocal cleanup_calls
        receipt = original_remove(tag, expected_feature)
        cleanup_calls += 1
        if cleanup_calls == 2:
            dataset = model.dataset_nodes["dsetA"]
            original_get_string = dataset.getString
            post_cleanup_reads = 0

            def read_link(name):
                nonlocal post_cleanup_reads
                if name == "solution":
                    post_cleanup_reads += 1
                    if post_cleanup_reads == 2:
                        return "solB"
                return original_get_string(name)

            dataset.getString = read_link
        return receipt

    model.numerical.remove_if_same_entity = cleanup_then_change_link_readback
    entries = [
        {"name": "first", "expression": "T_first", "aggregate": "none"},
        {"name": "second", "expression": "T_second", "aggregate": "none"},
    ]
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, entries)
    else:
        envelope = _public_metrics(monkeypatch, model, entries)

    assert cleanup_calls == 2
    assert envelope["success"] is False
    row = envelope["data"]["results"][-1]
    assert row.get("error_code") == "NATIVE_RESULT_BINDING_DRIFT"
    assert "value" not in row


@pytest.mark.parametrize(
    ("operation", "aggregate"),
    [
        ("evaluate_expressions", "none"),
        ("get_core_metrics", "none"),
        ("get_core_metrics", "max"),
        ("get_core_metrics", "min"),
        ("get_core_metrics", "avg"),
        ("get_core_metrics", "integral"),
    ],
)
@pytest.mark.parametrize(
    "transition",
    ["unbound_to_bound", "bound_to_unbound", "dataset_swap", "solution_swap"],
)
def test_wave40_r40_3_source_binding_transition_fails_closed(
    monkeypatch, operation, aggregate, transition,
):
    from comsol_mcp import _model_ops

    behaviors = {
        feature_type: {
            "real_by_data": {
                "none": ((1.0,),),
                "dsetA": ((2.0,),),
                "dsetB": ((3.0,),),
            },
        }
        for feature_type in ("EvalGlobal", "MaxSurface", "MinSurface", "IntSurface")
    }
    if transition == "unbound_to_bound":
        model = _EvalModel(behaviors=behaviors)
        model.datasets.clear()
        model.solutions.clear()
        model._sync_identity_nodes()
    else:
        model = _EvalModel(behaviors=behaviors)
    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)

    original_remove = model.numerical.remove_if_same_entity
    cleanup_calls = 0
    transition_applied = []

    def cleanup_then_change_source(tag, expected_feature):
        nonlocal cleanup_calls
        receipt = original_remove(tag, expected_feature)
        cleanup_calls += 1
        if cleanup_calls == 1:
            if transition == "unbound_to_bound":
                model.datasets["dsetA"] = "solA"
                model.solutions[:] = ["solA"]
            elif transition == "bound_to_unbound":
                model.datasets.clear()
                model.solutions.clear()
            elif transition == "dataset_swap":
                model.datasets.clear()
                model.datasets["dsetB"] = "solB"
                model.solutions[:] = ["solB"]
            else:
                model.datasets["dsetA"] = "solB"
                model.solutions[:] = ["solB"]
            transition_applied.append(transition)
        return receipt

    model.numerical.remove_if_same_entity = cleanup_then_change_source
    entry = {"name": "source_transition", "expression": "T", "aggregate": aggregate}
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, [entry])
    else:
        envelope = _public_metrics(monkeypatch, model, [entry])

    assert transition_applied == [transition]
    assert envelope["success"] is False
    data = envelope["data"]
    rows = data["results"]
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["error_code"] == "NATIVE_RESULT_BINDING_DRIFT"
    assert "value" not in rows[0]
    assert data["cleanup_failed"] is False
    _assert_worker_eval_methods_only(model)


@pytest.mark.parametrize("operation", ["evaluate_expressions", "get_core_metrics"])
def test_wave40_r40_3_stable_unbound_source_succeeds(monkeypatch, operation):
    model = _EvalModel(behaviors={
        "EvalGlobal": {"real_by_data": {"none": ((2.5,),)}},
    })
    model.datasets.clear()
    model.solutions.clear()
    model._sync_identity_nodes()
    entry = {"name": "unbound_control", "expression": "T", "aggregate": "none"}
    if operation == "evaluate_expressions":
        envelope = _public_eval(monkeypatch, model, [entry])
    else:
        envelope = _public_metrics(monkeypatch, model, [entry])

    assert envelope["success"] is True
    data = envelope["data"]
    assert data["cleanup_failed"] is False
    if operation == "evaluate_expressions":
        row = data["results"][0]
        assert row["ok"] is True
        assert row["dataset"] is None and row["solution"] is None
        assert row["data_mode"] == "none"
        binding = row["diagnosis"]["binding"]
        assert binding["data_mode"] == "none"
        assert binding["bound"] == "none" and binding["bound_verified"] is True
        assert row["diagnosis"]["dataset_inventory"]["readback"]["dataset_tags"] == []
    else:
        assert data["solution_tag"] in (None, "")
        assert data["dataset"] is None and data["solution"] is None
        assert data["binding"]["dataset"] is None and data["binding"]["solution"] is None
        assert data["binding"]["binding_observable"] is True
        assert data["binding"]["binding_complete"] is False
        assert data["dataset_inventory"]["readback"]["dataset_tags"] == []
        assert data["results"][0]["ok"] is True
    _assert_worker_eval_methods_only(model)


def test_wave147d_strict_remote_eval_uses_generation_checked_worker_cas(monkeypatch):
    import inspect
    import tests.test_fix14_evalpoint as strict

    allowed = strict._fix145c_worker_methods()
    for replaced in ("dataset", "solution", None):
        def replace_after_real(feature, kind=replaced):
            if kind is None:
                return
            model = feature.model
            if kind == "dataset":
                model.dataset_nodes["dsetA"] = _EvalDataset(model, "dsetA", "solA")
            else:
                model.solution_nodes["solA"] = object()
            feature.behavior["imag_by_data"]["dsetA"] = ((200.0,),)

        model = _EvalModel(behaviors={"EvalGlobal": {
            "complex": True,
            "real_by_data": {"dsetA": ((1.25,),)},
            "imag_by_data": {"dsetA": ((-0.5,),)},
            "after_real": replace_after_real,
        }})
        worker, proof_calls = _make_owned_strict_remote_worker(
            monkeypatch, strict, model, allowed,
        )
        assert inspect.getattr_static(worker, "remove_if_same_entity") is worker.__dict__["remove_if_same_entity"]
        attestation_calls = []
        worker.attest_remove_if_same_entity = lambda *args: attestation_calls.append(args)
        remote_model = worker.client().model("Model")
        envelope = _public_eval(monkeypatch, remote_model, [
            {"name": "remote_identity", "expression": "T"},
        ])
        if replaced is None:
            assert envelope["success"] is True
            row = envelope["data"]["results"][0]
            assert row["value"] == {"real": [[1.25]], "imag": [[-0.5]]}
        else:
            assert envelope["success"] is False
            row = envelope["data"]["results"][0]
            assert row["ok"] is False and "value" not in row
            assert "getImag" not in model.calls
        data = envelope["data"]
        assert data["cleanup_failed"] is False
        inventory = data["temporary_nodes"]
        assert len(inventory) == 1
        node = inventory[0]
        assert node["cleanup_status"] == "WORKER_LOCKED_CONDITIONAL_REMOVE"
        assert node["removed"] is True
        assert node["verified_removed"] is False
        assert node["cross_client_atomic_verified"] is False
        assert node["tag"] not in model.numerical.features
        assert "remove" not in model.calls
        methods = {
            call["payload"]["method"]
            for call in worker.calls
            if call.get("command") == "call" and isinstance(call.get("payload"), dict)
        }
        assert methods <= allowed
        assert worker.allowed_methods == allowed
        assert "remove" not in methods
        assert "remove_if_same_entity" not in methods
        assert worker.snapshot()["unallowlisted_calls"] == []
        _assert_strict_worker_cas_events(worker, node["tag"])
        assert attestation_calls == []
        # R42-4: one owned-server proof at preflight before create and one
        # recheck at cleanup time after evaluation.
        assert len(proof_calls) == 2
        assert proof_calls[0][1:] == ("127.0.0.1:56389", 6102)
        assert proof_calls[1] == proof_calls[0]
        _assert_worker_eval_methods_only(model)


def test_wave147d_production_worker_accepts_success_receipt(monkeypatch):
    from comsol_mcp import _model_ops

    result = MappingProxyType({
        "removed": True,
        "tag_absent_after_remove": True,
        "generation": 71,
        "replaced": False,
        "exclusion_scope": "worker_request_admission_lock",
        "cross_client_cas": False,
    })
    worker, collection, expected, calls = _actual_worker_cas_fixture(result)
    proof_calls = _install_isolated_owned_server_proof(monkeypatch)

    proof, proof_error = _model_ops._remote_cleanup_exclusion_proof(collection)
    assert proof_error == ""
    assert proof["proof_scope"] == "isolated test stub with connected-client observation"
    assert proof_calls == [({"test_only_receipt": True}, "127.0.0.1:56389", 6102)]

    receipt, outcome = _model_ops._worker_remove_if_same_entity(
        collection, "temporary_tag", expected,
    )

    assert outcome == "removed"
    assert receipt == dict(result)
    assert set(receipt) == {
        "removed", "tag_absent_after_remove", "generation", "replaced",
        "exclusion_scope", "cross_client_cas",
    }
    assert calls == [(
        "g2_remove_if_same_entity",
        {
            "collection_handle": "isolated-collection",
            "tag": "temporary_tag",
            "expected_handle": "isolated-expected",
            "generation": 71,
        },
        {"request_id": None, "rpc_timeout_s": None},
    )]
    assert worker.__dict__.get("_conditional_remove_unknown") is None


def test_wave147d_production_worker_preserves_replacement_receipt(monkeypatch):
    from comsol_mcp import _model_ops

    result = {
        "removed": False,
        "tag_absent_after_remove": False,
        "generation": 71,
        "replaced": True,
        "exclusion_scope": "worker_request_admission_lock",
        "cross_client_cas": False,
    }
    worker, collection, expected, calls = _actual_worker_cas_fixture(result)
    proof_calls = _install_isolated_owned_server_proof(monkeypatch)

    proof, proof_error = _model_ops._remote_cleanup_exclusion_proof(collection)
    assert proof_error == ""
    assert proof["proof_scope"] == "isolated test stub with connected-client observation"
    assert proof_calls == [({"test_only_receipt": True}, "127.0.0.1:56389", 6102)]

    receipt, outcome = _model_ops._worker_remove_if_same_entity(
        collection, "temporary_tag", expected,
    )

    assert outcome == "replacement"
    assert receipt == result
    assert calls == [(
        "g2_remove_if_same_entity",
        {
            "collection_handle": "isolated-collection",
            "tag": "temporary_tag",
            "expected_handle": "isolated-expected",
            "generation": 71,
        },
        {"request_id": None, "rpc_timeout_s": None},
    )]
    assert worker.__dict__.get("_conditional_remove_unknown") is None


def test_wave147d_bare_remote_java_without_owned_server_proof_does_not_dispatch(monkeypatch):
    import tests.test_fix14_evalpoint as strict

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    worker, proof_calls = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(), configured=False,
    )
    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "bare_remote_without_owned_proof", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert len(data["temporary_nodes"]) == 1
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["cleanup_error"]["code"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["dispatched"] is False
    assert node["removed"] is False
    assert node["created"] is False
    assert node["tag"] not in model.numerical.features
    assert proof_calls == []
    assert worker.cas_events == []
    assert not any(call.get("command") == "g2_remove_if_same_entity"
                   for call in worker.calls)
    assert "remove" not in model.calls
    assert "create" not in model.calls
    assert model.numerical.remove_calls == []


def test_r41_unstructured_remove_failure_does_not_inherit_old_predispatch_refusal(monkeypatch):
    import tests.test_fix14_evalpoint as strict
    from comsol_mcp._java_worker import JavaWorkerError

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    worker, _ = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(),
    )
    old_refusal = JavaWorkerError("earlier refusal", reply={
        "code": "ENGINE_BUSY", "post_dispatch": False,
        "execution_state_unknown": False,
    })
    current_error = RuntimeError("conditional removal failed without a dispatch receipt")
    current_error.__cause__ = old_refusal

    def fail_remove(*_args):
        raise current_error

    worker.remove_if_same_entity = fail_remove
    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "unknown_remove", "expression": "T"},
    ])

    assert envelope["success"] is False
    node = envelope["data"]["temporary_nodes"][0]
    assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert node["cleanup_error"]["safe_retry"] is False


@pytest.mark.parametrize(
    ("reply", "should_latch"),
    [
        (
            {
                "ok": False,
                "status": "FAILED",
                "code": "ENGINE_BUSY",
                "execution_state_unknown": False,
                "post_dispatch": False,
                "failure": {"code": "ENGINE_BUSY", "execution_state_unknown": False},
            },
            False,
        ),
        (
            {
                "ok": False,
                "status": "UNKNOWN",
                "code": "EXECUTION_STATE_UNKNOWN",
                "execution_state_unknown": True,
                "post_dispatch": True,
                "failure": {"code": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True},
            },
            True,
        ),
    ],
    ids=["uncorrelated-engine-busy", "ambiguous-post-dispatch"],
)
def test_wave148_r41_worker_remove_error_quarantines_unproven_refusals(
    reply, should_latch,
):
    from comsol_mcp._java_worker import (
        JavaWorkerError,
        _active_handle_lease,
        handle_lease,
    )

    worker, collection, expected, calls = _actual_worker_cas_fixture(None)
    error = JavaWorkerError("synthetic conditional-remove refusal", reply=reply)

    def fail_submit(command, payload, **kwargs):
        calls.append((command, dict(payload), dict(kwargs)))
        raise error

    worker.submit = fail_submit

    with handle_lease(worker):
        lease = _active_handle_lease(worker)
        assert lease is not None
        worker.__dict__.setdefault("_leased_handle_owners", {})[expected._handle] = lease

        with pytest.raises(JavaWorkerError) as caught:
            worker.remove_if_same_entity(collection, "temporary_tag", expected)

        assert caught.value is error
        # This synthetic exception has no correlated, recorded Worker reply.
        assert lease.quarantined is True
        assert "conditional_remove_unknown" in lease.quarantine_reasons
        assert (worker.__dict__.get("_conditional_remove_unknown") is not None) is should_latch
        assert len(calls) == 1
        assert calls[0][0] == "g2_remove_if_same_entity"


@pytest.mark.parametrize(
    "worker_result",
    [
        {},
        None,
        {
            "removed": True,
            "tag_absent_after_remove": False,
            "generation": 71,
            "replaced": False,
            "exclusion_scope": "worker_request_admission_lock",
            "cross_client_cas": False,
        },
    ],
    ids=["missing-fields", "non-mapping", "invalid-bool-triple"],
)
def test_wave147d_production_worker_missing_or_malformed_receipt_propagates_unknown(
    monkeypatch, worker_result,
):
    from comsol_mcp import _model_ops

    worker, collection, expected, calls = _actual_worker_cas_fixture(worker_result)
    proof_calls = _install_isolated_owned_server_proof(monkeypatch)
    proof, proof_error = _model_ops._remote_cleanup_exclusion_proof(collection)
    assert proof_error == ""
    assert proof is not None and len(proof_calls) == 1

    with pytest.raises(_model_ops.EvaluationStateUnknownError) as caught:
        _model_ops._worker_remove_if_same_entity(collection, "temporary_tag", expected)

    assert len(calls) == 1
    assert calls[0][0] == "g2_remove_if_same_entity"
    assert caught.value.details["execution_state_unknown"] is True
    assert caught.value.details["safe_retry"] is False
    assert caught.value.details["cause_type"] == "JavaWorkerError"
    assert worker.__dict__["_conditional_remove_unknown"]["status"] == "UNKNOWN"
    assert worker.__dict__["_conditional_remove_unknown"]["safe_retry"] is False


@pytest.mark.parametrize(
    "receipt_mode",
    ["none", "non_mapping", "extra_field", "mismatched_generation",
     "boolean_generation", "zero_generation", "invalid_triple", "raises"],
)
def test_wave147d_worker_cas_mutation_with_unusable_receipt_is_unknown(monkeypatch, receipt_mode):
    import tests.test_fix14_evalpoint as strict
    from comsol_mcp._domain_outcome import final_state

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    worker, proof_calls = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(),
    )
    original_remove = worker.remove_if_same_entity
    dispatches = []

    def mutate_then_lose_receipt(collection, tag, expected_feature):
        dispatches.append(tag)
        receipt = dict(original_remove(collection, tag, expected_feature))
        if receipt_mode == "none":
            return None
        if receipt_mode == "non_mapping":
            return [receipt]
        if receipt_mode == "extra_field":
            return {**receipt, "actor_scope": "all_competing_server_actors"}
        if receipt_mode == "mismatched_generation":
            return {**receipt, "generation": receipt["generation"] + 1}
        if receipt_mode == "boolean_generation":
            return {**receipt, "generation": True}
        if receipt_mode == "zero_generation":
            return {**receipt, "generation": 0}
        if receipt_mode == "invalid_triple":
            return {**receipt, "tag_absent_after_remove": False}
        if receipt_mode == "raises":
            raise RuntimeError("synthetic Worker receipt lost after CAS mutation")
        raise AssertionError(f"unexpected receipt mode: {receipt_mode}")

    worker.remove_if_same_entity = mutate_then_lose_receipt
    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "worker_cas_lost_receipt", "expression": "T"},
    ])
    assert len(proof_calls) == 2

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert data["safe_retry"] is False
    assert data["engine_state_unknown"] is True
    assert final_state(envelope)[0] == "unknown"
    assert not any("value" in item for item in _walk_mappings(envelope))
    assert len(data["temporary_nodes"]) == 1
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert node["removed"] is False
    assert node["verified_removed"] is None
    assert node["tag"] not in model.numerical.features
    assert dispatches == [node["tag"]]
    assert [event["phase"] for event in worker.cas_events] == ["remove"]
    assert node["cleanup_error"]["safe_retry"] is False
    assert "remove" not in model.calls
    assert model.numerical.remove_calls == []
    if receipt_mode == "raises":
        assert node["cleanup_error"]["cause_type"] == "RuntimeError"
        assert "receipt lost after CAS mutation" in node["cleanup_error"]["cause_message"]


@pytest.mark.parametrize(
    ("race", "expected_status", "expected_code", "expected_triple"),
    [
        ("replacement", "SKIPPED_AFTER_REPLACEMENT", "TEMPORARY_FEATURE_REPLACED",
         (False, False, True)),
        ("missing", "SKIPPED_AFTER_CAS_MISSING", "TEMPORARY_FEATURE_MISSING",
         (False, False, False)),
    ],
)
def test_wave147d_worker_cas_valid_negative_receipts_are_classified_by_receipt(
    monkeypatch, race, expected_status, expected_code, expected_triple,
):
    import tests.test_fix14_evalpoint as strict

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    worker, proof_calls = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(),
    )

    if race == "replacement":
        model.numerical.before_remove = lambda tag, _expected: model.numerical.replace_for_test(
            tag, _EvalFeature(model, "replacement")
        )
    else:
        model.numerical.before_remove = lambda tag, _expected: model.numerical.features.pop(tag)

    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "worker_negative_receipt", "expression": "T"},
    ])
    assert len(proof_calls) == 2

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert not any("value" in item for item in _walk_mappings(envelope))
    node = data["temporary_nodes"][0]
    receipt = model.numerical.cas_receipts[-1]
    assert node["cleanup_status"] == expected_status
    assert node["cleanup_error"]["code"] == expected_code
    assert node["cleanup_error"]["safe_retry"] is False
    assert (
        receipt["removed"], receipt["tag_absent_after_remove"], receipt["replaced"]
    ) == expected_triple
    assert receipt["generation"] == worker.generation
    assert receipt["exclusion_scope"] == "worker_request_admission_lock"
    assert receipt["cross_client_cas"] is False
    assert "actor_scope" not in receipt and "fence_token" not in receipt
    assert node.get("replacement_preserved", False) is (race == "replacement")
    assert node["removed"] is False
    assert node["verified_removed"] is None
    assert "remove" not in model.calls
    assert model.numerical.remove_calls == []


@pytest.mark.parametrize(
    "receipt_style", ["local_unscoped", "worker_unscoped", "local_scoped"]
)
@pytest.mark.parametrize("race", ["removed", "replacement"])
def test_wave147e_local_collection_cas_needs_no_external_fence(
    monkeypatch, receipt_style, race,
):
    from comsol_mcp._domain_outcome import final_state

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    returned_receipts = []
    attest_calls = []
    replacement = []

    if race == "replacement":
        def replace_before_remove(tag, _expected_feature):
            new_feature = _EvalFeature(model, "EvalGlobal")
            model.numerical.replace_for_test(tag, new_feature)
            replacement.append((tag, new_feature))

        model.numerical.before_remove = replace_before_remove

    def local_remove(tag, expected_feature):
        receipt = original_remove(tag, expected_feature)
        if receipt_style == "local_unscoped":
            returned = {
                key: receipt[key]
                for key in ("tag", "status", "matched_expected", "verified_removed")
            }
        elif receipt_style == "worker_unscoped":
            returned = {
                "removed": receipt["status"] == "removed",
                "verified_removed": receipt["verified_removed"],
                "generation": 71,
                "replaced": receipt["status"] == "identity_mismatch",
            }
        else:
            returned = {
                key: receipt[key]
                for key in (
                    "tag", "status", "matched_expected", "verified_removed",
                    "authoritative", "atomic", "actor_scope",
                )
            }
        returned_receipts.append(returned)
        return returned

    def attest(*args):
        attest_calls.append(args)
        raise AssertionError("local conditional removal must not require attestation")

    model.numerical.remove_if_same_entity = local_remove
    model.numerical.attest_remove_if_same_entity = attest
    envelope = _public_eval(monkeypatch, model, [
        {"name": "local_no_external_fence", "expression": "T"},
    ])

    assert attest_calls == []
    assert len(returned_receipts) == 1
    assert "fence_token" not in returned_receipts[0]
    assert "authority_id" not in returned_receipts[0]
    assert model.numerical.remove_calls == []
    node = envelope["data"]["temporary_nodes"][0]
    if receipt_style == "local_scoped":
        receipt = returned_receipts[0]
        assert receipt["authoritative"] is True and receipt["atomic"] is True
        assert receipt["actor_scope"] == "all_competing_server_actors"
        assert race == "removed" or model.numerical.features[node["tag"]] is replacement[0][1]
        if race == "removed":
            assert envelope["success"] is True
            assert node["cleanup_status"] == "LOCAL_COLLECTION_CAS_VERIFIED"
            assert node["verified_removed"] is True
            assert node["cross_client_atomic_verified"] is True
            assert node["tag"] not in model.numerical.features
        else:
            assert envelope["success"] is False
            assert node["cleanup_status"] == "SKIPPED_AFTER_REPLACEMENT"
            assert node["replacement_preserved"] is True
            assert node["verified_removed"] is None
            assert replacement[0][0] == node["tag"]
            assert model.numerical.features[node["tag"]] is replacement[0][1]
    else:
        assert "actor_scope" not in returned_receipts[0]
        assert envelope["success"] is False
        data = envelope["data"]
        assert data["cleanup_failed"] is True
        assert data["safe_retry"] is False
        assert data["engine_state_unknown"] is True
        assert final_state(envelope)[0] == "unknown"
        assert not any("value" in item for item in _walk_mappings(envelope))
        assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
        assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert node["removed"] is False
        assert node["verified_removed"] is None
        if race == "removed":
            assert node["tag"] not in model.numerical.features
        else:
            assert replacement[0][0] == node["tag"]
            assert model.numerical.features[node["tag"]] is replacement[0][1]


@pytest.mark.parametrize("failure_mode", ["none", "malformed", "raises"])
def test_wave147d_collection_cas_mutation_without_usable_receipt_is_unknown(
    monkeypatch, failure_mode,
):
    from comsol_mcp._domain_outcome import final_state

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    dispatches = []

    def mutate_then_lose_receipt(tag, expected_feature):
        dispatches.append(tag)
        original_remove(tag, expected_feature)
        if failure_mode == "raises":
            raise RuntimeError("synthetic receipt lost after CAS mutation")
        if failure_mode == "malformed":
            return {
                "tag": tag,
                "status": "removed",
                "matched_expected": True,
                "verified_removed": False,
            }
        return None

    model.numerical.remove_if_same_entity = mutate_then_lose_receipt
    envelope = _public_eval(monkeypatch, model, [
        {"name": "collection_cas_lost_receipt", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert data["safe_retry"] is False
    assert data["engine_state_unknown"] is True
    assert final_state(envelope)[0] == "unknown"
    assert not any("value" in item for item in _walk_mappings(envelope))
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert node["removed"] is False
    assert node["verified_removed"] is None
    assert node["tag"] not in model.numerical.features
    assert dispatches == [node["tag"]]
    assert model.numerical.remove_calls == []
    if failure_mode == "raises":
        assert node["cleanup_error"]["cause_type"] == "RuntimeError"
        assert "receipt lost after CAS mutation" in node["cleanup_error"]["cause_message"]


@pytest.mark.parametrize("status", ["identity_mismatch", "missing"])
@pytest.mark.parametrize("verified_removed", ["absent", None])
def test_wave147f_r39_1_malformed_local_mismatch_receipts_are_unknown(
    monkeypatch, status, verified_removed,
):
    from comsol_mcp._domain_outcome import final_state

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    original_remove = model.numerical.remove_if_same_entity
    dispatches = []
    replacements = []

    def race_at_remove_boundary(tag, _expected_feature):
        if status == "identity_mismatch":
            replacement = _EvalFeature(model, "replacement")
            model.numerical.replace_for_test(tag, replacement)
            replacements.append((tag, replacement))
        else:
            model.numerical.features.pop(tag)

    model.numerical.before_remove = race_at_remove_boundary

    def return_malformed_receipt(tag, expected_feature):
        dispatches.append(tag)
        actual = original_remove(tag, expected_feature)
        assert actual["status"] == status
        receipt = {
            "tag": tag,
            "status": status,
            "matched_expected": False,
        }
        if verified_removed is None:
            receipt["verified_removed"] = None
        return receipt

    model.numerical.remove_if_same_entity = return_malformed_receipt
    envelope = _public_eval(monkeypatch, model, [
        {"name": "malformed_local_cas_receipt", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert data["safe_retry"] is False
    assert data["engine_state_unknown"] is True
    assert final_state(envelope)[0] == "unknown"
    assert not any("value" in item for item in _walk_mappings(envelope))
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "SKIPPED_AFTER_UNKNOWN"
    assert node["cleanup_error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert node["cleanup_error"]["safe_retry"] is False
    assert node["removed"] is False
    assert node["verified_removed"] is None
    assert dispatches == [node["tag"]]
    assert model.numerical.remove_calls == []
    if status == "identity_mismatch":
        assert replacements[0][0] == node["tag"]
        assert model.numerical.features[node["tag"]] is replacements[0][1]
    else:
        assert node["tag"] not in model.numerical.features


def test_wave147d_remote_cleanup_never_falls_back_to_collection_helper(monkeypatch):
    from comsol_mcp import _model_ops

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    attest_calls = []
    remove_calls = []

    def attest(tag, _expected_feature):
        attest_calls.append(tag)
        return {"status": "unknown"}

    def conditional_remove(tag, _expected_feature):
        remove_calls.append(tag)
        raise AssertionError("remote cleanup must use the Worker API, not a collection helper")

    model.numerical.attest_remove_if_same_entity = attest
    model.numerical.remove_if_same_entity = conditional_remove
    monkeypatch.setattr(_model_ops, "_is_remote_java_proxy", lambda _collection: True)
    envelope = _public_eval(monkeypatch, model, [
        {"name": "remote_no_collection_fallback", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    node = data["temporary_nodes"][0]
    assert node["cleanup_status"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["cleanup_error"]["code"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["dispatched"] is False
    assert node["verified_removed"] is False
    assert node["removed"] is False
    assert node["created"] is False
    assert node["tag"] not in model.numerical.features
    assert "create" not in model.calls
    assert attest_calls == []
    assert remove_calls == []
    assert model.numerical.remove_calls == []


def test_wave1410a_remote_proof_revoked_mid_operation_still_refuses_removal(monkeypatch):
    """Preflight passes, the receipt is revoked during evaluation, and the
    cleanup recheck still refuses to dispatch conditional removal (R42-4)."""
    from comsol_mcp import _g2_isolation
    import tests.test_fix14_evalpoint as strict

    revoked: list[bool] = []
    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
        "after_real": lambda _feature: revoked.append(True),
    }})
    worker, proof_calls = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(),
    )
    preflight_receipt_provider = _g2_isolation.configured_receipt

    def receipt_provider():
        return None if revoked else preflight_receipt_provider()

    monkeypatch.setattr(_g2_isolation, "configured_receipt", receipt_provider)
    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "midop_revocation", "expression": "T"},
    ])

    assert envelope["success"] is False
    data = envelope["data"]
    assert data["cleanup_failed"] is True
    assert data["safe_retry"] is False
    assert revoked == [True]
    node = data["temporary_nodes"][0]
    assert node["created"] is True
    assert node["cleanup_status"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["cleanup_error"]["code"] == "REMOTE_EXCLUSION_UNPROVEN"
    assert node["cleanup_error"]["safe_retry"] is False
    assert node["dispatched"] is False
    assert node["removed"] is False
    assert node["verified_removed"] is False
    assert node["tag"] in model.numerical.features
    assert len(proof_calls) == 1
    assert worker.cas_events == []
    assert not any(call.get("command") == "g2_remove_if_same_entity"
                   for call in worker.calls)
    assert model.numerical.remove_calls == []


@pytest.mark.parametrize(
    ("reply", "expected_code"),
    [
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-nested-busy", "queued_at_ms": "1",
                "started_at_ms": "", "completed_at_ms": "2",
                "failure": {
                    "code": "ENGINE_BUSY", "message": "worker busy before removal",
                    "post_dispatch": False, "execution_state_unknown": False,
                    "safe_retry": True,
                },
            },
            "ENGINE_BUSY",
        ),
        (
            {
                "ok": False, "status": "FAILED", "code": "ENGINE_BUSY",
                "post_dispatch": False, "execution_state_unknown": False,
            },
            "ENGINE_BUSY",
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-post-true-nested",
                "failure": {"code": "REMOVE_DENIED", "post_dispatch": True,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-post-true-split", "post_dispatch": True,
                "failure": {"code": "REMOVE_DENIED", "post_dispatch": False,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-unknown-true",
                "failure": {"code": "EXECUTION_STATE_UNKNOWN", "post_dispatch": False,
                            "execution_state_unknown": True},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "UNKNOWN", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-status-unknown",
                "failure": {"code": "ENGINE_BUSY", "post_dispatch": False,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-malformed",
                "failure": {"code": "REMOVE_DENIED", "post_dispatch": "false",
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-half-marker",
                "failure": {"code": "REMOVE_DENIED", "post_dispatch": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-none-marker", "post_dispatch": None,
                "failure": {"code": "ENGINE_BUSY", "post_dispatch": False,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-code-unknown",
                "failure": {"code": "UNKNOWN", "post_dispatch": False,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-code-unresponsive",
                "failure": {"code": "ENGINE_UNRESPONSIVE", "post_dispatch": False,
                            "execution_state_unknown": False, "safe_retry": True},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-code-outcome-unknown",
                "failure": {"code": "OUTCOME_UNKNOWN", "post_dispatch": False,
                            "execution_state_unknown": False},
            },
            None,
        ),
        (
            {
                "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
                "request_id": "wrk-no-code", "post_dispatch": False,
                "execution_state_unknown": False,
            },
            None,
        ),
    ],
)
def test_wave1410a_pre_dispatch_markers_require_both_strict_false(reply, expected_code):
    from comsol_mcp import _model_ops
    from comsol_mcp._java_worker import JavaWorkerError

    error = JavaWorkerError("synthetic refusal", reply=reply)
    matched = _model_ops._pre_dispatch_worker_error(error, direct_only=True)
    if expected_code is None:
        assert matched is None
    else:
        assert matched is not None
        assert matched[0] is error
        assert matched[1] == expected_code


def test_wave1410a_contradictory_outer_reply_does_not_inherit_older_pre_dispatch_cause():
    from comsol_mcp import _model_ops
    from comsol_mcp._java_worker import JavaWorkerError

    older = JavaWorkerError("older busy refusal", reply={
        "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
        "request_id": "wrk-older",
        "failure": {"code": "ENGINE_BUSY", "post_dispatch": False,
                    "execution_state_unknown": False},
    })
    outer = JavaWorkerError("later refusal asserted dispatched", reply={
        "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
        "request_id": "wrk-outer", "post_dispatch": True,
    })
    outer.__cause__ = older
    assert _model_ops._pre_dispatch_worker_error(outer) is None


def test_wave1410a_nested_markers_remain_visible_through_cause_chain():
    from comsol_mcp import _model_ops
    from comsol_mcp._java_worker import JavaWorkerError

    inner = JavaWorkerError("nested busy refusal", reply={
        "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
        "request_id": "wrk-inner",
        "failure": {"code": "ENGINE_BUSY", "post_dispatch": False,
                    "execution_state_unknown": False, "safe_retry": True},
    })
    wrapper = RuntimeError("wrapper without a dispatch receipt")
    wrapper.__cause__ = inner
    matched = _model_ops._pre_dispatch_worker_error(wrapper)
    assert matched is not None
    assert matched[0] is inner and matched[1] == "ENGINE_BUSY"


def _wave1410a_nested_busy_refusal():
    from comsol_mcp._java_worker import JavaWorkerError

    return JavaWorkerError("busy before removal", reply={
        "ok": False, "status": "FAILED", "type": "g2_remove_if_same_entity",
        "request_id": "wrk-mixed-busy",
        "failure": {"code": "ENGINE_BUSY", "post_dispatch": False,
                    "execution_state_unknown": False, "safe_retry": True},
    })


def test_wave1410a_pure_pre_dispatch_cleanup_refusal_keeps_busy_cause():
    """Control: with no prior failure, the proven busy refusal stays in the
    cause chain so a lease may take the pre-dispatch release exception."""
    from comsol_mcp import _model_ops
    from comsol_mcp._java_worker import JavaWorkerError

    busy = _wave1410a_nested_busy_refusal()
    cleanup = _model_ops._pre_dispatch_cleanup_error(busy, "ENGINE_BUSY")
    with pytest.raises(_model_ops.NumericalCleanupError) as exc_info:
        _model_ops._raise_with_cleanup_error(None, cleanup)
    assert exc_info.value.__cause__ is busy
    assert isinstance(exc_info.value.__cause__, JavaWorkerError)


def test_wave1410a_pre_dispatch_refusal_with_prior_primary_keeps_primary_cause():
    """Negative: an independent prior failure must stay the propagated cause,
    with the refusal evidence machine-readable but not the sole cause link, so
    a busy-based lease release cannot treat the mixed failure as clean."""
    from comsol_mcp import _model_ops
    from comsol_mcp._java_worker import JavaWorkerError

    primary = RuntimeError("synthetic evaluation body failure")
    busy = _wave1410a_nested_busy_refusal()
    cleanup = _model_ops._pre_dispatch_cleanup_error(busy, "ENGINE_BUSY")
    with pytest.raises(_model_ops.NumericalCleanupError) as exc_info:
        _model_ops._raise_with_cleanup_error(primary, cleanup)

    error = exc_info.value
    assert getattr(error, "code", None) == "PRE_DISPATCH_REFUSED"
    assert getattr(error, "safe_retry", None) is False
    assert error.__cause__ is primary
    assert not isinstance(error.__cause__, JavaWorkerError)
    details = getattr(error, "details", None)
    assert isinstance(details, dict)
    assert details["original_code"] == "ENGINE_BUSY"
    assert details["post_dispatch"] is False
    assert details["execution_state_unknown"] is False
    assert details["safe_retry"] is False
    assert details["prior_evaluation_failure"]["type"] == "RuntimeError"


def test_wave1410a_nested_worker_busy_refusal_end_to_end_escaped_lease(
    tmp_path, monkeypatch,
):
    """R42-1 end-to-end through the real PersistentJavaWorker with the
    correlated transport fixtures: the actual nested busy receipt becomes
    PRE_DISPATCH_REFUSED when the NumericalCleanupError escapes the real
    handle_lease. Because the refusal is proven pre-dispatch, the lease is
    not quarantined and its leased handles are released exactly once, and no
    UNKNOWN state is latched. No Worker process or COMSOL is started by these
    fixtures."""
    import tests.test_fix14_6f_handle_lease as lease_fixtures
    import tests.test_fix14_evalpoint as evalpoint
    from comsol_mcp._java_worker import JavaWorkerError, handle_lease
    from comsol_mcp._model_ops import (
        NumericalCleanupError,
        _temporary_numerical_feature,
        temporary_node_inventory,
    )

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = lease_fixtures._worker(tmp_path, monkeypatch, tree)
    normal_request = transport.request
    observed: list[dict] = []

    def refuse_removal(body, **kwargs):
        if body.get("type") != "g2_remove_if_same_entity":
            return normal_request(body, **kwargs)
        reply = {
            "ok": False,
            "request_id": body["request_id"],
            "type": body["type"],
            "status": "FAILED",
            "queued_at_ms": "1",
            "started_at_ms": "",
            "completed_at_ms": "2",
            "failure": {
                "code": "ENGINE_BUSY",
                "message": ("other Worker requests are queued or running; "
                            "no entity removal was attempted"),
                "generation": lease_fixtures._GENERATION,
                "removed": False,
                "tag_absent_after_remove": False,
                "replaced": False,
                "unsettled_request_count": 1,
                "post_dispatch": False,
                "execution_state_unknown": False,
                "safe_retry": True,
            },
        }
        observed.append(reply)
        worker._known_requests[body["request_id"]] = dict(reply)
        return reply

    monkeypatch.setattr(worker, "_request", refuse_removal)

    with pytest.raises(NumericalCleanupError) as exc_info:
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    pass

    error = exc_info.value
    assert getattr(error, "code", None) == "PRE_DISPATCH_REFUSED"
    assert getattr(error, "safe_retry", None) is False
    cause = error.__cause__
    assert isinstance(cause, JavaWorkerError)
    assert cause.execution_state_unknown is False
    assert cause.reply["status"] == "FAILED"
    assert cause.reply["failure"]["code"] == "ENGINE_BUSY"
    assert cause.reply["failure"]["post_dispatch"] is False
    assert len(observed) == 1

    row = inventory[0]
    assert row["created"] is True
    assert row["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert row["dispatched"] is False
    assert row["removed"] is False
    assert row["verified_removed"] is False
    assert row["cleanup_error"]["code"] == "ENGINE_BUSY"
    assert row["cleanup_error"]["post_dispatch"] is False
    assert row["cleanup_error"]["execution_state_unknown"] is False
    assert row["cleanup_error"]["safe_retry"] is False
    assert row["tag"] in tree.numerical.items

    # The refusal is proven pre-dispatch, so the escaped cleanup error must
    # not quarantine the lease: the leased non-root handles are released
    # exactly once by the enclosing handle_lease.
    assert len(transport.release_frames) == 1
    assert transport.release_frames[0]["reply"]["status"] == "SUCCEEDED"
    # The correlated pre-dispatch refusal itself latched no UNKNOWN state.
    assert worker.__dict__.get("_conditional_remove_unknown") is None


def test_wave1410a_primary_failure_with_busy_cleanup_refusal_quarantines_lease(
    tmp_path, monkeypatch,
):
    """Negative end-to-end: an independent body failure plus a nested busy
    cleanup refusal must not borrow the pure-refusal lease release. The
    primary stays the propagated cause, the refusal evidence stays
    machine-readable, and the escaped lease quarantines with no release."""
    import tests.test_fix14_6f_handle_lease as lease_fixtures
    import tests.test_fix14_evalpoint as evalpoint
    from comsol_mcp._java_worker import handle_lease
    from comsol_mcp._model_ops import (
        NumericalCleanupError,
        _temporary_numerical_feature,
        temporary_node_inventory,
    )

    tree = evalpoint._fix145c_tree()
    evalpoint._fix145c_prepare_remote_tree(tree)
    worker, transport = lease_fixtures._worker(tmp_path, monkeypatch, tree)
    normal_request = transport.request
    observed: list[dict] = []

    def refuse_removal(body, **kwargs):
        if body.get("type") != "g2_remove_if_same_entity":
            return normal_request(body, **kwargs)
        reply = {
            "ok": False,
            "request_id": body["request_id"],
            "type": body["type"],
            "status": "FAILED",
            "queued_at_ms": "1",
            "started_at_ms": "",
            "completed_at_ms": "2",
            "failure": {
                "code": "ENGINE_BUSY",
                "message": ("other Worker requests are queued or running; "
                            "no entity removal was attempted"),
                "generation": lease_fixtures._GENERATION,
                "removed": False,
                "tag_absent_after_remove": False,
                "replaced": False,
                "unsettled_request_count": 1,
                "post_dispatch": False,
                "execution_state_unknown": False,
                "safe_retry": True,
            },
        }
        observed.append(reply)
        worker._known_requests[body["request_id"]] = dict(reply)
        return reply

    monkeypatch.setattr(worker, "_request", refuse_removal)
    body_error = RuntimeError("synthetic evaluation body failure")

    with pytest.raises(NumericalCleanupError) as exc_info:
        with handle_lease(worker):
            model = worker.client().model("Model")
            with temporary_node_inventory() as inventory:
                with _temporary_numerical_feature(model, "EvalGlobal"):
                    raise body_error

    error = exc_info.value
    assert getattr(error, "code", None) == "PRE_DISPATCH_REFUSED"
    assert error.__cause__ is body_error
    details = getattr(error, "details", None)
    assert isinstance(details, dict)
    assert details["original_code"] == "ENGINE_BUSY"
    assert details["post_dispatch"] is False
    assert details["execution_state_unknown"] is False
    assert details["prior_evaluation_failure"]["type"] == "RuntimeError"
    assert len(observed) == 1

    row = inventory[0]
    assert row["cleanup_status"] == "PRE_DISPATCH_REFUSED"
    assert row["dispatched"] is False
    assert row["cleanup_error"]["code"] == "ENGINE_BUSY"

    # A mixed failure cannot take the pure pre-dispatch release exception.
    assert transport.release_frames == []


def test_wave1410a_aggregate_none_rejects_explicit_selection(monkeypatch):
    from comsol_mcp import _model_ops

    evaluated: list[str] = []

    def fake_evaluate(_model, expression, _time_point, provenance=None):
        evaluated.append(expression)
        return 42.0

    monkeypatch.setattr(_model_ops, "_evaluate_expression_safely", fake_evaluate)
    for selection in ({"domains": [1]}, {"boundaries": [2]},
                      {"domains": [1], "boundaries": [3]}):
        with pytest.raises(ValueError, match="cannot apply domains or boundaries"):
            _model_ops._evaluate_aggregate(object(), "T", "none", **selection)
    assert _model_ops._evaluate_aggregate(object(), "T", "none", [], []) == 42.0
    assert evaluated == ["T"]


def test_wave1410a_core_metrics_reports_none_selection_rejection(monkeypatch):
    import json

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    envelope = _public_metrics(monkeypatch, model, [
        {"name": "none_with_domains", "expression": "T",
         "aggregate": "none", "domains": [1]},
    ])

    assert envelope["success"] is False
    report = json.dumps(envelope)
    assert "domains or boundaries" in report
    assert "aggregate 'none'" in report
    assert model.numerical.created_features == {}


def test_wave39_worker_cas_does_not_depend_on_preflight_helper(monkeypatch):
    import tests.test_fix14_evalpoint as strict

    model = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((1.25,),)},
    }})
    worker, proof_calls = _make_owned_strict_remote_worker(
        monkeypatch, strict, model, strict._fix145c_worker_methods(),
    )
    calls = []

    def unknown_attestation(*args):
        calls.append(args)

    worker.attest_remove_if_same_entity = unknown_attestation
    envelope = _public_eval(monkeypatch, worker.client().model("Model"), [
        {"name": "worker_without_preflight", "expression": "T"},
    ])
    assert len(proof_calls) == 2
    assert envelope["success"] is True
    node = envelope["data"]["temporary_nodes"][0]
    assert calls == []
    assert node["cleanup_status"] == "WORKER_LOCKED_CONDITIONAL_REMOVE"
    assert node["removed"] is True
    assert node["verified_removed"] is False
    assert node["cross_client_atomic_verified"] is False
    assert node["tag"] not in model.numerical.features
    assert [event["phase"] for event in worker.cas_events] == ["remove"]


def test_wave146d_core_metrics_aggregate_rejects_same_tag_source_and_feature_replacements(monkeypatch):
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    for replaced in ("dataset", "solution", "feature"):
        replacement = []

        def replace_after_real(feature, kind=replaced):
            model = feature.model
            if kind == "dataset":
                model.dataset_nodes["dsetA"] = _EvalDataset(model, "dsetA", "solA")
            elif kind == "solution":
                model.solution_nodes["solA"] = object()
            else:
                tag = next(tag for tag, node in model.numerical.features.items()
                           if node is feature)
                replacement_feature = _EvalFeature(model, feature.feature_type)
                model.numerical.replace_for_test(tag, replacement_feature)
                replacement.append((tag, replacement_feature))

        model = _EvalModel(behaviors={"MaxSurface": {
            "real_by_data": {"dsetA": ((7.0,),)},
            "after_real": replace_after_real,
        }})
        envelope = _public_metrics(monkeypatch, model, [
            {"name": "same_tag_metric", "expression": "T", "aggregate": "max"},
        ])
        assert envelope["success"] is False
        assert not any("value" in item for item in _walk_mappings(envelope))
        if replaced == "feature":
            tag, replacement_feature = replacement[0]
            assert model.numerical.features[tag] is replacement_feature
        _assert_worker_eval_methods_only(model)

    stable = _EvalModel(behaviors={"MaxSurface": {
        "real_by_data": {"dsetA": ((7.0,),)},
    }})
    accepted = _public_metrics(monkeypatch, stable, [
        {"name": "aggregate_control", "expression": "T", "aggregate": "max"},
    ])
    assert accepted["success"] is True
    assert accepted["data"]["solution_tag"] == "solA"
    row = accepted["data"]["results"][0]
    assert row["value"] == 7.0
    _assert_worker_eval_methods_only(stable)


def test_wave146d_replaced_feature_cleanup_preserves_replacement_and_records_unresolved_state(monkeypatch):
    import json
    import pytest
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    replacement = []

    def replace_after_real(feature):
        model = feature.model
        tag = next(tag for tag, node in model.numerical.features.items() if node is feature)
        replacement_feature = _EvalFeature(model, feature.feature_type)
        model.numerical.replace_for_test(tag, replacement_feature)
        replacement.append((tag, replacement_feature))

    model = _EvalModel(behaviors={"MaxSurface": {
        "real_by_data": {"dsetA": ((7.0,),)},
        "after_real": replace_after_real,
    }})
    with _model_ops.temporary_node_inventory(owner={"operation": "wave14.6d-cleanup-check"}) as records:
        with pytest.raises(_model_ops.NumericalCleanupError):
            _model_ops._evaluate_aggregate(model, "T", "max")

    tag, replacement_feature = replacement[0]
    assert model.numerical.features[tag] is replacement_feature
    assert len(records) == 1
    record = records[0]
    assert record["cleanup_status"] == "SKIPPED_AFTER_REPLACEMENT"
    assert record["replacement_preserved"] is True
    assert record["verified_removed"] is None
    assert record["cleanup_error"]["code"] == "TEMPORARY_FEATURE_REPLACED"
    assert tag in record["tags_after"]
    json.dumps(records)
    _assert_worker_eval_methods_only(model)


def test_wave146d_cleanup_unknown_supersedes_binding_failure_and_stops_public_dispatch(monkeypatch):
    from comsol_mcp import _model_ops
    from comsol_mcp._domain_outcome import final_state
    from comsol_mcp._java_worker import JavaWorkerError

    unknown = JavaWorkerError("cleanup identity unresolved", reply={
        "ok": False,
        "status": "UNKNOWN",
        "execution_state_unknown": True,
        "safe_retry": False,
        "failure": {"code": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True,
                     "safe_retry": False},
    })

    def replace_solution(feature):
        feature.model.solution_nodes["solA"] = object()

    model = _EvalModel(behaviors={"EvalGlobal": {
        "complex": True,
        "real_by_data": {"dsetA": ((1.25,),)},
        "imag_by_data": {"dsetA": ((-0.5,),)},
        "after_real": replace_solution,
    }})
    original_compare = _model_ops._same_engine_entity
    calls_when_unknown = []

    def unknown_during_cleanup(original, current, label, stage):
        if stage == "before_cleanup":
            calls_when_unknown.append(len(model.calls))
            raise unknown
        return original_compare(original, current, label, stage)

    monkeypatch.setattr(_model_ops, "_same_engine_entity", unknown_during_cleanup)
    envelope = _public_eval(monkeypatch, model, [
        {"name": "cleanup_unknown", "expression": "T"},
    ])
    assert envelope["success"] is False
    assert not any("value" in item for item in _walk_mappings(envelope))
    assert final_state(envelope)[0] == "unknown"
    assert envelope["data"].get("safe_retry") is False
    assert calls_when_unknown and len(model.calls) == calls_when_unknown[0]
    assert "remove" not in model.calls
    _assert_worker_eval_methods_only(model)


def test_wave145d_evalglobal_complex_source_drift_fails_closed_with_stable_positive_path(monkeypatch):
    def drift_after_real(feature):
        feature.data = "dsetB"

    behaviors = {
        "EvalGlobal": {
            "complex": True,
            "real_by_data": {"dsetA": ((1.0,),), "dsetB": ((100.0,),)},
            "imag_by_data": {"dsetA": ((-2.0,),), "dsetB": ((200.0,),)},
            "after_real": drift_after_real,
        }
    }
    model = _EvalModel(datasets={"dsetA": "solA", "dsetB": "solB"},
                       solutions=["solA", "solB"], behaviors=behaviors)
    envelope = _public_eval(monkeypatch, model, [
        {"name": "complex_probe", "expression": "emw.Ex"},
    ])
    assert envelope["success"] is False
    row = envelope["data"]["results"][0]
    assert row["ok"] is False
    assert "value" not in row
    assert not any(item.get("value") == {"real": [[1.0]], "imag": [[200.0]]}
                   for item in _walk_mappings(envelope))
    _assert_worker_eval_methods_only(model)

    stable = _EvalModel(datasets={"dsetA": "solA", "dsetB": "solB"},
                        solutions=["solA", "solB"], behaviors={
        "EvalGlobal": {
            "complex": True,
            "real_by_data": {"dsetA": ((1.0,),)},
            "imag_by_data": {"dsetA": ((-2.0,),)},
        }
    })
    accepted = _public_eval(monkeypatch, stable, [
        {"name": "complex_probe", "expression": "emw.Ex"},
    ])
    assert accepted["success"] is True
    accepted_row = accepted["data"]["results"][0]
    assert accepted_row["value"] == {"real": [[1.0]], "imag": [[-2.0]]}
    assert accepted_row["dataset"] == "dsetA" and accepted_row["solution"] == "solA"
    _assert_worker_eval_methods_only(stable)


def test_wave145d_required_dataset_readback_mismatch_is_not_published_as_provenance(monkeypatch):
    model = _EvalModel(datasets={"dsetA": "solA", "dsetB": "solB"},
                       solutions=["solA", "solB"], behaviors={
        "EvalGlobal": {
            "readback_data": "dsetB",
            "real_by_data": {"dsetA": ((7.0,),), "dsetB": ((9.0,),)},
        }
    })
    envelope = _public_eval(monkeypatch, model, [
        {"name": "temperature", "expression": "T"},
    ])
    assert envelope["success"] is False
    row = envelope["data"]["results"][0]
    assert row["ok"] is False and "value" not in row
    assert row.get("dataset") is None and row.get("solution") is None
    assert envelope["data"].get("dataset") is None
    assert not any(event[0] == "run" for event in model.trace)
    _assert_worker_eval_methods_only(model)

    stable = _EvalModel(behaviors={"EvalGlobal": {
        "real_by_data": {"dsetA": ((7.0,),)},
    }})
    accepted = _public_eval(monkeypatch, stable, [
        {"name": "temperature", "expression": "T"},
    ])
    assert accepted["success"] is True
    row = accepted["data"]["results"][0]
    assert row["value"] == [[7.0]]
    assert row["dataset"] == "dsetA" and row["solution"] == "solA"
    assert row["diagnosis"]["binding"]["bound_verified"] is True
    _assert_worker_eval_methods_only(stable)


def test_wave145d_dataset_setter_or_readback_failure_fails_closed(monkeypatch):
    original_set = _EvalFeature.set
    original_get = _EvalFeature.getString
    for method in ("set", "getString"):
        with monkeypatch.context() as isolated:
            if method == "set":
                def reject_set(self, name, value):
                    if name == "data":
                        raise RuntimeError("dataset setter failed")
                    return original_set(self, name, value)
                isolated.setattr(_EvalFeature, "set", reject_set)
            else:
                def reject_get(self, name):
                    if name == "data":
                        raise RuntimeError("dataset readback failed")
                    return original_get(self, name)
                isolated.setattr(_EvalFeature, "getString", reject_get)
            model = _EvalModel()
            envelope = _public_eval(isolated, model, [{"name": "field", "expression": "T"}])
            assert envelope["success"] is False
            row = envelope["data"]["results"][0]
            assert row["ok"] is False and "value" not in row
            assert not any(event[0] == "run" for event in model.trace)


def test_wave145d_aggregate_binds_and_stabilizes_the_source_used_for_public_provenance(monkeypatch):
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    model = _EvalModel(behaviors={"MaxSurface": {
        "real_by_data": {"dsetA": ((7.0,),)},
    }})
    accepted = _public_eval(monkeypatch, model, [
        {"name": "peak", "expression": "T", "aggregate": "max"},
    ])
    assert accepted["success"] is True
    row = accepted["data"]["results"][0]
    assert row["value"] == 7.0
    assert row["dataset"] == "dsetA" and row["solution"] == "solA"
    data_set = next(i for i, event in enumerate(model.trace)
                    if event[0] == "set" and event[1] == "MaxSurface" and event[2] == "data")
    data_readback = next(i for i, event in enumerate(model.trace)
                         if event[0] == "getString" and event[1] == "MaxSurface" and event[2] == "data")
    run = next(i for i, event in enumerate(model.trace)
               if event[0] == "run" and event[1] == "MaxSurface")
    assert data_set < data_readback < run
    assert row["diagnosis"]["binding"]["bound"] == "dsetA"
    assert row["diagnosis"]["binding"]["bound_verified"] is True
    _assert_worker_eval_methods_only(model)

    def replace_published_source(feature):
        feature.model.datasets = {"dsetB": "solB"}
        feature.model.solutions = ["solB"]

    drifted = _EvalModel(behaviors={"MaxSurface": {
        "real_by_data": {"dsetA": ((7.0,),)},
        "run_hook": replace_published_source,
    }})
    refused = _public_eval(monkeypatch, drifted, [
        {"name": "peak", "expression": "T", "aggregate": "max"},
    ])
    assert refused["success"] is False
    refused_row = refused["data"]["results"][0]
    assert refused_row["ok"] is False and "value" not in refused_row
    assert refused_row.get("dataset") != "dsetB"
    assert refused_row.get("solution") != "solB"
    _assert_worker_eval_methods_only(drifted)

    after_cleanup = _EvalModel(behaviors={"MaxSurface": {
        "real_by_data": {"dsetA": ((7.0,),)},
    }})
    remove_if_same = after_cleanup.numerical.remove_if_same_entity

    def lose_readback_after_cleanup(tag, expected_feature):
        receipt = remove_if_same(tag, expected_feature)
        def unavailable():
            raise RuntimeError("solution collection unavailable")
        after_cleanup.java.sol = unavailable
        return receipt

    after_cleanup.numerical.remove_if_same_entity = lose_readback_after_cleanup
    refused = _public_eval(monkeypatch, after_cleanup, [
        {"name": "peak", "expression": "T", "aggregate": "max"},
    ])
    assert refused["success"] is False
    row = refused["data"]["results"][0]
    assert row["ok"] is False and "value" not in row


def test_wave145d_core_metrics_bind_to_the_reported_solution(monkeypatch):
    from comsol_mcp import _model_ops

    monkeypatch.setattr(_model_ops, "_get_model_dimension", lambda _model: 2)
    model = _EvalModel(datasets={"dsetB": "solB", "dsetA": "solA"},
                       solutions=["solA", "solB"], behaviors={
        "MaxSurface": {"real_by_data": {"dsetA": ((7.0,),), "dsetB": ((99.0,),)}},
        "EvalGlobal": {"real_by_data": {"dsetA": ((5.0,),), "dsetB": ((98.0,),)}},
    })
    entries = [{"name": "peak", "expression": "T", "aggregate": "max"},
               {"name": "sample", "expression": "T", "aggregate": "none"}]
    envelope = _public_metrics(monkeypatch, model, entries)
    assert envelope["success"] is True
    assert envelope["data"]["solution_tag"] == "solA"
    assert [row["value"] for row in envelope["data"]["results"]] == [7.0, [[5.0]]]
    bound = [event[3] for event in model.trace if event[0] == "set" and event[2] == "data"]
    assert bound == ["dsetA", "dsetA"]
    _assert_worker_eval_methods_only(model)

    no_match = _EvalModel(datasets={"dsetB": "solB"}, solutions=["solA", "solB"])
    refused = _public_metrics(monkeypatch, no_match, entries[:1])
    assert refused["success"] is False
    row = refused["data"]["results"][0]
    assert row["ok"] is False and "value" not in row
    assert not any(event[0] == "run" for event in no_match.trace)

    unbound = _EvalModel()
    unbound.solutions.clear()
    unbound.java.result_node.dataset = None
    accepted = _public_metrics(monkeypatch, unbound, entries[1:])
    assert accepted["success"] is True
    assert accepted["data"]["solution_tag"] == ""
    assert accepted["data"]["results"][0]["value"] == [[3.0]]


def test_wave145d_eval_fallback_uses_allowlisted_complex_data_accessors_and_guards_shape(monkeypatch):
    global_failure = {"run_error": "EvalGlobal cannot evaluate this field"}
    mismatched = _EvalModel(behaviors={
        "EvalGlobal": global_failure,
        "Eval": {
            "complex": True,
            "data_by_data": {"dsetA": ((1.0, 2.0), (3.0, 4.0))},
            "imag_by_data": {"dsetA": ((10.0,),)},
        },
    })
    refused = _public_eval(monkeypatch, mismatched, [
        {"name": "field", "expression": "u"},
    ])
    assert refused["success"] is False
    row = refused["data"]["results"][0]
    assert row["ok"] is False and "value" not in row
    assert "getData" in mismatched.calls and "getImagData" in mismatched.calls
    _assert_worker_eval_methods_only(mismatched)

    stable = _EvalModel(behaviors={
        "EvalGlobal": global_failure,
        "Eval": {
            "complex": True,
            "data_by_data": {"dsetA": ((1.0,), (3.0,))},
            "imag_by_data": {"dsetA": ((-2.0,), (-4.0,))},
        },
    })
    accepted = _public_eval(monkeypatch, stable, [
        {"name": "field", "expression": "u"},
    ])
    assert accepted["success"] is True
    row = accepted["data"]["results"][0]
    assert row["value"] == {"real": [[1.0], [3.0]], "imag": [[-2.0], [-4.0]]}
    assert row["route"] == "results:Eval(getData)"
    assert "getData" in stable.calls and "getImagData" in stable.calls
    _assert_worker_eval_methods_only(stable)


def test_wave145d_unknown_worker_status_reaches_public_evaluate_envelope(monkeypatch):
    from comsol_mcp._domain_outcome import final_state
    from comsol_mcp._java_worker import JavaWorkerError

    unknown = JavaWorkerError("Worker result is unresolved", reply={
        "ok": False,
        "status": "UNKNOWN",
        "execution_state_unknown": True,
        "safe_retry": False,
        "failure": {"code": "EXECUTION_STATE_UNKNOWN", "execution_state_unknown": True,
                     "safe_retry": False},
    })
    model = _EvalModel(behaviors={
        "EvalGlobal": {"getReal_error": unknown},
        "Eval": {"getData_error": unknown},
    })
    envelope = _public_eval(monkeypatch, model, [
        {"name": "temperature", "expression": "T"},
    ])
    assert envelope["success"] is False
    assert not any("value" in row for row in envelope["data"].get("results", []))
    propagated = [entry for entry in _walk_mappings(envelope["data"])
                  if entry.get("status") == "UNKNOWN"
                  and entry.get("execution_state_unknown") is True]
    assert propagated, "the public tool envelope must preserve the Worker's UNKNOWN reply"
    assert any(entry.get("safe_retry") is False for entry in propagated)
    assert final_state(envelope)[0] == "unknown"
    assert envelope["data"].get("safe_retry") is False
    assert model.calls[-1] == "getReal", "no further Worker call is safe after UNKNOWN"
    _assert_worker_eval_methods_only(model)


def test_wave145d_nonfinite_numeric_components_are_not_published(monkeypatch):
    for component in ("real_by_data", "imag_by_data"):
        for invalid in (float("nan"), float("inf"), -float("inf")):
            behavior = {"complex": True, "real_by_data": {"dsetA": ((1.0,),)},
                        "imag_by_data": {"dsetA": ((2.0,),)}}
            behavior[component] = {"dsetA": ((invalid,),)}
            model = _EvalModel(behaviors={"EvalGlobal": behavior})
            envelope = _public_eval(monkeypatch, model, [
                {"name": "field", "expression": "emw.Ex"},
            ])
            assert envelope["success"] is False
            row = envelope["data"]["results"][0]
            assert row["ok"] is False and "value" not in row
            _assert_worker_eval_methods_only(model)


def test_wave145d_non_boolean_complex_status_does_not_publish_a_real_result(monkeypatch):
    for invalid in (None, "false", 1):
        with monkeypatch.context() as isolated:
            isolated.setattr(_EvalFeature, "isComplex", lambda self: invalid)
            model = _EvalModel()
            envelope = _public_eval(isolated, model, [
                {"name": "field", "expression": "T"},
            ])
            assert envelope["success"] is False
            row = envelope["data"]["results"][0]
            assert row["ok"] is False and "value" not in row
            assert "getReal" not in model.calls

    with monkeypatch.context() as isolated:
        isolated.setattr(_EvalFeature, "isComplex", None)
        model = _EvalModel()
        model.java.result_node.dataset = None
        envelope = _public_eval(isolated, model, [{"name": "field", "expression": "T"}])
        assert envelope["success"] is False
        row = envelope["data"]["results"][0]
        assert row["ok"] is False and "value" not in row
        assert "getReal" not in model.calls


def test_wave145d_feature_value_requires_a_source_guard():
    import pytest
    from comsol_mcp import _model_ops

    model = _EvalModel()
    feature = _EvalFeature(model, "EvalGlobal")
    with pytest.raises(_model_ops.EvaluationBindingError):
        _model_ops._feature_value(feature, guard=None)
    assert model.calls == []


def test_wave145d_opaque_inventory_rejects_a_later_feature_binding(monkeypatch):
    def change_binding(feature):
        feature.data = "dsetB"

    model = _EvalModel(behaviors={"EvalGlobal": {
        "complex": True, "after_real": change_binding,
    }})
    model.java.result_node.dataset = None
    envelope = _public_eval(monkeypatch, model, [{"name": "field", "expression": "emw.Ex"}])
    assert envelope["success"] is False
    row = envelope["data"]["results"][0]
    assert row["ok"] is False and "value" not in row
    assert "getImag" not in model.calls


def test_wave145d_solution_removed_between_components_is_not_published(monkeypatch):
    def remove_solution(feature):
        feature.model.solutions.clear()

    def lose_solution_readback(feature):
        def unavailable():
            raise RuntimeError("solution collection unavailable")
        feature.model.java.sol = unavailable

    for drift in (remove_solution, lose_solution_readback):
        model = _EvalModel(behaviors={"EvalGlobal": {
            "complex": True,
            "real_by_data": {"dsetA": ((1.0,),)},
            "imag_by_data": {"dsetA": ((2.0,),)},
            "after_real": drift,
        }})
        envelope = _public_eval(monkeypatch, model, [
            {"name": "field", "expression": "emw.Ex"},
        ])
        assert envelope["success"] is False
        row = envelope["data"]["results"][0]
        assert row["ok"] is False and "value" not in row
        assert "getImag" not in model.calls


def test_wave145d_initially_unreadable_solution_inventory_fails_closed(monkeypatch):
    def unavailable():
        raise RuntimeError("solution inventory unavailable")

    model = _EvalModel()
    model.java.sol = unavailable
    envelope = _public_eval(monkeypatch, model, [{"name": "field", "expression": "T"}])
    assert envelope["success"] is False
    row = envelope["data"]["results"][0]
    assert row["ok"] is False and "value" not in row
    assert not any(event[0] == "run" for event in model.trace)


def test_wave145d_geometry_dimension_discovery_uses_allowlisted_methods(monkeypatch):
    from comsol_mcp import _model_ops, _state
    from comsol_mcp._java_worker import JavaWorkerError

    monkeypatch.setattr(_state, "_read_workflow_state", lambda: {})
    calls = []

    class Node:
        geometries = ["geom1"]
        error = None

        def component(self, *args):
            calls.append("component")
            return self

        def geom(self, *args):
            calls.append("geom")
            return GeometryList() if not args else self

        def tags(self):
            calls.append("tags")
            return ["comp1"]

        def getSDim(self):
            calls.append("getSDim")
            if self.error is not None:
                raise self.error
            return 2

    class GeometryList:
        def tags(self):
            calls.append("tags")
            return node.geometries

    node = Node()
    model = type("Model", (), {"java": node})()
    assert _model_ops._get_model_dimension(model) == 2
    assert set(calls) <= {"component", "geom", "tags", "getSDim"}
    node.geometries = ["geom1", "geom2"]
    assert _model_ops._get_model_dimension(model) == 0
    node.geometries = ["geom1"]
    node.error = JavaWorkerError("unresolved", reply={"status": "UNKNOWN", "execution_state_unknown": True})
    try:
        _model_ops._get_model_dimension(model)
    except _model_ops.EvaluationStateUnknownError:
        pass
    else:
        raise AssertionError("UNKNOWN geometry readback was lost")
