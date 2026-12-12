import ast
import hashlib
import importlib.util
import itertools
import json
import re
import sys
import unittest
import uuid
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = ROOT / "comsol_mcp"
W21_SOURCE = CANDIDATE / "_w21_execution.py"
ENGINE_SOURCE = CANDIDATE / "_g2_engine.py"
DISPATCH_SOURCE = CANDIDATE / "_managed_backend.py"
DOMAIN_SOURCE = CANDIDATE / "_domain_outcome.py"
WORKER_SOURCE = CANDIDATE / "_java_worker.py"
WORKER_SOURCE = CANDIDATE / "_java_worker.py"
VIRTUAL_FILES = {}


class SyntheticExecutionContractError(Exception):
    def __init__(self, code, message, *, stage=None, details=None, safe_retry=False):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.details = dict(details or {})
        self.safe_retry = safe_retry


class SyntheticPreWriteRefusal(SyntheticExecutionContractError):
    def __init__(self, code, message, *, stage="validation", details=None, safe_retry=False):
        super().__init__(code, message, stage=stage, details=details, safe_retry=safe_retry)


class SyntheticBudget:
    def __init__(self, max_cases=1, max_wall_time_s=1):
        self.max_cases = max_cases
        self.max_wall_time_s = max_wall_time_s
        self.cases_evaluated = 0
        self.cases_failed = 0
        self.total_failures = 0

    def can_evaluate(self):
        return self.cases_evaluated < self.max_cases

    def status(self):
        return {"cases_evaluated": self.cases_evaluated, "max_cases": self.max_cases}


class SyntheticResultCache:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def compute_key(*args):
        return "synthetic-cache-key"

    def get(self, key):
        return None


class SyntheticOptimizer:
    def __init__(self, *args):
        self.history = []

    def run_bounded_search(self, grid_points, evaluate, *, stop_on_terminal_case_status):
        case = evaluate({"p": 0.5})
        return {"status": case.get("status", "COMPLETE"), "best_candidate": None}


class VirtualPath:
    def __init__(self, value):
        self.value = str(value)

    @property
    def parent(self):
        return VirtualPath(self.value.rsplit("/", 1)[0])

    def mkdir(self, **kwargs):
        return None

    def read_text(self, encoding=None):
        return VIRTUAL_FILES[self.value]

    def read_bytes(self):
        return VIRTUAL_FILES[self.value].encode("utf-8")

    def __str__(self):
        return self.value


class SyntheticArtifactStore:
    def __init__(self, root):
        self.root = root

    def resolve_safe_path(self, relative, allow_overwrite=False):
        return VirtualPath(relative)


class SyntheticInterpolation:
    def getType(self):
        return "Interpolation"

    def getString(self, name):
        assert name == "filename"
        return "synthetic-input.csv"


class SyntheticStep:
    def __init__(self, mode, error=None):
        self.mode = mode
        self.error = error

    def getType(self):
        return "Transient"

    def getString(self, name):
        if name == "useinitsol":
            return "on" if self.mode == "on" else "off"
        if name == "initstudy":
            if self.error is not None:
                raise self.error
            return "missing-study"
        raise AssertionError(name)


class SyntheticStudy:
    def __init__(self, step):
        self.step = step

    def feature(self, *args):
        return self.step if args else ["step1"]


class SyntheticModel:
    def __init__(self, source, *, export_error=None, step_mode="off", step_error=None):
        self.source = source
        self.export_error = export_error
        self.step = SyntheticStep(step_mode, step_error)

    def resetHist(self):
        return None

    def save(self, path, file_type):
        assert file_type == "java"
        VIRTUAL_FILES[str(path)] = self.source

    def func(self, tag):
        assert tag == "f"
        if self.export_error is not None:
            raise self.export_error
        return SyntheticInterpolation()

    def study(self, tag):
        assert tag == "study1"
        return SyntheticStudy(self.step)

    def sol(self, *args):
        return []


