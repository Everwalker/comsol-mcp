#!/usr/bin/env python3
"""Self-verify the U01-U12 coverage, provenance and revision-gate ledgers.

The checks are deliberately mechanical.  Every file, symbol, line span, tool name
and hash that the three ledgers assert is re-resolved against the Git blobs of the
pinned candidate commit, so the verification does not depend on the working tree
matching that commit.  Worktree drift is reported as an observation because other
workers may be editing tests at the same time.

Exit code 0 means every check passed.  A non-zero exit code lists the failures.
"""

from __future__ import annotations

import argparse
import re
import ast
import collections
import json
import os
import pathlib
import stat
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _coverage_route_index import (  # noqa: E402
    CandidateSource, is_protected, sha256_bytes, sha256_file, stdio_tool_names,
    symbol_spans, nested_symbol_spans,
)

MAP_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE_U01_U12.json"
PROVENANCE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE_CURRENT_PROVENANCE.json"
GATES_PATH = "docs/universal_mcp_execution/state/REVISION_GATES_R38_R47.json"
CATALOG_PATH = "comsol_mcp/data/g2/02_ACTION_CATALOG.json"
COVERAGE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE.json"
DOD_PATH = "docs/new_session_continuation_20261126/RELEASE_DOD.md"
TARGETS_PATH = "docs/new_session_continuation_20261126/config/TARGETS.json"
REVIEW_PATH = "docs/universal_mcp_execution/state/REVIEW.json"
ACCEPTANCE_SPEC_PATH = "docs/comsol_mcp_design_v1/03_ACCEPTANCE.md"
REGISTRATION_TEST = "tests/test_registration.py"
# Only the three ledgers this toolchain rewrites are exempt from source-drift
# accounting. GENERAL_COVERAGE.json is a pinned input and is never regenerated here.
GENERATED_LEDGER_PATHS = (MAP_PATH, PROVENANCE_PATH, GATES_PATH)

LEDGER_PATHS = (MAP_PATH, PROVENANCE_PATH, GATES_PATH)
STATUS_KEY_HINTS = ("status", "verdict", "disposition", "outcome")
FORBIDDEN_STATUSES = {
    "PASS", "DONE", "VERIFIED", "ACCEPTED", "COMPLETE", "COMPLETED", "GREEN",
    "PASSED", "UNIVERSAL_CORE_VERIFIED_SCOPED",
}
ALLOWED_STATUSES_WITHOUT_ACCEPTANCE = {
    "UNVERIFIED", "NOT_RUN", "NOT_ESTABLISHED_BY_MAPPING", "BLOCKED",
    "NOT_ASSESSED_BY_STATIC_MAPPING", "UNKNOWN",
}


class Checker:
    def __init__(self):
        self.failures: list[str] = []
        self.counts: collections.Counter = collections.Counter()

    def check(self, condition: bool, label: str, detail: str = "") -> None:
        if condition:
            self.counts[label] += 1
        else:
            self.failures.append(f"{label}: {detail}" if detail else label)

    def count(self, label: str) -> None:
        self.counts[label] += 1


def blob_lines(source: CandidateSource, path: str) -> list[str]:
    raw = source.blob(path)
    if raw is None:
        return []
    return raw.decode("utf-8").splitlines()


def candidate_changed_paths(source: CandidateSource) -> list[str]:
    """The ``comsol_mcp/**`` and ``tests/**`` paths the candidate commit changed."""

    import subprocess
    completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(source.root), "diff-tree",
         "--no-commit-id", "--name-only", "-r", "-c", source.commit],
        check=True, capture_output=True, text=True,
    )
    return sorted(path for path in completed.stdout.split()
                  if path.startswith(("comsol_mcp/", "tests/")) and not is_protected(path))


def candidate_tree_paths(source: CandidateSource) -> list[str]:
    # Every comsol_mcp/** or tests/** path present in the candidate tree, listed
    # from git ls-tree.  Protected names are filtered by name before anything
    # is read, so no protected blob or worktree entry is ever touched.

    import subprocess
    completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(source.root), "ls-tree", "-r", "-z",
         "--name-only", source.commit, "--", "comsol_mcp/", "tests/"],
        check=True, capture_output=True, text=True,
    )
    return sorted(path for path in completed.stdout.split(chr(0))
                  if path and not is_protected(path))


