import com.comsol.util.exceptions.FlException;
import comsol_mcp.worker_java.PersistentComsolWorker;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** No engine or Worker constructor: test the actual reflective discovery boundary. */
public class PersistentComsolWorkerCollectionProbeHarness {
  public static class Node {
    private final int mode;
    Node(int mode) { this.mode = mode; }
    public Object geom() throws Exception {
      switch (mode) {
        case 0: throw new FlException("This_method_is_not_allowed_in_this_context");
        case 1: throw new FlException("Entity_has_no_selection");
        case 2: throw new FlException("Unexpected_broken_handle");
        case 3: throw new IllegalStateException("Entity_has_no_selection");
        case 4: throw new NoSuchMethodException("accessor implementation failed");
        case 5: return null;
        default: return new Container();
      }
    }
  }
  public static class AbsentNode { }
  public static class Container {
    public String[] tags() { return new String[]{"g1"}; }
    public Object get(String tag) { return new Object(); }
  }

  public static void main(String[] args) throws Exception {
    Class<?> unsafeType = Class.forName("sun.misc.Unsafe");
    Field field = unsafeType.getDeclaredField("theUnsafe");
    field.setAccessible(true);
    Object worker = unsafeType.getMethod("allocateInstance", Class.class)
        .invoke(field.get(null), PersistentComsolWorker.class);
    Method probe = PersistentComsolWorker.class.getDeclaredMethod(
        "probeChildren", Object.class, List.class, List.class);
    probe.setAccessible(true);
    Map<String, Object> spec = new HashMap<>();
    spec.put("collection", "geom");
    spec.put("method", "geom");
    for (int mode = 0; mode <= 6; mode++) {
      List<Object> errors = new ArrayList<>();
      List<?> rows = (List<?>) probe.invoke(worker, new Node(mode), Arrays.asList(spec), errors);
      int expectedErrors = mode >= 2 && mode <= 5 ? 1 : 0;
      int expectedRows = mode == 6 ? 1 : 0;
      if (errors.size() != expectedErrors || rows.size() != expectedRows)
        throw new AssertionError("mode=" + mode + " rows=" + rows + " errors=" + errors);
    }
    List<Object> errors = new ArrayList<>();
    List<?> rows = (List<?>) probe.invoke(worker, new AbsentNode(), Collections.singletonList(spec), errors);
    if (!rows.isEmpty() || !errors.isEmpty()) throw new AssertionError("absent accessor was not ignored");
  }
}
