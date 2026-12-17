# COMSOL MCP v0.2.0 independent review, Round 4 — BLOCKED

2026-12-17 · work/new-session-20261126 · No approval issued.

Reviewed code 5b3646377159f17f6128d0fe1ec70eb17586f23a, verified tree cc1b29770d0ceda46152b7b5f6d10b5460f9e5ff and ledger HEAD 4b642d279498f9fb4e4112f3adc2adf777f92838. Only the three current ledgers differ from code to HEAD.

## Blocking native finding

On macOS ARM64 COMSOL 6.4.0 build 293, public stdio operation_call 16, validate.expressions with context {} and expressions [{"name":"missing","expr":"missing_var_xyz"}], returned success=false, EXECUTION_STATE_UNKNOWN at post_dispatch, safe_retry=false, revision 10. The witness reported two engine calls and mutation_issued=true for evaluate. The required deterministic FAIL and numerical FAIL were absent. The public error does not establish which Java exception or classifier condition caused this result. The Round 3 blocker persists.

The controller entered hold immediately. No further native calls, replay, disconnect, stop, process termination or cleanup on this activity. Preserve ownership and reconcile the original request before further action. Caller-only evaluation, both boundary validations and Model B are NOT_RUN. Worker retirement, server exit, reaping, listener absence, daemon shutdown and zero residue are UNVERIFIED.

## Native sequence

An earlier isolated setup created temp1 but my optional numeric T0 produced PROPERTY_TYPE_MISMATCH, PARTIAL_FAILURE and execution_state_unknown=false. The selection request was refused with REVISION_CONFLICT. Worker retirement and session.stop succeeded with exit_confirmed, child_reaped and listener_absent true. The controller and idle daemons were interrupted after stop. The checked PIDs and listeners were absent. This setup does not count as acceptance.

The fresh isolated activity used a private 0700 root, full profile and 18 public descriptions. Discovery and doctor PASS_STATIC preceded project creation, owned start and connect. Model A, w0 = 2.0[mm], c1, 2D g1, typed Rectangle r1, build, HeatTransfer ht, TemperatureBoundary temp1 with string T0 and explicit selection succeeded. Readback confirmed g1 dimension 1 and entities [1]. At revision 9, w0*2 returned engine PASS, numerical PASS and physical UNVERIFIED.

## Diff and software evidence

The earlier misleading temperature tag and missing live type regressions passed. Reviewed a7a0a303 through 5b364637. Reflection unwraps the invocation exception. The new determinate path requires call, evaluate or evaluateUnit, one nonempty String, ParamBase and a direct FlException without cause, suppressed exceptions or force-close. Every ID in a nonempty list must match one of ten codes after optional leading # removal. Other generic dispatch failures retain UNKNOWN. The synthetic classifier cases do not establish native behavior.

Selection inspection restricts getters to twelve scalar, array and matrix methods and propagates unknown probes. Scanner inventory grew from 67 to 72 sites, including three pair probes and the boundary reader alongside the guarded selection getter. Pair methods resolve to type or getType and boundary callers supply fixed metadata methods. No relaxation of scanner rejection checks or Worker method permissions found.

Corretto 11 compilation against 6.4 API plugins succeeded. Worker size 218188 bytes and SHA-256 6e00cb708e88b4e95f2befa5ddabc6e7b1abec2c522074d31f05d5935cd7a4d3 agree with bootstrap and provenance pins. GENERAL_COVERAGE.json and historical_baseline remain unchanged. Explicit code commit and ledger-check produced identical JSON. The latter reads the coverage ledger pin. Both passed 21,611 checks with zero failures and zero worktree hash mismatches. All 275/275 routes remain UNVERIFIED.

Loopback enabled, Python 3.14.9, all 22 requested modules including W13. Each run had zero failures or errors and only the Windows owner skip at test_java_worker.py line 957.

| pytest | Passed | Skipped | Seconds | Peak RSS bytes |
|---|---:|---:|---:|---:|
| 9.2.0 | 1324 | 1 | 243.04 | 1060896768 |
| 9.1.1 | 1324 | 1 | 243.63 | 1054523392 |

In a separate same-process T30 check the previous model was restored on all 31 iterations. Post-collection RSS rose from 94,128 to 94,320 KiB. Long-duration leak freedom remains unverified.

Retain 78 DONE / 1 BLOCKED, T48 BLOCKED, all prior attempts and historical UNKNOWNs including 34bd851e, 5da5b001 and eeb092d2. Physical validation remains UNVERIFIED. Desktop handoff remains limited to explicit save-as, close and same-version managed reopen. Intel Mac and Mac 6.3 remain skipped. Windows SCM is excluded. No Wave 3 package qualification or change to the prior Freeze5 approval.
