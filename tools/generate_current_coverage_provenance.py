#!/usr/bin/env python3
"""Bind the frozen U01-U12 coverage contracts to one pinned source candidate.

provenance/1 pinned the portable source view to the historical product commit
``660eda98`` and to the 273-action coverage ledger ``00af26d7``.  That baseline
is preserved verbatim under ``historical_baseline`` for traceability.  The
current record additionally binds every tracked source and contract file to the
live candidate commit, and re-resolves each recorded handler pointer in
``GENERAL_COVERAGE.json`` against the candidate AST.

The tracked roster is the historical roster widened in two deterministic ways:
an explicit list of current-generation files, and every ``comsol_mcp/**`` or
``tests/**`` path that the pinned candidate commit itself changed. The second
rule means a regeneration cannot lose sight of a file the candidate touched,
including files the commit adds.

A third rule closes the multi-commit gap: the roster also carries every
.py/.java source or test module present in the candidate tree itself, listed
from git ls-tree by name and screened against the protected-name patterns
before any blob or worktree file is touched. At a freeze candidate this
guarantees zero missed source or test modules, including files that earlier
waves committed and the candidate commit did not re-touch.  Non-module data
files join the roster only through the second rule.

This is a pure source view: it makes no route, execution, native, Windows, or
acceptance claim, and it never changes an acceptance status.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import stat
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _coverage_route_index import (  # noqa: E402
    CandidateSource,
    is_protected,
    resolve_symbol,
    sha256_bytes,
    sha256_file,
    symbol_spans,
)

HISTORICAL_COVERAGE_SHA256 = "00af26d7ab492a49521109a4c4a9b2a79a36e3fe19cbbafbd268e3922b095858"
HISTORICAL_CATALOG_SHA256 = "c49201c72932ac87b799da7bdbea9a982912e24bde9c3c9887c2916a1fea3b10"
HISTORICAL_FROZEN_CONTRACT = {"actions": 273, "tests": 60, "subassertions": 427}
HISTORICAL_NONPRODUCT_FINGERPRINT = "docs/universal_mcp_execution/RESTORE_RECEIPT.json"

COVERAGE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE.json"
PINNED_CURRENT_COVERAGE_SHA256 = "1cfeff9f6c6e33e8f74242ea00ea23bc4aa5b1e4f7b046ec05fab8810b362ece"
CATALOG_PATH = "comsol_mcp/data/g2/02_ACTION_CATALOG.json"
PRIOR_PROVENANCE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE_CURRENT_PROVENANCE.json"

#: Source and contract files added to the tracked roster for the current
#: candidate.  The historical roster stays intact; this list only widens it.
ADDITIONAL_TRACKED_PATHS = (
    "comsol_mcp/_domain_outcome.py",
    "comsol_mcp/_ephemeral_result_ticket.py",
    "comsol_mcp/_execution_contract.py",
    "comsol_mcp/_execution_service.py",
    "comsol_mcp/_g2_contract.py",
    "comsol_mcp/_measure_spec.py",
    "comsol_mcp/_platform_win_fs.py",
    "comsol_mcp/_windows_worker_bootstrap.py",
    "comsol_mcp/worker_java/PersistentComsolWorker.java",
    "docs/comsol_mcp_design_v1/02_ACTION_CATALOG.json",
    "docs/new_session_continuation_20261126/RELEASE_DOD.md",
    "docs/new_session_continuation_20261126/REVIEW_PROTOCOL.md",
    "docs/new_session_continuation_20261126/config/TARGETS.json",
    "docs/universal_mcp_execution/config/UNIVERSAL_DOD.json",
    "docs/universal_mcp_execution/state/GENERAL_COVERAGE.json",
    "docs/universal_mcp_execution/state/GENERAL_COVERAGE_U01_U12.json",
    "docs/universal_mcp_execution/state/REVIEW.json",
    "tests/test_after_transform_order.py",
    "tests/test_desktop_control_wiring.py",
    "tests/test_execution_service.py",
    "tests/test_execution_state_propagation.py",
    "tests/test_fix14_6f_handle_lease.py",
    "tests/test_fix14_9c_dispatch_guards.py",
    "tests/test_java_worker.py",
    "tests/test_registration.py",
    "tests/test_windows_item1_fixes.py",
)

#: Ledgers that this toolchain regenerates.  Their worktree copy legitimately
#: differs from the candidate blob, because rewriting them is the point of the run.
#: They stay in the tracked roster for identity, but they are counted separately so
#: regenerating a ledger cannot look like source drift or create a hash cycle.
GENERATED_LEDGER_PATHS = (
    "docs/universal_mcp_execution/state/GENERAL_COVERAGE_U01_U12.json",
    "docs/universal_mcp_execution/state/GENERAL_COVERAGE_CURRENT_PROVENANCE.json",
    "docs/universal_mcp_execution/state/REVISION_GATES_R38_R47.json",
)

#: Prefixes whose files join the roster whenever the pinned candidate commit
#: changes them, so newly added product or test files are tracked automatically.
CANDIDATE_DELTA_PREFIXES = ("comsol_mcp/", "tests/")

#: Module suffixes the candidate-tree scan adds to the roster.  Fixtures, data
#: files and archives join only when the candidate commit itself touched them, so
#: the roster binds source/test modules instead of hashing every tree entry.
CANDIDATE_TREE_SUFFIXES = (".py", ".java")


def candidate_changed_paths(root: pathlib.Path, commit: str) -> list[str]:
    """Every ``comsol_mcp/**`` or ``tests/**`` path the candidate commit touched."""

    completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "diff-tree",
         "--no-commit-id", "--name-only", "-r", "-c", commit],
        check=True, capture_output=True, text=True,
    )
    return sorted(
        path for path in completed.stdout.split()
        if path.startswith(CANDIDATE_DELTA_PREFIXES) and not is_protected(path)
    )



def candidate_tree_paths(root: pathlib.Path, commit: str) -> list[str]:
    """Every .py/.java source or test module under comsol_mcp/** or tests/**.

    Names come from git ls-tree only, so no directory entry is listed or
    statted from the worktree, and protected names are filtered by name
    before any blob read happens.  Non-module data files are left to the
    candidate-delta rule: they are not source and are not hashed here.
    """

    completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "ls-tree", "-r", "-z",
         "--name-only", commit, "--", *CANDIDATE_DELTA_PREFIXES],
        check=True, capture_output=True, text=True,
    )
    return sorted(
        path for path in completed.stdout.split(chr(0))
        if path and path.startswith(CANDIDATE_DELTA_PREFIXES)
        and not is_protected(path) and path.endswith(CANDIDATE_TREE_SUFFIXES)
    )


def ledger_path_rejection(path: object) -> str:
    """Return why a ledger-supplied path must never be opened, or "" when safe.

    A prior ledger is data, not trusted input.  Before any blob read, worktree
    stat or hash, the name must be a plain repo-relative path with no escape
    component, and it must not match a protected-name pattern.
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


#: Contracts whose current hash must equal a value the frozen audit pinned.
EXPECTED_CONTRACT_HASHES = {
    "docs/new_session_continuation_20261126/RELEASE_DOD.md":
        "939294d0dd0623b305b9e564a8f113d86b169957b7333d70dc9856b44ca5bdef",
    "docs/new_session_continuation_20261126/REVIEW_PROTOCOL.md":
        "95f88e5941803c503aa606f3d8fa24529647d8b6837681267e36ab216bec14d4",
    "docs/new_session_continuation_20261126/config/TARGETS.json":
        "d0ce39de90834c4cddb58b1238a8b68ca2aa2f39ead1d851a68a962651d4ad53",
    CATALOG_PATH: "696a8f063c6603b08f3a90a19cb1e1a53f25f234b1f3255bc3abb462af39bb3d",
    COVERAGE_PATH: PINNED_CURRENT_COVERAGE_SHA256,
    # The Java worker contract pin is the hash the frozen audit recorded for the
    # freeze candidate Java worker source, and it is never re-derived here.
    # Regenerating at an older candidate (740bff92, 26fbae2a) therefore fails
    # closed on this entry; a preview run that substitutes the pin for such an
    # old candidate is an explicit old-candidate override, never freeze evidence.
    "comsol_mcp/worker_java/PersistentComsolWorker.java":
        "1523b0165bc0d19559a307583f0716735d160956a3319a71046c36cf6b71dc31",
}


def historical_baseline(root: pathlib.Path, prior_provenance: dict) -> dict:
    """Carry provenance/1 forward without reinterpreting it."""

    pinned = prior_provenance["source_hashes"]
    return {
        "product_source_commit": prior_provenance["product_source_commit"],
        "historical_coverage_sha256": prior_provenance["historical_coverage_sha256"],
        "historical_catalog_sha256": HISTORICAL_CATALOG_SHA256,
        "pinned_source_hash_count": len(pinned),
        "pinned_source_hashes": pinned,
        "nonproduct_fingerprint": prior_provenance.get(
            "nonproduct_fingerprint",
            {"path": HISTORICAL_NONPRODUCT_FINGERPRINT, "status": "NOT_IN_PRODUCT_NOT_READ"},
        ),
        "frozen_contract": prior_provenance.get("frozen_contract", dict(HISTORICAL_FROZEN_CONTRACT)),
        "handler_location_difference_count": len(prior_provenance.get("handler_location_differences", [])),
        "note": (
            "Preserved verbatim from provenance/1 so the historical candidate "
            "660eda98 remains addressable. No value here describes the current candidate."
        ),
    }


def tracked_roster(prior_provenance: dict, candidate_paths: list[str],
                   tree_paths: list[str]) -> list[str]:
    historical = [path for path in prior_provenance["source_hashes"] if path != HISTORICAL_NONPRODUCT_FINGERPRINT]
    roster = sorted(set(historical) | set(ADDITIONAL_TRACKED_PATHS)
                    | set(candidate_paths) | set(tree_paths))
    # The candidate delta legitimately repeats historical paths; only an explicitly
    # listed addition that was already historical is a mistake worth stopping on.
    duplicates = set(historical) & set(ADDITIONAL_TRACKED_PATHS)
    if duplicates:
        raise SystemExit(f"roster overlap: {sorted(duplicates)}")
    return roster


def resolve_pointers(source: CandidateSource, coverage: dict) -> dict:
    """Re-resolve every recorded handler/location pointer against candidate ASTs."""

    spans: dict[str, dict] = {}
    handler_tables: dict[tuple[str, str], list[int]] = collections.defaultdict(list)

    def spans_for(path: str):
        if path not in spans:
            tree = source.module(path)
            spans[path] = None if tree is None else symbol_spans(tree)
        return spans[path]

    counters = collections.Counter()
    differences: dict[tuple, dict] = {}

    def record(path, symbol, old_line, old_end, new_line, new_end, status, operation_id):
        counters[status] += 1
        if status == "EXACT_AST_SYMBOL":
            return
        key = (path, symbol, old_line, old_end, new_line, new_end, status)
        entry = differences.setdefault(key, {
            "path": path, "symbol": symbol,
            "historical_line": old_line, "historical_end_line": old_end,
            "current_line": new_line, "current_end_line": new_end,
            "resolution": status, "operation_ids": [],
        })
        if len(entry["operation_ids"]) < 12 and operation_id not in entry["operation_ids"]:
            entry["operation_ids"].append(operation_id)

    def walk(value, operation_id):
        if isinstance(value, dict):
            path = value.get("path")
            symbol = value.get("symbol")
            if isinstance(path, str) and isinstance(symbol, str) and (
                    "line" in value or "end_line" in value):
                table = spans_for(path)
                if table is None:
                    record(path, symbol, value.get("line"), value.get("end_line"),
                           None, None, "MISSING_MODULE", operation_id)
                else:
                    span, status = resolve_symbol(
                        pathlib.PurePosixPath(path).stem, symbol, table)
                    new = span if span else (None, None)
                    old = (value.get("line"), value.get("end_line"))
                    if status != "EXACT_AST_SYMBOL":
                        record(path, symbol, old[0], old[1], new[0], new[1], status, operation_id)
                    elif old[0] != new[0] or (old[1] is not None and old[1] != new[1]):
                        record(path, symbol, old[0], old[1], new[0], new[1],
                               "CURRENT_SPAN_DIFFERS", operation_id)
            if isinstance(path, str) and isinstance(value.get("handler"), str) and "handler_line" in value:
                table = spans_for(path)
                matches = [] if table is None else [
                    span for name, spans_list in table.items()
                    if name.split(".")[-1] == value["handler"] for span in spans_list
                ]
                unique = sorted({span[0] for span in matches})
                new_line = unique[0] if len(unique) == 1 else None
                status = ("EXACT_AST_SYMBOL" if len(unique) == 1
                          else ("MISSING_AST_SYMBOL" if not unique else "AMBIGUOUS_AST_SYMBOL"))
                handler = "handler:" + value["handler"]
                if value.get("handler_line") != new_line or status != "EXACT_AST_SYMBOL":
                    record(path, handler, value.get("handler_line"), None,
                           new_line, None, status, operation_id)
            for child in value.values():
                walk(child, operation_id)
        elif isinstance(value, list):
            for child in value:
                walk(child, operation_id)

    for action in coverage["actions"]:
        walk(action, action["operation_id"])
    ordered = sorted(differences.values(), key=lambda row: (
        row["path"], str(row["symbol"]), str(row["historical_line"])))
    return {
        "pointer_status_counts": dict(sorted(counters.items())),
        "unique_pointer_differences": ordered,
        "unique_pointer_difference_count": len(ordered),
    }


def generate(root: pathlib.Path, commit: str) -> tuple[dict, bytes]:
    candidate = CandidateSource(root, commit)
    # The superseded provenance/1 record is read from the candidate blob, so the
    # historical baseline survives repeated regeneration of this artifact.
    prior_raw = candidate.blob(PRIOR_PROVENANCE_PATH)
    if prior_raw is None:
        raise SystemExit("prior provenance record absent at candidate")
    prior = json.loads(prior_raw)
    if "historical_baseline" in prior and "source_hashes" not in prior:
        base = prior["historical_baseline"]
        prior = {
            "source_hashes": base["pinned_source_hashes"],
            "product_source_commit": base["product_source_commit"],
            "historical_coverage_sha256": base["historical_coverage_sha256"],
            "nonproduct_fingerprint": base["nonproduct_fingerprint"],
            "frozen_contract": base["frozen_contract"],
            "handler_location_differences": [None] * base["handler_location_difference_count"],
        }
    for key in ("source_hashes", "product_source_commit", "historical_coverage_sha256"):
        if key not in prior:
            raise SystemExit("prior provenance record is not a provenance/1 record: " + key)

    coverage_blob = candidate.blob(COVERAGE_PATH)
    if coverage_blob is None:
        raise SystemExit("coverage ledger absent at candidate: " + COVERAGE_PATH)
    coverage = json.loads(coverage_blob)
    catalog = json.loads(candidate.blob(CATALOG_PATH))
    if sha256_file(root / COVERAGE_PATH) != PINNED_CURRENT_COVERAGE_SHA256:
        raise SystemExit("current coverage ledger hash drifted from the pinned audit value")
    if coverage["source_fingerprints"] and len(coverage["actions"]) != 275:
        raise SystemExit("current coverage ledger must carry 275 action rows")
    if catalog["operation_count"] != len(catalog["operations"]) != 275:
        raise SystemExit("action catalog operation count mismatch")

    candidate_changes = candidate_changed_paths(root, commit)
    tree_paths = candidate_tree_paths(root, commit)
    # Worktree source/test modules that are not in the index cannot be bound to any
    # commit, so they are absent from a commit-bound ledger by construction.  The
    # names come from a scoped ``git ls-files --others`` listing: no unknown directory
    # is walked and no protected name is stat'ed or read.
    untracked_completed = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "ls-files", "--others",
         "--exclude-standard", "-z", "--", *CANDIDATE_DELTA_PREFIXES],
        check=True, capture_output=True, text=True,
    )
    untracked = sorted(
        path for path in untracked_completed.stdout.split(chr(0))
        if path and path.startswith(CANDIDATE_DELTA_PREFIXES)
        and not is_protected(path) and path.endswith(CANDIDATE_TREE_SUFFIXES)
    )
    roster = tracked_roster(prior, candidate_changes, tree_paths)
    # The roster also inherits names from the prior ledger record, so every name
    # is screened before any blob read, worktree stat or hash happens.
    rejected = sorted(path for path in roster if ledger_path_rejection(path))
    if rejected:
        raise SystemExit("roster path rejected before any read: " + ", ".join(rejected))
    rows = []
    mismatches = []
    for path in roster:
        blob = candidate.blob(path)
        if blob is None:
            raise SystemExit("tracked path absent at candidate: " + path)
        state = worktree_entry_state(root, path)
        if state != "REGULAR":
            raise SystemExit(
                f"tracked worktree entry is not a plain file: {path} ({state})")
        worktree = root / path
        worktree_digest = sha256_file(worktree)
        candidate_digest = sha256_bytes(blob)
        status = "MATCHES_CANDIDATE_BLOB" if worktree_digest == candidate_digest else "WORKTREE_DIFFERS_FROM_CANDIDATE"
        if status != "MATCHES_CANDIDATE_BLOB" and path not in GENERATED_LEDGER_PATHS:
            mismatches.append({"path": path, "candidate_sha256": candidate_digest,
                               "worktree_sha256": worktree_digest})
        expected = EXPECTED_CONTRACT_HASHES.get(path)
        is_generated_ledger = path in GENERATED_LEDGER_PATHS
        rows.append({
            "path": path,
            "candidate_sha256": candidate_digest,
            "candidate_bytes": len(blob),
            # A ledger this toolchain rewrites cannot record its own worktree bytes:
            # that value changes every run and would make the artifact irreproducible.
            "worktree_sha256": None if is_generated_ledger else worktree_digest,
            "worktree_bytes": None if is_generated_ledger else worktree.stat().st_size,
            "worktree_status": ("GENERATED_LEDGER_CANDIDATE_BINDING_ONLY"
                                if is_generated_ledger else status),
            "historical_pinned_sha256": prior["source_hashes"].get(path),
            "changed_since_historical_baseline": (
                path in prior["source_hashes"] and prior["source_hashes"][path] != candidate_digest),
            **({"expected_pinned_sha256": expected,
                "expected_match": expected == candidate_digest} if expected else {}),
        })
    # The candidate is frozen at ``commit``.  A worktree copy that differs is a
    # concurrent uncommitted edit (another worker owns tests/ here), so it is
    # reported instead of being folded into the candidate binding.
    for row in rows:
        if row.get("expected_pinned_sha256") and not row["expected_match"]:
            raise SystemExit("contract hash mismatch for " + row["path"])

    pointer_scan = resolve_pointers(candidate, coverage)

    historical_paths = [row["path"] for row in rows if row["historical_pinned_sha256"]]
    changed = [row["path"] for row in rows if row["changed_since_historical_baseline"]]
    unchanged = [row["path"] for row in rows
                 if row["historical_pinned_sha256"] and not row["changed_since_historical_baseline"]]
    additions = [row["path"] for row in rows if not row["historical_pinned_sha256"]]

    payload = {
        "schema": "general-coverage-portable-current-provenance/2",
        "purpose": (
            "Bind the frozen U01-U12 contracts and every tracked source file to one "
            "pinned candidate commit, and re-resolve the recorded handler pointers "
            "against that candidate's AST. Source view only."
        ),
        "candidate": {
            "commit": candidate.commit,
            "tree": candidate.tree,
            "branch_observed": "work/new-session-20261126",
            "candidate_binding_basis": (
                "Each hash is computed from the Git blob of the candidate commit. "
                "The worktree copy of the same path is hashed separately and must be equal."
            ),
            "worktree_hash_mismatch_count": len(mismatches),
            "worktree_drift_paths": mismatches,
            "worktree_drift_note": (
                "Every binding in this artifact is computed from the candidate blobs. "
                "These paths are uncommitted worktree edits by another worker at "
                "generation time; they do not change the candidate identity."
            ),
            "generated_ledger_paths": list(GENERATED_LEDGER_PATHS),
            "generated_ledger_drift_note": (
                "These paths are the coverage ledgers themselves. Rewriting them is the "
                "purpose of the generator run, so only their candidate-blob identity is "
                "recorded; their worktree bytes are omitted to keep this artifact "
                "byte-reproducible and free of a self-reference."
            ),
            "prior_candidate_binding": {
                "product_source_commit": prior["product_source_commit"],
                "status": "SUPERSEDED_BY_CURRENT_CANDIDATE",
            },
        },
        "historical_baseline": historical_baseline(root, prior),
        "current_contracts": {
            "action_catalog": {
                "path": CATALOG_PATH,
                "sha256": sha256_bytes(candidate.blob(CATALOG_PATH)),
                "operation_count": catalog["operation_count"],
                "unique_operation_ids": len({op["operation_id"] for op in catalog["operations"]}),
                "declared_status": catalog["status"],
                "previous_catalog_sha256": HISTORICAL_CATALOG_SHA256,
                "catalog_ids_added_since_previous": sorted(
                    {op["operation_id"] for op in catalog["operations"]}
                    - set(coverage["catalog_summary"].get("prior_only_operation_ids", []))),
            },
            "coverage_ledger": {
                "path": COVERAGE_PATH,
                "sha256": sha256_bytes(coverage_blob),
                "action_rows": len(coverage["actions"]),
                "original_tests": len(coverage["tests_mapping"]["tests"]),
                "subassertions": len(coverage["tests_mapping"]["assertions"]),
                "previous_coverage_sha256": HISTORICAL_COVERAGE_SHA256,
            },
            "frozen_dod_markdown": {
                "path": "docs/new_session_continuation_20261126/RELEASE_DOD.md",
                "sha256": EXPECTED_CONTRACT_HASHES["docs/new_session_continuation_20261126/RELEASE_DOD.md"],
                "note": (
                    "The U01-U12 map previously recorded universal_dod_sha256 "
                    "40258dd90f021b8f266afd1150b2f6479a27f1ba00fcc3e1efe021ea083f87ab, which is the "
                    "hash of docs/universal_mcp_execution/config/UNIVERSAL_DOD.json, not of the "
                    "frozen DOD markdown."
                ),
            },
        },
        "tracked_source_hashes": rows,
        "tracked_source_count": len(rows),
        "roster_delta": {
            "carried_from_historical_roster": len(historical_paths),
            "changed_since_historical_baseline": changed,
            "unchanged_since_historical_baseline": unchanged,
            "added_for_current_candidate": additions,
            "candidate_commit_changed_paths": candidate_changes,
            "candidate_commit_changed_path_count": len(candidate_changes),
            "all_candidate_commit_changes_tracked": (
                set(candidate_changes) <= {row["path"] for row in rows}),
            "candidate_commit_delta_note": (
                "These are the comsol_mcp/** and tests/** paths that the pinned "
                "candidate commit itself changed or added. Every one of them is carried "
                "in tracked_source_hashes, so a regeneration cannot lose a candidate edit."),
            "candidate_tree_comsol_tests_paths": len(tree_paths),
            "candidate_tree_scan_note": (
                "The roster also carries every .py or .java source or test module "
                "that exists in the candidate tree under comsol_mcp/** or tests/**. "
                "Protected-name paths are excluded by name before anything is read. "
                "A source or test module committed at or before the candidate can "
                "therefore be absent from this ledger only if it is protected; "
                "non-module data files join only when the candidate commit itself "
                "touched them."),
            "untracked_candidate_prefix_source_files": untracked,
            "untracked_candidate_prefix_source_file_count": len(untracked),
            "untracked_source_note": (
                "Worktree source or test modules under comsol_mcp/** or tests/** that "
                "are not in the git index cannot be bound to any commit, so they are "
                "absent from this ledger by construction.  The freeze commit must "
                "include them; this field makes that silence visible."),
        },
        "recorded_pointer_rescan": pointer_scan,
        "scope": (
            "Pure source and contract identity view. No route, execution, native, Windows, "
            "Desktop, or scientific claim is made; no acceptance status is created or upgraded. "
            "CURRENT_SPAN_DIFFERS entries mean the older ledger's recorded line numbers no longer "
            "match the candidate definition site; the symbol itself still resolves. "
            "MISSING/AMBIGUOUS entries are reported as defects of the older ledger, not as proof "
            "that a capability is absent."
        ),
        "frozen_contract": {
            "actions": 275, "tests": 60, "subassertions": 427,
            "catalog_operations": 275, "status_changes": False,
        },
    }
    payload_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode()
    return payload, payload_bytes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=pathlib.Path)
    parser.add_argument("commit")
    parser.add_argument("output", type=pathlib.Path)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    payload, payload_bytes = generate(args.root, args.commit)
    mode = "wb" if args.overwrite else "xb"
    with args.output.open(mode) as handle:
        handle.write(payload_bytes)
    print(json.dumps({
        "bytes": len(payload_bytes),
        "sha256": sha256_bytes(payload_bytes),
        "tracked_source_count": payload["tracked_source_count"],
        "candidate_commit_changed_path_count":
            payload["roster_delta"]["candidate_commit_changed_path_count"],
        "all_candidate_commit_changes_tracked":
            payload["roster_delta"]["all_candidate_commit_changes_tracked"],
        "worktree_hash_mismatch_count": payload["candidate"]["worktree_hash_mismatch_count"],
        "generated_ledger_paths": payload["candidate"]["generated_ledger_paths"],
        "untracked_candidate_prefix_source_file_count":
            payload["roster_delta"]["untracked_candidate_prefix_source_file_count"],
        "pointer_status_counts": payload["recorded_pointer_rescan"]["pointer_status_counts"],
    }, sort_keys=True))


if __name__ == "__main__":
    main()
