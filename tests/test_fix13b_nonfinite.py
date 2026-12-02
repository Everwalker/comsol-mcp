from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from comsol_mcp._domain_outcome import record_engine_method
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g2_engine import inspect_node
from comsol_mcp._java_worker import JavaWorkerError, _structured_worker_unknown
from comsol_mcp._managed_backend import ManagedBackend


class _FakeNode:
    def __init__(self, property_name: str, value_type: str, failure: dict[str, object]) -> None:
        self.property_name = property_name
        self.value_type = value_type
        self.failure = failure

    @staticmethod
    def _record(method: str, *args: object) -> None:
        record_engine_method(method, *args, command="call", receiver="fixture-node")

    def tag(self) -> str:
        self._record("tag")
        return "fixture"

    def label(self) -> str:
        self._record("label")
        return "fixture node"

    def getType(self) -> str:
        self._record("getType")
        return "GeomFeature"

    def properties(self) -> list[str]:
        self._record("properties")
        return [self.property_name]

    def getValueType(self, name: str) -> str:
        self._record("getValueType", name)
        return self.value_type

    def getAllowedPropertyValues(self, name: str) -> None:
        self._record("getAllowedPropertyValues", name)
        return None

    def _fail(self, method: str, name: str) -> None:
        self._record(method, name)
        reply = {
            "ok": False,
            "type": "call",
            "status": "FAILED",
            "failure": dict(self.failure),
        }
        raise JavaWorkerError("fixture non-finite property read", reply=reply)

    def getDouble(self, name: str) -> float:
        self._fail("getDouble", name)
        raise AssertionError("unreachable")

    def getDoubleArray(self, name: str) -> list[float]:
        self._fail("getDoubleArray", name)
        raise AssertionError("unreachable")


class _FakeClient:
    def __init__(self, node: _FakeNode) -> None:
        self.node = node

    def model(self, _tag: str) -> _FakeNode:
        return self.node


class _FakeWorker:
    def __init__(self, node: _FakeNode) -> None:
        self._client = _FakeClient(node)

    def client(self) -> _FakeClient:
        return self._client


def _worker_nonfinite_failure(*, unknown: bool = False) -> dict[str, object]:
    failure: dict[str, object] = {
        "code": "NON_FINITE_JSON_VALUE",
        "non_finite_property_read": True,
        "execution_state_unknown": unknown,
        "post_dispatch": True,
    }
    if unknown:
        failure["serialization_failed"] = True
    return failure


def _managed_include_values_inspect(property_name: str, value_type: str,
                                    failure: dict[str, object]) -> dict[str, object]:
    node = _FakeNode(property_name, value_type, failure)
    return ManagedBackend._dispatch_with_witness(
        "node.inspect",
        lambda: inspect_node(_FakeWorker(node), "fixture", {"segments": []}, include_values=True),
        effect="inspect",
    )


@pytest.mark.parametrize(
    ("property_name", "value_type", "getter"),
    [("temperature", "Double", "getDouble"), ("arrowdispl", "DoubleArray", "getDoubleArray")],
)
def test_managed_node_inspect_include_values_is_terminal_failed_for_nonfinite_read(
    property_name: str, value_type: str, getter: str,
):
    envelope = _managed_include_values_inspect(
        property_name, value_type, _worker_nonfinite_failure(),
    )
    assert envelope["success"] is False
    assert envelope["domain_outcome"]["state"] == "failed"
    assert envelope["execution_state_unknown"] is False
    assert envelope["error"]["code"] == "API_UNSUPPORTED"
    assert envelope["dispatch_stage"] == "post_dispatch"
    witness = envelope["data"]["witness"]
    assert witness["mutation_issued"] is False
    assert witness["dispatches"][-1]["method"] == getter
    assert witness["dispatches"][-1]["args_count"] == 1
    assert witness["dispatches"][-1]["is_mutation"] is False


def test_unknown_worker_reply_is_not_downgraded_by_the_read_marker():
    with pytest.raises(ExecutionContractError) as raised:
        _managed_include_values_inspect(
            "arrowdispl", "DoubleArray", _worker_nonfinite_failure(unknown=True),
        )
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["witness"]["mutation_issued"] is False


def test_mutation_witness_blocks_the_deterministic_read_failure_exception():
    failure = ExecutionContractError(
        "API_UNSUPPORTED", "synthetic post-dispatch read marker", stage="post_dispatch",
        details={
            "non_finite_property_read": True,
            "execution_state_unknown": False,
            "post_dispatch": True,
        },
    )

    def mutated_call() -> None:
        record_engine_method("set", "temperature", 1.0, command="call", receiver="fixture-node")
        raise failure

    with pytest.raises(ExecutionContractError) as raised:
        ManagedBackend._dispatch_with_witness("node.inspect", mutated_call, effect="inspect")
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["witness"]["mutation_issued"] is True