def compile_nodes(source, names, namespace):
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    selected_names = set(names)
    selected = [node for node in tree.body if getattr(node, "name", None) in selected_names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec"), namespace)


def load_worker_signals():
    """Build the Worker error classes and signal reader that the engine helper
    reaches through its package-relative import."""
    namespace: dict[str, Any] = {"Mapping": Mapping, "Any": Any, "BaseException": BaseException}
    compile_nodes(WORKER_SOURCE,
                  {"_structured_worker_unknown", "JavaWorkerError", "JavaWorkerTimeout"}, namespace)
    return namespace


def load_worker_failure_unknown(package_name):
    tree = ast.parse(ENGINE_SOURCE.read_text(encoding="utf-8"), filename=str(ENGINE_SOURCE))
    node = next(node for node in tree.body if getattr(node, "name", None) == "_worker_failure_unknown")
    # The helper reads the Worker signals through a package-relative import, so
    # the probe package must resolve _java_worker while the helper runs.
    namespace = {
        "Mapping": Mapping,
        "BaseException": BaseException,
        "__package__": package_name,
        "__name__": package_name + "._g2_engine",
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ENGINE_SOURCE), "exec"), namespace)
    return namespace["_worker_failure_unknown"]


def load_domain_outcome(package_name):
    spec = importlib.util.spec_from_file_location(package_name + "._domain_outcome", DOMAIN_SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module.__name__] = module
    spec.loader.exec_module(module)
    return module


def load_dispatcher(package_name):
    tree = ast.parse(DISPATCH_SOURCE.read_text(encoding="utf-8"), filename=str(DISPATCH_SOURCE))
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "ManagedBackend")
    function = next(node for node in owner.body
                    if isinstance(node, ast.FunctionDef) and node.name == "_dispatch_with_witness")
    function.decorator_list = []
    namespace = {
        "Any": Any,
        "Mapping": Mapping,
        "ExecutionContractError": SyntheticExecutionContractError,
        "PreWriteRefusal": SyntheticPreWriteRefusal,
        "__package__": package_name,
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(DISPATCH_SOURCE), "exec"), namespace)
    return namespace["_dispatch_with_witness"]


def raised_from(outer, inner):
    try:
        raise outer from inner
    except Exception as caught:
        return caught


def hidden_context_from_none(ordinary, hidden):
    try:
        raise hidden
    except Exception:
        try:
            raise ordinary from None
        except Exception as caught:
            return caught


def implicit_context_from_unknown(hidden):
    try:
        raise hidden
    except Exception:
        try:
            raise RuntimeError("ordinary implicit wrapper")
        except Exception as caught:
            return caught