def ledger_path_rejection(path: object) -> str:
    """Return why a ledger-supplied path must never be opened, or "" when safe.

    The provenance artifact is data, not trusted input.  Before any blob read,
    worktree stat or hash, the name must be a plain repo-relative path with no
    escape component, and it must not match a protected-name pattern.
    """

    if not isinstance(path, str) or not path:
        return "not_a_relative_path"
    if path.startswith("/") or (len(path) > 1 and path[1] == ":"):
        return "not_a_relative_path"
    if chr(92) in path or path.split("/")[0].endswith(":"):
        return "not_a_relative_path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "path_escape"
    if is_protected(path):
        return "protected_name"
    return ""


def worktree_entry_state(root: pathlib.Path, relpath: str) -> str:
    """Classify a worktree entry using lstat only, never following a symlink.

    The relpath argument must already have passed ledger_path_rejection.
    """

    parts = relpath.split("/")
    current = root
    final = None
    for index, part in enumerate(parts):
        current = current / part
        try:
            final = os.lstat(current)
        except OSError:
            return "MISSING"
        if stat.S_ISLNK(final.st_mode):
            return "SYMLINK"
        if index < len(parts) - 1 and not stat.S_ISDIR(final.st_mode):
            return "ANCESTOR_NOT_A_DIRECTORY"
    return ("REGULAR" if final is not None and stat.S_ISREG(final.st_mode)
            else "NOT_A_REGULAR_FILE")


def live_drift_observation(root: pathlib.Path, provenance: dict, check: Checker) -> dict:
    """Re-hash the worktree copies now, so stale provenance cannot hide new edits.

    Ledger names are untrusted input: each is screened for protected names and
    path escapes before anything is opened, and every entry is inspected with
    lstat so a symlinked component is rejected rather than followed.  This scan
    records check failures, so the emitted summary must be built only after it
    has run.
    """

    live_drift: list[str] = []
    rejected_entries: list[str] = []
    for row in provenance["tracked_source_hashes"]:
        path = row.get("path")
        reason = ledger_path_rejection(path)
        if reason:
            check.check(False, "live_drift_scan_path_rejected", repr(path) + ": " + reason)
            continue
        if path in GENERATED_LEDGER_PATHS:
            continue
        state = worktree_entry_state(root, path)
        if state == "MISSING":
            live_drift.append(path)
        elif state != "REGULAR":
            check.check(False, "live_drift_scan_entry_not_a_plain_file",
                        path + ": " + state)
            rejected_entries.append(path)
        elif sha256_file(root / path) != row.get("candidate_sha256"):
            live_drift.append(path)
    return {
        "path_count": len(live_drift),
        "paths": live_drift,
        "rejected_entry_count": len(rejected_entries),
        "rejected_entries": rejected_entries,
        "note": "Re-hashed at verification time using lstat only; protected names, "
                "path escapes and symlinked entries are rejected rather than read. "
                "Drift stays an observation because other workers may hold "
                "uncommitted edits, but an entry that is not a plain file fails.",
    }


def checker_results(check: Checker) -> dict:
    """The check tally as of this call, so build it after every check has run."""

    return {
        "checks_passed": sum(check.counts.values()),
        "check_kind_counts": dict(sorted(check.counts.items())),
        "failure_count": len(check.failures),
        "failures": check.failures[:40],
    }


