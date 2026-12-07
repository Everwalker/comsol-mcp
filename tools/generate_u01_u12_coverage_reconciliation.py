#!/usr/bin/env python3
"""Regenerate GENERAL_COVERAGE_U01_U12.json as an exact, candidate-pinned map.

Version 2 of the ledger keeps the frozen U01-U12 contract (60 original tests and
427 frozen subassertions) unchanged, but rebuilds the action rows from the action
catalog that is committed inside the pinned candidate.  Every action row is bound
to (a) the in-source route table that publishes it, (b) the current handler
definition, (c) the registered stdio tool names that reach it, and (d) the
regression tests that name it.  Nothing here executes a test or a COMSOL call,
and no acceptance status is created or upgraded.
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _coverage_route_index import (  # noqa: E402
    CandidateSource, g3_module_names, module_string_sets, nested_symbol_spans,
    operation_route_bindings, operation_tables, sha256_bytes, source_line_literals,
    stdio_tool_names, string_constant_index, symbol_spans,
)

# Default tracks the candidate pinned by the committed ledgers as of the 26fbae2a
# rebind.  After any freeze rebind, pass the new candidate explicitly.
CANDIDATE = "740bff92590f1489c975cf2be1667c5818bd427d"

CATALOG_PATH = "comsol_mcp/data/g2/02_ACTION_CATALOG.json"
COVERAGE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE.json"
PRIOR_MAP_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE_U01_U12.json"
PROVENANCE_PATH = "docs/universal_mcp_execution/state/GENERAL_COVERAGE_CURRENT_PROVENANCE.json"
GATES_PATH = "docs/universal_mcp_execution/state/REVISION_GATES_R38_R47.json"
DOD_PATH = "docs/new_session_continuation_20261126/RELEASE_DOD.md"
TARGETS_PATH = "docs/new_session_continuation_20261126/config/TARGETS.json"
REVIEW_PATH = "docs/universal_mcp_execution/state/REVIEW.json"
ACCEPTANCE_SPEC_PATH = "docs/comsol_mcp_design_v1/03_ACCEPTANCE.md"
REGISTRATION_TEST = "tests/test_registration.py"

# The frozen U06 line of RELEASE_DOD.md, split clause by clause in the order the
# sentence states them.  ``needles`` are literal substrings of a subassertion text;
# the rule is deliberately mechanical so the mapping is reproducible.
U06_DOD_LINE = 12
U06_CLAUSES = [
    {"clause_id": "U06-D1", "text": "多表达式",
     "needles": ["多表达式", "两个表达式", "多个表达式", "表达式数组", "分别请求",
                 "分别读取", "分别绑定", "导出复场", "各分量", "分量"]},
    {"clause_id": "U06-D2", "text": "复杂数组",
     "needles": ["大数组", "分块", "chunk", "shape", "截断", "拼接", "完整文件",
                 "完整数值", "数据表", "采样表", "原始表"]},
    {"clause_id": "U06-D3", "text": "复数",
     "needles": ["复数", "复场", "phase", "abs", "real", "imag", "虚部", "preserve",
                 "归一化", "重叠", "eta_mode", "eta_capture", "光场", "角向",
                 "径向平均", "离轴热点", "Q(x,y)"]},
    {"clause_id": "U06-D4", "text": "outer/inner/实际时间参数",
     "needles": ["inner", "outer", "时间", "参数", "瞬态", "case", "索引", "revision",
                 "time", "阶段", "状态", "UV", "热固化", "冷却", "台阶", "校准",
                 "参考态", "扫描", "标量"]},
    {"clause_id": "U06-D5", "text": "坐标单位不混淆",
     "needles": ["单位", "坐标", "m/mm", "W/m", "错单位", "不一致", "厚度", "吸收率",
                 "维数", "geom", "端点", "表面", "轴对称", "半径", "角度", "1D",
                 "2D", "3D", "网格"]},
    {"clause_id": "U06-D6", "text": "积分平均等符合测度",
     "needles": ["积分", "平均", "avg", "integral", "max", "min", "权重", "总功率",
                 "功率预算", "体积", "测度", "热流", "热源", "功率", "温度", "应力",
                 "误差", "门槛", "eta", "解析值", "对照", "抽查", "可复算", "ROI"]},
    {"clause_id": "U06-D7", "text": "未知表达式名称无需改核心",
     "needles": ["无效表达式", "未知", "表达式", "报警", "不固定", "临时节点", "清理",
                 "删除其他节点", "关联不变", "用户节点", "不可行", "如实报告",
                 "不静默丢", "Derived Values"]},
    {"clause_id": "U06-D8", "text": "图像与同一存储解绑定并能经MCP获得",
     "needles": ["图像", "结果图", "图/数据", "PNG", "导出", "metadata", "色标",
                 "解码", "非空", "hash", "mph", "日志", "快照", "artifact",
                 "输入文件", "recipe", "验收", "假设清单", "求解", "材料/散热",
                 "构建"]},
]

# Each frozen clause is additionally linked to the public routes that carry it in
# the pinned candidate.  This is a route hypothesis taken from source membership;
# it is not evidence that the route produces the required result.
CLAUSE_ROUTES = {
    "U06-D1": ["result.evaluate", "result.at_points"],
    "U06-D2": ["result.field_export", "result.at_points", "result.evaluate"],
    "U06-D3": ["result.evaluate", "result.at_points", "result.numerical_manage"],
    "U06-D4": ["result.evaluate", "result.at_points", "result.sample_grid"],
    "U06-D5": ["result.at_points", "result.evaluate"],
    "U06-D6": ["result.evaluate", "measure_spec.positive_dimension_measures",
               "result.numerical_manage"],
    "U06-D7": ["result.evaluate", "result.numerical_manage"],
    "U06-D8": ["result.field_export", "result.at_points"],
}

# Public result routes, resolved against the pinned candidate in this run.  The
# audit ranges are recorded as quoted by the v5.4 gate review and each one is
# checked against the anchor that this generator verified.
AUDIT_ROUTE_RANGES = {
    "result.at_points.interp": [11492, 11543],
    "result.at_points.registration": [15440, 15469],
    "result.evaluate.body": [7156, 7235],
    "result.evaluate.selector_refusal": [7237, 7246],
    "result.sample_grid": [613, 651],
    "result.field_export": [15218, 15249],
    "measure_spec.point_resolution": [62, 72],
    "measure_spec.positive_dimension": [74, 109],
}
AUDIT_GUARD_RANGES = [
    [3689, 3699], [3717, 3732], [6562, 6573], [6579, 6601], [7596, 7642], [14715, 14721],
]


def load_json_blob(source: CandidateSource, relpath: str):
    return json.loads(source.blob(relpath).decode("utf-8"))


def load_worktree_json(root: pathlib.Path, relpath: str):
    """Read a ledger that this toolchain regenerates and that is not yet committed.

    The provenance and revision-gate artifacts are produced by sibling generators
    in the same run, so they exist in the worktree before they exist in a commit.
    Their identity is recorded explicitly, and each one must self-declare the same
    candidate commit that this ledger is pinned to.
    """

    path = root / relpath
    if not path.is_file():
        raise SystemExit(f"required generated ledger is missing: {relpath}")
    return json.loads(path.read_text(encoding="utf-8")), path.read_bytes()


def text_blob(source: CandidateSource, relpath: str) -> list[str]:
    return source.blob(relpath).decode("utf-8").splitlines()


def package_module_names(source: CandidateSource, commit: str) -> list[str]:
    import subprocess
    out = subprocess.run(
        ["git", "--no-optional-locks", "-C", ".", "ls-tree", "--name-only",
         f"{commit}:comsol_mcp"],
        check=True, capture_output=True, text=True).stdout.split()
    return [name[:-3] for name in out if name.endswith(".py")]


def test_paths(source: CandidateSource, commit: str) -> list[str]:
    import subprocess
    out = subprocess.run(
        ["git", "--no-optional-locks", "-C", ".", "ls-tree", "-r", "--name-only",
         commit, "--", "tests"],
        check=True, capture_output=True, text=True).stdout.split()
    return sorted(p for p in out if p.endswith(".py"))


def build_test_symbol_index(source: CandidateSource, commit: str) -> dict[str, list[dict]]:
    """operation/handler token -> the test functions whose body names it literally."""

    index: dict[str, list[dict]] = collections.defaultdict(list)
    for path in test_paths(source, commit):
        tree = source.module(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            literals = {child.value for child in ast.walk(node)
                        if isinstance(child, ast.Constant) and isinstance(child.value, str)}
            for literal in literals:
                index[literal].append({
                    "test_file": path, "test_function": node.name,
                    "def_line": node.lineno, "def_end_line": node.end_lineno,
                    "binding_basis": "STRING_LITERAL_INSIDE_TEST_FUNCTION",
                })
    return index


def stdio_routes_for(operation_id: str, tool_names: list[str], aliases: dict) -> dict:
    dotted_underscore = operation_id.replace(".", "_")
    names = [name for name in tool_names
             if name == operation_id or name == dotted_underscore
             or aliases.get(name) == operation_id or aliases.get(name) == dotted_underscore]
    return {
        "registered_stdio_tool_names": names,
        "registered_stdio_tool_count": len(names),
        "reachable_via_generic_tools": ["registry_call", "operation_call"],
        "stdio_tool_inventory_source": f"{REGISTRATION_TEST}::EXPECTED_TOOLS",
        "stdio_registration_is_not_execution_proof": True,
    }


def acceptance_line_index(spec_lines: list[str]) -> dict:
    """Map each original test id to its section header and each section line set."""

    headers = {}
    order = []
    for position, line in enumerate(spec_lines, start=1):
        if line.startswith("## T"):
            test_id = line[3:7]
            if test_id.startswith("T") and test_id[1:].isdigit():
                headers[test_id] = position
                order.append((position, test_id))
    bounds = {}
    for position, test_id in order:
        start = position
        end = len(spec_lines)
        for next_position, _ in order:
            if next_position > position:
                end = next_position - 1
                break
        bounds[test_id] = (start, end)
    return {"headers": headers, "bounds": bounds}


def resolve_spec_ref(assertion: dict, spec_lines: list[str], index: dict) -> dict:
    test_id = assertion["test_id"]
    headers = index["headers"]
    bounds = index["bounds"]
    header_line = headers.get(test_id)
    reference = {
        "path": ACCEPTANCE_SPEC_PATH,
        "original_test_section_header_line": header_line,
        "original_test_section_line_range": list(bounds[test_id]) if test_id in bounds else None,
        "resolution": None,
        "matched_line": None,
    }
    if header_line is None:
        reference["resolution"] = "ORIGINAL_TEST_SECTION_NOT_FOUND"
        return reference
    start, end = bounds[test_id]
    text = assertion["text"]
    for position in range(start, end + 1):
        if text and text in spec_lines[position - 1]:
            reference["matched_line"] = position
            reference["resolution"] = "SUBSTRING_TEXT_LINE"
            return reference
    reference["resolution"] = "TEXT_NOT_FOUND_IN_ORIGINAL_SECTION"
    return reference


def rebind_known_gap_pointers(known_gaps: list[dict], source: CandidateSource) -> dict:
    """Re-resolve the prior map's desktop adapter pointers against the candidate.

    The prior map recorded handler spans for the Desktop gap.  Source has moved
    since then, so each span is re-found by symbol name in the candidate AST.  The
    prior values stay in the record; they are not silently overwritten.
    """

    span_cache: dict[str, dict] = {}
    rebound = 0
    stale = 0
    unresolved = 0
    for gap in known_gaps:
        for route in (gap.get("route_by_operation") or {}).values():
            for platform in (route.get("platforms") or {}).values():
                for location in platform.get("method_locations", []):
                    path = location["path"]
                    if path not in span_cache:
                        tree = source.module(path)
                        span_cache[path] = nested_symbol_spans(tree) if tree else {}
                    spans = span_cache[path] or {}
                    symbol = location["symbol"]
                    # Adapter methods are stored as Class.method; the AST index keys
                    # nested defs by the same dotted path, with a bare-name fallback.
                    candidates = spans.get(symbol) or spans.get(symbol.split(".")[-1], [])
                    prior = (tuple(location["prior_map_span"]) if "prior_map_span" in location
                             else (location["line"], location["end_line"]))
                    if not candidates:
                        unresolved += 1
                        location["prior_map_span"] = list(prior)
                        location["candidate_resolution"] = "SYMBOL_NOT_FOUND"
                        continue
                    chosen = next((span for span in candidates if span == prior), candidates[0])
                    location["line"], location["end_line"] = chosen[0], chosen[1]
                    location["prior_map_span"] = list(prior)
                    location["candidate_resolution"] = (
                        "EXACT_AST_SYMBOL" if chosen == prior else "CURRENT_SPAN_DIFFERS")
                    if chosen == prior:
                        rebound += 1
                    else:
                        stale += 1
    return {"method_locations_carried": rebound + stale + unresolved,
            "method_locations_exact": rebound,
            "method_locations_re_pointed": stale,
            "method_locations_unresolved": unresolved}


def u06_clause_ids(text: str) -> list[str]:
    return [clause["clause_id"] for clause in U06_CLAUSES
            if any(needle in text for needle in clause["needles"])]


CROSS_READ_CLAUSES = {
    "multi_expression_evalpoint": ["U06-D1", "U06-D2"],
    "complex_real_imag": ["U06-D3"],
    "multiple_outer_evalpoint_reads": ["U06-D4"],
    "weighted_numerator_denominator": ["U06-D6"],
    "point_sum_measure_denominator": ["U06-D6"],
    "centered_variance": ["U06-D6"],
    "rms_square_integral": ["U06-D6"],
}


def cross_read_path(lines, raise_line):
    """The cross_read_path label belonging to a refusal, inside its guard block."""

    window = lines[max(0, raise_line - 26):raise_line + 14]
    found = None
    for line in window:
        stripped = line.strip()
        if stripped.startswith('cross_read_path = "'):
            found = stripped.split('"')[1]
        elif stripped.startswith('"cross_read_path": "'):
            found = stripped.split('"')[3]
    if found is None:
        # A few refusals carry no label and name the withheld combination only in the
        # message. Mapping that wording keeps the guard joinable to a frozen clause.
        message = " ".join(lines[max(0, raise_line - 2):raise_line + 3])
        if "multi-expression" in message:
            found = "multi_expression_evalpoint"
        elif "complex" in message:
            found = "complex_real_imag"
    return found


def guard_sites(source: CandidateSource) -> list[dict]:
    path = "comsol_mcp/_g3_results.py"
    lines = text_blob(source, path)
    spans = symbol_spans(source.module(path))
    sites = []
    for line in source_line_literals(lines, "POINT_IDENTITY_UNVERIFIED"):
        # One hit is the frozenset that declares the refusal code rather than a site
        # that raises it. It stays in the record, labelled as a declaration.
        declaration = any(start <= line <= stop
                          for start, stop in spans.get("_LOCAL_NUMERICAL_REFUSAL_CODES", []))
        owners = sorted(name for name, values in spans.items()
                        if any(start <= line <= stop for start, stop in values)
                        and name != "_LOCAL_NUMERICAL_REFUSAL_CODES")
        owner = owners[0] if owners else None
        entry = {
            "guard_site_role": "REFUSAL_CODE_DECLARATION" if declaration else "RAISE_SITE",
            "path": path, "raise_code_line": line,
            "containing_symbol": owner,
            "containing_symbol_span": list(spans[owner]) if owner else None,
            "guard_code": "POINT_IDENTITY_UNVERIFIED",
            "guard_disposition": "FAIL_CLOSED_REFUSAL_VERIFIED_IN_SOURCE",
            "verified_by": "candidate blob line scan + AST containing-symbol span",
        }
        contained = [rng for rng in AUDIT_GUARD_RANGES if rng[0] <= line <= rng[1]]
        entry["audit_quoted_range"] = contained[0] if contained else None
        entry["audit_range_contains_anchor"] = bool(contained)
        entry["cross_read_path"] = cross_read_path(lines, line)
        sites.append(entry)
    return sites


def public_routes(source: CandidateSource) -> list[dict]:
    results_lines = text_blob(source, "comsol_mcp/_g3_results.py")
    solver_lines = text_blob(source, "comsol_mcp/_g3_solver_ops.py")
    measure_lines = text_blob(source, "comsol_mcp/_measure_spec.py")
    g3_tree = source.module("comsol_mcp/_g3_results.py")
    tables = {row["operation_id"]: row
              for row in operation_tables(g3_tree, "_g3_results")}

    def row(operation_id, path, lines, anchors, audit_key, role, limits):
        anchor_records = []
        for label, needle in anchors:
            hits = source_line_literals(lines, needle)
            anchor_records.append({
                "anchor_label": label, "path": path, "needle": needle,
                "verified_candidate_lines": hits[:8],
                "verified_count": len(hits),
            })
        table = tables.get(operation_id)
        return {
            "operation_id": operation_id,
            "route_role": role,
            "operations_table_entry_line": table["key_line"] if table else None,
            "operations_table_symbol": table["table_symbol"] if table else None,
            "audit_quoted_range": AUDIT_ROUTE_RANGES.get(audit_key),
            "verified_anchors": anchor_records,
            "documented_boundaries": limits,
            "evidence_status": "SOURCE_ROUTE_VERIFIED_EXECUTION_UNVERIFIED",
        }

    routes = [
        row("result.at_points", "comsol_mcp/_g3_results.py", results_lines, [
            ("definition_first", "def result_at_points"),
            ("effective_public_wrapper", "result_at_points = _lease_public_result(result_at_points)"),
            ("native_feature_kind", 'feature_kind="Interp"'),
            ("selector_refusal", "matching is unavailable for result.at_points"),
        ], "result.at_points.interp",
            "Explicit spatial coordinates through an Interp numerical feature.",
            ["refuses time/frequency/parameters matching",
             "does not reproduce a stored geometry-bound EvalPoint array",
             "single Mac single-expression sample only; multi-expression/complex unrun"]),
        row("result.evaluate", "comsol_mcp/_g3_results.py", results_lines, [
            ("effective_body", "def _result_evaluate_body"),
            ("public_wrapper_def", "def result_evaluate"),
            ("lease_rebind", "result_evaluate = _lease_public_result(result_evaluate)"),
            ("selector_refusal", "matching is unavailable for this operation"),
        ], "result.evaluate.body",
            "Expression arrays, complex transforms and aggregate modes; native "
            "Int*/Av* measures for positive-dimensional regions.",
            ["time/frequency/parameter selectors refused until matching metadata exists",
             "EvalPoint cross-read cases refused by the identity guards"]),
        row("result.numerical_manage", "comsol_mcp/_g3_results.py", results_lines, [
            ("definition", "def result_numerical_manage"),
            ("evalpoint_refusal", "POINT_IDENTITY_UNVERIFIED"),
        ], None,
            "User-visible numerical feature evaluation.",
            ["EvalPoint expression count other than one is refused before run"]),
        row("result.field_export", "comsol_mcp/_g3_results.py", results_lines, [
            ("definition", "def result_field_export"),
            ("delegates_to_result_evaluate", "result_evaluate("),
        ], "result.field_export",
            "Export path that delegates to result_evaluate.",
            ["inherits the EvalPoint and selector limits; not a bypass"]),
    ]
    routes.append({
        "operation_id": "result.sample_grid",
        "route_role": "Explicit-grid sampling that delegates to result_at_points.",
        "operations_table_entry_line": source_line_literals(solver_lines, '"result.sample_grid"')[:1],
        "operations_table_symbol": "_g3_solver_ops.OPERATIONS",
        "audit_quoted_range": AUDIT_ROUTE_RANGES["result.sample_grid"],
        "verified_anchors": [
            {"anchor_label": "definition", "path": "comsol_mcp/_g3_solver_ops.py",
             "needle": "def result_sample_grid",
             "verified_candidate_lines": source_line_literals(solver_lines, "def result_sample_grid"),
             "verified_count": 1},
            {"anchor_label": "delegates", "path": "comsol_mcp/_g3_solver_ops.py",
             "needle": "result_at_points",
             "verified_candidate_lines": source_line_literals(solver_lines, "result_at_points"),
             "verified_count": len(source_line_literals(solver_lines, "result_at_points"))},
        ],
        "documented_boundaries": ["schema rejects aggregates and weights; sampling only"],
        "evidence_status": "SOURCE_ROUTE_VERIFIED_EXECUTION_UNVERIFIED",
    })
    routes.append({
        "operation_id": "measure_spec.positive_dimension_measures",
        "route_role": "Native measure selection: zero dimension resolves EvalPoint, "
                      "positive dimension resolves Int*/Av*, global aggregate resolves EvalGlobal.",
        "operations_table_entry_line": None,
        "operations_table_symbol": None,
        "audit_quoted_range": AUDIT_ROUTE_RANGES["measure_spec.positive_dimension"],
        "verified_anchors": [
            {"anchor_label": label, "path": "comsol_mcp/_measure_spec.py", "needle": needle,
             "verified_candidate_lines": source_line_literals(measure_lines, needle),
             "verified_count": len(source_line_literals(measure_lines, needle))}
            for label, needle in [
                ("EvalGlobal", "EvalGlobal"), ("EvalPoint", "EvalPoint"),
                ("IntLine", "IntLine"), ("AvLine", "AvLine"),
                ("IntSurface", "IntSurface"), ("AvVolume", "AvVolume"),
            ]
        ],
        "documented_boundaries": [
            "positive-dimensional weighted measure paths remain available for their data",
            "the refusals do not establish that these alternate routes fail"],
        "evidence_status": "SOURCE_ROUTE_VERIFIED_EXECUTION_UNVERIFIED",
    })
    return routes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("candidate", nargs="?", default=CANDIDATE)
    parser.add_argument("output")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    root = pathlib.Path(args.root).resolve()
    out_path = pathlib.Path(args.output)
    if out_path.exists() and not args.overwrite:
        print("refusing to overwrite without --overwrite", file=sys.stderr)
        return 2
    commit = git_rev(root, args.candidate)
    source = CandidateSource(root, commit)

    catalog = load_json_blob(source, CATALOG_PATH)
    coverage = load_json_blob(source, COVERAGE_PATH)
    prior = load_json_blob(source, PRIOR_MAP_PATH)
    review = load_json_blob(source, REVIEW_PATH)
    provenance, provenance_bytes = load_worktree_json(root, PROVENANCE_PATH)
    gates, gates_bytes = load_worktree_json(root, GATES_PATH)
    for artifact_name, payload, declared in (
        (PROVENANCE_PATH, provenance, provenance["candidate"]["commit"]),
        (GATES_PATH, gates, gates["candidate_commit"]),
    ):
        if declared != commit:
            raise SystemExit(f"{artifact_name} declares candidate {declared}, not {commit}")
    dod_lines = text_blob(source, DOD_PATH)
    spec_lines = text_blob(source, ACCEPTANCE_SPEC_PATH)

    catalog_operations = catalog["operations"]
    catalog_ids = [row["operation_id"] for row in catalog_operations]
    coverage_ids = [row["operation_id"] for row in coverage["actions"]]
    assert len(catalog_ids) == len(set(catalog_ids)) == len(coverage_ids), "catalog/coverage id sets must be unique and aligned"

    prior_rows = {row["operation_id"]: row for row in prior["actions"]}
    modules = package_module_names(source, commit)
    g3_modules = g3_module_names(source.module("comsol_mcp/_g3_ops.py"))
    bindings = operation_route_bindings(source, modules, g3_modules)
    tool_names = stdio_tool_names(source.module(REGISTRATION_TEST))
    aliases = {}
    registry_tree = source.module("comsol_mcp/_g2_registry.py")
    for stmt in registry_tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "MCP_ALIASES":
                    for key, value in zip(stmt.value.keys, stmt.value.values):
                        if isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                            aliases[value.value] = key.value
    test_index = build_test_symbol_index(source, commit)
    registry_sets = module_string_sets(registry_tree)
    # Sites inside the package that name the operation id, used where a route table
    # records membership only and publishes no handler symbol of its own.
    package_sites = string_constant_index(source, modules)

    # ---- reconciliation of the action set --------------------------------
    is_v2_prior = prior.get("schema_version") == 2
    if is_v2_prior:
        added_ids = list(prior["reconciliation"]["added_action_ids"])
        removed_ids = list(prior["reconciliation"]["removed_action_ids"])
    else:
        added_ids = [op for op in catalog_ids if op not in prior_rows]
        removed_ids = [op for op in prior_rows if op not in catalog_ids]

    actions = []
    for catalog_row in catalog_operations:
        operation_id = catalog_row["operation_id"]
        old = prior_rows.get(operation_id)
        binding = bindings.get(operation_id)
        if old:
            row = {key: value for key, value in old.items()}
            requirement_basis = (old.get("requirement_groups_basis", "INHERITED_FROM_PRIOR_MAP_ROW")
                                 if is_v2_prior else "INHERITED_FROM_PRIOR_MAP_ROW")
        else:
            # Two catalog rows had no prior row. Their frozen requirement groups are
            # inherited from the longest-prefix sibling operation in the prior map,
            # which is recorded explicitly instead of silently guessed.
            prefix = operation_id.rsplit(".", 1)[0]
            while prefix and prefix not in prior_rows:
                prefix = prefix.rsplit(".", 1)[0] if "." in prefix else ""
            sibling = prior_rows.get(prefix)
            row = {
                "operation_id": operation_id,
                "requirement_groups_candidate": list(sibling["requirement_groups_candidate"]) if sibling else [],
                "mapping_basis": ("frozen requirement groups inherited from the longest-prefix "
                                  "catalog sibling in the prior map; route/handler/stdio bindings "
                                  "are current-candidate resolved"),
                "catalog_domain": catalog_row["domain"],
                "catalog_effect": catalog_row["effect"],
                "route": "control_plane",
                "route_status": "STATIC_CONTROL_HANDLER_PRESENT_UNVERIFIED",
                "handler_paths_present": [],
                "handler_paths_not_materialized_or_absent": [],
                "historical_route_details": None,
                "status": "UNVERIFIED",
                "candidate_test_files": [],
                "current_evidence": [],
                "installed_registry": {
                    "executable": True,
                    "implementation_status": catalog_row["implementation_status"],
                    "evidence": "comsol_mcp/data/g2/02_ACTION_CATALOG.json membership "
                                "plus _g2_registry.CONTROL_IMPLEMENTED_OPERATIONS membership",
                    "scope": "catalog and registry declaration only; not engine execution",
                },
            }
            requirement_basis = f"INHERITED_FROM_LONGEST_PREFIX_SIBLING:{prefix or 'NONE'}"
        row["current_implementation"] = binding or {
            "route_table": "NOT_BOUND",
            "handler_resolution": "NOT_RESOLVED",
        }
        row["stdio_routes"] = stdio_routes_for(operation_id, tool_names, aliases)
        sites = [entry for entry in package_sites.get(operation_id, [])
                 if entry["path"].startswith("comsol_mcp/")]
        row["current_implementation"]["implementation_sites"] = sites[:4]
        row["current_implementation"]["implementation_site_count"] = len(sites)
        refs = list(test_index.get(operation_id, []))
        handler = (binding or {}).get("handler")
        if handler:
            refs += [r for r in test_index.get(handler, []) if r not in refs]
        refs.sort(key=lambda r: (r["test_file"], r["def_line"]))
        row["regression_tests"] = refs[:10]
        row["regression_test_count"] = len(refs)
        row["regression_test_truncated_at"] = 10
        row["requirement_groups_basis"] = requirement_basis
        if old is None:
            # The two catalog rows absent from the prior map have no inherited test
            # files or handler paths, so both come from the current candidate scan.
            row["candidate_test_files"] = sorted({ref["test_file"] for ref in refs})
            row["handler_paths_present"] = sorted({
                site["path"] for site in
                row["current_implementation"]["implementation_sites"]})
        actions.append(row)

    if is_v2_prior:
        synthetic_rows = list(prior["reconciliation"]["removed_rows"])
    else:
        synthetic_rows = [{
            "operation_id": operation_id,
            "disposition": "REMOVED_FROM_ACTION_ROWS_NOT_IN_CATALOG",
            "reason": "The prior map carried this id because it is a registry declaration; it is "
                      "not an operation in the pinned action catalog, so it no longer appears as an "
                      "action row. Membership is recorded here for traceability.",
            "still_registered_in": sorted(
                set_name for set_name, members in registry_sets.items()
                if operation_id in members),
        } for operation_id in sorted(removed_ids)]

    registry_only = sorted(
        op for op, binding in bindings.items() if op not in set(catalog_ids))

    # ---- original spec references for the frozen contract ----------------
    spec_index = acceptance_line_index(spec_lines)
    u06_guard_sites = guard_sites(source)
    known_gaps = [dict(gap) for gap in prior["known_gaps"]]
    gap_pointer_rescan = rebind_known_gap_pointers(known_gaps, source)
    assertions = []
    for assertion in prior["assertions"]:
        row = dict(assertion)
        row["original_spec_ref"] = resolve_spec_ref(assertion, spec_lines, spec_index)
        row["evidence_status"] = "NOT_RUN"
        assertions.append(row)
    tests = []
    for test in prior["tests"]:
        row = dict(test)
        header = spec_index["headers"].get(test["id"])
        row["original_spec_ref"] = {
            "path": ACCEPTANCE_SPEC_PATH,
            "original_test_section_header_line": header,
            "original_test_section_line_range": list(spec_index["bounds"].get(test["id"], []))
                                                or None,
            "resolution": "TEST_SECTION_HEADER_LINE" if header else "ORIGINAL_TEST_SECTION_NOT_FOUND",
        }
        row["current_case_status"] = "NOT_RUN"
        tests.append(row)

    u06_rows = [row for row in assertions if "U06" in row["requirement_groups_candidate"]]
    guard_site_index = u06_guard_sites
    clause_counts = collections.Counter()
    subassertions = []
    for row in u06_rows:
        clause_ids = u06_clause_ids(row["text"])
        route_candidates = sorted({route for clause_id in clause_ids
                                   for route in CLAUSE_ROUTES[clause_id]})
        guard_refs = [
            f"_g3_results.py:{site['raise_code_line']}" for site in guard_site_index
            if site["cross_read_path"]
            and set(CROSS_READ_CLAUSES.get(site["cross_read_path"], [])) & set(clause_ids)]
        for clause_id in clause_ids:
            clause_counts[clause_id] += 1
        subassertions.append({
            "assertion_id": row["assertion_id"],
            "test_id": row["test_id"],
            "kind": row["kind"],
            "scope_class": row["scope_class"],
            "text": row["text"],
            "original_spec_ref": row["original_spec_ref"],
            "dod_clause_ids": clause_ids,
            "route_candidates": route_candidates,
            "guard_refs": guard_refs,
            "existing_core_test_refs": row["linked_existing_core_tests"],
            "evidence_status": "NOT_RUN",
        })

    artifact = {
        "schema_version": 2,
        "purpose": "Coverage navigation for frozen U01-U12 bound to one pinned source candidate; "
                   "not a pass report and not an acceptance record.",
        "source_identity": {
            "source_candidate_commit": commit,
            "source_candidate_tree": source.tree,
            "catalog_sha256": sha256_bytes(source.blob(CATALOG_PATH)),
            "coverage_sha256": sha256_bytes(source.blob(COVERAGE_PATH)),
            "universal_dod_sha256": sha256_bytes(source.blob(DOD_PATH)),
            "universal_dod_path": DOD_PATH,
            "targets_sha256": sha256_bytes(source.blob(TARGETS_PATH)),
            "targets_path": TARGETS_PATH,
            "review_json_sha256": sha256_bytes(source.blob(REVIEW_PATH)),
            "review_json_path": REVIEW_PATH,
            "acceptance_spec_sha256": sha256_bytes(source.blob(ACCEPTANCE_SPEC_PATH)),
            "acceptance_spec_path": ACCEPTANCE_SPEC_PATH,
            "registration_test_sha256": sha256_bytes(source.blob(REGISTRATION_TEST)),
            "provenance_artifact": {"path": PROVENANCE_PATH,
                                    "sha256": sha256_bytes(provenance_bytes),
                                    "schema": provenance["schema"],
                                    "candidate_commit": provenance["candidate"]["commit"],
                                    "read_from": "WORKTREE_GENERATED_INPUT_NOT_YET_COMMITTED"},
            "revision_gates_artifact": {"path": GATES_PATH,
                                        "sha256": sha256_bytes(gates_bytes),
                                        "schema": gates["schema"],
                                        "criterion_count": gates["criterion_count"],
                                        "read_from": "WORKTREE_GENERATED_INPUT_NOT_YET_COMMITTED"},
            "prior_coverage_sha256": prior["source_identity"]["prior_coverage_sha256"],
            "historical_basis_commit": (
                prior["source_identity"]["historical_basis_commit"] if is_v2_prior
                else prior["source_identity"]["basis_commit"]),
            "prior_map_universal_dod_sha256": (
                prior["source_identity"]["prior_map_universal_dod_sha256"] if is_v2_prior
                else prior["source_identity"]["universal_dod_sha256"]),
            "prior_map_universal_dod_note": (
                "The prior map's universal_dod_sha256 is the hash of "
                "docs/universal_mcp_execution/config/UNIVERSAL_DOD.json, not of the frozen "
                "RELEASE_DOD.md markdown that the v5.4 review pinned. Both values are recorded "
                "so the substitution is visible."),
        },
        "inherited_gap_pointer_rescan": gap_pointer_rescan,
        "reconciliation": {
            "supersedes": (
                prior["reconciliation"]["supersedes"] if is_v2_prior else
                {"path": PRIOR_MAP_PATH,
                 "sha256": sha256_bytes(source.blob(PRIOR_MAP_PATH)),
                 "schema_version": prior["schema_version"],
                 "action_rows": len(prior["actions"])}),
            "action_rows": len(actions),
            "catalog_operations": len(catalog_ids),
            "coverage_ledger_rows": len(coverage_ids),
            "added_action_ids": added_ids,
            "added_id_requirement_group_basis": {
                op: next(r["requirement_groups_basis"] for r in actions
                         if r["operation_id"] == op) for op in added_ids},
            "removed_action_ids": removed_ids,
            "removed_rows": synthetic_rows,
            "registry_implemented_non_catalog_operations": registry_only,
            "id_sets_match_catalog": sorted(catalog_ids) == sorted(r["operation_id"] for r in actions),
        },
        "mapping_method": prior["mapping_method"],
        "scope": prior["scope"],
        "platform_scope_note": prior["platform_scope_note"],
        "summary": {
            "catalog_operations": len(catalog_ids),
            "action_rows": len(actions),
            "original_tests": len(tests),
            "frozen_assertions": len(assertions),
            "assertions_by_kind": prior["summary"]["assertions_by_kind"],
            "assertions_by_scope": prior["summary"]["assertions_by_scope"],
            "stdio_registered_tool_names": len(tool_names),
            "operations_bound_to_a_route_table": sum(
                1 for r in actions if r["current_implementation"]["route_table"] != "NOT_BOUND"),
            "operations_with_resolved_handler": sum(
                1 for r in actions
                if (r["current_implementation"] or {}).get("handler_binding")),
            "operations_with_regression_tests": sum(1 for r in actions if r["regression_test_count"]),
            "route_table_counts": dict(collections.Counter(
                r["current_implementation"]["route_table"] for r in actions)),
            "action_status_counts": dict(collections.Counter(r["status"] for r in actions)),
            "assertion_evidence_status_counts": dict(collections.Counter(
                row["evidence_status"] for row in assertions)),
            "test_case_status_counts": dict(collections.Counter(
                row["current_case_status"] for row in tests)),
            "assertions_with_original_spec_line": sum(
                1 for row in assertions
                if row["original_spec_ref"]["resolution"] == "SUBSTRING_TEXT_LINE"),
            "assertions_without_original_spec_line": sum(
                1 for row in assertions
                if row["original_spec_ref"]["resolution"] != "SUBSTRING_TEXT_LINE"),
        },
        "requirements": prior["requirements"],
        "target_policy": prior["target_policy"],
        "actions": actions,
        "tests": tests,
        "assertions": assertions,
        "u06_route_mapping": {
            "frozen_clause_source": {"path": DOD_PATH, "line": U06_DOD_LINE,
                                     "text": dod_lines[U06_DOD_LINE - 1]},
            "dod_clauses": [
                {**{k: clause[k] for k in ("clause_id", "text")},
                 "needles": clause["needles"],
                 "mapped_subassertion_count": clause_counts[clause["clause_id"]],
                 "public_route_candidates": CLAUSE_ROUTES[clause["clause_id"]]}
                for clause in U06_CLAUSES],
            "clause_mapping_basis": (
                "A frozen clause is linked to a subassertion when the subassertion text "
                "contains one of the listed literal needles. The rule is mechanical and "
                "reproducible; it is a navigation link, not proof that the clause is satisfied. "
                "A subassertion with no clause id is recorded as unmapped rather than dropped."),
            "public_routes": public_routes(source),
            "evalpoint_guard_sites": u06_guard_sites,
            "subassertion_count": len(subassertions),
            "unmapped_subassertion_ids": [row["assertion_id"] for row in subassertions
                                          if not row["dod_clause_ids"]],
            "subassertion_clauses": subassertions,
            "adjudication": {
                "u06_status": "UNVERIFIED",
                "reason": "All 96 U06 subassertions are NOT_RUN. The POINT_IDENTITY_UNVERIFIED "
                          "guards are verified fail-closed source behavior for direct EvalPoint "
                          "cross-read paths; the guard alone is not a product defect and is not "
                          "acceptance. No equivalent public route is proven in the reviewed "
                          "source for every geometry-bound EvalPoint combination.",
                "capability_limits_not_delivered_behavior": [
                    "multi-expression EvalPoint reads",
                    "complex EvalPoint real/imaginary pairing",
                    "weighted point measures and point averages/std/rms",
                    "multiple outer EvalPoint reads",
                    "time/frequency/parameter selection in result.at_points and result.evaluate"],
                "no_pass_claim": True,
            },
        },
        "acceptance": {
            "review_json_status": review.get("status", "NOT_RUN"),
            "review_json_candidate_identity": review.get("candidate_identity"),
            "review_json_session_ids": [review.get("main_session_id"),
                                        review.get("reviewer_session_id")],
            "review_json_findings_count": len(review.get("findings") or []),
            "overall_product_acceptance": "NOT_RUN",
            "windows_native_acceptance": "NOT_RUN_BLOCKED_PENDING_HOST_PROVISIONING",
            "u11_acceptance": "NOT_RUN_BLOCKED",
            "u12_acceptance": "NOT_RUN",
            "macos_x64_6_4_distribution": "WAITING_EXTERNAL",
            "action_row_status": "UNVERIFIED",
            "assertion_evidence_status": "NOT_RUN",
            "note": "This ledger records mapping completeness against one pinned candidate. It "
                    "does not close, upgrade, or substitute for any U01-U12 acceptance gate.",
        },
        "known_gaps": known_gaps,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=1,
                                   sort_keys=True) + "\n", encoding="utf-8")
    payload = out_path.read_bytes()
    print(json.dumps({
        "bytes": len(payload),
        "sha256": sha256_bytes(payload),
        "action_rows": len(actions),
        "catalog_operations": len(catalog_ids),
        "added_action_ids": added_ids,
        "removed_action_ids": removed_ids,
        "registry_only_operations": registry_only,
        "stdio_tools": len(tool_names),
        "assertions_with_spec_line": artifact["summary"]["assertions_with_original_spec_line"],
        "assertions_without_spec_line": artifact["summary"]["assertions_without_original_spec_line"],
        "u06_subassertions": len(subassertions),
        "u06_unmapped": len(artifact["u06_route_mapping"]["unmapped_subassertion_ids"]),
        "guard_sites": len(artifact["u06_route_mapping"]["evalpoint_guard_sites"]),
        "gap_pointers": gap_pointer_rescan,
    }, ensure_ascii=False, indent=1))
    return 0


def git_rev(root: pathlib.Path, rev: str) -> str:
    import subprocess
    return subprocess.run(["git", "--no-optional-locks", "-C", str(root), "rev-parse", rev],
                          check=True, capture_output=True, text=True).stdout.strip()


if __name__ == "__main__":
    raise SystemExit(main())
