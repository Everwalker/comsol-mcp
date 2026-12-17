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
    spoof_package = tmp_path / "spoof-src" / "comsol" / "model"
    spoof_package.mkdir(parents=True)
    spoof_prop_feature = spoof_package / "PropFeature.java"
    spoof_prop_feature.write_text(
        "package com.comsol.model; public interface PropFeature { double getDouble(String name); }\n",
        encoding="utf-8",
    )
    spoof_mesh_sequence = spoof_package / "MeshSequence.java"
    spoof_mesh_sequence.write_text(
        "package com.comsol.model; public interface MeshSequence { double getMeanQuality(); }\n",
        encoding="utf-8",
    )
    spoof_mesh_statistics = spoof_package / "MeshStatistics.java"
    spoof_mesh_statistics.write_text(
        "package com.comsol.model; public interface MeshStatistics { double getMeanQuality(); }\n",
        encoding="utf-8",
    )
    spoof_classes = tmp_path / "spoof-classes"
    spoof_classes.mkdir()
    spoof_compile = subprocess.run(
        [javac, "--release", "11", "-encoding", "UTF-8", "-d", str(spoof_classes),
         str(spoof_prop_feature), str(spoof_mesh_sequence), str(spoof_mesh_statistics)],
        cwd=repo, capture_output=True, text=True, timeout=120,
    )
    assert spoof_compile.returncode == 0, spoof_compile.stdout + spoof_compile.stderr
    harness = tmp_path / "Fix13bNonfiniteHarness.java"
    classes = tmp_path / "classes"
    classes.mkdir()
    harness.write_text(
        '''package comsol_mcp.worker_java;
import com.comsol.model.ModelParam;
import com.comsol.util.classes.FlStringList;
import com.comsol.util.exceptions.FlException;
import static comsol_mcp.worker_java.PersistentComsolWorker.isDeterministicParamExpressionEvaluationFailure;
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
  // The public constructor initializes Eclipse localization outside the standalone harness.
  private static class ClientError extends com.comsol.util.exceptions.CsParserException {
    ClientError() { super(""); }
    String key;
    Throwable cause;
    boolean force;
    public String getMessage() { return key; }
    public String getMessageNonStripped() { return key; }
    public Throwable getCause() { return cause; }
    public boolean isForceClose() { return force; }
    public FlStringList getMessages() { return new FlStringList(getTranslatableMessageArray()[0]); }
    public String[] getTranslatableMessageArray() {
      if ("Syntax_error_in_expression".equals(key))
        return new String[]{"表达式出现语法错误。", "#\\n", "#  - ", "表达式", "#: 1+\\n",
            "#  - ", "子表达式", "#: +\\n", "#  - ", "位置", "#: 2"};
      return new String[]{"未知模型参数。", "#\\n", "#  - ", "参数", "#: missing_var_xyz"};
    }
  }
  private static ClientError expressionError(String key, Throwable cause) throws Exception {
    Field field = Unsafe.class.getDeclaredField("theUnsafe");
    field.setAccessible(true);
    Unsafe unsafe = (Unsafe) field.get(null);
    ClientError e = (ClientError) unsafe.allocateInstance(ClientError.class);
    unsafe.putObject(e, unsafe.objectFieldOffset(Throwable.class.getDeclaredField("suppressedExceptions")),
        Collections.emptyList());
    e.key = key;
    e.cause = cause;
    return e;
  }
  private static void checkExpressions() throws Exception {
    String key = "Unknown_model_parameter";
    ClientError missing = expressionError(key, null);
    Object param = Proxy.newProxyInstance(ModelParam.class.getClassLoader(), new Class<?>[] { ModelParam.class },
        (proxy, method, args) -> { throw missing; });
    List<?> arg = List.of("missing_var_xyz");
    for (String method : List.of("evaluate", "evaluateUnit")) {
      ClientError syntax = expressionError("Syntax_error_in_expression", null);
      check(isDeterministicParamExpressionEvaluationFailure("call", method, List.of("1+"), param, syntax), method);
      // Synthetic parser wrapper. The live client delivered a single FlException.
      check(isDeterministicParamExpressionEvaluationFailure("call", method, List.of("1+"), param,
          expressionError(syntax.key, syntax)), "parser chain");
    }
    check(isDeterministicParamExpressionEvaluationFailure("call", "evaluate", arg, param, missing), key);
    ClientError forced = expressionError(key, null), suppressed = expressionError(key, null);
    forced.force = true;
    suppressed.addSuppressed(new java.io.IOException());
    ClientError cycle = expressionError(key, null);
    cycle.cause = cycle;
    Throwable deep = missing;
    for (int i=0; i<4; i++) deep = expressionError(key, deep);
    for (Throwable error : List.of(expressionError("RPC_error", null), expressionError(key + " extra", null),
        expressionError(key, expressionError("RPC_error", null)), forced, suppressed, cycle, deep,
        expressionError(key, forced), expressionError(key, suppressed), expressionError(key, new RuntimeException()),
        expressionError(key, new java.io.IOException()), expressionError(key, new java.rmi.RemoteException()),
        expressionError(key, new Error()), new RuntimeException("wrapper", missing), new SecurityException(),
        new OutOfMemoryError(), new java.io.IOException()))
      check(!isDeterministicParamExpressionEvaluationFailure("call", "evaluate", arg, param, error), "unknown error");
    for (String method : Arrays.asList(null, "set", "remove", "clear"))
      check(!isDeterministicParamExpressionEvaluationFailure("call", method, arg, param, missing), "wrong method");
    for (List<?> args : Arrays.asList(null, List.of(), List.of(""), List.of(1), List.of("x", "m")))
      check(!isDeterministicParamExpressionEvaluationFailure("call", "evaluate", args, param, missing), "wrong args");
    check(!isDeterministicParamExpressionEvaluationFailure("call", "evaluate", arg, new Object(), missing), "target");
    Object result = Proxy.newProxyInstance(ModelParam.class.getClassLoader(),
        new Class<?>[] { com.comsol.model.ResultParam.class }, (proxy, method, args) -> null);
    check(!isDeterministicParamExpressionEvaluationFailure("call", "evaluate", arg, result, missing), "result");
    check(!isDeterministicParamExpressionEvaluationFailure("other", "evaluate", arg, param, missing), "command");
  }
  public interface MutatingNumber { double set(String name, double value); }
  private static void check(boolean condition, String message) {
    if (!condition) throw new AssertionError(message);
  }
  private static void setField(Object target, String name, Object value) throws Exception {
    Field field = PersistentComsolWorker.class.getDeclaredField(name);
    field.setAccessible(true); field.set(target, value);
  }
  private static Object runWorker(Object receiver, String method, List<?> args) throws Exception {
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
    return state;
  }
  @SuppressWarnings("unchecked")
  private static Map<String,Object> failureOf(Object state) throws Exception {
    Method snapshot = state.getClass().getDeclaredMethod("snapshot"); snapshot.setAccessible(true);
    return (Map<String,Object>) ((Map<String,Object>) snapshot.invoke(state)).get("failure");
  }
  private static boolean latchedUnknown(Object state) throws Exception {
    Method unknown = state.getClass().getDeclaredMethod("executionStateUnknown");
    unknown.setAccessible(true);
    return (Boolean) unknown.invoke(state);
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
    checkExpressions();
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
    Class<?> meshSequence = Class.forName("com.comsol.model.MeshSequence");
    Class<?> meshStatistics = Class.forName("com.comsol.model.MeshStatistics");
    check(meshSequence.isInterface() && meshStatistics.isInterface(), "mesh metric interfaces are available");
    java.lang.reflect.InvocationHandler nanMetrics = (proxy, method, callArgs) ->
        method.getReturnType() == double.class ? Double.NaN : null;
    Object meshNode = Proxy.newProxyInstance(
        meshSequence.getClassLoader(), new Class<?>[] { meshSequence }, nanMetrics);
    Object statisticsNode = Proxy.newProxyInstance(
        meshStatistics.getClassLoader(), new Class<?>[] { meshStatistics }, nanMetrics);
    check(meshSequence.isInstance(meshNode) && meshStatistics.isInstance(statisticsNode),
        "legitimate nodes implement the runtime COMSOL mesh interfaces");
    check(PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Collections.emptyList(), meshNode), "MeshSequence zero-arg mean-quality signature");
    check(PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Collections.singletonList("skew"), meshNode), "MeshSequence String mean-quality signature");
    check(PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMaxVolume", Collections.emptyList(), statisticsNode), "MeshStatistics zero-arg max-volume signature");
    check(PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getVolume", Collections.singletonList("2D"), statisticsNode), "MeshStatistics String volume signature");
    check(PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMaxGrowthRate", Collections.emptyList(), meshNode), "MeshSequence zero-arg growth-rate signature");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanGrowthRate", Collections.singletonList("skew"), meshNode),
        "MeshSequence growth-rate String overload stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMaxGrowthRate", Collections.singletonList("skew"), statisticsNode),
        "MeshStatistics growth-rate String overload stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMaxDimension", Collections.singletonList("2D"), statisticsNode),
        "int-returning getMaxDimension stays outside the whitelist");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getNumElem", Collections.emptyList(), meshNode),
        "int-returning getNumElem stays outside the whitelist");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "setQualityMeasure", Collections.singletonList("skew"), statisticsNode),
        "MeshStatistics mutation stays unexempted");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "autoMeshSize", Collections.emptyList(), meshNode),
        "non-metric double getter stays outside the whitelist");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getVertex", Collections.emptyList(), meshNode),
        "array-returning getVertex stays outside the whitelist");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Arrays.asList("a", "b"), meshNode), "wrong mesh arity stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Collections.singletonList(""), meshNode), "empty mesh metric name stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Collections.singletonList(7), meshNode), "non-string mesh metric name stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "set", Arrays.asList("temperature", 1.0), meshNode), "mesh receiver setter stays unexempted");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "node.inspect", "getMeanQuality", Collections.emptyList(), meshNode), "non-call command stays closed");
    check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
        "call", "getMeanQuality", Collections.emptyList(), new Object()), "wrong mesh receiver stays closed");

    Object scalarState = runWorker(node, "getDouble", Collections.singletonList("temperature"));
    checkReadFailure(failureOf(scalarState));
    check(!latchedUnknown(scalarState), "deterministic scalar property read leaves no UNKNOWN latch");
    Object arrayState = runWorker(node, "getDoubleArray", Collections.singletonList("arrowdispl"));
    checkReadFailure(failureOf(arrayState));
    check(!latchedUnknown(arrayState), "deterministic array property read leaves no UNKNOWN latch");
    Object meshQualityState = runWorker(meshNode, "getMeanQuality", Collections.emptyList());
    checkReadFailure(failureOf(meshQualityState));
    check(!latchedUnknown(meshQualityState), "deterministic mesh metric read leaves no UNKNOWN latch");
    Object meshVolumeState = runWorker(meshNode, "getMinVolume", Collections.singletonList("2D"));
    checkReadFailure(failureOf(meshVolumeState));
    check(!latchedUnknown(meshVolumeState), "deterministic String-overload mesh read leaves no UNKNOWN latch");
    Object statisticsState = runWorker(statisticsNode, "getVolume", Collections.emptyList());
    checkReadFailure(failureOf(statisticsState));
    check(!latchedUnknown(statisticsState), "deterministic MeshStatistics read leaves no UNKNOWN latch");
    Object growthState = runWorker(meshNode, "getMaxGrowthRate", Collections.emptyList());
    checkReadFailure(failureOf(growthState));
    check(!latchedUnknown(growthState), "deterministic growth-rate read leaves no UNKNOWN latch");
    Object statisticsGrowthState = runWorker(statisticsNode, "getMeanGrowthRate", Collections.emptyList());
    checkReadFailure(failureOf(statisticsGrowthState));
    check(!latchedUnknown(statisticsGrowthState), "MeshStatistics growth-rate read leaves no UNKNOWN latch");
    Object mutatingNode = Proxy.newProxyInstance(MutatingNumber.class.getClassLoader(),
        new Class<?>[] { MutatingNumber.class },
        (proxy, method, callArgs) -> method.getReturnType() == double.class ? Double.NaN : null);
    Object mutationState = runWorker(mutatingNode, "set", Arrays.asList("temperature", 1.0));
    Map<String,Object> mutationFailure = failureOf(mutationState);
    check(Boolean.TRUE.equals(mutationFailure.get("execution_state_unknown")), "mutation stays UNKNOWN");
    check(Boolean.TRUE.equals(mutationFailure.get("post_dispatch")), "mutation keeps post-dispatch marker");
    check(Boolean.TRUE.equals(mutationFailure.get("serialization_failed")), "mutation keeps generic failure classification");
    check(latchedUnknown(mutationState), "mutation latches UNKNOWN");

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
      Object spoofState = runWorker(spoofNode, "getDouble", Collections.singletonList("temperature"));
      Map<String,Object> spoofFailure = failureOf(spoofState);
      check(Boolean.TRUE.equals(spoofFailure.get("execution_state_unknown")),
          "spoofed getter result remains UNKNOWN");
      check(Boolean.TRUE.equals(spoofFailure.get("post_dispatch")), "spoof keeps post-dispatch marker");
      check(Boolean.TRUE.equals(spoofFailure.get("serialization_failed")),
          "spoof keeps generic serialization failure classification");
      check(!spoofFailure.containsKey("non_finite_property_read"),
          "spoof does not receive the determinate property-read marker");
      check(latchedUnknown(spoofState), "spoofed getter result latches UNKNOWN");
      for (Class<?> actualMeshType : Arrays.asList(meshSequence, meshStatistics)) {
        Class<?> spoofMeshType = spoofLoader.loadClass(actualMeshType.getName());
        check(spoofMeshType != actualMeshType, "spoof mesh interface comes from a second classloader");
        Object spoofMeshNode = Proxy.newProxyInstance(spoofLoader, new Class<?>[] { spoofMeshType },
            (proxy, method, callArgs) -> method.getReturnType() == double.class ? Double.NaN : null);
        check(!actualMeshType.isInstance(spoofMeshNode), "binary-name spoof is not the runtime COMSOL interface");
        check(!PersistentComsolWorker.isDeterministicMeshMetricNumericRead(
            "call", "getMeanQuality", Collections.emptyList(), spoofMeshNode),
            "second-classloader mesh interface spoof is rejected");
        Object spoofMeshState = runWorker(spoofMeshNode, "getMeanQuality", Collections.emptyList());
        Map<String,Object> spoofMeshFailure = failureOf(spoofMeshState);
        check("NON_FINITE_JSON_VALUE".equals(spoofMeshFailure.get("code")), "spoofed mesh read keeps the non-finite code");
        check(Boolean.TRUE.equals(spoofMeshFailure.get("execution_state_unknown")),
            "spoofed mesh getter result remains UNKNOWN");
        check(Boolean.TRUE.equals(spoofMeshFailure.get("post_dispatch")), "spoofed mesh read keeps post-dispatch marker");
        check(Boolean.TRUE.equals(spoofMeshFailure.get("serialization_failed")),
            "spoofed mesh read keeps generic serialization failure classification");
        check(!spoofMeshFailure.containsKey("non_finite_property_read"),
            "spoofed mesh read does not receive the determinate property-read marker");
        check(latchedUnknown(spoofMeshState), "spoofed mesh read latches UNKNOWN");
      }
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