def verify_tracked_hashes(source: CandidateSource, provenance: dict, check: Checker) -> None:
    """Every tracked source hash must equal the pinned candidate blob, exactly once."""

    seen = set()
    safe_rows = []
    for row in provenance["tracked_source_hashes"]:
        path = row.get("path")
        reason = ledger_path_rejection(path)
        if reason:
            # A legacy ledger name must never reach git, the worktree or a hash.
            check.check(False, "provenance_tracked_path_rejected",
                        repr(path) + ": " + reason)
            continue
        check.check(path not in seen, "provenance_tracked_path_listed_once", path)
        seen.add(path)
        safe_rows.append(row)
        blob = source.blob(path)
        check.check(blob is not None, "provenance_tracked_path_exists_at_candidate", path)
        if blob is None:
            continue
        actual = sha256_bytes(blob)
        check.check(row["candidate_sha256"] == actual,
                    "provenance_tracked_hash_matches_candidate",
                    f"{path} recorded {row['candidate_sha256'][:12]} candidate {actual[:12]}")
        check.check(row["candidate_bytes"] == len(blob), "provenance_tracked_bytes_match", path)
    check.check(provenance["tracked_source_count"] == len(seen)
                == len(provenance["tracked_source_hashes"]),
                "provenance_tracked_count_consistent",
                f"{provenance['tracked_source_count']} vs {len(seen)}")
    check.check(len(seen) >= 58, "provenance_tracks_at_least_the_historical_58_files",
                str(len(seen)))
    # The ledgers this toolchain regenerates drift from the candidate by design, so
    # they are counted apart from real source drift.
    ledger_paths = set(provenance["candidate"]["generated_ledger_paths"])
    check.check(ledger_paths == set(GENERATED_LEDGER_PATHS),
                "provenance_generated_ledger_paths_match", str(sorted(ledger_paths)))
    source_drift = [row["path"] for row in safe_rows
                    if row["worktree_status"] not in ("MATCHES_CANDIDATE_BLOB",
                                                      "GENERATED_LEDGER_CANDIDATE_BINDING_ONLY")]
    check.check(provenance["candidate"]["worktree_hash_mismatch_count"] == len(source_drift),
                "provenance_source_drift_count_consistent", str(source_drift))
    for row in safe_rows:
        if row["path"] in ledger_paths:
            check.check(row["worktree_sha256"] is None,
                        "generated_ledger_records_no_self_worktree_hash", row["path"])
    zero_hash_mismatch = all(row["candidate_sha256"] == sha256_bytes(source.blob(row["path"]))
                             for row in safe_rows)
    check.check(zero_hash_mismatch, "zero_candidate_hash_mismatches_across_tracked_roster")
    # Every product or test file the candidate itself touched must appear in the
    # roster, otherwise the ledger would be silent about a candidate edit.
    tracked = {row["path"] for row in safe_rows}
    for path in candidate_changed_paths(source):
        check.check(path in tracked, "provenance_tracks_candidate_commit_change", path)
    # A multi-commit range can add source or test files the single candidate
    # commit never re-touched, so the roster must cover the whole candidate tree
    # under comsol_mcp/ and tests/ for those file types.
    for path in candidate_tree_paths(source):
        if path.endswith((".py", ".java")):
            check.check(path in tracked, "provenance_tracks_candidate_tree_source_file", path)


def verify_contract_hashes(source: CandidateSource, ledger: dict, provenance: dict,
                           check: Checker) -> None:
    expected = {
        CATALOG_PATH: ledger["source_identity"]["catalog_sha256"],
        COVERAGE_PATH: ledger["source_identity"]["coverage_sha256"],
        DOD_PATH: ledger["source_identity"]["universal_dod_sha256"],
        TARGETS_PATH: ledger["source_identity"]["targets_sha256"],
        REVIEW_PATH: ledger["source_identity"]["review_json_sha256"],
        ACCEPTANCE_SPEC_PATH: ledger["source_identity"]["acceptance_spec_sha256"],
        REGISTRATION_TEST: ledger["source_identity"]["registration_test_sha256"],
    }
    for path, recorded in expected.items():
        blob = source.blob(path)
        check.check(blob is not None, "ledger_contract_path_exists", path)
        if blob is None:
            continue
        check.check(recorded == sha256_bytes(blob), "ledger_contract_hash_matches_candidate",
                    f"{path} recorded {recorded[:12]} candidate {sha256_bytes(blob)[:12]}")
    contracts = provenance["current_contracts"]
    for key, path in (("action_catalog", CATALOG_PATH), ("coverage_ledger", COVERAGE_PATH)):
        recorded = contracts[key]["sha256"]
        check.check(recorded == sha256_bytes(source.blob(path)),
                    "provenance_contract_hash_matches_candidate",
                    f"{key} recorded {recorded[:12]}")
    check.check(contracts["frozen_dod_markdown"]["sha256"] == sha256_bytes(source.blob(DOD_PATH)),
                "provenance_dod_hash_matches_candidate")
    check.check(contracts["action_catalog"]["operation_count"] == 275
                == contracts["action_catalog"]["unique_operation_ids"],
                "provenance_catalog_operation_count_275",
                str(contracts["action_catalog"]["operation_count"]))


