---
name: comsol-mcp
description: Use when operating COMSOL Multiphysics through the comsol-mcp server, debugging COMSOL MCP tool failures or unknown execution states, or encountering missing COMSOL MCP capabilities during daily simulation work.
---

# COMSOL MCP Companion Guide

## Overview & Core Principles

`comsol-mcp` (`v0.4.0`) is a governed server-first MCP bridge to COMSOL Multiphysics (275 catalog operations / 116 default `full` direct tools).

**Core rules:**
1. **Never guess schemas** — inspect unfamiliar operations with `operation_describe(operation_id)` first.
2. **Never replay uncertain mutations** — reconcile `EXECUTION_STATE_UNKNOWN` / timeouts before retrying.
3. **Always log MCP errors and capability gaps** — capture structured diagnostics for future MCP optimization.

---

## Select the session before acting

If `compute_overview` is available, use it for the intended targets. Unified tools accept a top-level `compute_target` of `mac64`, `win64` or `win2027` where available. Check the configured default. Keep the target with every project, session, model and job. Set it explicitly on reconnect, cancel, disconnect and stop. Standalone tools omit this field.

For interactive 2027 work, call `native_session` with `{"action":"start"}`, verify READY and keep the instance ID. Read `native_get_agent_instructions` before sending trusted code to `native_java_shell`. Native and managed sessions have separate models. Verify saved work before any explicit discard. Use managed jobs for durable execution. On a paired Mac, `project_transfer` copies a file, then the destination must register it before loading.

## Preflight & Discovery (Read-Only)

Run these read-only checks before launching COMSOL (consumes no COMSOL license seat):

1. Call `server_info` to verify the selected node and `code_identity`.
2. Call `operation_call("runtime.discover", {})` to detect local COMSOL installations.
3. Call `operation_call("runtime.doctor", {"runtime_id": "<selected id>"})` and confirm `PASS_STATIC` (checks `COMSOL_ROOT`, full JDK 11 for 6.4 or 21 for 2027, `COMSOL_PROJECT_ROOT`, `COMSOL_SERVER_MCP_HOME`).

> Note: `runtime.discover`, `runtime.inspect`, `runtime.doctor`, and `runtime.compatibility_report` are control-plane operation IDs invoked via `operation_call` (or `registry_call`), not standalone direct tools.

**Tool & Documentation Discovery:**
- Search operations with `registry_search` / `registry_list` and inspect exact parameters with `operation_describe(operation_id)`.
- When COMSOL Java API methods, physics feature tags, or property names are unclear, consult the offline COMSOL knowledge base (`comsol-local-kb` skill or `comsol_kb` MCP if available) rather than guessing.

---

## Standard Managed Workflow

1. **Project & Session Setup**:
   - `project.create` (grant only needed permissions: `inspect`, `project_write`, `compute`, `host_control`)
   - `session.start` -> `session.connect`
2. **Create or Load Model**:
   - New model: `model.create`.
   - Existing `.mph`: place the file inside the authorized `COMSOL_PROJECT_ROOT` project directory, call `artifact.register(role="model", classification="project_local")` (ensure `project_id` and `idempotency_key` in arguments match outer `execution` if supplied), then call `model.load` with the returned `artifact_id`.
3. **Track Model State**:
   - Carry the latest `model_ref` and `expected_revision` across every mutating call.
4. **Property Updates (`node.property_set`)**:
   - Use `NodePath` (`{"segments": [...]}`) and `PropertySet` (an array of `{"name": ..., "value": TypedValue}` objects), NOT raw JSON arrays/strings.
   - `TypedValue` requires `{"kind": <boolean|int32|int64|float64|string|expression|complex128>, "shape": [...], "data": ...}`; `unit` is allowed as a string/null only on `expression` or `string` (must be `null` or omitted on numeric/boolean kinds). See [references/operations-cheatsheet.md](references/operations-cheatsheet.md).
5. **Saving Models (`model.save`)**:
   - Ensure the destination parent directory already exists inside the project directory before saving (otherwise `INVALID_DESTINATION` is returned).
6. **Validation & Dirty-State Reconciliation**:
   - `validate.expressions` and `validate.boundary_conditions` return `PASS`, `FAIL`, or `UNVERIFIED` (`physical_validation_status` stays `UNVERIFIED` until verified against physical criteria).
   - Because `EVALUATE` operations may use ephemeral nodes, if an `EVALUATE` call fails deterministically (`execution_state_unknown=false`) and reports `dirty=true`, call `model.inspect` (refreshing state) before continuing.