def test_worker_nonfinite_numeric_envelopes_and_setter_unknown(tmp_path: Path):
    javac = shutil.which("javac")
    java = shutil.which("java")
    if javac is None or java is None:
        pytest.skip("NOT_RUN: Java compiler/runtime unavailable")

    comsol_root = Path(os.environ.get("COMSOL_ROOT", "/Applications/COMSOL64/Multiphysics")).expanduser()
    api_dir = comsol_root / "apiplugins"
    jars = sorted(api_dir.glob("*.jar")) if api_dir.is_dir() else []
    if not jars:
        pytest.skip("NOT_RUN: COMSOL Java API classpath unavailable")

    repo = Path(__file__).resolve().parents[1]
    worker_source = repo / "comsol_mcp" / "worker_java" / "PersistentComsolWorker.java"
    spoof_source = tmp_path / "spoof-src" / "comsol" / "model" / "PropFeature.java"
    spoof_source.parent.mkdir(parents=True)
    spoof_source.write_text(
        "package com.comsol.model; public interface PropFeature { double getDouble(String name); }\n",
        encoding="utf-8",
    )
    spoof_classes = tmp_path / "spoof-classes"
    spoof_classes.mkdir()
    spoof_compile = subprocess.run(
        [javac, "--release", "11", "-encoding", "UTF-8", "-d", str(spoof_classes), str(spoof_source)],
        cwd=repo, capture_output=True, text=True, timeout=120,
    )
    assert spoof_compile.returncode == 0, spoof_compile.stdout + spoof_compile.stderr
    harness = tmp_path / "Fix13bNonfiniteHarness.java"
    classes = tmp_path / "classes"
    classes.mkdir()
    harness.write_text(
        '''package comsol_mcp.worker_java;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;
import sun.misc.Unsafe;

public final class Fix13bNonfiniteHarness {
  public interface MutatingNumber { double set(String name, double value); }
  private static void check(boolean condition, String message) {
    if (!condition) throw new AssertionError(message);
  }
  private static void setField(Object target, String name, Object value) throws Exception {
    Field field = PersistentComsolWorker.class.getDeclaredField(name);
    field.setAccessible(true); field.set(target, value);
  }
  @SuppressWarnings("unchecked")
  private static Map<String,Object> runWorker(Object receiver, String method, List<?> args) throws Exception {
    Field unsafeField = Unsafe.class.getDeclaredField("theUnsafe");
    unsafeField.setAccessible(true);
    PersistentComsolWorker worker = (PersistentComsolWorker) ((Unsafe) unsafeField.get(null))
        .allocateInstance(PersistentComsolWorker.class);
    setField(worker, "connected", Boolean.TRUE);
    setField(worker, "generation", new AtomicLong(1L));
    Map<String,Object> handles = new HashMap<>(); handles.put("node", receiver);
    setField(worker, "handles", handles);
    Class<?> stateType = Class.forName("comsol_mcp.worker_java.PersistentComsolWorker$RequestState");
    Constructor<?> constructor = stateType.getDeclaredConstructor(String.class, String.class, String.class);
    constructor.setAccessible(true);
    Object state = constructor.newInstance("fix13b", "call", "fixture");
    Map<String,Object> request = new LinkedHashMap<>();
    request.put("type", "call"); request.put("handle", "node"); request.put("generation", 1L);
    request.put("method", method); request.put("args", args);
    Method execute = PersistentComsolWorker.class.getDeclaredMethod("execute", stateType, Map.class);
    execute.setAccessible(true); execute.invoke(worker, state, request);
    Method snapshot = stateType.getDeclaredMethod("snapshot"); snapshot.setAccessible(true);
    return (Map<String,Object>) ((Map<String,Object>) snapshot.invoke(state)).get("failure");
  }
  private static void checkReadFailure(Map<String,Object> failure) {
    check("NON_FINITE_JSON_VALUE".equals(failure.get("code")), "read failure code");
    check(Boolean.FALSE.equals(failure.get("execution_state_unknown")), "read is determinate");
    check(Boolean.TRUE.equals(failure.get("post_dispatch")), "getter was dispatched");
    check(Boolean.TRUE.equals(failure.get("non_finite_property_read")), "narrow read marker");
    check(!failure.containsKey("serialization_failed"), "no generic serialization uncertainty");
  }
  public static void main(String[] args) throws Exception {
    for (Object value : Arrays.asList(Double.NaN, Double.POSITIVE_INFINITY, Double.NEGATIVE_INFINITY,
        Arrays.asList(1.0, Double.NaN))) {
      try {
        PersistentComsolWorker.Json.write(value);
        throw new AssertionError("strict JSON writer accepted a non-finite number");
      } catch (PersistentComsolWorker.Json.NonFiniteJsonValue expected) { }
    }
    Class<?> propFeature = Class.forName("com.comsol.model.PropFeature");
    check(propFeature.isInterface(), "PropFeature interface is available");
    Object node = Proxy.newProxyInstance(propFeature.getClassLoader(), new Class<?>[] { propFeature },
        (proxy, method, callArgs) -> {
          if ("getDouble".equals(method.getName())) return Double.NaN;
          if ("getDoubleArray".equals(method.getName())) return new double[] { Double.POSITIVE_INFINITY };
          if ("getDoubleMatrix".equals(method.getName())) return new double[][] { { Double.NEGATIVE_INFINITY } };
          return null;
        });
    check(propFeature.isInstance(node), "legitimate node implements runtime COMSOL PropFeature");
    check(PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "getDouble", Collections.singletonList("temperature"), node), "scalar read signature");
    check(PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "getDoubleArray", Collections.singletonList("arrowdispl"), node), "array read signature");
    check(PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "getDoubleMatrix", Collections.singletonList("matrix"), node), "matrix read signature");
    check(!PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "set", Arrays.asList("temperature", 1.0), node), "setter is not exempt");
    check(!PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "getDouble", Arrays.asList("temperature", 1.0), node), "wrong arity stays closed");
    check(!PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
        "call", "getDouble", Collections.singletonList("temperature"), new Object()), "wrong receiver stays closed");

    checkReadFailure(runWorker(node, "getDouble", Collections.singletonList("temperature")));
    checkReadFailure(runWorker(node, "getDoubleArray", Collections.singletonList("arrowdispl")));
    Object mutatingNode = Proxy.newProxyInstance(MutatingNumber.class.getClassLoader(),
        new Class<?>[] { MutatingNumber.class },
        (proxy, method, callArgs) -> method.getReturnType() == double.class ? Double.NaN : null);
    Map<String,Object> mutationFailure = runWorker(mutatingNode, "set", Arrays.asList("temperature", 1.0));
    check(Boolean.TRUE.equals(mutationFailure.get("execution_state_unknown")), "mutation stays UNKNOWN");
    check(Boolean.TRUE.equals(mutationFailure.get("post_dispatch")), "mutation keeps post-dispatch marker");
    check(Boolean.TRUE.equals(mutationFailure.get("serialization_failed")), "mutation keeps generic failure classification");

    try (URLClassLoader spoofLoader = new URLClassLoader(
        new URL[] { Paths.get(args[0]).toUri().toURL() }, null)) {
      Class<?> spoofPropFeature = spoofLoader.loadClass("com.comsol.model.PropFeature");
      check(spoofPropFeature != propFeature, "spoof interface comes from a second classloader");
      check(spoofPropFeature.getName().equals(propFeature.getName()), "spoof has the same binary name");
      Object spoofNode = Proxy.newProxyInstance(spoofLoader, new Class<?>[] { spoofPropFeature },
          (proxy, method, callArgs) -> method.getReturnType() == double.class ? Double.NaN : null);
      check(!propFeature.isInstance(spoofNode), "binary-name spoof is not runtime COMSOL PropFeature");
      check(!PersistentComsolWorker.isDeterministicNodePropertyNumericRead(
          "call", "getDouble", Collections.singletonList("temperature"), spoofNode),
          "second-classloader interface spoof is rejected");
      Map<String,Object> spoofFailure = runWorker(
          spoofNode, "getDouble", Collections.singletonList("temperature"));
      check(Boolean.TRUE.equals(spoofFailure.get("execution_state_unknown")),
          "spoofed getter result remains UNKNOWN");
      check(Boolean.TRUE.equals(spoofFailure.get("post_dispatch")), "spoof keeps post-dispatch marker");
      check(Boolean.TRUE.equals(spoofFailure.get("serialization_failed")),
          "spoof keeps generic serialization failure classification");
      check(!spoofFailure.containsKey("non_finite_property_read"),
          "spoof does not receive the determinate property-read marker");
    }
    System.out.println("FIX13B_NONFINITE_PASS");
  }
}''',
        encoding="utf-8",
    )
    classpath = os.pathsep.join(str(path) for path in jars)
    compile_result = subprocess.run(
        [javac, "-encoding", "UTF-8", "-classpath", classpath, "-d", str(classes),
         str(worker_source), str(harness)],
        cwd=repo, capture_output=True, text=True, timeout=120,
    )
    assert compile_result.returncode == 0, compile_result.stdout + compile_result.stderr
    execution = subprocess.run(
        [java, "-cp", str(classes) + os.pathsep + classpath,
         "comsol_mcp.worker_java.Fix13bNonfiniteHarness", str(spoof_classes)],
        cwd=repo, capture_output=True, text=True, timeout=30,
    )
    assert execution.returncode == 0, execution.stdout + execution.stderr
    assert execution.stdout.strip() == "FIX13B_NONFINITE_PASS"
