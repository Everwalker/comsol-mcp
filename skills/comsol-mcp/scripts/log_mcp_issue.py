#!/usr/bin/env python3
"""Zero-dependency CLI logger for comsol-mcp issues and capability gaps.

Appends structured JSONL + human-readable Markdown diagnostics to
${COMSOL_MCP_ISSUE_LOG_DIR:-$HOME/.local/share/comsol-mcp/issue-logs}
with automatic redaction of common credential/token patterns.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import secrets
import sys
from typing import Any


CATEGORIES = (
    "bug",
    "schema_error",
    "unknown_state",
    "missing_capability",
    "workaround_needed",
    "usability",
)

SEVERITIES = ("low", "medium", "high", "blocker")

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|password|passwd|secret|credentials?)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "[REDACTED]"),
)


def sanitize_text(value: str | None) -> str | None:
    """Redact common credential/token patterns from a text field."""
    if value is None:
        return None
    text = str(value)
    for pattern, replacement in _REDACT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def resolve_log_dir(cli_dir: str | None) -> Path:
    """Resolve and secure the issue log directory."""
    raw = cli_dir or os.environ.get("COMSOL_MCP_ISSUE_LOG_DIR")
    path = Path(raw).expanduser() if raw else Path.home() / ".local" / "share" / "comsol-mcp" / "issue-logs"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _load_envelope(envelope_json: str | None, envelope_file: str | None) -> dict[str, Any]:
    raw_text = envelope_json
    if not raw_text and envelope_file:
        raw_text = Path(envelope_file).expanduser().read_text(encoding="utf-8")
    if not raw_text:
        return {}
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Envelope JSON must be an object.")
    return parsed


def _generate_issue_id(now_utc: datetime) -> str:
    return f"CMCP-{now_utc.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2).upper()}"


def _format_markdown_entry(record: dict[str, Any]) -> str:
    lines = [
        f"## {record['issue_id']} | {record['summary']}",
        "",
        f"- **Timestamp (UTC)**: `{record['timestamp_utc']}`",
        f"- **Category / Severity**: `{record['category']}` / `{record['severity']}`",
        f"- **Operation / Tool**: `{record.get('operation') or 'n/a'}`",
        f"- **Host / OS**: `{record['host_os']} ({record['host_arch']})`",
        f"- **Versions**: MCP `{record.get('mcp_version') or 'unknown'}`"
        + (f" (`{record['code_identity']}`)" if record.get("code_identity") else "")
        + f" | COMSOL `{record.get('comsol_version') or 'unknown'}`",
        f"- **Execution State Unknown**: `{str(bool(record.get('execution_state_unknown'))).lower()}`",
    ]
    if record.get("error_code") or record.get("error_type") or record.get("error_message"):
        lines.append(
            "- **Error**: "
            f"`{record.get('error_code') or 'none'}`"
            + (f" ({record['error_type']})" if record.get("error_type") else "")
            + (f" — {record['error_message']}" if record.get("error_message") else "")
        )
    if record.get("session_id") or record.get("job_id") or record.get("request_id"):
        meta_parts = []
        if record.get("session_id"):
            meta_parts.append(f"session=`{record['session_id']}`")
        if record.get("job_id"):
            meta_parts.append(f"job=`{record['job_id']}`")
        if record.get("request_id"):
            meta_parts.append(f"request=`{record['request_id']}`")
        lines.append(f"- **Context IDs**: {', '.join(meta_parts)}")
    if record.get("tags"):
        lines.append(f"- **Tags**: {', '.join(f'`{t}`' for t in record['tags'])}")
    lines.extend(
        [
            f"- **Goal**: {record.get('goal') or 'n/a'}",
            f"- **Request Shape**: {record.get('request_shape') or 'n/a'}",
            f"- **Workaround**: {record.get('workaround') or 'none'}",
            f"- **Suggested Optimization**: {record.get('suggestion') or 'n/a'}",
        ]
    )
    if record.get("notes"):
        lines.append(f"- **Notes**: {record['notes']}")
    return "\n".join(lines) + "\n\n"


def _read_issues(jsonl_path: Path) -> list[dict[str, Any]]:
    if not jsonl_path.exists():
        return []
    records: list[dict[str, Any]] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def cmd_log(args: argparse.Namespace) -> int:
    log_dir = resolve_log_dir(args.log_dir)
    jsonl_path = log_dir / "issues.jsonl"
    md_path = log_dir / "issues.md"

    env = _load_envelope(args.envelope_json, args.envelope_file)
    env_error = env.get("error") if isinstance(env.get("error"), dict) else {}
    env_data = env.get("data") if isinstance(env.get("data"), dict) else {}
    env_exec = env.get("execution") if isinstance(env.get("execution"), dict) else {}

    unknown_state = bool(args.unknown_state or env_data.get("execution_state_unknown"))
    now_utc = datetime.now(timezone.utc)
    issue_id = _generate_issue_id(now_utc)

    tags = [sanitize_text(t.strip()) for t in (args.tags or []) if t.strip()]

    record: dict[str, Any] = {
        "issue_id": issue_id,
        "timestamp_utc": now_utc.isoformat(),
        "category": args.category,
        "severity": args.severity,
        "summary": sanitize_text(args.summary),
        "goal": sanitize_text(args.goal),
        "operation": sanitize_text(args.operation),
        "error_code": sanitize_text(args.error_code or env_error.get("code")),
        "error_type": sanitize_text(env_error.get("type")),
        "error_message": sanitize_text(args.error_message or env_error.get("message")),
        "envelope_status": sanitize_text(env_data.get("status")),
        "safe_retry": env_error.get("safe_retry") if "safe_retry" in env_error else None,
        "execution_state_unknown": unknown_state,
        "mcp_version": sanitize_text(args.mcp_version),
        "code_identity": sanitize_text(args.code_identity),
        "comsol_version": sanitize_text(args.comsol_version),
        "host_os": platform.system(),
        "host_arch": platform.machine(),
        "session_id": sanitize_text(args.session_id),
        "job_id": sanitize_text(args.job_id),
        "request_id": sanitize_text(args.request_id or env_exec.get("request_id")),
        "idempotency_key": sanitize_text(args.idempotency_key or env_exec.get("idempotency_key")),
        "request_shape": sanitize_text(args.request_shape),
        "workaround": sanitize_text(args.workaround),
        "suggestion": sanitize_text(args.suggestion),
        "notes": sanitize_text(args.notes),
        "tags": [t for t in tags if t],
    }

    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    if not md_path.exists() or md_path.stat().st_size == 0:
        md_header = "# COMSOL MCP Issue & Optimization Log\n\nStructured records captured during daily COMSOL operations.\n\n"
        md_path.write_text(md_header, encoding="utf-8")

    with md_path.open("a", encoding="utf-8") as fh:
        fh.write(_format_markdown_entry(record))

    print(
        json.dumps(
            {
                "ok": True,
                "issue_id": issue_id,
                "jsonl_path": str(jsonl_path),
                "markdown_path": str(md_path),
                "execution_state_unknown": unknown_state,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    log_dir = resolve_log_dir(args.log_dir)
    records = _read_issues(log_dir / "issues.jsonl")
    if args.category:
        records = [r for r in records if r.get("category") == args.category]
    if args.severity:
        records = [r for r in records if r.get("severity") == args.severity]
    if args.operation:
        records = [r for r in records if r.get("operation") == args.operation]

    records = records[-args.limit :] if args.limit > 0 else records
    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
        return 0

    if not records:
        print(f"No matching issues in {log_dir / 'issues.jsonl'}.")
        return 0

    for r in reversed(records):
        unk = " [UNKNOWN_STATE]" if r.get("execution_state_unknown") else ""
        op = r.get("operation") or "-"
        code = r.get("error_code") or "-"
        print(f"{r.get('issue_id')} | {r.get('severity')} | {r.get('category')} | {op} | {code}{unk} | {r.get('summary')}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    log_dir = resolve_log_dir(args.log_dir)
    records = _read_issues(log_dir / "issues.jsonl")
    summary = {
        "log_dir": str(log_dir),
        "total": len(records),
        "execution_state_unknown_count": sum(1 for r in records if r.get("execution_state_unknown")),
        "by_category": dict(Counter(r.get("category") or "unknown" for r in records)),
        "by_severity": dict(Counter(r.get("severity") or "unknown" for r in records)),
        "top_operations": dict(Counter(r.get("operation") or "unspecified" for r in records).most_common(10)),
        "top_error_codes": dict(
            Counter(r.get("error_code") for r in records if r.get("error_code")).most_common(10)
        ),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    log_dir = resolve_log_dir(args.log_dir)
    records = _read_issues(log_dir / "issues.jsonl")
    for r in records:
        if r.get("issue_id") == args.issue_id:
            if args.markdown:
                print(_format_markdown_entry(r))
            else:
                print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
    print(f"Issue not found: {args.issue_id}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Log and inspect comsol-mcp issues and capability gaps.")
    parser.add_argument("--log-dir", help="Override issue log directory (default: COMSOL_MCP_ISSUE_LOG_DIR or ~/.local/share/comsol-mcp/issue-logs)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_log = sub.add_parser("log", help="Append a new MCP issue or capability gap entry")
    p_log.add_argument("--category", required=True, choices=CATEGORIES)
    p_log.add_argument("--severity", default="medium", choices=SEVERITIES)
    p_log.add_argument("--summary", required=True, help="One-line title of the error or gap")
    p_log.add_argument("--goal", required=True, help="User modeling/simulation goal")
    p_log.add_argument("--operation", help="catalog operation_id or MCP tool name")
    p_log.add_argument("--error-code", help="Returned error.code if applicable")
    p_log.add_argument("--error-message", help="Sanitized returned error message")
    p_log.add_argument("--unknown-state", action="store_true", help="Set if execution_state_unknown=true occurred")
    p_log.add_argument("--mcp-version", help="comsol-mcp version from server_info")
    p_log.add_argument("--code-identity", help="code_identity SHA-256 or short hash")
    p_log.add_argument("--comsol-version", help="Target COMSOL version (e.g. 6.4.0.293)")
    p_log.add_argument("--session-id", help="Sanitized session identifier")
    p_log.add_argument("--job-id", help="Sanitized job identifier")
    p_log.add_argument("--request-id", help="Execution request_id")
    p_log.add_argument("--idempotency-key", help="Execution idempotency_key")
    p_log.add_argument("--request-shape", help="Sanitized argument keys/types (NO secrets)")
    p_log.add_argument("--workaround", help="Workaround applied (or none)")
    p_log.add_argument("--suggestion", help="Concrete optimization suggestion for comsol-mcp")
    p_log.add_argument("--notes", help="Extra sanitized diagnostic notes")
    p_log.add_argument("--tags", nargs="*", help="Optional tags")
    p_log.add_argument("--envelope-json", help="Raw MCP response JSON string (auto-extracted & redacted)")
    p_log.add_argument("--envelope-file", help="Path to saved MCP response JSON file (auto-extracted & redacted)")
    p_log.set_defaults(func=cmd_log)

    p_list = sub.add_parser("list", help="List recent logged issues")
    p_list.add_argument("--category", choices=CATEGORIES)
    p_list.add_argument("--severity", choices=SEVERITIES)
    p_list.add_argument("--operation")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_stats = sub.add_parser("stats", help="Summarize counts by category, severity, and operation")
    p_stats.set_defaults(func=cmd_stats)

    p_show = sub.add_parser("show", help="Show full details for one issue ID")
    p_show.add_argument("issue_id")
    p_show.add_argument("--markdown", action="store_true")
    p_show.set_defaults(func=cmd_show)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