def verify_action_rows(source: CandidateSource, ledger: dict, check: Checker) -> None:
    catalog = json.loads(source.blob(CATALOG_PATH))
    coverage = json.loads(source.blob(COVERAGE_PATH))
    catalog_ids = {row["operation_id"] for row in catalog["operations"]}
    coverage_ids = {row["operation_id"] for row in coverage["actions"]}
    action_ids = {row["operation_id"] for row in ledger["actions"]}
    check.check(len(catalog_ids) == 275, "catalog_operation_count_275", str(len(catalog_ids)))
    check.check(catalog_ids == action_ids, "action_rows_equal_catalog")
    check.check(catalog_ids == coverage_ids, "coverage_ledger_equal_catalog")
    check.check(len(ledger["actions"]) == 275, "action_row_count_275", str(len(ledger["actions"])))
    for operation_id in ledger["reconciliation"]["added_action_ids"]:
        row = next(r for r in ledger["actions"] if r["operation_id"] == operation_id)
        check.check(bool(row["candidate_test_files"]), "added_row_has_current_test_refs",
                    operation_id)
        check.check(bool(row["handler_paths_present"]), "added_row_has_handler_paths",
                    operation_id)

    tools = set(stdio_tool_names(source.module(REGISTRATION_TEST)))
    check.check(len(tools) == 116, "stdio_tool_count_116", str(len(tools)))

    span_cache: dict[str, dict] = {}
    line_cache: dict[str, list[str]] = {}

    def definition_spans(path: str) -> dict:
        if path not in span_cache:
            tree = source.module(path)
            span_cache[path] = nested_symbol_spans(tree) if tree else {}
        return span_cache[path]

    for row in ledger["actions"]:
        operation_id = row["operation_id"]
        check.check(row["status"] == "UNVERIFIED", "action_row_status_unverified", operation_id)
        implementation = row["current_implementation"]
        check.check(implementation["route_table"] != "NOT_BOUND",
                    "action_row_bound_to_route_table", operation_id)
        path = implementation.get("publishing_module")
        if path:
            lines = line_cache.setdefault(path, blob_lines(source, path))
            check.check(bool(lines), "route_publishing_module_present", path)
            for key in ("table_line", "table_end_line", "operations_entry_line"):
                value = implementation.get(key)
                if value is None:
                    continue
                in_range = 1 <= value <= len(lines)
                check.check(in_range, "route_table_line_in_range",
                            f"{operation_id} {key}={value} len={len(lines)}")
            entry_line = implementation.get("operations_entry_line")
            if entry_line and 1 <= entry_line <= len(lines):
                # The OPERATIONS key may be a literal or a module-level Name constant
                # such as OPERATION_ID, which the generator resolves through that alias.
                aliased = ("OPERATION_ID" in lines[entry_line - 1]
                           and any(row.strip() == f'OPERATION_ID = "{operation_id}"'
                                   for row in lines))
                check.check(operation_id in lines[entry_line - 1] or aliased,
                            "operations_entry_line_names_operation",
                            f"{operation_id} line {entry_line}: {lines[entry_line - 1][:80]}")
            handler = implementation.get("handler_binding")
            if handler:
                handler_path = handler["path"]
                handler_lines = line_cache.setdefault(handler_path, blob_lines(source, handler_path))
                check.check(bool(handler_lines), "handler_path_present", handler_path)
                found = definition_spans(handler_path).get(handler["symbol"], [])
                matching = [span for span in found
                            if span[0] == handler["line"] and span[1] == handler["end_line"]]
                check.check(bool(matching), "handler_symbol_span_resolves",
                            f"{operation_id} {handler_path}:{handler['symbol']} "
                            f"recorded {handler['line']}-{handler['end_line']} ast {found}")
                if matching and 1 <= handler["line"] <= len(handler_lines):
                    check.check("def " + handler["symbol"] in handler_lines[handler["line"] - 1],
                                "handler_def_line_is_a_definition",
                                f"{handler_path}:{handler['line']}")
        sites = implementation.get("implementation_sites", [])
        check.check(len(sites) <= implementation.get("implementation_site_count", 0),
                    "implementation_sites_not_over_reported", operation_id)
        for site in sites:
            site_lines = line_cache.setdefault(site["path"], blob_lines(source, site["path"]))
            line = site["line"]
            check.check(1 <= line <= len(site_lines)
                        and operation_id in site_lines[line - 1],
                        "implementation_site_names_operation",
                        f"{operation_id} {site['path']}:{line}")
        for ref in row["regression_tests"]:
            tree = source.module(ref["test_file"])
            check.check(tree is not None, "regression_test_file_present", ref["test_file"])
            if tree is None:
                continue
            spans = test_spans_by_name(tree)
            candidates = spans.get(ref["test_function"], [])
            check.check((ref["def_line"], ref["def_end_line"]) in candidates,
                        "regression_test_def_span_resolves",
                        f"{ref['test_file']}:{ref['test_function']} recorded "
                        f"{ref['def_line']}-{ref['def_end_line']} ast {candidates}")
        for name in row["stdio_routes"]["registered_stdio_tool_names"]:
            check.check(name in tools, "stdio_route_name_registered", f"{operation_id} -> {name}")


def test_spans_by_name(tree: ast.Module) -> dict[str, list[tuple[int, int]]]:
    """Definition spans per test name; one name may be defined more than once."""

    spans: dict[str, list[tuple[int, int]]] = {}
    for node in _test_nodes(tree):
        spans.setdefault(node["name"], []).append((node["line"], node["end_line"]))
    return spans


