# `comsol-mcp` Operations & Payload Cheatsheet (`v0.4.0`)

Use `operation_describe(operation_id)` whenever unsure of optional fields. All control-plane and catalog operations can be invoked via `operation_call(operation_id, arguments)` (and many are exposed directly as tools under the default `full` profile).

---

## 1. Preflight & Diagnostics (Read-Only)

- `server_info()` -> check `code_identity` and connection state. Add `compute_target` at the top level on unified calls.
- `operation_call("runtime.discover", {})` -> discovers COMSOL installations (`status = "OBSERVED"`).
- `operation_call("runtime.doctor", {"runtime_id": "<id>"})` -> checks `COMSOL_ROOT`, JDK 11 for 6.4 or 21 for 2027 (`java` + `javac`), `COMSOL_PROJECT_ROOT`, `COMSOL_SERVER_MCP_HOME` (`PASS_STATIC`).
- `operation_call("runtime.inspect", {"runtime_id": "<id>"})`
- `operation_call("runtime.compatibility_report", {"runtime_ids": ["<id>"], "requirements": {...}})`

---

## 2. Project & Session Lifecycle

- **`project.create`** (`STATE_WRITE`)
  ```json
  {
    "idempotency_key": "proj-001",
    "label": "heat-sink-study",
    "workspace": {"root": "heat-sink-study"},
    "policy": {
      "permissions": ["inspect", "project_write", "compute", "host_control"]
    }
  }
  ```
- **`session.start`** (`HOST_CONTROL`)
  - Required: `project_id`, `idempotency_key`, `runtime_id`
  - Optional: `options`, `resources`
- **`session.connect`** (`STATE_WRITE`)
  - Required: `project_id`, `idempotency_key`, `runtime_id`, `endpoint`
  - Optional: `session_id`, `credentials_ref`
- **`session.disconnect`** (`STATE_WRITE`)
  - Required: `project_id`, `idempotency_key`, `session_id`
  - Set `"retire_worker": true` to cleanly terminate and reap this daemon's worker subprocess (requires verifiable worker birth/quiescence fence; does not stop COMSOL Server).
- **`session.stop`** (`HOST_CONTROL`)
  - Required: `project_id`, `idempotency_key`, `session_id`, `authorization_ref`
  - Confirm `exit_confirmed=true`, `child_reaped=true`, `listener_absent=true`.

---

## 3. Artifacts & Models

- **`artifact.register`** (`FILE_WRITE`)
  - Required: `project_id`, `idempotency_key`, `path` (inside project dir), `role` (e.g., `"model"`), `classification` (e.g., `"project_local"`)
  - Important: `project_id` and `idempotency_key` in `arguments` MUST match outer `execution` if `execution` is provided.
- **`model.create`** (`WRITE`)
  - Required: `project_id`, `idempotency_key`, `session_id`, `label` (optional `dimension`)
- **`model.load`** (`WRITE`)
  - Uses the registered `artifact_id` for existing `.mph` files.
- **`model.inspect`** (`READ`)
  - Refreshes and inspects model state (call to reconcile after a deterministic `EVALUATE` failure sets `dirty=true`).
- **`model.save`** (`FILE_WRITE`)
  - Ensure the parent directory of the save path already exists inside the authorized project directory (`INVALID_DESTINATION` otherwise).

---

## 4. `NodePath`, `PropertySet`, and `TypedValue` (`node.property_set`)

- **`node.property_schema`**: Required `project_id`, `session_id`, `model_ref`, `path` (`NodePath`), optional `name`.
- **`node.property_set`**: Required `project_id`, `session_id`, `model_ref`, `expected_revision`, `idempotency_key`, `path` (`NodePath`), `properties` (`PropertySet`).

**Exact `NodePath` shape** (each segment has EITHER `collection`+`tag` OR `accessor`):
```json
{
  "segments": [
    {"collection": "component", "tag": "comp1"},
    {"collection": "physics", "tag": "ht"},
    {"collection": "feature", "tag": "temp1"}
  ]
}
```

**Exact `PropertySet` + `TypedValue` shape**:
```json
[
  {
    "name": "T0",
    "value": {
      "kind": "expression",
      "shape": [],
      "data": "350[K]",
      "unit": "K"
    }
  },
  {
    "name": "enableFlag",
    "value": {
      "kind": "boolean",
      "shape": [],
      "data": true,
      "unit": null
    }
  }
]
```
Allowed `kind` values: `"boolean"`, `"int32"`, `"int64"`, `"float64"`, `"string"`, `"expression"`, `"complex128"`. Non-`expression`/`string` kinds accept only `unit: null` (or omit `unit`).

---

## 5. Validation Operations (`EVALUATE`)

- **`validate.expressions`**
  - Required: `project_id`, `session_id`, `model_ref`, `idempotency_key`, `expressions` (array of objects), `context` (object)
  - Outcomes: `PASS` / `FAIL` (deterministic syntax, unit, or missing-symbol error) / `UNVERIFIED`.
- **`validate.boundary_conditions`**
  - Required: `project_id`, `session_id`, `model_ref`, `idempotency_key` (optional `scope` as `NodePath`, `rules` as array of strings)
  - Note: `physical_validation_status` remains `UNVERIFIED` until checked against engineering/physical benchmarks.

---

## 6. Recovery on Timeout or `EXECUTION_STATE_UNKNOWN`

1. **`job.status`**: `{"job_id": "<job_id>"}`
2. **`job.reconcile`**: `{"job_id": "<job_id>"}`
3. **`session.recover`**: `{"project_id": "<project_id>", "idempotency_key": "<new_key>", "session_id": "<session_id>"}` (optional `recovery_policy`)

Never replay an unverified mutating/solve operation before reconciling!

---

## 7. Java Workflow & Desktop Handoff

- **Project Java**: `code.describe_java` (`project_id`, `source_artifact`) -> `code.compile_java` (`project_id`, `idempotency_key`, `runtime_id`, `source_artifact`, `entrypoint`) -> `code.execute_java` (`project_id`, `session_id`, `model_ref`, `expected_revision`, `idempotency_key`, `source_artifact`, `entrypoint`, `arguments`, `mode`, optional `timeout_s`, `invariants`).
- **Desktop Inspection**: `desktop.show_model` (`project_id`, `idempotency_key`, `window_ref`, `model_ref`) or explicit Save As -> clean session stop -> same-version COMSOL Desktop open.