7. **Java Escape Hatch (`code.*`)**:
   - Store `.java` files inside the authorized project directory and run `code.describe_java` -> `code.compile_java` -> `code.execute_java`.
   - Whenever Java or manual GUI steps are required only because `comsol-mcp` lacks a native operation or property support, **log it as a capability gap** (see below).
8. **Desktop Handoff**:
   - Use `desktop.show_model` / explicit Save As -> clean session close -> same-version COMSOL Desktop reopen when visual inspection is needed.
9. **Clean Shutdown (Mandatory)**:
   - Call `session.disconnect(retire_worker=True)` -> `session.stop(authorization_ref="...")`.
   - Verify `exit_confirmed=true`, `child_reaped=true`, and `listener_absent=true`. Closing the host stdin does NOT stop a managed COMSOL Server.

---

## Critical Safety Rule: `EXECUTION_STATE_UNKNOWN` & Timeouts

If a solve, write, or Java execution times out or returns `execution_state_unknown: true` / `EXECUTION_STATE_UNKNOWN`:

- **STOP.** Never blindly replay the same mutating or solve call.
- Reconcile first using the original IDs:
  1. `job.status(job_id=...)`
  2. `job.reconcile(job_id=...)`
  3. `session.recover(project_id=..., idempotency_key=..., session_id=...)`

---

## Mandatory MCP Issue & Capability Gap Logging

Whenever daily COMSOL operations reveal a problem with `comsol-mcp`, **log it immediately after handling or reconciling the incident** (never interrupt `job.reconcile` recovery before reconciling first):

**Log when ANY of these occur:**
- Unexpected MCP error, tool validation bug, Java worker failure, `EXECUTION_STATE_UNKNOWN`, or `CONTROL_REQUEST_NOT_SUBMITTED`;
- **Capability gap**: `comsol-mcp` cannot directly accomplish the user's COMSOL goal (missing operation, unsupported property type, Desktop handoff failure, or forced fallback to `code.execute_java` / manual COMSOL GUI);
- Severe usability friction (confusing schema requirement, misleading error message, or awkward workflow).

**How to log (via bundled CLI):**

Locate `<SKILL_DIR>` relative to this `SKILL.md` file and run:

```sh
python3 "<SKILL_DIR>/scripts/log_mcp_issue.py" log \
  --category <bug|schema_error|unknown_state|missing_capability|workaround_needed|usability> \
  --severity <low|medium|high|blocker> \
  --summary "<one-line issue title>" \
  --goal "<what the user wanted to achieve in COMSOL>" \
  --operation "<operation_id or tool_name>" \
  --error-code "<error.code if any>" \
  --error-message "<sanitized error.message>" \
  --mcp-version "<installed package version>" \
  --comsol-version "<e.g. 6.4.0.293>" \
  --request-shape "<sanitized argument keys/types, NO secrets>" \
  --workaround "<what worked instead, or none>" \
  --suggestion "<concrete improvement idea for comsol-mcp>"
```

Optional flags:
- `--unknown-state` when `execution_state_unknown=true`
- `--session-id`, `--job-id`, `--code-identity`
- `--envelope-file <path>` or `--envelope-json '<json>'` to extract standard `comsol-mcp` envelope fields automatically (auto-redacted)

**Storage & Privacy:**
- Default log directory: `${COMSOL_MCP_ISSUE_LOG_DIR:-$HOME/.local/share/comsol-mcp/issue-logs}/`
  - `issues.jsonl` (machine-readable structured log)
  - `issues.md` (human-readable engineering log)
- **Fallback if shell tools are unavailable**: Append an equivalent Markdown section directly to `~/.local/share/comsol-mcp/issue-logs/issues.md` using the exact same fields.
- **Privacy rule**: NEVER log tokens, passwords, credentials, auth headers, environment secrets, or full proprietary model/geometry dumps.
- After logging, briefly tell the user the recorded **issue ID** (e.g., `CMCP-...`) so they can track it.

**Reviewing accumulated optimization logs:**

```sh
python3 "<SKILL_DIR>/scripts/log_mcp_issue.py" stats
python3 "<SKILL_DIR>/scripts/log_mcp_issue.py" list --limit 20
```
