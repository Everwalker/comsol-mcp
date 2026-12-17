# v0.2.0 independent review sign-off · 2026-12-17

**APPROVED · UNIVERSAL_CORE_VERIFIED_SCOPED · NO_BLOCKING_FINDINGS**

Branch `work/new-session-20261126` binds code `7e54879cf789a9c32a58ebb4b794dda30170326e` (tree `d58611d6c0f4016ab523ececf50fb1e0c402ea35`) to ledger `f98a5bda6512e1e9b9bde5fdb3ca7dd8f4146de5` (tree `ce42f152127a1de1916b7a1366c7b3340f4a17c7`). Only the three ledgers changed. REVIEW.json records their SHA-256 digests. This decision covers the software checks and bounded Mac U09 run below.

## Remediation history

- R1 addressed selection readback in `physics.create`. R2 corrected `_boundary_kind` and preserved `unavailable_feature_type` when inspection cannot establish a type.
- [R3](v020-review-r3-blocked.md) recorded a tree discrepancy and an indeterminate missing-parameter result. [R4](v020-review-r4-blocked.md) reproduced the latter after the first classifier change. The closed selection getter guard in `_g3_w13.py` restricts inspection. Across R3–R5, `PersistentComsolWorker.java` narrowed deterministic `FlException` classification to exact keys with command, method, argument, target, exception-chain and message checks. Rejected cases retain unknown state.
- R5b scoped `_domain_outcome.py` to eight allowlisted `validate.*` operations. An `UNVERIFIED` validation can report successful execution only with `execution_status == "PASS"`. Missing, FAIL or UNKNOWN execution status remains unknown. The validation itself stays UNVERIFIED.

## R5-A PASS · software

Reviewer session `01a28187-39dc-7763-811f-b20286b42062` verified Worker source size 218,457 bytes and SHA-256 `029197d87642666180974431f19555867c3295f96077afb5f1ebac151c7e44dd`. Corretto 11.0.31 compiled it against COMSOL 6.4 with exit 0, zero errors and 23 class files.

Explicit code and ledger-check modes each passed 21,630 checks with 0 mismatches, drift paths or rejected entries. All 275/275 actions remain UNVERIFIED. The 60 cases and 427 assertions retain NOT_RUN mapping status. The historical baseline stayed intact.

| Loopback enabled, 23 modules | Passed | Expected Windows owner skip | Failed | Errors |
|---|---:|---:|---:|---:|
| pytest 9.2.0 | 1,549 | 1 | 0 | 0 |
| pytest 9.1.1 | 1,549 | 1 | 0 | 0 |

## R5-B PASS · native U09 on macOS ARM64, COMSOL 6.4.0 Build 293

Reviewer session `01a28187-9b30-7891-ae5c-134a3ca13f9e` observed `runtime.discover` OBSERVED and `runtime.doctor` PASS_STATIC. Project creation, start and connection succeeded. Correcting the geometry NodePath resolved an initial INVALID_NODE_PATH.

| Check | success | Result | execution_state_unknown |
|---|---|---|---|
| Model A, `w0*2` | true | PASS, numerical PASS | false |
| Model A, `missing_var_xyz` | false | FAIL, numerical FAIL, OPERATION_FAILED with Unknown_model_parameter | false |
| Model A, caller-only `ext=7.5` | true | UNVERIFIED, numerical UNVERIFIED | false |
| Model A, `temp1` TemperatureBoundary, dimension 1, entity 1 | true | PASS for conflicting_temperature_boundaries and bc.temperature | false |
| Model B, empty physics | true | UNVERIFIED for all four rules | false |

After the missing parameter, refreshed inspection cleared dirty state at revision 10. Model B returned empty feature lists and `no_matching_features_in_scope` for conflicting_temperature_boundaries, bc.temperature_inflow, bc.thermal_insulation and bc.temperature. Zero false PASS results.

Disconnect retired the Worker. Stop confirmed server exit. Both children were reaped, stdio exited 0 and the reviewer counted zero remaining owned processes, listeners or open files. The original R5-B overall BLOCKED label concerned only automatic approval rejection of temporary directory deletion. The coordinator subsequently verified no open files and removed the directory. Sign-off confirmed its absence. Zero residue for this run.

## Worker C and retained limits

Worker C reported peak RSS 1,704.0 MiB and median 395.1 MiB in `rss-report.md`. Its `rss-fix.patch` eliminated leaks of 38 SQLite connections, 114 file descriptors and 35 threads. The historical 56 GiB cause remains UNKNOWN.

- 78 DONE / 1 BLOCKED. T48 BLOCKED, attempts only. Historical UNKNOWN records `34bd851e`, `5da5b001`, `eeb092d2`, `2701eb2a` and all earlier holds remain unchanged.
- `physical_validation_status=UNVERIFIED`. No scientific qualification or fresh Windows native run.
- Desktop handoff covers explicit Save As, close and same-version managed reopen only. Automatic takeover and OS denial remain unverified. Windows Desktop internal modification flag remains UNKNOWN.
- Intel Mac and Mac 6.3 skipped by request. Windows SCM excluded. Wave 3 packaging pending. Freeze5 packages remain historical.