def _test_nodes(tree: ast.Module) -> list[dict]:
    return [{"name": node.name, "line": node.lineno, "end_line": node.end_lineno}
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")]


def verify_frozen_contract_refs(source: CandidateSource, ledger: dict, check: Checker) -> None:
    spec_lines = blob_lines(source, ACCEPTANCE_SPEC_PATH)
    check.check(len(ledger["assertions"]) == 427, "assertion_count_427",
                str(len(ledger["assertions"])))
    check.check(len(ledger["tests"]) == 60, "test_count_60", str(len(ledger["tests"])))
    for row in ledger["assertions"]:
        reference = row["original_spec_ref"]
        check.check(row["evidence_status"] == "NOT_RUN", "assertion_evidence_status_not_run",
                    row["assertion_id"])
        line = reference.get("matched_line")
        check.check(line is not None, "assertion_spec_line_resolved", row["assertion_id"])
        if line is None:
            continue
        check.check(1 <= line <= len(spec_lines), "assertion_spec_line_in_range",
                    f"{row['assertion_id']} line {line} of {len(spec_lines)}")
        if 1 <= line <= len(spec_lines):
            check.check(row["text"] in spec_lines[line - 1], "assertion_spec_line_matches_text",
                        f"{row['assertion_id']} -> {spec_lines[line - 1][:80]}")
        header = reference.get("original_test_section_header_line")
        check.check(header is not None, "assertion_spec_section_resolved", row["assertion_id"])
        if header and 1 <= header <= len(spec_lines):
            check.check(spec_lines[header - 1].startswith("## " + row["test_id"]),
                        "assertion_spec_section_header_matches_test",
                        f"{row['assertion_id']} -> {spec_lines[header - 1][:60]}")
    for row in ledger["tests"]:
        reference = row["original_spec_ref"]
        check.check(row["current_case_status"] == "NOT_RUN", "test_case_status_not_run", row["id"])
        header = reference.get("original_test_section_header_line")
        check.check(header is not None, "test_spec_section_resolved", row["id"])
        if header and 1 <= header <= len(spec_lines):
            check.check(spec_lines[header - 1].startswith("## " + row["id"]),
                        "test_spec_section_header_matches",
                        f"{row['id']} -> {spec_lines[header - 1][:60]}")


def verify_inherited_gap_pointers(source: CandidateSource, ledger: dict,
                                  check: Checker) -> None:
    """Every Desktop adapter pointer inherited from the prior map must resolve now."""

    rescan = ledger.get("inherited_gap_pointer_rescan")
    check.check(rescan is not None, "ledger_has_gap_pointer_rescan")
    if rescan is None:
        return
    checked = 0
    for gap in ledger["known_gaps"]:
        for operation_id, route in (gap.get("route_by_operation") or {}).items():
            for platform, detail in (route.get("platforms") or {}).items():
                for location in detail.get("method_locations", []):
                    checked += 1
                    path = location["path"]
                    tree = source.module(path)
                    check.check(tree is not None, "gap_pointer_file_present", path)
                    if tree is None:
                        continue
                    symbol = location["symbol"]
                    spans = nested_symbol_spans(tree)
                    candidates = spans.get(symbol) or spans.get(symbol.split(".")[-1], [])
                    check.check(
                        (location["line"], location["end_line"]) in candidates,
                        "gap_pointer_span_resolves",
                        f"{operation_id}/{platform} {symbol} recorded "
                        f"{location['line']}-{location['end_line']} ast {candidates}")
                    check.check(location.get("candidate_resolution")
                                in ("EXACT_AST_SYMBOL", "CURRENT_SPAN_DIFFERS"),
                                "gap_pointer_resolution_recorded",
                                f"{operation_id}/{platform} {symbol}")
    check.check(checked == rescan["method_locations_carried"],
                "gap_pointer_rescan_count_matches",
                f"{checked} vs {rescan['method_locations_carried']}")


def verify_u06_route_mapping(source: CandidateSource, ledger: dict, check: Checker) -> None:
    mapping = ledger["u06_route_mapping"]
    dod_lines = blob_lines(source, DOD_PATH)
    frozen = mapping["frozen_clause_source"]
    check.check(dod_lines[frozen["line"] - 1] == frozen["text"], "u06_frozen_clause_line_matches")
    check.check(len(mapping["subassertion_clauses"]) == 96, "u06_subassertion_count_96",
                str(len(mapping["subassertion_clauses"])))
    check.check(not mapping["unmapped_subassertion_ids"], "u06_all_subassertions_mapped",
                str(mapping["unmapped_subassertion_ids"]))
    for row in mapping["subassertion_clauses"]:
        check.check(row["evidence_status"] == "NOT_RUN", "u06_subassertion_not_run",
                    row["assertion_id"])
        check.check(bool(row["dod_clause_ids"]), "u06_subassertion_has_clause",
                    row["assertion_id"])
        known = {clause["clause_id"] for clause in mapping["dod_clauses"]}
        check.check(set(row["dod_clause_ids"]) <= known, "u06_clause_id_defined",
                    row["assertion_id"])

    for clause in mapping["dod_clauses"]:
        for route in clause["public_route_candidates"]:
            known_routes = {entry["operation_id"] for entry in mapping["public_routes"]}
            check.check(route in known_routes, "u06_clause_route_defined",
                        f"{clause['clause_id']} -> {route}")

    line_cache: dict[str, list[str]] = {}
    for route in mapping["public_routes"]:
        for anchor in route["verified_anchors"]:
            path = anchor["path"]
            lines = line_cache.setdefault(path, blob_lines(source, path))
            recorded = anchor["verified_candidate_lines"]
            check.check(bool(recorded), "u06_route_anchor_found",
                        f"{route['operation_id']} {anchor['anchor_label']}")
            for line in recorded:
                in_range = 1 <= line <= len(lines)
                check.check(in_range, "u06_route_anchor_line_in_range",
                            f"{path}:{line} needle {anchor['needle']!r}")
                if in_range:
                    check.check(anchor["needle"] in lines[line - 1],
                                "u06_route_anchor_needle_on_line",
                                f"{path}:{line} needle {anchor['needle']!r}")
        entry = route.get("operations_table_entry_line")
        if entry:
            first = entry[0] if isinstance(entry, list) else entry
            check.check(isinstance(first, int) and first >= 1,
                        "u06_route_operations_entry_line_present", route["operation_id"])

    roles = collections.Counter(site.get("guard_site_role")
                                for site in mapping["evalpoint_guard_sites"])
    check.check(roles["RAISE_SITE"] == 8 and roles["REFUSAL_CODE_DECLARATION"] == 1,
                "u06_guard_site_roles_classified", str(dict(roles)))
    for site in mapping["evalpoint_guard_sites"]:
        if site.get("guard_site_role") == "RAISE_SITE":
            check.check(bool(site.get("containing_symbol")), "u06_raise_site_has_symbol",
                        f"{site['path']}:{site['raise_code_line']}")
        lines = line_cache.setdefault(site["path"], blob_lines(source, site["path"]))
        line = site["raise_code_line"]
        check.check(1 <= line <= len(lines), "u06_guard_line_in_range",
                    f"{site['path']}:{line}")
        if 1 <= line <= len(lines):
            check.check("POINT_IDENTITY_UNVERIFIED" in lines[line - 1],
                        "u06_guard_line_names_code", f"{site['path']}:{line}")
        symbol = site.get("containing_symbol")
        if symbol:
            spans = nested_symbol_spans(source.module(site["path"]))
            check.check(any(start <= line <= stop for start, stop in spans.get(symbol, [])),
                        "u06_guard_containing_symbol_span",
                        f"{site['path']}:{line} in {symbol} {spans.get(symbol)}")
    check.check(mapping["adjudication"]["u06_status"] == "UNVERIFIED", "u06_status_unverified")
    check.check(mapping["adjudication"]["no_pass_claim"] is True, "u06_no_pass_claim")


def verify_revision_gates(source: CandidateSource, gates: dict, check: Checker) -> None:
    rounds = collections.Counter()
    for criterion in gates["criteria"]:
        criterion_id = criterion["criterion_id"]
        rounds[criterion["reviewer_round"]] += 1
        check.check(criterion["acceptance_status"] == "UNVERIFIED",
                    "gate_acceptance_status_unverified", criterion_id)
        recorded = criterion["test_bindings"]
        check.check(len(recorded) == min(criterion["test_binding_total"],
                                         criterion["test_binding_limit"]),
                    "gate_test_binding_record_count_consistent",
                    f"{criterion_id} recorded {len(recorded)} of {criterion['test_binding_total']}")
        check.check(len(recorded) <= criterion["test_binding_total"],
                    "gate_test_binding_not_over_reported", criterion_id)
        for binding in criterion["test_bindings"]:
            tree = source.module(binding["path"])
            check.check(tree is not None, "gate_test_file_present", binding["path"])
            if tree is None:
                continue
            if binding["test"] == "<module-level>":
                # This shape records a criterion identifier found in a comment or
                # module constant instead of inside a test body.
                lines = blob_lines(source, binding["path"])
                line = binding["def_line"]
                check.check(binding["binding_basis"] == "GATE_MARKER_AT_MODULE_LEVEL",
                            "gate_module_level_binding_basis",
                            f"{criterion_id} {binding['path']}:{line}")
                shown = lines[line - 1][:80] if 1 <= line <= len(lines) else ""
                check.check(1 <= line <= len(lines) and criterion_id in lines[line - 1],
                            "gate_module_level_marker_on_line",
                            f"{criterion_id} {binding['path']}:{line} -> {shown}")
                continue
            spans = test_spans_by_name(tree)
            candidates = spans.get(binding["test"], [])
            check.check((binding["def_line"], binding["end_line"]) in candidates,
                        "gate_test_binding_span_resolves",
                        f"{criterion_id} {binding['path']}:{binding['test']} recorded "
                        f"{binding['def_line']}-{binding['end_line']} ast {candidates}")
        for production in criterion["production_bindings"]:
            for site in production["first_reference_sites"]:
                lines = blob_lines(source, site["path"])
                line = site["line"]
                check.check(1 <= line <= len(lines), "gate_production_site_line_in_range",
                            f"{criterion_id} {site['path']}:{line}")
                if 1 <= line <= len(lines):
                    check.check(production["token"] in lines[line - 1],
                                "gate_production_site_token_on_line",
                                f"{criterion_id} {site['path']}:{line} "
                                f"token {production['token']!r}")
        for attestation in (criterion["marker_attestations"]["source_and_tool_files"]
                            + criterion["marker_attestations"]["test_files"]):
            lines = blob_lines(source, attestation["path"])
            line = attestation["line"]
            check.check(1 <= line <= len(lines), "gate_marker_line_in_range",
                        f"{criterion_id} {attestation['path']}:{line}")
            if 1 <= line <= len(lines):
                check.check(criterion_id in lines[line - 1],
                            "gate_marker_line_names_the_criterion",
                            f"{criterion_id} {attestation['path']}:{line} "
                            f"-> {lines[line - 1][:80]}")
    check.check(gates["criterion_count"] == len(gates["criteria"]) == 39,
                "gate_criterion_count_39", str(gates["criterion_count"]))
    check.check(sorted(rounds) == [38, 39, 40, 41, 42, 43, 44, 45, 46, 47],
                "gate_rounds_cover_r38_r47", str(sorted(rounds.items())))
    check.check(gates["candidate_commit"] == source.commit, "gate_candidate_commit_matches")


def verify_no_acceptance_inflation(ledgers: dict[str, dict], review: dict,
                                   check: Checker) -> None:
    """No ledger may carry an acceptance-looking value in a status-shaped field.

    The scan is keyed rather than textual: a key must look like a status, verdict,
    disposition or outcome before its value is judged.  Frozen assertion *kind*
    labels such as PASS (the 通过标准 line of an original test) are not statuses and
    stay untouched.
    """

    def walk(node, path: str, ledger_name: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{path}.{key}"
                if isinstance(value, str) and any(hint in key.lower() for hint in STATUS_KEY_HINTS):
                    if value.upper() in FORBIDDEN_STATUSES:
                        check.failures.append(
                            f"acceptance_inflation:{ledger_name} {child} = {value}")
                    check.counts["status_field_scanned"] += 1
                walk(value, child, ledger_name)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]", ledger_name)

    for ledger_name, payload in ledgers.items():
        walk(payload, "$", ledger_name)

    map_ledger = ledgers[MAP_PATH]
    check.check(map_ledger["summary"]["action_status_counts"] == {"UNVERIFIED": 275},
                "all_action_rows_unverified", str(map_ledger["summary"]["action_status_counts"]))
    check.check(map_ledger["summary"]["assertion_evidence_status_counts"] == {"NOT_RUN": 427},
                "all_assertions_not_run",
                str(map_ledger["summary"]["assertion_evidence_status_counts"]))
    check.check(map_ledger["summary"]["test_case_status_counts"] == {"NOT_RUN": 60},
                "all_tests_not_run", str(map_ledger["summary"]["test_case_status_counts"]))
    acceptance = map_ledger["acceptance"]
    check.check(acceptance["review_json_status"] == "NOT_RUN", "review_json_still_not_run",
                acceptance["review_json_status"])
    check.check(acceptance["overall_product_acceptance"] == "NOT_RUN",
                "overall_product_acceptance_not_run")
    check.check(review.get("status") == "NOT_RUN", "review_json_file_still_not_run",
                str(review.get("status")))
    check.check(not review.get("main_session_id") and not review.get("reviewer_session_id")
                and not review.get("candidate_identity") and not review.get("findings"),
                "review_json_has_no_reviewer_identity", str(review))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("candidate", nargs="?", help="candidate revision (default: coverage ledger pin)")
    parser.add_argument("--code-commit", help="explicit candidate revision or ledger-check")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable summary")
    parser.add_argument("--sha256-table", action="store_true",
                        help="include the input/output SHA-256 table")
    args = parser.parse_args()

    root = pathlib.Path(args.root).resolve()
    import subprocess
    check = Checker()

    # The three ledgers are the artifacts under test, so they are read from the
    # worktree.  Everything they *assert about* is resolved against the pinned
    # candidate blobs below, which keeps the check independent of the worktree.
    ledger_bytes: dict[str, bytes] = {}
    ledgers: dict[str, dict] = {}
    for path in LEDGER_PATHS:
        ledger_bytes[path] = (root / path).read_bytes()
        ledgers[path] = json.loads(ledger_bytes[path].decode("utf-8"))
        check.count("ledgers_loaded")

    ledger = ledgers[MAP_PATH]
    provenance = ledgers[PROVENANCE_PATH]
    gates = ledgers[GATES_PATH]

    if args.candidate and args.code_commit:
        parser.error("specify the candidate only once")
    revision = args.code_commit or args.candidate
    if revision is None or args.code_commit == "ledger-check":
        revision = ledger["source_identity"]["source_candidate_commit"]
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            parser.error("coverage ledger must pin a full Git commit SHA")
    resolved = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "rev-parse", "--verify",
         "--end-of-options", f"{revision}^{{commit}}"],
        capture_output=True, text=True)
    if resolved.returncode:
        parser.error(f"cannot resolve candidate {revision!r} in local Git history")
    commit = resolved.stdout.strip()
    source = CandidateSource(root, commit)

    check.check(ledger["source_identity"]["source_candidate_commit"] == commit,
                "ledger_pinned_to_requested_candidate",
                f"{ledger['source_identity']['source_candidate_commit']} != {commit}")
    check.check(provenance["candidate"]["commit"] == commit, "provenance_pinned_to_requested_candidate")
    check.check(gates["candidate_commit"] == commit, "gates_pinned_to_requested_candidate")
    check.check(ledger["source_identity"]["source_candidate_tree"] == source.tree,
                "ledger_candidate_tree_matches")
    check.check(ledger["source_identity"]["provenance_artifact"]["sha256"]
                == sha256_bytes(ledger_bytes[PROVENANCE_PATH]),
                "ledger_provenance_hash_matches_written_artifact")
    check.check(ledger["source_identity"]["revision_gates_artifact"]["sha256"]
                == sha256_bytes(ledger_bytes[GATES_PATH]),
                "ledger_gates_hash_matches_written_artifact")

    verify_tracked_hashes(source, provenance, check)
    verify_contract_hashes(source, ledger, provenance, check)
    verify_action_rows(source, ledger, check)
    verify_frozen_contract_refs(source, ledger, check)
    verify_inherited_gap_pointers(source, ledger, check)
    verify_u06_route_mapping(source, ledger, check)
    verify_revision_gates(source, gates, check)
    review = json.loads(source.blob(REVIEW_PATH).decode("utf-8"))
    verify_no_acceptance_inflation(ledgers, review, check)

    drift = {"candidate_blob_view": "authoritative",
             "worktree_hash_mismatch_count": provenance["candidate"]["worktree_hash_mismatch_count"],
             "worktree_drift_paths": provenance["candidate"]["worktree_drift_paths"]}

    # The live scan can record failures (a symlinked or escaping ledger entry is
    # a defect), so it runs before the tally is frozen into the summary.  Building
    # the tally first would report failure_count 0 while still exiting 1.
    live_observation = live_drift_observation(root, provenance, check)

    summary = {
        "candidate_commit": commit,
        "candidate_tree": source.tree,
        **checker_results(check),
        "worktree_drift_observation": drift,
        "live_worktree_drift_observation": live_observation,
    }
    if args.sha256_table:
        rows = []
        for path in (MAP_PATH, PROVENANCE_PATH, GATES_PATH, CATALOG_PATH, COVERAGE_PATH,
                     DOD_PATH, TARGETS_PATH, REVIEW_PATH, ACCEPTANCE_SPEC_PATH,
                     REGISTRATION_TEST):
            worktree = root / path
            blob = source.blob(path)
            rows.append({
                "path": path,
                "candidate_blob_sha256": sha256_bytes(blob) if blob is not None else None,
                "worktree_sha256": sha256_file(worktree) if worktree.is_file() else None,
            })
        summary["sha256_table"] = rows

    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if not check.failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