class CacheUnknownRepairTests(unittest.TestCase):
    def setUp(self):
        VIRTUAL_FILES.clear()

    def make_harness(self, model=None):
        package_name = "_t24_cache_repair_" + uuid.uuid4().hex
        package = ModuleType(package_name)
        package.__path__ = [str(CANDIDATE)]
        sys.modules[package_name] = package
        self.addCleanup(lambda: [sys.modules.pop(name, None) for name in tuple(sys.modules)
                                 if name == package_name or name.startswith(package_name + ".")])
        domain = load_domain_outcome(package_name)
        worker_failure_unknown = load_worker_failure_unknown(package_name)
        engine_identity_calls = []

        runtime = ModuleType(package_name + "._g3_runtime")
        runtime._engine_identity = lambda worker: engine_identity_calls.append(worker) or {
            "comsol_version": "synthetic", "source": "synthetic", "channel": "fake",
        }
        java_worker = ModuleType(package_name + "._java_worker")
        java_worker.RemoteJava = type("RemoteJava", (), {})
        worker_signals = load_worker_signals()
        java_worker.JavaWorkerError = worker_signals["JavaWorkerError"]
        java_worker.JavaWorkerTimeout = worker_signals["JavaWorkerTimeout"]
        java_worker._structured_worker_unknown = worker_signals["_structured_worker_unknown"]
        worker_signals = load_worker_signals()
        java_worker.JavaWorkerError = worker_signals["JavaWorkerError"]
        java_worker.JavaWorkerTimeout = worker_signals["JavaWorkerTimeout"]
        java_worker._structured_worker_unknown = worker_signals["_structured_worker_unknown"]
        observation = ModuleType(package_name + "._observation_store")
        observation.solution_identity = lambda worker, tag, sol: {"solution": sol}
        g3_w21 = ModuleType(package_name + "._g3_w21")
        g3_w21.ResultCache = SyntheticResultCache
        g3_w21.ComputationBudget = SyntheticBudget
        g3_w21.BoundedOptimizer = SyntheticOptimizer
        validation = ModuleType(package_name + "._g3_w20_validation")
        validation.validate_solution = lambda *args, **kwargs: None
        for module in (runtime, java_worker, observation, g3_w21, validation):
            sys.modules[module.__name__] = module

        if model is None:
            model = SyntheticModel("// synthetic export\n")
        namespace = {
            "ArtifactStore": SyntheticArtifactStore,
            "BaseException": BaseException,
            "ExecutionContractError": SyntheticExecutionContractError,
            "Mapping": Mapping,
            "Path": VirtualPath,
            "PreWriteRefusal": SyntheticPreWriteRefusal,
            "_call": lambda receiver, method, *args: getattr(receiver, method)(*args),
            "_worker_failure_unknown": worker_failure_unknown,
            "bound_model": lambda worker, tag: model,
            "current_context": lambda: {
                "model_ref": {"model_tag": "synthetic-model"},
                "producer": "synthetic-producer",
                "store": object(),
            },
            "hashlib": hashlib,
            "itertools": itertools,
            "json": json,
            "re": re,
            "tag_list": list,
            "trusted_project_root": lambda worker: None,
            "uuid": uuid,
            "__package__": package_name,
            "__name__": package_name + "._w21_execution",
        }
        compile_nodes(W21_SOURCE, {
            "_exception_chain", "_exception_is_unknown", "_execution_is_unknown", "digest", "require",
            "_checked_cache_value", "exported_input_identity", "model_identity", "execute_case",
            "_case_retry_limit", "_dispatch_case", "op_study_sweep_manage", "op_optimization_bounded_run",
        }, namespace)
        namespace["validate_parameters"] = lambda *args, **kwargs: None
        namespace["validate_definition"] = lambda *args, **kwargs: None
        namespace["apply_parameters"] = lambda *args, **kwargs: None
        namespace["persist"] = lambda *args, **kwargs: None
        namespace["key_for"] = lambda *args, **kwargs: "synthetic-result-key"
        dispatcher = load_dispatcher(package_name)
        return namespace, domain, dispatcher, engine_identity_calls

    def identity(self, module):
        return module["model_identity"](
            object(), "model1", [], {"input_artifacts": []}, "study1"
        )

    def test_classifier_uses_structured_signals_explicit_causes_and_legacy_codes(self):
        module, _, _, _ = self.make_harness()
        cases = [
            SyntheticExecutionContractError(
                "API_UNSUPPORTED", "safe outer text", details={"execution_state_unknown": True}
            ),
            SyntheticExecutionContractError("ENGINE_UNRESPONSIVE", "synthetic engine failure"),
            SyntheticExecutionContractError("WORKER_TIMEOUT", "synthetic Worker timeout"),
            SyntheticExecutionContractError("EXECUTION_STATE_UNKNOWN", "synthetic explicit unknown"),
            raised_from(
                SyntheticExecutionContractError("API_UNSUPPORTED", "outer wrapper"),
                SyntheticExecutionContractError(
                    "API_UNSUPPORTED", "inner wrapper", details={"execution_state_unknown": True}
                ),
            ),
            raised_from(
                SyntheticExecutionContractError("API_UNSUPPORTED", "outer wrapper"),
                SyntheticExecutionContractError("WORKER_TIMEOUT", "nested timeout"),
            ),
        ]
        for error in cases:
            with self.subTest(code=error.code, cause=error.__cause__ is not None):
                self.assertTrue(module["_exception_is_unknown"](error))

        cycle = RuntimeError("synthetic cause cycle")
        cycle.__cause__ = cycle
        self.assertFalse(module["_exception_is_unknown"](cycle))

    def test_from_none_ordinary_exception_does_not_inherit_hidden_unknown_context(self):
        module, _, _, _ = self.make_harness()
        hidden = SyntheticExecutionContractError(
            "API_UNSUPPORTED", "hidden", details={"execution_state_unknown": True}
        )
        ordinary = hidden_context_from_none(RuntimeError("ordinary failure"), hidden)
        self.assertIs(ordinary.__context__, hidden)
        self.assertTrue(ordinary.__suppress_context__)
        self.assertFalse(module["_exception_is_unknown"](ordinary))
        implicit = implicit_context_from_unknown(hidden)
        self.assertIs(implicit.__context__, hidden)
        self.assertFalse(implicit.__suppress_context__)
        self.assertFalse(module["_exception_is_unknown"](implicit))

    def test_both_cache_identity_fallbacks_bare_raise_confirmed_unknowns(self):
        source = 'model.func("f").set("filename", "synthetic-input.csv");'
        errors = (
            SyntheticExecutionContractError(
                "API_UNSUPPORTED", "synthetic structured unknown",
                details={"execution_state_unknown": True},
            ),
            SyntheticExecutionContractError("ENGINE_UNRESPONSIVE", "synthetic engine failure"),
            SyntheticExecutionContractError("WORKER_TIMEOUT", "synthetic Worker timeout"),
        )
        for location in ("export", "initial"):
            for error in errors:
                with self.subTest(location=location, code=error.code):
                    if location == "export":
                        model = SyntheticModel(source, export_error=error)
                        module, _, _, engine_calls = self.make_harness(model)
                        operation = lambda: module["exported_input_identity"](source, model)
                    else:
                        model = SyntheticModel(
                            "// synthetic export\n", step_mode="on", step_error=error
                        )
                        module, _, _, engine_calls = self.make_harness(model)
                        operation = lambda: self.identity(module)
                    with self.assertRaises(SyntheticExecutionContractError) as caught:
                        operation()
                    self.assertIs(caught.exception, error)
                    self.assertEqual(engine_calls, [])

    def test_ordinary_cache_failures_keep_both_nonreusable_fallbacks(self):
        hidden = SyntheticExecutionContractError(
            "API_UNSUPPORTED", "hidden prior unknown", details={"execution_state_unknown": True}
        )
        ordinary = hidden_context_from_none(RuntimeError("ordinary input failure"), hidden)
        source = 'model.func("f").set("filename", "synthetic-input.csv");'
        model = SyntheticModel(source, export_error=ordinary)
        module, _, _, _ = self.make_harness(model)
        transformed, bindings = module["exported_input_identity"](source, model)
        self.assertEqual(transformed, source)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(set(bindings[0]), {"unresolved_import"})

        model = SyntheticModel("// synthetic export\n", step_mode="on", step_error=ordinary)
        module, _, _, engine_calls = self.make_harness(model)
        identity = self.identity(module)
        self.assertTrue(identity["cache_policy"].startswith("BYPASS_UNRESOLVED_INITIAL_DEPENDENCY: "))
        self.assertEqual(set(identity["initial_sources"][0]), {"non_reusable_request"})
        self.assertEqual(len(engine_calls), 1)

    def test_optimizer_keeps_nested_unknown_as_unknown_without_cause_details(self):
        module, _, _, _ = self.make_harness()
        inner = SyntheticExecutionContractError(
            "API_UNSUPPORTED", "SENSITIVE_SYNTHETIC_CAUSE_MESSAGE",
            details={"execution_state_unknown": True, "private": "SENSITIVE_SYNTHETIC_DETAIL"},
        )
        outer = raised_from(
            SyntheticExecutionContractError("API_UNSUPPORTED", "safe optimizer wrapper"), inner
        )
        module["execute_case"] = lambda *args, **kwargs: (_ for _ in ()).throw(outer)
        result = module["op_optimization_bounded_run"](object(), "model1", {
            "definition": {"units": {"p": "1"}},
            "study": "study1",
            "parameter_bounds": {"p": [0.0, 1.0]},
            "objective_name": "synthetic_objective",
            "constraints": [{}],
            "max_cases": 1,
            "max_wall_time_s": 1,
        })
        self.assertEqual(result["status"], "EXECUTION_STATE_UNKNOWN")
        self.assertEqual(result["completion_status"], "EXECUTION_STATE_UNKNOWN")
        self.assertEqual(result["stopped_case"]["status"], "UNKNOWN")
        self.assertNotIn("cause_chain", result["stopped_case"])
        rendered = json.dumps(result, sort_keys=True)
        self.assertNotIn("SENSITIVE_SYNTHETIC_CAUSE_MESSAGE", rendered)
        self.assertNotIn("SENSITIVE_SYNTHETIC_DETAIL", rendered)

    def test_sweep_uses_existing_managed_dispatcher_classification_without_detail_leak(self):
        module, domain, dispatcher, _ = self.make_harness()
        module["model_identity"] = lambda *args, **kwargs: {
            "engine": {"comsol_version": "synthetic"},
            "cache_policy": "REUSE_VERIFIED_CONFIGURATION",
        }
        inner = SyntheticExecutionContractError(
            "API_UNSUPPORTED", "SENSITIVE_SYNTHETIC_CAUSE_MESSAGE",
            details={"execution_state_unknown": True, "private": "SENSITIVE_SYNTHETIC_DETAIL"},
        )
        outer = raised_from(
            SyntheticExecutionContractError("API_UNSUPPORTED", "safe case wrapper"), inner
        )
        module["apply_parameters"] = lambda *args, **kwargs: (_ for _ in ()).throw(outer)
        sweep = module["op_study_sweep_manage"](object(), "model1", {
            "action": "run",
            "definition": {"units": {"p": "1"}, "parameters": {"p": [0.0, 1.0]}},
            "study": "study1",
            "max_cases": 2,
            "max_wall_time_s": 1,
        })
        self.assertEqual(sweep["status"], "EXECUTION_STATE_UNKNOWN")
        self.assertTrue(sweep["execution_state_unknown"])
        self.assertEqual(len(sweep["cases"]), 1)
        self.assertEqual(sweep["cases"][0]["status"], "UNKNOWN")
        self.assertNotIn("cause_chain", sweep["cases"][0])
        self.assertNotIn("details", sweep["cases"][0])

        public_sweep = dispatcher("study.sweep_manage", lambda: sweep, effect="compute")
        self.assertEqual(domain.classify_envelope(public_sweep).state, "unknown")
        self.assertTrue(public_sweep["execution_state_unknown"])
        rendered = json.dumps(public_sweep, sort_keys=True)
        self.assertNotIn("SENSITIVE_SYNTHETIC_CAUSE_MESSAGE", rendered)
        self.assertNotIn("SENSITIVE_SYNTHETIC_DETAIL", rendered)


