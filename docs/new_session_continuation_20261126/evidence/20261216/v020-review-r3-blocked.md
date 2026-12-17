# v0.2.0 independent review, Round 3 — BLOCKED

2026-12-17 · work/new-session-20261126 · No approval issued.

## Blocking findings

1. The requested code commit a7a0a3033e7b5ae641dc33aa9f99e2d194519386 resolves to tree 96ebcf6e1559847e666a19e0008eda289c816dc3 in both rev-parse and the raw commit without replacements. All three ledgers at 00da4cdb911f8c19c04d46d7b084837a3789184a agree. The supplied tree 5e8623d0d9d08151f108245d3b278483aa5f6d13 does not match. Results below apply to the observed tree. Only the three ledgers differ between code and HEAD.
2. Native public stdio validate.expressions with context {} and a single object containing name "missing" and expr "missing_var_xyz" returned EXECUTION_STATE_UNKNOWN at post_dispatch with safe_retry false instead of the required FAIL. The witness recorded param and evaluate, mutation_issued true and one unknown worker reply. The controller entered hold immediately. No replay, disconnect, stop, kill or cleanup. Preserve the original owner and reconcile the original operation before further action. Session exit, child reaping, listener absence and zero residue remain UNVERIFIED.

## Software checks

Reviewed the 47da2732 to a7a0a303 delta including boundary classification, in-scope type availability, 12 new regression cases, prior report and ledger changes. Independent offline input with empty type, feature_type HeatFluxBoundary, tag temp1 and entities [1] returned FAIL for bc.temperature with no checked feature. Live HeatFluxBoundary alone returned UNVERIFIED for conflict and FAIL for temperature. Both None and whitespace live types returned UNVERIFIED with unavailable_feature_type for both rules alone and beside TemperatureBoundary. Only the valid sibling appeared when present.

The ledger verifier passed 21,610 checks with zero failures and zero worktree hash mismatches. Regression references cover 275/275 catalog operations. The first test wrapper lost grep through a shell PATH collision. Corrected runs of all 15 requested modules with loopback enabled exited zero, with no failures or errors.

| pytest | Passed | Seconds | Peak RSS bytes |
|---|---:|---:|---:|
| 9.2.0 | 636 | 3.87 | 160645120 |
| 9.1.1 | 636 | 4.09 | 154107904 |

T30 dispatch fixture restores the previous model in finally. No teardown failure observed. These peaks do not establish long-term leak freedom.

## Native evidence and limits

Private Mac ARM64 COMSOL 6.4 build 293. Public operation_describe returned 18 schemas before use. Discovery found one installation and doctor returned PASS_STATIC. Project, owned start, connect, Model A, w0, c1, g1 and typed rectangle succeeded. Size read back as double[2] with both entries 0.1. Build passed. HeatTransfer ht creation returned APPLIED with dimension 2, g1, entities [1] and no named or entities errors, confirming the Round 1 selection readback fix. TemperatureBoundary temp1 with typed T0 applied. Explicit selection read back dimension 1 and entities [1].

A bare expression string was rejected as INVALID_REQUEST. With object input, w0*2 returned overall PASS at revision 9. Separate numerical and physical fields were not independently inspected before the hold. Caller-only and both models' boundary checks were NOT_RUN. No scientific acceptance.

Retain 78 DONE / 1 BLOCKED, T48 BLOCKED, prior UNKNOWN records including 34bd851e and 5da5b001, physical_validation_status=UNVERIFIED, existing Desktop handoff limits, skipped Intel Mac and Mac 6.3, and excluded Windows SCM. Wave 3 packaging remains pending. No approval ledger changes.
