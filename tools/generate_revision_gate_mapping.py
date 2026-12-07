#!/usr/bin/env python3
"""Machine-checkable criterion-to-source-to-test mapping for Reviewer R38-R47.

The final audit left ``R47-3``, ``R45-1``, ``R44-2``, ``R41`` and the remaining
``R38-R43`` clauses unmapped because no artifact recorded which criterion each
identifier carried, and it treated the JUnit counts as supplied rather than
bound to named tests.  This artifact closes that gap as far as the local
evidence allows:

* every criterion identifier that any local record attests is listed once;
* each criterion carries the exact candidate lines where its identifier marker
  appears, plus AST-verified definition/raise sites for the code tokens the
  criterion names;
* each criterion carries the AST-verified ``tests/test_*.py`` functions that
  name that marker or those tokens, with definition spans;
* where no local record states the criterion, the artifact says so and records
  the deterministic search that proves the identifier is absent.

Nothing here is an acceptance status.  Every acceptance field stays
``UNVERIFIED`` because the frozen DOD forbids promoting an unrun or
unreviewed gate, and no native Windows/U11 run has been performed.
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _coverage_route_index import (  # noqa: E402
    CandidateSource,
    package_def_index,
    is_protected,
    sha256_bytes,
    test_functions,
)

AUDIT_DIR = "/Volumes/SSD/Comsol-MCP/.v54-audit-20261205/final_audit"
SEARCH_SCOPES = ("comsol_mcp", "tools", "tests")
EXCLUDED_LEDGER_TOOLS = frozenset({
    "tools/_coverage_route_index.py",
    "tools/generate_current_coverage_provenance.py",
    "tools/generate_revision_gate_mapping.py",
    "tools/generate_u01_u12_coverage_reconciliation.py",
    "tools/verify_coverage_and_gate_ledgers.py",
})
OV_PEER = "viking://user/dawei/peers/github.com-everwalker-comsol-mcp/memories"

#: Criterion inventory.  ``criterion_text`` is quoted from the local or shared
#: record named in ``criterion_provenance``; ``None`` means no local record
#: states the criterion text.
CRITERIA = (
    {"id": "R38-1", "criterion_text": None,
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:18",
                               "quote": "R38-1 through R38-8"}],
     "tokens": []},
    {"id": "R38-2", "criterion_text": "Same-tag entity replacement must preserve the "
     "replaced node and prove identity before removal.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_6d.md:9",
                               "quote": "R38-2: same-tag entity replacement"}],
     "tokens": ["g2_remove_if_same_entity", "same_tag"]},
    {"id": "R38-3", "criterion_text": "Worker failure classification must stay "
     "structured and message-text must never decide UNKNOWN.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_6b.md:9",
                               "quote": "R38-3 classifier repair"}],
     "tokens": ["_worker_failure_is_unknown"]},
    {"id": "R38-4", "criterion_text": "Isolation-receipt headroom and boundary "
     "probes must stay bounded and retryable.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_6c_r38_4.md:1",
                               "quote": "COMSOL Fix Wave 14.6C R38-4"},
                              {"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7c.md:27",
                               "quote": "R38-4 headroom and boundary probes"}],
     "tokens": ["isolation_receipt"]},
    {"id": "R38-5", "criterion_text": "Reopen error classification must distinguish "
     "feature-identity failure from cleanup failure and UNKNOWN.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_6d.md:16",
                               "quote": "R38-5: reopen error classification"}],
     "tokens": ["TEMPORARY_FEATURE_IDENTITY_FAILED"]},
    {"id": "R38-6", "criterion_text": "Reviewer 38 P1 conditional about implicit "
     "G3 result source selection; the criterion text is not in any local record.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/03/fix14_6e_completion.md:18",
                               "quote": "Exact Reviewer 38 Finding to Fix (R38-6) ... P1 conditional"}],
     "tokens": []},
    {"id": "R38-7", "criterion_text": "Worker handle leases must be released through "
     "the real PersistentJavaWorker proxy path, generation-fenced.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/03/java_handle_lease_implementation.md:4",
                               "quote": "Implement R38-7 Python side ONLY comsol_mcp/_java_worker.py. "
                                       "Add release_handles generation-fenced helper"},
                              {"kind": "TEST_MODULE_DOCSTRING",
                               "ref": "tests/test_fix14_6f_handle_lease.py:1",
                               "quote": "R38-7 regressions for leases through the real "
                                       "PersistentJavaWorker proxy path."}],
     "tokens": ["release_handles"]},
    {"id": "R38-8", "criterion_text": None,
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:18",
                               "quote": "R38-1 through R38-8"}],
     "tokens": []},
    {"id": "R39-1", "criterion_text": "Worker-side conditional removal plus "
     "``_model_ops`` conditional cleanup and ``_domain_outcome`` witness recognition "
     "must fail closed without claiming verified removal.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:20",
                               "quote": "R39-1: 14.7A g2_remove_if_same_entity + _model_ops.py "
                                       "conditional cleanup + _domain_outcome.py witness recognition"}],
     "tokens": ["g2_remove_if_same_entity"]},
    {"id": "R39-2", "criterion_text": "Package-wide AST scanner for engine dispatch "
     "sites, covering multiline calls, quoting, expression receivers, keyword arguments, "
     "bound helpers, and negative controls.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:21",
                               "quote": "R39-2: Package-wide AST scanner in tests/test_java_worker.py"},
                              {"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7c.md:20",
                               "quote": "The R39-2 AST scanner has negative controls for multiline calls, "
                                       "quoting, expression receivers, keyword arguments, and bound helpers."}],
     "tokens": ["dispatched_engine_method_scan"], "test_name_patterns": ["dispatched_engine_method_scan"]},
    {"id": "R39-3", "criterion_text": "Batch dataset/solution identity anchoring across "
     "``evaluate_expressions`` and ``get_core_metrics`` for none/max/min/avg/integral.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:22",
                               "quote": "R39-3: Batch dataset/solution identity anchoring across "
                                       "evaluate_expressions and get_core_metrics"}],
     "tokens": ["solution_binding", "dataset_binding", "evaluate_expressions", "get_core_metrics"],
     "token_note": "evaluate_expressions and get_core_metrics are the two public routes R39-3 names; "
                   "they carry no product symbol of their own, so they appear only as test-side hits.", "token_scope": "comsol_mcp/_g3_results.py|comsol_mcp/_g3_metrics.py"},
    {"id": "R39-4", "criterion_text": "Distinct reopen feature-identity and cleanup error "
     "codes, with EXECUTION_STATE_UNKNOWN and safe_retry=False when conditional removal state is unknown.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:23",
                               "quote": "R39-4: Distinct reopen feature-identity/cleanup error codes "
                                       "(_gate_a_reopen.py)"}],
     "tokens": ["EvaluationFeatureIdentityError", "safe_retry"], "token_scope": "comsol_mcp/_gate_a_reopen.py"},
    {"id": "R39-5", "criterion_text": "``ExecutionService.execute_legacy`` inspect callback "
     "must preserve the live read witness through ledger freeze and error synthesis and block "
     "dependent writes.",
     "criterion_provenance": [{"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:24",
                               "quote": "R39-5: ExecutionService.execute_legacy inspect callback "
                                       "preserving live read_witness"},
                              {"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7b.md:7",
                               "quote": "R39-5 concerned inspect reads classifying with a trusted "
                                       "live witness but omitting it when freezing the ledger"}],
     "tokens": ["read_witness", "execute_legacy"]},
    {"id": "R39-6", "criterion_text": "Bounded temporary receipt, no-replace publication, "
     "``.stopped`` cleanup, and the W21 8 MiB/32 MiB checks.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7c.md:9",
                               "quote": "R39-6 fix"},
                              {"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_audit_started.md:25",
                               "quote": "R39-6: tools/run_w21_stage_native.py bounded temporary receipt "
                                       "+ no-replace publication + .stopped cleanup"}],
     "tokens": ["isolation_receipt", "_mark_isolation_receipt_stopped"], "token_scope": "tools/run_w21_stage_native.py"},
    {"id": "R40-1", "criterion_text": "Cleanup-receipt safety repair (Fix Wave 14.8A).",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_8a.md:2",
                               "quote": "R40-1 清理回执安全修复与 R40-3 求值来源锚定"}],
     "tokens": ["isolation_receipt"], "token_scope": "tools/run_w21_stage_native.py"},
    {"id": "R40-2", "criterion_text": "``_mark_isolation_receipt_stopped`` checked the source "
     "SHA-256 and then replaced the original path, which could overwrite a concurrent update.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_8c.md:7",
                               "quote": "R40-2 addressed a race where _mark_isolation_receipt_stopped(path) "
                                       "checked the source SHA-256 and then replaced the original path"}],
     "tokens": ["_mark_isolation_receipt_stopped"], "token_scope": "tools/run_w21_stage_native.py"},
    {"id": "R40-3", "criterion_text": "Evaluation source anchoring (Fix Wave 14.8A).",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_8a.md:2",
                               "quote": "R40-3 求值来源锚定"},
                              {"kind": "AUDIT_RECORD",
                               "ref": AUDIT_DIR + "/final_audit_report.md:62",
                               "quote": "broad JUnit includes R40-3 module 26 passed"}],
     "tokens": ["_result_evaluate_body"]},
    {"id": "R40-4", "criterion_text": "Fix Wave 14.8B subject; the criterion text is not in "
     "any local record.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_8b.md:1",
                               "quote": "COMSOL Fix Wave 14.8B (R40-4)"}],
     "tokens": []},
    {"id": "R41-1", "criterion_text": "Fail-closed remote conditional removal unless configured "
     "owned-server verification proves RemoteJava Worker identity and client exclusion; missing "
     "proof yields REMOTE_EXCLUSION_UNPROVEN before removal.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_9d.md:16",
                               "quote": "R41-1 adds fail-closed remote conditional removal unless configured "
                                       "owned-server verification proves the RemoteJava Worker identity"}],
     "tokens": ["REMOTE_EXCLUSION_UNPROVEN"]},
    {"id": "R41-2", "criterion_text": "Pass provenance through non-aggregate metric evaluation, "
     "preserve EvalGlobal or model.param().evaluate route/binding evidence, avoid dataset binding "
     "for parameter fallback, and refuse empty required metrics with EMPTY_METRIC_VALUE.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_9d.md:17",
                               "quote": "R41-2 passes provenance through non-aggregate metric evaluation"},
                              {"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_48.md:20",
                               "quote": "R41-2 mapping was explicitly inferred"}],
     "tokens": ["EMPTY_METRIC_VALUE"]},
    {"id": "R41-3", "criterion_text": "Chain EvaluationFeatureIdentityError for same-tag cleanup "
     "replacement so reopen classifies TEMPORARY_FEATURE_IDENTITY_FAILED, preserving cleanup-failure "
     "and UNKNOWN priorities.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_9d.md:18",
                               "quote": "R41-3 chains EvaluationFeatureIdentityError for same-tag cleanup "
                                       "replacement"}],
     "tokens": ["EvaluationFeatureIdentityError", "TEMPORARY_FEATURE_IDENTITY_FAILED"]},
    {"id": "R41-4", "criterion_text": "Preserve explicit structured pre-dispatch ENGINE_BUSY "
     "refusals without quarantining the Worker lease; cleanup reports PRE_DISPATCH_REFUSED, "
     "dispatched=false, post_dispatch=false. Reviewer 42 later found the markers are nested while "
     "cleanup checks only the top level.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_9d.md:19",
                               "quote": "R41-4 preserves explicit structured pre-dispatch ENGINE_BUSY refusals"},
                              {"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_42.md:18",
                               "quote": "R41-4 remained unresolved: Worker pre-dispatch refusal markers are "
                                       "nested, while cleanup checks only the top level"}],
     "tokens": ["PRE_DISPATCH_REFUSED", "post_dispatch"]},
    {"id": "R41-5", "criterion_text": "Current-source dispatch guards, STOPPED sidecar "
     "preservation, route-witness preservation and retained-handle continuity.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_42.md:23",
                               "quote": "R41-5 current-source dispatch guards, STOPPED sidecar preservation, "
                                       "route-witness preservation, and retained-handle continuity"}],
     "tokens": ["STOPPED"]},
    {"id": "R42-1", "criterion_text": "Recognize strictly boolean False post_dispatch and "
     "execution_state_unknown markers at the reply top level and under failure; unknown, "
     "contradictory, malformed, uncorrelated or stale receipts stay fail-closed.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7_int.md:22",
                               "quote": "R42-1 recognizes strictly boolean False post_dispatch and "
                                       "execution_state_unknown markers"}],
     "tokens": ["post_dispatch", "execution_state_unknown"]},
    {"id": "R42-2", "criterion_text": "A live inspect UNKNOWN supersedes a contradictory "
     "ENGINE_BUSY read and is projected as a structured UNKNOWN record instead of a data error.",
     "criterion_provenance": [{"kind": "TEST_MODULE_COMMENT",
                               "ref": "tests/test_execution_service.py:482",
                               "quote": "Fix 14.10B (R42-2/R42-3): returned inspect UNKNOWN is explicit"},
                              {"kind": "AUDIT_RECORD",
                               "ref": AUDIT_DIR + "/final_audit_report.md:62",
                               "quote": "R42-2/-3/-4/-6 have static source mappings and dispatch-scanner controls"}],
     "tokens": []},
    {"id": "R42-3", "criterion_text": "Dirty/frozen state is durably emitted and a persistence "
     "failure stays UNKNOWN.",
     "criterion_provenance": [{"kind": "AUDIT_RECORD",
                               "ref": AUDIT_DIR + "/evidence/java_ast_review.md:35",
                               "quote": "R42-3 (dirty state is durably emitted; persistence failure remains UNKNOWN)"}],
     "tokens": []},
    {"id": "R42-4", "criterion_text": "Check remote cleanup-exclusion proof before creating a "
     "temporary numerical feature and recheck it before cleanup.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7_int.md:24",
                               "quote": "R42-4 checks remote cleanup-exclusion proof before creating a "
                                       "temporary numerical feature and rechecks it before cleanup"},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/evidence/java_ast_review.md:35",
                               "quote": "R42-4 (_model_ops.py: owned-server exclusion is checked before "
                                       "create and again before cleanup)"}],
     "tokens": ["REMOTE_EXCLUSION_UNPROVEN"]},
    {"id": "R42-5", "criterion_text": "A successful parameter-fallback result must not be "
     "misclassified as a failure and strand the Worker handle lease.",
     "criterion_provenance": [{"kind": "TEST_DOCSTRING",
                               "ref": "tests/test_g3_results.py:4553",
                               "quote": "R42-5: five successful fallback calls each release their handles."}],
     "tokens": ["release_handles"]},
    {"id": "R42-6", "criterion_text": "Reject non-empty domains or boundaries with aggregate=none "
     "in metric validation, expression batches, and _evaluate_aggregate.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_fix_14_7_int.md:25",
                               "quote": "R42-6 rejects non-empty domains or boundaries with aggregate=\"none\" "
                                       "in metric validation, expression batches, and _evaluate_aggregate"},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/evidence/java_ast_review.md:35",
                               "quote": "R42-6 (_tools_params.py: selections with aggregate none are rejected "
                                       "before temporary-node creation)"}],
     "tokens": ["_evaluate_aggregate", 'aggregate": "none']},
    {"id": "R42-7", "criterion_text": "The dispatch scanner must not keep a stale finite-value "
     "inventory: tuple/list unpacking and scope-local helper shadowing must stay visible.",
     "criterion_provenance": [{"kind": "TEST_DOCSTRING",
                               "ref": "tests/test_java_worker.py:2466",
                               "quote": "it would hide a shadowed dispatch helper (R42-7)."}],
     "tokens": ["dispatched_engine_method_scan"], "test_name_patterns": ["dispatched_engine_method_scan"]},
    {"id": "R43-1", "criterion_text": "In the Desktop binding flow a Worker read with unknown "
     "outcome must stay EXECUTION_STATE_UNKNOWN with safe_retry=False and a durable parent-job "
     "UNKNOWN, while determinate pre-dispatch refusals stay FAILED with zero Worker calls.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_43.md:19",
                               "quote": "R43-1: In the Desktop binding flow, a simulated Worker read with "
                                       "unknown outcome could be relabeled as safely retryable"}],
     "tokens": ["_determinate_pre_dispatch_refusal_code", "MODEL_BINDING_UNKNOWN"],
     "test_name_patterns": ["unresolved_raised_label_read", "unresolved_returned_label_read",
                            "engine_call_preserves_unresolved_state",
                            "keeps_unknown_and_fences_the_parent_job"]},
    {"id": "R43-2", "criterion_text": "Desktop handling of a service-returned UNKNOWN envelope "
     "must not raise NameError because MODEL_BINDING_UNKNOWN is undefined.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_43.md:20",
                               "quote": "R43-2: Desktop handling of a service-returned UNKNOWN envelope could "
                                       "raise NameError because MODEL_BINDING_UNKNOWN was undefined"}],
     "tokens": ["MODEL_BINDING_UNKNOWN"]},
    {"id": "R44-1", "criterion_text": "Pre-invocation Worker gate refusals must stay determinate "
     "(FAILED, not latched UNKNOWN) across the Java Worker, JavaWorker decode, and the "
     "coordinator, while a post-invocation UNKNOWN still latches.",
     "criterion_provenance": [{"kind": "SOURCE_MARKER",
                               "ref": "comsol_mcp/worker_java/PersistentComsolWorker.java:758",
                               "quote": "R44-1: a pre-invocation Worker gate refusal dispatched nothing, so the"},
                              {"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/java_worker_gate_audit.md:4",
                               "quote": "Your subtask is independent R44-1: Java Worker pre-invocation gating "
                                       "vs post-invocation reflection, Java-to-Python chain"}],
     "tokens": ["WorkerGateRejection", "_pre_invocation_allowlist_refusal"]},
    {"id": "R44-2", "criterion_text": None,
     "criterion_provenance": [{"kind": "AUDIT_RECORD",
                               "ref": AUDIT_DIR + "/evidence/java_ast_review.md:34",
                               "quote": "R44-2: No explicit source marker/acceptance criterion or in-scope "
                                       "test name located."},
                              {"kind": "OPENVIKING_EVENT",
                               "ref": OV_PEER + "/events/2026/12/04/comsol_fix_wave_14_review.md:2",
                               "quote": "desktop.bind returned safe_retry=true for a determinate ownership "
                                       "refusal despite zero Worker calls (Reviewer 44 summary; identifier not "
                                       "stated in the record)"}],
     "tokens": ["_determinate_pre_dispatch_refusal_code"],
     "test_name_patterns": ["unresolved_raised_label_read", "unresolved_returned_label_read",
                            "engine_call_preserves_unresolved_state"],
     "candidate_binding_status": "UNCONFIRMED_HYPOTHESIS",
     "candidate_binding_note": (
         "The desktop.bind determinate-refusal path below is the only Reviewer 44 "
         "subject that no other identifier already covers. No record in this "
         "repository, in the audit workspace, or in shared memory states that "
         "R44-2 is that subject, so the binding is recorded as a hypothesis and "
         "the gate stays unmapped."
     )},
    {"id": "R45-1", "criterion_text": None,
     "criterion_provenance": [{"kind": "AUDIT_RECORD",
                               "ref": AUDIT_DIR + "/evidence/java_ast_review.md:32",
                               "quote": "R45-1: No explicit source marker or acceptance criterion located."},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/prompt.txt:18",
                               "quote": "AST gate/dispatch scan verifying R47-1/2/3, R46-1, R45-1, R44-1/2, R38-R43"}],
     "tokens": []},
    {"id": "R46-1", "criterion_text": "An allow-list refusal claim is accepted only with the "
     "complete pre-invocation proof; a malformed or partial claim latches UNKNOWN.",
     "criterion_provenance": [{"kind": "SOURCE_MARKER",
                               "ref": "comsol_mcp/_java_worker.py:3866",
                               "quote": "def _incomplete_allowlist_refusal(reply: Any) -> bool:"},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/evidence/java_ast_review.md:31",
                               "quote": "_java_worker.py::_incomplete_allowlist_refusal recognizes claims by "
                                       "code/marker and requires the full refusal proof"},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/final_audit_report.md:62",
                               "quote": "R46-1 25 passed"}],
     "tokens": ["_incomplete_allowlist_refusal"]},
    {"id": "R47-1", "criterion_text": "Contradictory outer refusal markers with valid nested "
     "markers must fail closed to UNKNOWN, latch, persist, and block later dispatch; nested-only "
     "and valid outer-true gates stay determinate.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_48.md:12",
                               "quote": "R47-1: ... contradictory outer refusal markers fail closed to UNKNOWN, "
                                       "latch and persist, and block subsequent dispatch"},
                              {"kind": "SOURCE_MARKER", "ref": "comsol_mcp/_java_worker.py:3833",
                               "quote": "R47-1: the positive markers may be nested"}],
     "tokens": ["_pre_invocation_allowlist_refusal"]},
    {"id": "R47-2", "criterion_text": "A raw failure reply decoded directly by ``_decode_reply`` "
     "must latch operation UNKNOWN, quarantine an active handle lease, and block same-operation "
     "follow-up before transport.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_48.md:13",
                               "quote": "R47-2: raw Worker TCP replies decoded directly produced latched "
                                       "UNKNOWN; active handle leases were quarantined"},
                              {"kind": "SOURCE_MARKER", "ref": "comsol_mcp/_java_worker.py:3919",
                               "quote": "R47-2: a raw failure reply can reach the decoder without ever having"}],
     "tokens": ["_decode_reply"]},
    {"id": "R47-3", "criterion_text": "Managed-backend refusal mapping and malformed-envelope "
     "UNKNOWN handling.",
     "criterion_provenance": [{"kind": "OPENVIKING_MEMORY",
                               "ref": OV_PEER + "/entities/project/comsol_reviewer_48.md:13",
                               "quote": "R47-3 managed-backend refusal and malformed-envelope UNKNOWN tests passed"},
                              {"kind": "AUDIT_RECORD", "ref": AUDIT_DIR + "/evidence/java_ast_review.md:30",
                               "quote": "R47-3: No explicit source marker or acceptance criterion located in "
                                       "the candidate package."}],
     "tokens": ["_invoke_g2_model", "_incomplete_allowlist_refusal", "_decode_reply"],
     "token_scope": "comsol_mcp/_managed_backend.py|comsol_mcp/_java_worker.py"},
)

#: Software run counts that an audit recorded for these identifiers.  They are
#: reproduced with their source so a reader can see what was measured, and they
#: are never converted into acceptance.
AUDIT_RECORDED_RUNS = {
    "R38-7": "R38-7 module 62 passed (broad JUnit)",
    "R39-2": "R39 scanner negative cases 17 passed by name",
    "R40-3": "R40-3 26 passed (broad JUnit)",
    "R42-1": "static source mapping plus dispatch-scanner controls",
    "R42-2": "static source mapping plus dispatch-scanner controls",
    "R42-3": "static source mapping plus dispatch-scanner controls",
    "R42-4": "static source mapping plus dispatch-scanner controls",
    "R42-6": "static source mapping plus dispatch-scanner controls",
    "R43-2": "R43-2 Desktop UNKNOWN test 5 passed",
    "R44-1": "R44-1 12 passed plus 1 initially skipped, with the skipped Java gate harness separately passed",
    "R46-1": "R46-1 25 passed",
    "R47-1": "R47-1 62 passed",
    "R47-2": "R47-2 7 passed",
    "R47-3": "R47-3 managed-backend refusal and malformed-envelope UNKNOWN tests passed per shared memory; "
             "the final audit found no in-candidate marker",
    "R41-4": "Reviewer 42 reported the finding unresolved at review time",
}
AUDIT_RECORDED_RUN_SOURCE = AUDIT_DIR + "/final_audit_report.md:62"


def candidate_paths(source: CandidateSource) -> list[str]:
    # Every .py/.java path inside the search scopes at the candidate, listed
    # from git ls-tree of the candidate only.  No worktree directory entry is
    # listed or statted, and protected names are filtered by name before any
    # blob read happens.

    completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(source.root), "ls-tree", "-r", "-z",
         "--name-only", source.commit, "--", *SEARCH_SCOPES],
        check=True, capture_output=True, text=True,
    )
    return sorted(
        path for path in completed.stdout.split(chr(0))
        if path.endswith((".py", ".java")) and not is_protected(path)
    )


def package_modules(source: CandidateSource) -> list[str]:
    return sorted(p[len("comsol_mcp/"):-len(".py")] for p in candidate_paths(source)
                  if p.startswith("comsol_mcp/") and p.endswith(".py"))


def mapping_for(criterion: dict, source: CandidateSource, blob_lines: dict,
                def_index: dict, test_index: dict, marker_hits: dict) -> dict:
    gate = criterion["id"]
    marker_paths = marker_hits.get(gate, [])
    marker_source_files = [hit for hit in marker_paths if not hit["path"].startswith("tests/")]
    marker_test_files = [hit for hit in marker_paths if hit["path"].startswith("tests/")]

    scoped = criterion.get("token_scope")
    scope_prefixes = tuple(scoped.split("|")) if scoped else ("comsol_mcp/", "tools/")
    token_bindings = []
    unresolved_tokens = []
    for token in criterion["tokens"]:
        definitions = [entry for entry in def_index.get(token, [])
                       if any(entry["path"].startswith(prefix) for prefix in scope_prefixes)]
        references = [hit for hit in marker_hits.get("token:" + token, [])
                      if any(hit["path"].startswith(prefix) for prefix in scope_prefixes)]
        if not definitions and not references:
            unresolved_tokens.append(token)
            continue
        token_bindings.append({
            "token": token,
            "definition_sites": definitions[:4],
            "reference_count": len(references),
            "first_reference_sites": references[:4],
        })

    test_bindings: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add_test(path: str, test: dict, basis: str):
        key = (path, test["name"])
        if key in seen:
            return
        seen.add(key)
        test_bindings.append({"path": path, "test": test["name"],
                              "def_line": test["line"], "end_line": test["end_line"],
                              "binding_basis": basis})

    for hit in marker_test_files:
        for test in test_index.get(hit["path"], []):
            if test["line"] <= hit["line"] <= test["end_line"]:
                add_test(hit["path"], test, "GATE_MARKER_INSIDE_TEST_BODY")
        if not any(test["line"] <= hit["line"] <= test["end_line"]
                   for test in test_index.get(hit["path"], [])):
            # The marker sits in a comment or module-level constant, outside any test
            # body. It is still an in-repo attestation of the criterion identifier, so
            # it is kept together with the marker text that proves it.
            add_test(hit["path"], {"name": "<module-level>", "line": hit["line"],
                                   "end_line": hit["line"]}, "GATE_MARKER_AT_MODULE_LEVEL")
            test_bindings[-1]["marker_text"] = hit["excerpt"]
    for token in criterion["tokens"]:
        for hit in marker_hits.get("token:" + token, []):
            if not hit["path"].startswith("tests/"):
                continue
            for test in test_index.get(hit["path"], []):
                if test["line"] <= hit["line"] <= test["end_line"]:
                    add_test(hit["path"], test, "TOKEN_INSIDE_TEST_BODY")
    for pattern in criterion.get("test_name_patterns", []):
        compiled = re.compile(pattern)
        for path, tests in test_index.items():
            for test in tests:
                if compiled.search(test["name"]):
                    add_test(path, test, "TEST_NAME_PATTERN")

    marker_attested_source = bool(marker_source_files)
    marker_attested_tests = bool(marker_test_files)
    if marker_attested_source and marker_attested_tests:
        mapping_status = "MARKER_ATTESTED_IN_SOURCE_AND_TESTS"
    elif marker_attested_tests:
        mapping_status = "MARKER_ATTESTED_IN_TESTS_ONLY"
    elif marker_attested_source:
        mapping_status = "MARKER_ATTESTED_IN_SOURCE_ONLY"
    elif token_bindings:
        mapping_status = "TOKEN_DERIVED_NO_MARKER"
    elif test_bindings:
        mapping_status = "TEST_SIDE_ONLY"
    else:
        mapping_status = "NO_LOCAL_ATTESTATION"

    result = {
        "criterion_id": gate,
        "reviewer_round": int(gate[1:3]),
        "criterion_text": criterion["criterion_text"],
        "criterion_text_status": ("ATTESTED" if criterion["criterion_text"] else "NOT_ATTESTED_LOCALLY"),
        "criterion_provenance": criterion["criterion_provenance"],
        "marker_attestations": {
            "source_and_tool_files": marker_source_files,
            "test_files": marker_test_files,
            "search_scopes": list(SEARCH_SCOPES),
        },
        "production_bindings": token_bindings,
        "tokens_without_product_site": unresolved_tokens,
        "test_bindings": sorted(test_bindings,
                                key=lambda row: (row["path"], row["def_line"]))[:TEST_BINDING_LIMIT],
        "test_binding_total": len(test_bindings),
        "test_bindings_recorded": min(len(test_bindings), TEST_BINDING_LIMIT),
        "test_binding_limit": TEST_BINDING_LIMIT,
        "mapping_status": mapping_status,
        "audit_recorded_software_run": AUDIT_RECORDED_RUNS.get(gate),
        "audit_recorded_software_run_source": (AUDIT_RECORDED_RUN_SOURCE
                                               if gate in AUDIT_RECORDED_RUNS else None),
        "acceptance_status": "UNVERIFIED",
        "acceptance_reason": (
            "A source marker, a token hit, or an audit-reported software count is not "
            "acceptance. No independent reviewer has approved this criterion against the "
            "frozen candidate, and no native Windows or U11 run has been performed."
        ),
    }
    if criterion.get("candidate_binding_status"):
        result["candidate_binding_status"] = criterion["candidate_binding_status"]
        result["candidate_binding_note"] = criterion["candidate_binding_note"]
    return result


def generate(root: pathlib.Path, commit: str) -> tuple[dict, bytes]:
    source = CandidateSource(root, commit)
    paths = candidate_paths(source)
    lines = {path: source.blob(path).decode("utf-8", "replace").splitlines() for path in paths}

    marker_hits: dict[str, list[dict]] = collections.defaultdict(list)
    gate_ids = [criterion["id"] for criterion in CRITERIA]
    tokens = sorted({token for criterion in CRITERIA for token in criterion["tokens"]})
    for path in paths:
        if path in EXCLUDED_LEDGER_TOOLS:
            continue
        for index, text in enumerate(lines[path], start=1):
            for gate in gate_ids:
                if gate in text:
                    marker_hits[gate].append({"path": path, "line": index,
                                              "excerpt": text.strip()[:160]})
            for token in tokens:
                if token in text:
                    marker_hits["token:" + token].append({"path": path, "line": index,
                                                          "excerpt": text.strip()[:160]})

    def_index = package_def_index(source, package_modules(source))
    test_index: dict[str, list[dict]] = {}
    for path in paths:
        if not path.startswith("tests/") or not path.endswith(".py"):
            continue
        tree = source.module(path)
        if tree is not None:
            test_index[path] = test_functions(tree)

    criteria = [mapping_for(criterion, source, lines, def_index, test_index, marker_hits)
                for criterion in CRITERIA]

    status_counts = collections.Counter(row["mapping_status"] for row in criteria)
    unmapped = [row["criterion_id"] for row in criteria if row["mapping_status"] == "NO_LOCAL_ATTESTATION"]
    payload = {
        "schema": "comsol-mcp-revision-gate-mapping/1",
        "purpose": (
            "Criterion-to-source-to-test mapping for Reviewer 38 through 47 gates, "
            "resolved against the pinned candidate. Not an acceptance record."
        ),
        "candidate_commit": commit,
        "candidate_tree": source.tree,
        "generated_from": "Git blobs of the candidate commit; tests are parsed by AST, never executed.",
        "criterion_count": len(criteria),
        "criterion_identifier_provenance_note": (
            "Reviewer 38-47 reports live outside this repository (isolated reviewer "
            "workspaces under /private/tmp, which are gone). The criterion texts quoted "
            "here come from shared session memory and from the v5.4 audit records; each "
            "carries its reference. Where no record states a criterion, the field is null "
            "and criterion_text_status is NOT_ATTESTED_LOCALLY."
        ),
        "search_record": {
            "scopes": list(SEARCH_SCOPES),
            "files_scanned": len(paths),
            "gate_identifiers_searched": gate_ids,
            "identifiers_with_zero_attestation": [gate for gate in gate_ids if gate not in marker_hits],
        },
        "mapping_status_counts": dict(sorted(status_counts.items())),
        "criteria_without_local_attestation": unmapped,
        "mapping_status_meanings": MAPPING_STATUS_MEANINGS,
        "previously_unmatched_resolution": {
            "R47-3": "Criterion text recovered from shared Reviewer 48 memory; production "
                     "binding now resolved to the managed-backend JavaWorkerError path and the "
                     "_java_worker decode/refusal-proof symbols, with named tests. No in-candidate "
                     "R47-3 marker exists.",
            "R44-2": "No attestation of this identifier exists in the candidate, the audit workspace, "
                     "or shared memory. It stays NO_LOCAL_ATTESTATION; the closest uncovered Reviewer 44 "
                     "subject is recorded as an explicit unconfirmed hypothesis.",
            "R45-1": "No attestation of this identifier anywhere in the local evidence; the search "
                     "record above is the deterministic proof.",
            "R41": "R41-1 through R41-5 criteria recovered from shared Fix Wave 14.9A/Reviewer 42 "
                   "memories and bound to error-code and helper symbols with named tests.",
            "R38-R43 clauses": "Each clause identifier attested by any local or shared record is listed "
                               "with its own bindings; R38-1, R38-6 and R38-8 keep criterion text null "
                               "rather than inventing one.",
        },
        "criteria": criteria,
        "scope": (
            "Static mapping only. No test was executed, no COMSOL or Windows action was taken, "
            "and no gate is marked accepted, passed, or done. Recorded audit counts are kept "
            "with their source and are not re-derived here."
        ),
    }
    payload_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode()
    return payload, payload_bytes


MAPPING_STATUS_MEANINGS = {
    "MARKER_ATTESTED_IN_SOURCE_AND_TESTS":
        "The literal criterion identifier appears in product or tool source and in a test, "
        "so the revision is identifiable in the implementation and in its regression cover.",
    "MARKER_ATTESTED_IN_SOURCE_ONLY":
        "The literal criterion identifier appears only in product or tool source; no test "
        "names it.",
    "MARKER_ATTESTED_IN_TESTS_ONLY":
        "The literal criterion identifier appears only under tests/. No product-source "
        "marker exists.",
    "TOKEN_DERIVED_NO_MARKER":
        "No literal criterion identifier exists in the repository. The bindings come from the "
        "subject tokens recorded for that criterion, so they identify a plausible code and "
        "test region rather than a marker a reviewer wrote into the source.",
    "TEST_SIDE_ONLY":
        "Only test-side evidence was found for the recorded subject.",
    "NO_LOCAL_ATTESTATION":
        "Neither the identifier nor usable subject tokens for this criterion appear anywhere "
        "in the candidate, and the criterion text itself is not attested locally.",
}


TEST_BINDING_LIMIT = 24


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=pathlib.Path)
    parser.add_argument("commit")
    parser.add_argument("output", type=pathlib.Path)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    payload, payload_bytes = generate(args.root, args.commit)
    with args.output.open("wb" if args.overwrite else "xb") as handle:
        handle.write(payload_bytes)
    print(json.dumps({
        "bytes": len(payload_bytes),
        "sha256": sha256_bytes(payload_bytes),
        "criterion_count": payload["criterion_count"],
        "mapping_status_counts": payload["mapping_status_counts"],
        "criteria_without_local_attestation": payload["criteria_without_local_attestation"],
        "mapping_status_meanings": payload["mapping_status_meanings"],
    }, sort_keys=True))


if __name__ == "__main__":
    main()