class StudyStepCacheTests(unittest.TestCase):
    """Real W21 and observation code with an in-memory model and export."""

    def setUp(self):
        from comsol_mcp import _w21_execution as execution
        from comsol_mcp._observation_store import observation_context

        self.assertEqual(Path(execution.__file__).resolve(), W21_SOURCE.resolve())
        self.execution = execution
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(observation_context(Mock(), {"model_tag": "m"}, 1, "producer", "project"))
        stack.enter_context(patch.object(execution, "ArtifactStore", SyntheticArtifactStore))
        self.addCleanup(VIRTUAL_FILES.clear)
        self.param, self.time = Mock(), Mock()
        self.param.getType.return_value = "Parametric"
        self.param.properties.return_value = ["pname", "plistarr"]
        self.param.getString.side_effect = self.unknown()
        self.time.getType.return_value = "Transient"
        self.time.getString.side_effect = {"useinitsol": "on", "initstudy": "source"}.__getitem__
        steps = {"param": self.param, "time": self.time}
        study = SimpleNamespace(feature=lambda *args: steps[args[0]] if args else SimpleNamespace(tags=lambda: list(steps)))
        source = SimpleNamespace(getLastComputationDate=lambda: 42, getLastComputationVersion=lambda: "test")
        solution = SimpleNamespace(study=lambda: "source", getPVals=lambda: [0.0, 0.125])
        model = SyntheticModel("// in-memory export")
        self.model, self.source = model, source
        model.study = {"std1": study, "source": source}.__getitem__
        model.sol = lambda *args: solution if args else SimpleNamespace(tags=lambda: ["sol2"])
        self.version = Mock(return_value="test")
        self.worker = SimpleNamespace(project_root=ROOT, client=lambda: SimpleNamespace(
            model=lambda tag: model, getComsolVersion=self.version))

    @staticmethod
    def unknown():
        from comsol_mcp._execution_contract import ExecutionContractError
        return ExecutionContractError("ENGINE_CALL_FAILED", "Unknown_property",
                                      details={"execution_state_unknown": True})

    def identity(self):
        return self.execution.model_identity(self.worker, "m", [], {}, "std1")

    def test_missing_parametric_key_bypasses_but_checks_next_source(self):
        first, second = self.identity(), self.identity()
        self.param.getString.assert_not_called()
        self.time.properties.assert_not_called()
        self.assertTrue(first["cache_policy"].startswith("BYPASS_UNRESOLVED_INITIAL_DEPENDENCY: "))
        self.assertEqual(first["initial_sources"][0], {
            "study": "source", "solution": "sol2", "computation_date": 42,
            "computation_version": "test", "times": [0.0, 0.125]})
        self.assertIn("non_reusable_request", first["initial_sources"][-1])
        self.assertNotEqual(self.execution.digest(first), self.execution.digest(second))

    def test_present_key_and_other_step_types_keep_source_readback(self):
        self.param.properties.return_value = ["pname", "useinitsol"]
        self.param.getString.side_effect = self.time.getString.side_effect
        self.time.getString.side_effect = lambda name: "off"
        for kind in ("Parametric", "Transient"):
            self.param.reset_mock()
            self.param.getType.return_value = kind
            result = self.identity()
            self.assertEqual(self.param.getString.call_args_list, [call("useinitsol"), call("initstudy")])
            self.assertEqual(result["initial_sources"][0]["solution"], "sol2")
            self.assertEqual(result["cache_policy"], "REUSE_VERIFIED_CONFIGURATION")

    def test_ambiguous_metadata_never_authorizes_reuse_or_hides_a_source(self):
        self.param.getString.side_effect = self.time.getString.side_effect
        self.time.getString.side_effect = lambda name: "off"
        for names in (None, [], "pname", [None], ["pname", ""], ["useinitsol", None], ["pname", "pname"]):
            with self.subTest(names=names):
                self.param.properties.return_value = names
                result = self.identity()
                self.assertTrue(result["cache_policy"].startswith("BYPASS_"))
                self.assertEqual(result["initial_sources"][0]["solution"], "sol2")

    def test_first_unknown_stops_before_further_step_or_engine_reads(self):
        self.param.properties.return_value = ["useinitsol"]
        for method in ("getType", "properties", "getString"):
            with self.subTest(method=method):
                error = self.unknown()
                target = getattr(self.param, method)
                target.side_effect = error
                self.param.reset_mock()
                with self.assertRaises(type(error)) as raised:
                    self.identity()
                self.assertIs(raised.exception, error)
                self.assertEqual(self.param.method_calls[-1][0], method)
                self.time.getType.assert_not_called()
                self.version.assert_not_called()
                target.side_effect = None

    def test_structured_unknown_result_never_falls_through_to_source_or_version(self):
        from comsol_mcp._execution_contract import ExecutionContractError
        self.param.getString.side_effect = None
        self.param.getString.return_value = "off"
        self.param.properties.return_value = ["useinitsol"]
        for method in ("getType", "properties", "getString"):
            with self.subTest(method=method), patch.object(
                    self.param, method, return_value={"failure": {"execution_state_unknown": True}}):
                with self.assertRaises(ExecutionContractError) as raised:
                    self.identity()
                self.assertEqual(raised.exception.code, "EXECUTION_STATE_UNKNOWN")
                self.time.getType.assert_not_called()
                self.version.assert_not_called()

    def dispatch_case(self):
        from comsol_mcp import _g3_w21, _g3_w20_validation
        with patch.object(_g3_w21, "ResultCache") as cache, patch.object(
                _g3_w20_validation, "validate_solution", return_value={"numerical_verification_status": "PASS"}), \
                patch.multiple(self.execution, validate_parameters=Mock(), apply_parameters=Mock(return_value={}),
                               study_run=Mock(return_value={"status": "APPLIED"}),
                               result_at_points=Mock(return_value={"status": "PASS", "dataset": "dset1"}),
                               stored_times=Mock(return_value=([0.0], {})), register_observation=Mock(return_value={}),
                               extract_metrics=Mock(return_value={})):
            cache.return_value.get.return_value = None
            self.cache, self.write, self.solve = cache, self.execution.apply_parameters, self.execution.study_run
            self.param.getString.side_effect = lambda name: "off"
            return self.execution.execute_case(self.worker, "m", "std1", {
                "units": {"p": "m"}, "sample": {}, "times": [0.0], "validation": {}, "metrics": {},
            }, {"p": 1.0}, _g3_w21.ComputationBudget(), "case-1")

    def test_bypass_blocks_cache_lookup_and_publication(self):
        for dependency in ("parametric", "import", "source_version"):
            for before, after in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(dependency=dependency, before=before, after=after), \
                        patch.object(self.execution, "Path", VirtualPath), \
                        patch.object(VirtualPath, "read_bytes", side_effect=[
                            b"payload" if ok else OSError("unreadable export") for ok in (before, after)
                        ]) as read:
                    self.model.source = ('model.func("f").set("filename", "export.csv");'
                                         if dependency == "import" else "// in-memory export")
                    self.param.properties.side_effect = [
                        ["pname"] if dependency == "parametric" and not ok else ["useinitsol"]
                        for ok in (before, after)]
                    self.source.getLastComputationVersion = Mock(side_effect=[
                        "" if dependency == "source_version" and not ok else "test" for ok in (before, after)])
                    data = self.dispatch_case()
                    self.assertEqual(data["status"], "COMPLETED")
                    self.solve.assert_called_once()
                    self.assertEqual(read.call_count, 2 if dependency == "import" else 0)
                    self.assertEqual(self.source.getLastComputationVersion.call_count, 2)
                    cache = self.cache.return_value
                    self.assertEqual((cache.get.call_count, cache.store.call_count,
                                      data["cache_policy"].startswith("BYPASS_")),
                                     (int(before), int(before and after), not (before and after)))

    def test_unknown_intermediate_stops_dispatch_immediately(self):
        from comsol_mcp import _g2_engine, _g3_common
        from comsol_mcp._execution_contract import ExecutionContractError
        self.param.properties.return_value = ["useinitsol"]
        self.model.source = 'model.func("f").set("filename", "export.csv");'
        VIRTUAL_FILES["export.csv"] = "payload"
        original = self.execution._call
        # The source identity re-resolves sol and study. Guard both passes and
        # each getter, before the next call can overwrite the unknown result.
        for method, index in (("model", 1), ("model", 2), ("resetHist", 1), ("save", 1),
                              ("func", 1), ("getType", 1),
                              ("getString", 1), ("study", 1), ("feature", 1), ("tags", 1),
                              ("feature", 2), ("sol", 1), ("tags", 2), ("sol", 2), ("study", 2),
                              ("sol", 3), ("study", 3), ("study", 4), ("getLastComputationDate", 1),
                              ("getLastComputationVersion", 1), ("getPVals", 1)):
            self.version.reset_mock()
            calls = []

            def inject(node, name, *args):
                calls.append(name)
                if name == method and calls.count(name) == index:
                    return {"failure": {"execution_state_unknown": True}}
                return original(node, name, *args)

            client = self.worker.client()
            with self.subTest(method=method, index=index), patch.object(self.execution, "Path", VirtualPath), \
                    patch.object(self.worker, "client", return_value=SimpleNamespace(
                        model=lambda tag: inject(client, "model", tag), getComsolVersion=self.version)), \
                    patch.object(self.execution, "_call", inject), patch.object(_g2_engine, "_call", inject), \
                    patch.object(_g3_common, "_call", inject):
                with self.assertRaises(ExecutionContractError) as raised:
                    self.dispatch_case()
                self.assertEqual(raised.exception.code, "EXECUTION_STATE_UNKNOWN")
                self.assertEqual((calls[-1], calls.count(method)), (method, index))
                self.version.assert_not_called()
                self.write.assert_not_called()
                self.solve.assert_not_called()
                self.assertEqual(self.cache.mock_calls, [])

    def test_incomplete_or_mismatched_source_identity_is_not_reusable(self):
        from comsol_mcp import _observation_store
        self.param.properties.return_value = ["useinitsol"]
        valid = {"study": "source", "solution": "sol2", "computation_date": 42,
                 "computation_version": "test", "times": [0.0, 0.125]}
        missing = [{k: v for k, v in valid.items() if k != field} for field in valid]
        invalid = [dict(valid, **change) for change in (
            {"study": "other"}, {"solution": "sol3"}, {"computation_date": 0},
            {"computation_date": None}, {"computation_version": " "}, {"times": []},
            {"times": [True]}, {"times": [float("nan")]}, {"times": None})]
        for identity in missing + invalid:
            with self.subTest(identity=identity), patch.object(
                    _observation_store, "solution_identity", return_value=identity):
                data = self.dispatch_case()
                self.assertEqual(data["status"], "COMPLETED")
                self.assertTrue(data["cache_policy"].startswith("BYPASS_UNRESOLVED_INITIAL_DEPENDENCY"))
                self.cache.return_value.get.assert_not_called()
                self.cache.return_value.store.assert_not_called()

    def test_empty_live_import_binding_is_not_reusable(self):
        self.param.properties.return_value = ["useinitsol"]
        self.model.source = 'model.func("f").set("filename", "export.csv");'
        VIRTUAL_FILES["export.csv"] = "payload"
        with patch.object(self.execution, "Path", VirtualPath), \
                patch.object(SyntheticInterpolation, "getString", return_value=""):
            data = self.dispatch_case()
        self.assertEqual(data["status"], "COMPLETED")
        self.cache.return_value.get.assert_not_called()
        self.cache.return_value.store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
