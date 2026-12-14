"""Offline witness plugin for the batch guard. Loaded only inside a guarded pytest child.

It is attribution and corroboration only. The parent decides from its own sampling.
Rows written to COMSOL_MCP_WITNESS_PATH:

  collect_end  collected item count
  node_start   the node about to run (written before its body)
  node_end     the node that finished its call phase
  forbidden    a node that was refused by the public skip marker
  summary      executed / skipped / failed counts plus the collected total
  session_end  the pytest exit status (a status, never a node id)

The child also reports its own high-water mark (ru_maxrss, a process-wide maximum
that never decreases). That is a different quantity from the parent's sampled current
resident size and must never be merged with it. A skip marker stops a test body only;
it does not prevent the import-time side effects of the module that contains it.
"""
import json
import os
import resource
import sys
import time

import pytest

PATH = os.environ.get("COMSOL_MCP_WITNESS_PATH", "")
FORBIDDEN = [line.strip() for line in
             os.environ.get("COMSOL_MCP_FORBIDDEN_NODES", "").splitlines() if line.strip()]
START = time.monotonic()
COUNTS = {"executed": 0, "passed": 0, "failed": 0, "skipped": 0, "collect_errors": 0}


def high_water_bytes() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def emit(kind: str, node: str) -> None:
    if not PATH:
        return
    row = {"kind": kind, "node": node, "t_s": round(time.monotonic() - START, 3),
           "high_water_bytes": high_water_bytes(), "pid": os.getpid()}
    with open(PATH, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + chr(10))
        handle.flush()


def pytest_collectreport(report) -> None:
    if report.failed:
        COUNTS["collect_errors"] += 1


def pytest_collection_finish(session) -> None:
    emit("collect_end", str(len(session.items)))


def pytest_runtest_protocol(item, nextitem):
    emit("node_start", item.nodeid)
    if any(pattern in item.nodeid for pattern in FORBIDDEN):
        emit("forbidden", item.nodeid)
        item.session.shouldstop = True
        item.add_marker(pytest.mark.skip(reason="offline batch guard refused this node"))
    return None


def pytest_runtest_logreport(report) -> None:
    if report.when == "call":
        if report.passed:
            COUNTS["executed"] += 1
            COUNTS["passed"] += 1
        elif report.failed:
            COUNTS["executed"] += 1
            COUNTS["failed"] += 1
        else:
            COUNTS["skipped"] += 1
        emit("node_end", report.nodeid)
    elif report.when in ("setup", "teardown") and report.skipped:
        COUNTS["skipped"] += 1


def pytest_sessionfinish(session, exitstatus) -> None:
    summary = dict(COUNTS)
    summary["collected"] = len(session.items)
    emit("summary", json.dumps(summary, sort_keys=True))
    emit("session_end", str(int(exitstatus)))
