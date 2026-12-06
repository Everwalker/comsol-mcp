"""Durable job control with one serial engine queue and responsive cached reads."""
from __future__ import annotations

from ._code_identity import LOADED_CODE_IDENTITY

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import ContextVar
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _StdlibThreadingHTTPServer
import ipaddress
import itertools
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import sqlite3
from socketserver import TCPServer
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Mapping
from uuid import uuid4


class ThreadingHTTPServer(_StdlibThreadingHTTPServer):
    """Bind the private numeric loopback listener without reverse DNS.

    HTTPServer's hostname discovery can block before the authenticated control
    endpoint is published. This service uses an exact numeric address and has
    no hostname-dependent routing. Retain the existing factory seam for SCM
    and listener-failure controls while avoiding that unrelated network query.
    """

    def server_bind(self):
        if self.server_address[0] != "127.0.0.1":
            raise ValueError("control listener must bind numeric IPv4 loopback")
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

from ._execution_contract import (
    ExecutionContractError, ResourceReservationOutcome, canonical_request_hash,
)
from ._managed_backend import ManagedBackend, ProcessLock, SessionConnectFailure, collect_legacy_registry, _g3_operations
from ._operation_store import (
    IdempotencyConflict, JobCleanupError, JobResultReadError, JobEventFieldReadError, OperationStore,
    StagePlanStoreConflict, JOB_RESULT_READ_MAX_PAGE_BYTES,
    JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES, JOB_EVENT_MAX_ROW_BYTES,
    JOB_LOG_RESPONSE_MAX_BYTES,
    session_recovery_evidence_sha256,
)
from ._platform_process import process_identity, terminate_process_tree
from ._platform_win_fs import private_mkdir
from ._desktop_platforms import create_native_metadata_adapter
from ._desktop_service import BLOCKED_PERMISSION, MODEL_BINDING_UNKNOWN, DesktopCoordinator, DesktopOperationError
from ._project_authority import ProjectAuthority, PROJECT_OPERATIONS
from ._session_context import (
    CanonicalSocket,
    OwnedServerProcessIdentity,
    SessionEndpointIdentity,
    SessionContextMissing,
    SessionRuntimeConfig,
    SessionRuntimeContext,
    session_state_directory,
    SessionEndpointScheduler,
    SessionBindingBusy,
    SessionRuntimeRegistry,
    SessionSchedulerClosed,
    SessionIdentityConflict,
    active_session_context,
    use_session_context,
    runtime_state_root,
)
from ._session_server import ManagedServerHandle, OwnedServerError, OwnedServerLauncher
from ._session_lifecycle import (
    SessionLifecycleStore,
    SessionLifecycleProjectConflict,
    new_lifecycle_record,
    validate_lifecycle_record,
)

TERMINAL = {"SUCCEEDED", "FAILED", "EXPIRED", "LOST", "CANCELLED"}
_ABANDONED_CONNECT_SCOPE = "ABANDONED_UNKNOWN_CONNECT_CURRENT_HOST_QUIESCENCE"
_ABANDONED_STOP_SCOPE = "ABANDONED_UNKNOWN_STOP_CURRENT_HOST_QUIESCENCE"
_ABANDONED_STOP_HISTORY_OPERATIONS = frozenset({
    "session.start", "session.connect", "session.disconnect", "session.stop",
    "session.recover", "session.inspect", "session.health",
})
CONTROL_READS = {
    "session_health", "server_info", "job_status", "job_log", "job_result", "job_result_read", "job_log_event_read", "job_reconcile",
    "job_list", "job_wait", "job_cancel",
    "job.status", "job.log", "job.result", "job.reconcile",
    "job.list", "job.wait", "job.cancel",
    "run_study_status", "visible_main_workflow_status",
    "registry_list", "registry_describe", "registry_search", "registry_manifest", "operation_describe",
    "docs_search", "docs_get", "docs_examples", "docs_error_search", "checkpoint_list", "checkpoint_inspect",
}
CACHED_JOB_ACTIONS = frozenset({
    "job.list", "job.status", "job.log", "job.log.event.read", "job.result", "job.result.read", "job.reconcile", "job.wait", "job.cancel", "job.cleanup",
    "solver.log_read",
})
_SCOPED_CACHED_JOB_READS = frozenset({"job.list", "job.status", "job.log", "job.log.event.read", "job.result", "job.result.read", "job.wait"})
_SCOPED_LEGACY_JOB_READS = frozenset({
    "job_list", "job_status", "job_log", "job_log_event_read", "job_result", "job_result_read", "job_wait",
    "run_study_status", "visible_main_workflow_status",
})

# Proposed operational admission caps for the bounded job.log read path
# wired through store.job_log_read_snapshot / job_log_page_bounded.
# Compatibility change: a job.log page whose single event exceeds the
# response budget, or whose read transaction cannot be closed in a known
# state, now fails closed with EXECUTION_STATE_UNKNOWN instead of
# serving an unbounded page. These caps are proposed operational
# admission limits only: they are not a C/RSS usage ceiling and not a
# real-principal security guarantee.
_JOB_LOG_ADMISSION_MAX_BINDING_BYTES = 4 * 1024 * 1024
_JOB_LOG_ADMISSION_MAX_RESPONSE_BYTES = JOB_LOG_RESPONSE_MAX_BYTES
# Status/wait historically include the same stored result twice. Relative to
# the existing 4 MiB job.log response budget, two raw result copies at this
# threshold use one eighth of that budget, leaving room for metadata/framing.
# This is per-result guidance, not a status/wait response or RSS guarantee.
_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES = _JOB_LOG_ADMISSION_MAX_RESPONSE_BYTES // 16
# Bound retained Worker evidence by the existing job.log response budget.
# This is not a SQLite-internal or whole-process memory ceiling.
_JOB_RECONCILIATION_EVIDENCE_MAX_BYTES = JOB_LOG_RESPONSE_MAX_BYTES
DESKTOP_OPERATIONS = frozenset({
    "desktop.status", "desktop.bind", "desktop.show_model", "desktop.select_node",
    "desktop.capture", "desktop.action", "desktop.shell_execute", "desktop.migrate_standalone",
})
SESSION_OPERATIONS = frozenset({
    "session.list", "session.connect", "session.start", "session.inspect",
    "session.reconnect", "session.disconnect", "session.stop", "session.health",
    "session.recover",
})
EXPERIMENT_DURABLE_READS = frozenset({"experiment.inspect", "experiment.case_result"})
ARTIFACT_CONTROL_READS = frozenset({"artifact.list", "artifact.inspect", "artifact.verify", "artifact.preview"})
ARTIFACT_READ_ALIASES = {
    "artifact_list": "artifact.list",
    "artifact_inspect": "artifact.inspect",
    "artifact_verify": "artifact.verify",
    "artifact_preview": "artifact.preview",
}


def _authorize_cached_job_read(project_authority: ProjectAuthority, execution: dict[str, Any]) -> str:
    """Check the outer project grant before accessing cached job contents."""
    project_id = execution.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "job reads require outer execution.project_id")
    project_authority.authorize_operation(project_id, "inspect")
    return project_id


_PRESERVE_SERVER_PROCESS_IDENTITY = object()
_CONTROL_DAEMON_IDENTITY_SCHEMA = "COMSOL_CONTROL_DAEMON_IDENTITY_V1"
_CONTROL_DAEMON_IDENTITY_FIELDS = frozenset({
    "schema", "event", "observed_at_utc", "pid", "birth", "exit_code",
    "exception_type", "errno", "winerror", "error_category",
})
_CONTROL_DAEMON_BIRTH_RE = re.compile(r"^start_epoch_ms:[1-9][0-9]{0,18}$")
_CONTROL_DAEMON_SAFE_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SESSION_ALIASES = {f"session_{name}": f"session.{name}" for name in (
    "list", "connect", "start", "inspect", "reconnect", "disconnect", "stop", "recover",
)}


def _utc_millis() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _write_control_daemon_identity(home: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Persist a strictly separate, credential-free control-daemon identity snapshot."""
    if not isinstance(payload, Mapping) or set(payload) != _CONTROL_DAEMON_IDENTITY_FIELDS:
        raise ValueError("control daemon identity fields do not match the fixed schema")
    row = dict(payload)
    if row.get("schema") != _CONTROL_DAEMON_IDENTITY_SCHEMA:
        raise ValueError("control daemon identity schema is unsupported")
    if row.get("event") not in {
            "DAEMON_READY", "DAEMON_SERVE_RETURNED", "DAEMON_SERVE_FAILED"}:
        raise ValueError("control daemon identity event is unsupported")
    timestamp = row.get("observed_at_utc")
    if (not isinstance(timestamp, str) or len(timestamp) != 24
            or not timestamp.endswith("Z")):
        raise ValueError("control daemon identity timestamp is malformed")
    if type(row.get("pid")) is not int or row["pid"] <= 1:
        raise ValueError("control daemon identity PID is malformed")
    birth = row.get("birth")
    if birth is not None and (not isinstance(birth, str) or not _CONTROL_DAEMON_BIRTH_RE.fullmatch(birth)):
        raise ValueError("control daemon identity birth is malformed")
    if row["event"] == "DAEMON_READY":
        if any(row.get(key) is not None for key in (
                "exit_code", "exception_type", "errno", "winerror", "error_category")):
            raise ValueError("ready identity cannot contain exit details")
    elif row["event"] == "DAEMON_SERVE_RETURNED":
        if (row.get("exit_code") is not None
                or any(row.get(key) is not None for key in ("exception_type", "errno", "winerror"))
                or row.get("error_category") != "DAEMON_SERVE_LOOP_RETURNED"):
            raise ValueError("serve-returned identity cannot claim process exit")
    else:
        if row.get("exit_code") is not None:
            raise ValueError("serve-failed identity cannot claim process exit")
        exception_type = row.get("exception_type")
        if (not isinstance(exception_type, str)
                or not _CONTROL_DAEMON_SAFE_TYPE_RE.fullmatch(exception_type)):
            raise ValueError("control daemon exception type is malformed")
        for key in ("errno", "winerror"):
            if row.get(key) is not None and type(row[key]) is not int:
                raise ValueError(f"control daemon {key} is malformed")
        if row.get("error_category") != "DAEMON_SERVE_LOOP_RAISED":
            raise ValueError("control daemon serve-failure category is unsupported")
    from ._process_diagnostics import write_atomic_json_snapshot

    return write_atomic_json_snapshot(Path(home) / "control-daemon-identity.json", row)


_WINDOWS_SESSION_START_PROBE_PS = r"""
$ErrorActionPreference = 'Stop'
try {
  $cfg = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__CONFIG_B64__')) | ConvertFrom-Json
  function Normalize-Path([string]$value) {
    if ([string]::IsNullOrWhiteSpace($value)) { return '' }
    try { return [IO.Path]::GetFullPath($value).TrimEnd([char[]]@('\','/')).ToLowerInvariant() }
    catch { return '' }
  }
  function Is-Under([string]$value, [string]$root) {
    if ([string]::IsNullOrWhiteSpace($value) -or [string]::IsNullOrWhiteSpace($root)) { return $false }
    return $value -eq $root -or $value.StartsWith(($root + '\'), [StringComparison]::OrdinalIgnoreCase)
  }
  function Mentions-Root([string]$value, [string]$root) {
    if ([string]::IsNullOrWhiteSpace($value) -or [string]::IsNullOrWhiteSpace($root)) { return $false }
    return $value.IndexOf($root, [StringComparison]::OrdinalIgnoreCase) -ge 0
  }
  $taskRoot = Normalize-Path ([string]$cfg.task_owned_root)
  $installRoot = Normalize-Path ([string]$cfg.installation_root)
  $jdkRoot = Normalize-Path ([string]$cfg.jdk_root)
  if (!$taskRoot -or !$installRoot -or !$jdkRoot) { throw 'invalid-root' }
  $engineNames = @('comsolmphserver.exe','comsol.exe','comsolbatch.exe','java.exe','javaw.exe')
  $all = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop)
  $allPids = @{}
  $taskPids = @{}
  $canonicalPids = @{}
  $candidateCount = 0
  $unresolvedCandidates = 0
  $taskMatches = 0
  $canonicalMatches = 0
  foreach ($process in $all) {
    $observedProcessId = [int]$process.ProcessId
    if ($observedProcessId -gt 0) { $allPids[[string]$observedProcessId] = $true }
    $name = ([string]$process.Name).ToLowerInvariant()
    $exe = Normalize-Path ([string]$process.ExecutablePath)
    $commandLine = [string]$process.CommandLine
    $taskMatch = (Is-Under $exe $taskRoot) -or (Mentions-Root $commandLine $taskRoot)
    $canonicalMatch = (Is-Under $exe $installRoot) -or (Is-Under $exe $jdkRoot) -or
      (Mentions-Root $commandLine $installRoot) -or (Mentions-Root $commandLine $jdkRoot)
    $namedCandidate = $engineNames -contains $name
    if (!$taskMatch -and !$canonicalMatch -and !$namedCandidate) { continue }
    $candidateCount++
    if ($namedCandidate -and ([string]::IsNullOrWhiteSpace([string]$process.ExecutablePath) -or
        [string]::IsNullOrWhiteSpace($commandLine))) {
      $unresolvedCandidates++
      continue
    }
    if ($taskMatch) { $taskPids[[string]$observedProcessId] = $true; $taskMatches++ }
    if ($canonicalMatch) { $canonicalPids[[string]$observedProcessId] = $true; $canonicalMatches++ }
  }
  $connections = @(Get-NetTCPConnection -State Listen -ErrorAction Stop)
  $unresolvedOwners = 0
  $taskListeners = 0
  $canonicalListeners = 0
  foreach ($connection in $connections) {
    $ownerPid = 0
    if ($null -eq $connection.OwningProcess -or
        ![int]::TryParse([string]$connection.OwningProcess, [ref]$ownerPid) -or $ownerPid -le 0) {
      $unresolvedOwners++
      continue
    }
    if (!$allPids.ContainsKey([string]$ownerPid)) { $unresolvedOwners++; continue }
    if ($taskPids.ContainsKey([string]$ownerPid)) { $taskListeners++ }
    if ($canonicalPids.ContainsKey([string]$ownerPid)) { $canonicalListeners++ }
  }
  $output = [ordered]@{
    probe_status = 'COMPLETE'
    process_inventory = [ordered]@{
      status = 'COMPLETE'; candidate_count = $candidateCount
      unresolved_candidate_count = $unresolvedCandidates
      task_owned_match_count = $taskMatches
      canonical_engine_match_count = $canonicalMatches
    }
    listener_inventory = [ordered]@{
      status = 'COMPLETE'; rows_scanned = $connections.Count
      owner_query_unresolved_count = $unresolvedOwners
      task_owned_match_count = $taskListeners
      canonical_engine_match_count = $canonicalListeners
    }
  }
  [Console]::Out.WriteLine(($output | ConvertTo-Json -Compress -Depth 4))
} catch {
  [Console]::Out.WriteLine('{"probe_status":"FAILED"}')
  exit 2
}
"""


def _darwin_process_census() -> dict[int, tuple[int, str]]:
    """Read stable births and executable paths, never process arguments."""
    import ctypes
    from ._platform_process import _darwin_process_identity

    if os.geteuid() != 0:
        raise RuntimeError("PROCESS_CENSUS_PRIVILEGE_INSUFFICIENT")
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    list_pids = libproc.proc_listallpids
    list_pids.argtypes = (ctypes.c_void_p, ctypes.c_int)
    list_pids.restype = ctypes.c_int
    pid_path = libproc.proc_pidpath
    pid_path.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    pid_path.restype = ctypes.c_int
    count = list_pids(None, 0)
    if count <= 0:
        raise RuntimeError("PROCESS_CENSUS_UNAVAILABLE")
    capacity = count + 256
    pids = (ctypes.c_int * capacity)()
    observed = list_pids(pids, ctypes.sizeof(pids))
    if observed <= 0 or observed >= capacity:
        raise RuntimeError("PROCESS_CENSUS_INCOMPLETE")
    result = {}
    for pid in pids[:observed]:
        if pid == 0:  # kernel task, not a userspace process
            continue
        if pid < 0 or pid in result:
            raise RuntimeError("PROCESS_CENSUS_MALFORMED")
        before = _darwin_process_identity(pid)
        buf = ctypes.create_string_buffer(4096)
        length = pid_path(pid, buf, len(buf))
        second_buf = ctypes.create_string_buffer(4096)
        second_length = pid_path(pid, second_buf, len(second_buf))
        after = _darwin_process_identity(pid)
        if (before != after or before.get("alive") is not True
                or type(before.get("start_epoch_ms")) is not int
                or before["start_epoch_ms"] <= 0 or length <= 0 or length >= len(buf)
                or length != len(buf.value) or second_length != length or second_buf.value != buf.value):
            raise RuntimeError("PROCESS_IDENTITY_UNAVAILABLE")
        try:
            executable = os.fsdecode(buf.value)
        except (TypeError, ValueError):
            raise RuntimeError("PROCESS_PATH_MALFORMED") from None
        if not os.path.isabs(executable):
            raise RuntimeError("PROCESS_PATH_MALFORMED")
        result[pid] = (before["start_epoch_ms"], os.path.realpath(executable))
    return result


def _darwin_listener_census() -> set[tuple[int, str, int, str]]:
    """Cross-check all lsof owners against the kernel TCP listener listing."""
    from ._session_server import _split_address_port

    def endpoint(family: str, address: str, port: str) -> tuple[str, int, str]:
        try:
            number = int(port)
            if not 1 <= number <= 65535:
                raise ValueError
            if address == "*":
                address = "0.0.0.0" if family == "IPv4" else "::"
            parsed = ipaddress.ip_address(address.strip("[]"))
            if parsed.version != (4 if family == "IPv4" else 6):
                raise ValueError
            return parsed.compressed, number, family
        except (TypeError, ValueError):
            raise RuntimeError("LISTENER_CENSUS_MALFORMED") from None

    try:
        listed = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpftn"],
                                capture_output=True, text=True, check=False, timeout=10)
        kernel = subprocess.run(["/usr/sbin/netstat", "-anl", "-p", "tcp"],
                                capture_output=True, text=True, check=False, timeout=10)
    except Exception:
        raise RuntimeError("LISTENER_CENSUS_UNAVAILABLE") from None
    if (listed.returncode not in (0, 1) or kernel.returncode != 0
            or not isinstance(listed.stderr, str) or not isinstance(kernel.stderr, str)
            or listed.stderr or kernel.stderr or not isinstance(listed.stdout, str)
            or not isinstance(kernel.stdout, str)
            or (listed.stdout and not listed.stdout.endswith("\n"))
            or not kernel.stdout.endswith("\n")):
        raise RuntimeError("LISTENER_CENSUS_INCOMPLETE")
    rows = set()
    pid = None
    pid_has_row = False
    family = None
    pending = False
    for line in listed.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit() and not pending:
            if pid is not None and not pid_has_row:
                raise RuntimeError("LISTENER_CENSUS_INCOMPLETE")
            pid = int(line[1:])
            pid_has_row = False
            if pid <= 0:
                raise RuntimeError("LISTENER_OWNER_UNRESOLVED")
        elif line.startswith("f") and pid is not None and not pending and line[1:]:
            pending, family = True, None
        elif line in {"tIPv4", "tIPv6"} and pending and family is None:
            family = line[1:]
        elif line.startswith("n") and pending and family:
            try:
                address, port = _split_address_port(line[1:])
                socket = endpoint(family, address, port)
            except ValueError:
                raise RuntimeError("LISTENER_CENSUS_MALFORMED") from None
            row = (pid, *socket)
            if row in rows:
                raise RuntimeError("LISTENER_CENSUS_AMBIGUOUS")
            rows.add(row)
            pid_has_row = True
            pending = False
        else:
            raise RuntimeError("LISTENER_CENSUS_MALFORMED")
    if pending or (pid is not None and not pid_has_row) or (listed.returncode == 1 and rows):
        raise RuntimeError("LISTENER_CENSUS_INCOMPLETE")
    kernel_lines = kernel.stdout.splitlines()
    if (len(kernel_lines) < 2 or not kernel_lines[0].startswith("Active Internet connections")
            or kernel_lines[1].split() != ["Proto", "Recv-Q", "Send-Q", "Local", "Address",
                                          "Foreign", "Address", "(state)"]
            or (listed.returncode == 0 and not rows)):
        raise RuntimeError("LISTENER_CENSUS_INCOMPLETE")
    kernel_rows = set()
    tcp_states = {
        "LISTEN", "ESTABLISHED", "SYN_SENT", "SYN_RCVD", "FIN_WAIT_1", "FIN_WAIT_2",
        "CLOSE_WAIT", "CLOSING", "LAST_ACK", "TIME_WAIT", "CLOSED", "BOUND",
    }
    for line in kernel_lines[2:]:
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 6:
            raise RuntimeError("LISTENER_CENSUS_MALFORMED")
        proto, recv_q, send_q, local, foreign, state = parts
        if (proto not in {"tcp4", "tcp6", "tcp46"} or state not in tcp_states
                or not recv_q.isascii() or not recv_q.isdecimal()
                or not send_q.isascii() or not send_q.isdecimal()):
            raise RuntimeError("LISTENER_CENSUS_MALFORMED")
        addresses = []
        for raw in (local, foreign):
            address, separator, port = raw.rpartition(".")
            if (not separator or not address or not port
                    or (port != "*" and (not port.isascii() or not port.isdecimal()
                                          or len(port) > 5 or int(port) > 65535))):
                raise RuntimeError("LISTENER_CENSUS_MALFORMED")
            version = None
            if address != "*":
                try:
                    version = ipaddress.ip_address(address).version
                except ValueError:
                    raise RuntimeError("LISTENER_CENSUS_MALFORMED") from None
                if (proto == "tcp4" and version != 4) or (proto == "tcp6" and version != 6):
                    raise RuntimeError("LISTENER_CENSUS_MALFORMED")
            addresses.append((address, port, version))
        if state != "LISTEN":
            continue
        address, port, version = addresses[0]
        family = "IPv4" if proto == "tcp4" or version == 4 else "IPv6"
        item = endpoint(family, address, port)
        if item in kernel_rows:
            raise RuntimeError("LISTENER_CENSUS_AMBIGUOUS")
        kernel_rows.add(item)
    if len(rows) != len(kernel_rows) or {row[1:] for row in rows} != kernel_rows:
        raise RuntimeError("LISTENER_OWNER_UNRESOLVED")
    return rows


def _darwin_session_start_census(task_root: Path, installation_root: Path, jdk_root: Path) -> dict[str, Any]:
    """Require two identical process/listener views; retain only bounded counts."""
    first = _darwin_process_census()
    if (not isinstance(first, dict) or not first
            or any(type(pid) is not int or pid <= 0 or not isinstance(value, tuple)
                   or len(value) != 2 or type(value[0]) is not int or value[0] <= 0
                   or not isinstance(value[1], str) or not os.path.isabs(value[1])
                   for pid, value in first.items())):
        raise RuntimeError("PROCESS_CENSUS_MALFORMED")
    listeners = _darwin_listener_census()
    if (not isinstance(listeners, set)
            or any(not isinstance(row, tuple) or len(row) != 4 or type(row[0]) is not int
                   or row[0] <= 0 or not isinstance(row[1], str) or type(row[2]) is not int
                   or not 1 <= row[2] <= 65535 or row[3] not in {"IPv4", "IPv6"}
                   for row in listeners)):
        raise RuntimeError("LISTENER_CENSUS_MALFORMED")
    if listeners != _darwin_listener_census() or first != _darwin_process_census():
        raise RuntimeError("PROCESS_OR_LISTENER_CENSUS_UNSTABLE")
    roots = (str(task_root), str(installation_root), str(jdk_root))
    task_pids, engine_pids, unresolved_pids = set(), set(), set()
    for pid, (_birth, executable) in first.items():
        def under(root):
            return executable == root or executable.startswith(root + os.sep)
        if under(roots[0]):
            task_pids.add(pid)
        if under(roots[1]) or under(roots[2]):
            engine_pids.add(pid)
        # An executable outside those trees can still run a task script or load
        # task code. Without reading arguments or proving its ancestry it is
        # not safe to classify it as unrelated. The current control process is
        # already guarded by the singleton and its own birth recheck.
        if pid != os.getpid() and pid not in task_pids | engine_pids:
            unresolved_pids.add(pid)
    if any(pid not in first for pid, *_ in listeners):
        raise RuntimeError("LISTENER_OWNER_UNRESOLVED")
    return {
        "observed_at_utc": _utc_millis(),
        "process_inventory": {"status": "COMPLETE", "candidate_count": len(task_pids | engine_pids | unresolved_pids),
                              "unresolved_candidate_count": len(unresolved_pids),
                              "task_owned_match_count": len(task_pids),
                              "canonical_engine_match_count": len(engine_pids)},
        "listener_inventory": {"status": "COMPLETE", "rows_scanned": len(listeners),
                               "owner_query_unresolved_count": 0,
                               "task_owned_match_count": sum(pid in task_pids for pid, *_ in listeners),
                               "canonical_engine_match_count": sum(pid in engine_pids for pid, *_ in listeners)},
    }


class WorkerRetirementRefused(RuntimeError):
    """The exact daemon Worker cannot yet enter a retirement fence."""

    def __init__(self, message: str, *, readback: dict[str, Any] | None = None):
        super().__init__(message)
        self.readback = readback


class WorkerRetirementLease:
    """Admission fence held while the caller verifies/stops one exact Worker."""

    def __init__(self, daemon, worker, identity, process, readback):
        self._daemon = daemon
        self._worker = worker
        self._identity = dict(identity)
        self._process = process
        self._confirmed = False
        self.cleanup_started = False
        self.readback = readback
        self.worker_pid = getattr(process, "pid", None)

    def mark_cleanup_started(self) -> None:
        if self._confirmed:
            raise WorkerRetirementRefused("Worker retirement is already confirmed")
        self.cleanup_started = True

    def confirm_worker_stopped(self) -> None:
        """Confirm exit of the exact Popen child bound at lease acquisition.

        COMSOL-server ownership is deliberately outside this confirmation; the
        external lifecycle owner still needs its own PID/birth/listener proof.
        """
        if not self.cleanup_started:
            raise WorkerRetirementRefused("mark exact Worker cleanup started before confirming retirement")
        if self._process is None or type(self.worker_pid) is not int or self.worker_pid <= 0:
            raise WorkerRetirementRefused("lease has no exact owned Worker child process handle")
        try:
            exited = self._process.poll() is not None
        except Exception as exc:
            raise WorkerRetirementRefused("exact Worker child state could not be read") from exc
        if not exited:
            raise WorkerRetirementRefused("exact Worker child is still live")
        if self._daemon.backend.worker is not self._worker:
            raise WorkerRetirementRefused("daemon Worker binding changed during retirement")
        if self._daemon.backend.worker_identity != self._identity:
            raise WorkerRetirementRefused("daemon Worker epoch changed during retirement")
        current_process = getattr(self._worker, "_process", None)
        if current_process not in (None, self._process):
            raise WorkerRetirementRefused("Worker object now refers to a different child process")
        self._confirmed = True


def configure_remote_backend(worker):
    import comsol_mcp._server as server
    server._remote_client_factory = worker.client


#: Machine-readable cause keys a stage failure may carry into durable
#: evidence.  The publication keys keep a publisher's three-state
#: publication status from being reduced to exception text.
_STAGE_CAUSE_DETAIL_KEYS = (
    "cause_type", "cause_code", "cause_stage", "cause_message",
    "publication_status", "original_preservation", "temporary_retention_observed",
)


def _stage_failure_cause_details(exc: BaseException) -> dict[str, Any]:
    """Project an exception's structured cause record onto durable stage evidence.

    Values keep the historical wire shape: stringified and capped at 300
    characters, with absent keys omitted rather than invented when the
    exception carries no such field.  A missing or non-Mapping ``details``
    attribute yields an empty record, exactly as the previous inline
    filter did.

    Provenance-aware lower layer (T08 F-2 r3): only when the exception
    carries the sealed in-process carrier that ``ExecutionService.execute_legacy``
    attaches (exact carrier class, token-sealed construction, and the live
    ``__cause__`` chain still identical to the recorded source) are the
    baseline-effective lower ``cause_code``/``cause_stage`` claims projected
    in their historical key positions, stringified and capped like every
    other value.  A missing, wrong-class, token-invalid or chain-mismatched
    carrier changes nothing.  No mapping spelling is whitelisted for this
    purpose: an arbitrary ``details`` mapping can never create the claim.
    The projected value remains a wrapper-recorded *claim* about the
    callback's self-reported stage, never proof a dispatch or publication
    actually occurred.  The carrier is an in-process provenance record, not
    a security boundary against arbitrary trusted in-process Python.

    r4 evaluation-order correction: for a validated carrier the effective
    ``cause_code``/``cause_stage`` values are decided **before** any
    stringification, so the top-level envelope values those keys will be
    replaced with are never read or stringified.  (The F-2 envelope keeps the
    immediate error's own attribute values at top level; evaluating a value
    the carrier will replace can raise on side-effecting ``str`` subclasses
    and abort the whole projection, a regression vs the baseline which
    overwrote the slot before projecting.)  Keys not owned by the carrier
    keep the exact historical read semantics: presence via ``get``, value
    via indexing, ``str`` then 300-char cap, in ``_STAGE_CAUSE_DETAIL_KEYS``
    order.  An explicit-None claim omits its key, matching the baseline
    projection of an explicit-None mapping entry.  A carrier on an exception
    whose ``details`` is not a Mapping contributes nothing, matching the
    baseline's empty record for that shape (unreachable via the wrapper,
    which always builds a dict envelope).
    """
    raw_details = getattr(exc, "details", None)
    carrier = getattr(exc, "_legacy_wrapped_cause_claims", None)
    claims: dict[str, Any] | None = None
    if carrier is not None:
        from ._execution_service import _WrappedCauseClaims
        if type(carrier) is _WrappedCauseClaims:
            claims = carrier.claims_for(exc)
    details: dict[str, Any] = {}
    if isinstance(raw_details, Mapping):
        for key in _STAGE_CAUSE_DETAIL_KEYS:
            if claims is not None and key in ("cause_code", "cause_stage"):
                value = claims.get(key)
                if value is not None:
                    details[key] = str(value)[:300]
                continue
            if raw_details.get(key) is not None:
                details[key] = str(raw_details[key])[:300]
    return details


class _StageUnknownReportingFailure(RuntimeError):
    """Route nested UNKNOWN-reporting failures without treating them as preflight refusals."""


def _claim_stage_callback(daemon, record, timeouts, submitted):
    """Claim one queued stage callback before any stage side effects."""
    def unknown(reason, **details):
        result = daemon._error(
            "EXECUTION_STATE_UNKNOWN", reason,
            data={"job_id": record["job_id"], "engine_dispatched": None},
            safe_retry=False, **details,
        )
        result["execution"] = {
            key: record[key] for key in ("request_id", "operation_id", "request_hash", "idempotency_key", "job_id")
        }
        return result

    claim_id = None
    try:
        claim_id = uuid4().hex
        claimed, status, job = daemon.store.transition_status(
            record["job_id"], ("QUEUED",), "RUNNING",
            metadata={"stage_callback_claim_id": claim_id},
            event_name="RUNNING", event_meta={"operation_id": record["operation_id"], "at": time.time()},
        )
    except Exception as exc:
        result = unknown("stage callback admission could not be established; inspect the original job",
                         type=type(exc).__name__)
        if claim_id is not None:
            try:
                authoritative = daemon.store.record_stage_claim_failure(
                    record["job_id"], record["operation_id"], claim_id, result,
                )
            except Exception:
                pass
            else:
                if authoritative is not None:
                    return authoritative
        return result
    if not claimed:
        if job and job.get("result") is not None:
            return job["result"]
        if job and status in {"STARTING", "RUNNING", "UNKNOWN", "RECONCILING"}:
            return daemon._pending(record, engine_dispatched=None)
        return unknown("stage callback was not admitted and its job state is unavailable",
                       observed_status=status)
    if timeouts["queue_timeout_s"] is not None and time.monotonic() - submitted > timeouts["queue_timeout_s"]:
        return daemon._finish(
            record,
            daemon._error("QUEUE_TIMEOUT", "request expired before stage dispatch",
                          data={"status": "NOT_EXECUTED", "engine_dispatched": False}, safe_retry=True),
            "EXPIRED",
        )
    return None


class ControlDaemon:
    def __init__(self, home, *, service=None, registry=None, worker=None, project_root=None,
                 desktop_adapter=None, project_authorization_verifier=None,
                 host_provider_config=None,
                 disk_resource_config=None,
                 memory_resource_config=None,
                 windows_t037_profile=None,
                 session_runtime_resolver=None, session_worker_factory=None,
                 session_peer_observer=None, session_credentials_resolver=None,
                 session_server_launcher=None):
        if host_provider_config is not None and project_authorization_verifier is not None:
            raise ValueError("configure either the host provider file or an injected verifier, not both")
        trusted_t037_profile = None
        if windows_t037_profile is not None:
            from ._windows_t037 import load_trusted_profile
            trusted_t037_profile = load_trusted_profile(windows_t037_profile)
        trusted_memory_config = None
        if memory_resource_config is not None:
            from ._w26_memory_resources import TrustedMemoryResourceConfig
            trusted_memory_config = TrustedMemoryResourceConfig.load(memory_resource_config)
        scoped_host_provider = project_authorization_verifier
        owns_scoped_host_provider = False
        if host_provider_config is not None:
            from ._host_scoped_provider import load_host_scoped_provider
            scoped_host_provider = load_host_scoped_provider(host_provider_config)
            owns_scoped_host_provider = True
        self.home = Path(home)
        private_mkdir(self.home, parents=True, exist_ok=True)
        self.store = OperationStore(self.home / "operations.sqlite3")
        # Receipt authentication is tied to this original daemon owner.  A
        # restarted owner cannot authenticate its predecessor's local stages.
        self._artifact_receipt_key = secrets.token_bytes(32)
        self._artifact_receipt_epoch = uuid4().hex
        self.backend = ManagedBackend(
            self.home,
            self.store,
            service=service,
            registry=registry,
            worker=worker,
            project_root=project_root,
            session_worker_factory=session_worker_factory,
            session_peer_observer=session_peer_observer,
        )
        self.project_authority = ProjectAuthority(
            self.store,
            workspace_root=self.backend.project_root,
            grant_ceiling=frozenset(self.backend.host_permission_ceiling),
            permission_provider=self._project_host_permissions,
            # The historic callback remains the project.policy_set verifier.
            # A callable provider object may additionally expose the stricter
            # ``verify_scope``/``resolve_destination`` host-delivery hooks;
            # those are installed on ManagedBackend below and are never
            # inferred from a plain nonempty authorization reference.
            authorization_verifier=(scoped_host_provider if callable(scoped_host_provider) else None),
        )
        self._scoped_host_provider = scoped_host_provider
        self._owns_scoped_host_provider = owns_scoped_host_provider
        self._windows_t037_profile = trusted_t037_profile
        self._windows_t037_profile_path = (
            os.fspath(windows_t037_profile) if windows_t037_profile is not None else None
        )
        self._windows_t037_scm_runtime = None
        self._windows_t037_scm_binding = None
        self.backend.project_authorizer = self.project_authority.authorize_operation
        self.backend.scoped_host_provider = scoped_host_provider
        self._disk_resource_coordinator = None
        if disk_resource_config is not None:
            from ._w26_os_resources import DiskResourceCoordinator, TrustedDiskResourceConfig
            trusted_disk_config = TrustedDiskResourceConfig.load(disk_resource_config)
            self._disk_resource_coordinator = DiskResourceCoordinator(
                config=trusted_disk_config, store=self.store, authority=self.project_authority,
            )
        self._memory_resource_coordinator = None
        if trusted_memory_config is not None:
            from ._w26_memory_resources import MemoryResourceCoordinator
            self._memory_resource_coordinator = MemoryResourceCoordinator(
                config=trusted_memory_config, store=self.store, authority=self.project_authority,
            )
        self.queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="comsol-engine-queue")
        self.session_registry = SessionRuntimeRegistry()
        self.session_scheduler = SessionEndpointScheduler()
        self.session_lifecycle = SessionLifecycleStore(self.store)
        self.session_runtime_resolver = session_runtime_resolver
        self.session_worker_factory = session_worker_factory
        self.session_peer_observer = session_peer_observer
        self.session_credentials_resolver = session_credentials_resolver
        self.session_server_launcher = session_server_launcher or OwnedServerLauncher()
        self._session_connect_lock = threading.RLock()
        self._session_worker_handles: dict[tuple[str, str], Any] = {}
        self._session_backends: dict[tuple[str, str], ManagedBackend] = {}
        self._session_runtime_configs: dict[tuple[str, str], SessionRuntimeConfig] = {}
        # Set only by ``serve`` after it has acquired the process-wide control
        # singleton lock.  Session-start recovery may use this to distinguish a
        # fresh controller from the original still-running controller.
        self._control_singleton_lock_held = False
        # Only the opaque local credential reference is retained in memory.
        # Resolved user/password values are request-local and never persisted.
        self._session_credentials_refs: dict[tuple[str, str], str | None] = {}
        self._session_process_identities: dict[tuple[str, str], Any] = {}
        # Retirement requires both the exact Worker Popen object and its
        # platform-reported birth identity. This is ephemeral host evidence,
        # never caller supplied and never reconstructed from a PID alone.
        self._session_worker_child_identities: dict[tuple[str, str], dict[str, Any]] = {}
        # A Server is controllable only while this daemon retains the exact
        # launcher Popen handle and the host-observed process birth/listener.
        # Durable lifecycle rows deliberately do not recreate this handle.
        self._session_server_handles: dict[tuple[str, str], ManagedServerHandle] = {}
        # A scoped managed-stop origin is created before the original launch
        # call and retained for the daemon lifetime, including UNKNOWN and
        # public handle-map removal. Durable lifecycle rows never rebuild it.
        self._managed_stop_origins: dict[tuple[str, str], Any] = {}
        self._session_t037_process_factories: dict[tuple[str, str], Any] = {}
        self._retained_host_control_executors = {}
        # A successful AppContainer CREATE outlives its temporary SDK
        # allocations and operation executor. Keep its exact private owner
        # separately so ordinary executor cleanup cannot release the profile.
        self._retained_appcontainer_profile_effects = {}
        self._appcontainer_profile_effect_lock = threading.RLock()
        self._t037_policy_observation_owner = None
        self.desktop = DesktopCoordinator(
            store=self.store,
            adapter=desktop_adapter if desktop_adapter is not None else create_native_metadata_adapter(),
            authorize=self._authorize_desktop,
            engine_queue=self._desktop_engine_queue,
            resolve_action=self._resolve_desktop_action,
            resolve_artifact=self._resolve_desktop_artifact,
            authorize_save_copy=self._authorize_desktop_save_copy,
            publish_capture=self._publish_desktop_capture,
            publish_save_copy=self._publish_desktop_save_copy,
        )
        self._desktop_request_scope = ContextVar(f"desktop_request_{id(self)}", default=None)
        self._desktop_unpersisted_attempts = {}
        self.lock = threading.RLock()
        self._admission_lock = threading.RLock()
        self._worker_retirement_state = "OPEN"
        self._worker_admission_inflight = 0
        self._control_dispatch_inflight = 0
        self._dispatch_condition = threading.Condition(self._admission_lock)
        self._closing = False
        self._close_started = False
        self._close_complete = False
        self._shutdown_tasks_drained = False
        # Engine-queue admission advances this value while holding ``lock``;
        # quiescence snapshots compare it before and after durable readback.
        self._activity_generation = 0
        self.running = {}
        self.worker_health = {"status": "NOT_STARTED", "observed_at": None}
        self.store.reconcile_after_restart(
            preserve_verified_session_start=self._session_start_lifecycle_recovery_resolution_is_valid,
        )
        self.closed = threading.Event()
        self.monitor = threading.Thread(target=self._monitor, name="comsol-cached-control", daemon=True)
        self.monitor.start()

    @property
    def backend(self):
        context = active_session_context()
        if context is not None and context.backend is not None:
            return context.backend
        return self._default_backend

    @backend.setter
    def backend(self, value):
        self._default_backend = value

    @property
    def service(self): return self.backend.service

    @property
    def worker(self): return self.backend.worker

    def quiescence_readback(self, project_id: str, session_id: str) -> dict[str, Any]:
        """Trusted in-process readback before retiring this daemon's Worker."""
        from ._daemon_quiescence import control_daemon_quiescence_readback

        return control_daemon_quiescence_readback(self, project_id, session_id)

    @contextmanager
    def worker_retirement_guard(self, project_id: str, session_id: str):
        """Fence new Worker admissions through exact child-process retirement.

        A plain quiescence snapshot is observational only. This context manager
        closes the existing Worker admission gate before re-reading durable and
        direct-RPC state, then keeps admissions closed until the caller confirms
        exit of the exact Popen child. Exiting without cleanup revokes the fence;
        uncertain cleanup leaves it fail-closed.
        """
        with self._admission_lock:
            if self._worker_retirement_state != "OPEN":
                raise WorkerRetirementRefused(
                    f"Worker admission is {self._worker_retirement_state.lower()}"
                )
            if self._worker_admission_inflight:
                raise WorkerRetirementRefused("a direct Worker observation is still in progress")
            readback = self.quiescence_readback(project_id, session_id)
            data = readback.get("data") if isinstance(readback, dict) else None
            if (not isinstance(data, dict) or data.get("worker_status") != "QUIESCENT"
                    or data.get("safe_to_retire_worker") is not True):
                raise WorkerRetirementRefused("Worker has queued, running, unknown, or unobserved work",
                                              readback=readback)
            worker = self.backend.worker
            identity = dict(self.backend.worker_identity or {})
            process = getattr(worker, "_process", None)
            if (worker is None or not callable(getattr(process, "poll", None))
                    or type(getattr(process, "pid", None)) is not int
                    or process.pid <= 0):
                raise WorkerRetirementRefused(
                    "exact Worker Popen identity is unavailable; cannot fence retirement",
                    readback=readback,
                )
            self._worker_retirement_state = "RETIRING"
            lease = WorkerRetirementLease(self, worker, identity, process, readback)
        try:
            yield lease
        except BaseException:
            with self._admission_lock:
                self._worker_retirement_state = "UNKNOWN" if lease.cleanup_started else "OPEN"
            raise
        else:
            with self._admission_lock:
                self._worker_retirement_state = (
                    "RETIRED" if lease._confirmed else
                    ("UNKNOWN" if lease.cleanup_started else "OPEN")
                )

    def _worker_admission_refusal(self) -> dict[str, Any] | None:
        state = self._worker_retirement_state
        if state == "OPEN":
            return None
        code = "WORKER_RETIREMENT_IN_PROGRESS" if state == "RETIRING" else "WORKER_RETIRED_OR_UNKNOWN"
        return self._error(code, "managed Worker admission is closed by its retirement fence",
                           data={"engine_dispatched": False, "worker_retirement_state": state})

    @contextmanager
    def _worker_observation_admission(self):
        with self._admission_lock:
            refusal = self._worker_admission_refusal()
            if refusal is not None:
                raise ExecutionContractError(refusal["error"]["code"], refusal["error"]["message"])
            self._worker_admission_inflight += 1
        try:
            yield
        finally:
            with self._admission_lock:
                self._worker_admission_inflight -= 1
                self._dispatch_condition.notify_all()

    def _project_host_permissions(self):
        permissions = set(self.backend.host_permission_ceiling)
        service = self.backend.service
        if service is not None:
            current = getattr(getattr(service, "ledger", None), "permissions", None)
            if not isinstance(current, (set, frozenset)):
                raise RuntimeError("connected service permission state is unavailable")
            permissions &= set(current)
        return permissions

    def dispatch(self, request):
        # Linearize close against every public request before it can block on
        # a session lock, create a Worker, or enter an engine lane. Close first
        # closes this gate, then waits for admitted calls before retiring
        # children and draining accepted scheduler work.
        with self._dispatch_condition:
            if self._closing:
                return self._error(
                    "CONTROL_DAEMON_CLOSING",
                    "control daemon is closing and no longer accepts requests",
                    data={"engine_dispatched": False},
                    safe_retry=False,
                )
            self._control_dispatch_inflight += 1
        try:
            return self._dispatch_admitted(request)
        finally:
            with self._dispatch_condition:
                self._control_dispatch_inflight -= 1
                self._dispatch_condition.notify_all()

    def _windows_t037_host_control_issuer(self, runtime):
        """Create the trusted in-process issuer only inside the configured SCM service."""
        from ._windows_t037 import WindowsT037ProfileV2
        from ._host_scoped_provider import HostScopedProvider
        from ._windows_t037_broker import ScmServiceRuntime, WindowsScmError, WindowsT037HostControlIssuer

        profile = self._windows_t037_profile
        provider = self._scoped_host_provider
        if (type(profile) is not WindowsT037ProfileV2 or self._windows_t037_profile_path is None
                or type(runtime) is not ScmServiceRuntime or not runtime.is_active
                or runtime.service_name != profile.service_name):
            raise WindowsScmError(
                "HOST_CONTROL_SCM_RUNTIME_REQUIRED",
                "host-control issuer requires the active configured SCM service runtime",
                safe_retry=False, stage="validation",
            )
        if (type(provider) is not HostScopedProvider
                or self.project_authority.authorization_verifier is not provider):
            raise WindowsScmError(
                "HOST_CONTROL_PROVIDER_REQUIRED",
                "host-control issuer requires the pinned startup authorization provider",
                safe_retry=False, stage="validation",
            )
        return WindowsT037HostControlIssuer(
            authority=self.project_authority, provider=provider,
            profile=profile.host_resource_profile,
            profile_source_sha256=profile.source_sha256,
        )

    def _submit_scm_host_control(self, runtime, *, phase, plan, authorization_ref, receipt=None):
        """Trusted ServiceMain route; ordinary RPC cannot call this capability."""
        issuer = self._windows_t037_host_control_issuer(runtime)
        request = issuer.issue(runtime, phase=phase, plan=plan,
                               authorization_ref=authorization_ref, receipt=receipt)
        return self._submit_internal_host_control(request)

    def _submit_internal_host_control(self, request):
        """Queue one sealed SCM-issued host mutation on the existing serial lane."""
        from ._host_scoped_provider import HostScopedProvider
        from ._w26_os_resources import HostChangePlan, AppliedHostChangeReceipt, HostChangeApproval, validate_host_change_plan
        from ._windows_t037 import WindowsT037ProfileV2
        from ._windows_t037_broker import InternalHostControlRequest, WindowsScmError

        profile = self._windows_t037_profile
        provider = self._scoped_host_provider
        if (type(request) is not InternalHostControlRequest
                or type(profile) is not WindowsT037ProfileV2
                or type(provider) is not HostScopedProvider
                or self._windows_t037_profile_path is None
                or self.project_authority.authorization_verifier is not provider
                or request.authority is not self.project_authority
                or request.provider is not provider):
            raise WindowsScmError(
                "HOST_CONTROL_INTERNAL_REQUEST_REQUIRED",
                "host mutations are accepted only through a sealed request from this daemon's SCM issuer",
                safe_retry=False, stage="validation",
            )
        policy = profile.host_resource_profile.windows_isolation
        if (policy is None or request.phase not in {"APPLY", "RESTORE"}
                or request.project_id != profile.host_resource_profile.project_id
                or request.profile_sha256 != profile.host_resource_profile.sha256
                or request.profile_source_sha256 != profile.source_sha256
                or request.runtime.service_name != policy.service_name
                or type(request.plan) is not HostChangePlan):
            raise WindowsScmError(
                "HOST_CONTROL_REQUEST_BINDING_MISMATCH",
                "internal request differs from the current daemon profile or exact service",
                safe_retry=False, stage="validation",
            )
        plan_payload = validate_host_change_plan(request.plan)
        if (plan_payload.get("project_id") != profile.host_resource_profile.project_id
                or plan_payload.get("profile_sha256") != profile.host_resource_profile.sha256):
            raise WindowsScmError(
                "HOST_CONTROL_SCOPE_MISMATCH", "host-change plan is not bound to this daemon profile",
                safe_retry=False, stage="validation",
            )
        if request.phase == "APPLY":
            if (type(request.approval) is not HostChangeApproval
                    or request.approval.plan_sha256 != request.plan.sha256
                    or request.approval.authorization_ref != request.authorization_ref
                    or request.receipt is not None):
                raise WindowsScmError(
                    "HOST_CONTROL_APPROVAL_MISMATCH", "apply ticket does not bind its exact plan and authorization",
                    safe_retry=False, stage="validation",
                )
        elif (request.approval is not None or type(request.receipt) is not AppliedHostChangeReceipt
              or request.receipt.plan_sha256 != request.plan.sha256):
            raise WindowsScmError(
                "HOST_CONTROL_RECEIPT_MISMATCH", "restore ticket does not bind the exact source receipt",
                safe_retry=False, stage="validation",
            )
        # The provider rechecks expiry and the complete dynamic restore scope
        # under OperationStore's SQLite write transaction immediately before
        # admission. This check ensures the project grant is still live before
        # spending the one-use service capability.
        self.project_authority.authorize_operation(request.project_id, "host_control")
        request.consume(service_name=policy.service_name,
                        project_id=profile.host_resource_profile.project_id,
                        profile_sha256=profile.host_resource_profile.sha256)
        with self._dispatch_condition:
            if self._closing:
                raise WindowsScmError(
                    "CONTROL_DAEMON_CLOSING", "host-control request cannot queue while the daemon is closing",
                    safe_retry=False, stage="validation",
                )
            self._control_dispatch_inflight += 1
        try:
            future = self.queue.submit(self._execute_internal_host_control, request)
        except BaseException:
            with self._dispatch_condition:
                self._control_dispatch_inflight -= 1
                self._dispatch_condition.notify_all()
            raise

        def release_dispatch(_future):
            with self._dispatch_condition:
                self._control_dispatch_inflight -= 1
                self._dispatch_condition.notify_all()

        future.add_done_callback(release_dispatch)
        return future

    def _execute_internal_host_control(self, request):
        from ._windows_t037 import WindowsT037ProfileV2, load_trusted_profile
        from ._windows_host_change import WindowsHostChangeExecutor

        profile = self._windows_t037_profile
        if type(profile) is not WindowsT037ProfileV2 or self._windows_t037_profile_path is None:
            raise ExecutionContractError("HOST_CONTROL_PROFILE_REQUIRED", "trusted T037 v2 profile is not configured")
        key = ("pending", id(request))
        if key in self._retained_host_control_executors or any(record["request"] is request for record in self._retained_host_control_executors.values()):
            raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "original host request already retains its executor", safe_retry=False)
        record = {"key": key, "request": request, "executor": None, "first_cause": None}
        self._retained_host_control_executors[key] = record
        try:
            result = self._execute_registered_host_control(request, record)
        except BaseException as error:
            record["first_cause"] = error
            # Keep actual executor/API/registry and exception frame even if failure precedes admission.
            raise
        else:
            executor = record["executor"]
            from ._windows_owned_resources import registry_for
            from ._windows_service_sid import original_preflights_terminal
            from ._windows_t037_qualification import retirement_known
            if (executor is not None and not registry_for(executor.api).unresolved()
                    and original_preflights_terminal(executor.api) and retirement_known(record)):
                self._retained_host_control_executors.pop(record["key"], None)
            return result

    def _execute_registered_host_control(self, request, record):
        from ._windows_t037 import WindowsT037ProfileV2, load_trusted_profile
        from ._windows_host_change import WindowsHostChangeExecutor
        profile = self._windows_t037_profile
        current = load_trusted_profile(self._windows_t037_profile_path)
        if (type(current) is not WindowsT037ProfileV2
                or current.source_sha256 != request.profile_source_sha256
                or current.host_resource_profile.sha256 != request.profile_sha256
                or current.source_sha256 != profile.source_sha256):
            raise ExecutionContractError("HOST_CONTROL_PROFILE_CHANGED", "trusted T037 profile changed before serial dispatch")
        self.project_authority.authorize_operation(request.project_id, "host_control")
        executor = WindowsHostChangeExecutor.from_trusted_profile_path(
            store=self.store, authority=self.project_authority,
            trusted_profile_path=self._windows_t037_profile_path,
        )
        record["executor"] = executor
        from ._windows_wfp_mutation_owner import registry as mutation_registry
        mutation_registry(executor.api)
        def bind_admission(actual_executor, admission):
            if actual_executor is not executor or record["executor"] is not executor:
                raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "actual executor admission owner changed", safe_retry=False)
            actual_key = ("admission", admission.job_id, admission.operation_id)
            self._retained_host_control_executors[actual_key] = record
            self._retained_host_control_executors.pop(record["key"], None)
            record["key"] = actual_key
            from ._windows_t037_qualification import bind_admission as bind_qualification
            bind_qualification(executor, admission)
        executor._on_original_host_admission = bind_admission

        def retain_appcontainer_effect(actual_executor, admission, action, subject):
            if actual_executor is not executor or record["executor"] is not executor:
                raise ExecutionContractError(
                    "HOST_CONTROL_OWNER_UNKNOWN",
                    "AppContainer CREATE must use the exact original admitted executor", safe_retry=False,
                )
            return self._retain_appcontainer_profile_effect(
                request=request, record=record, executor=executor,
                admission=admission, action=action, subject=subject,
            )

        executor._on_original_appcontainer_profile_effect = retain_appcontainer_effect
        if request.phase == "RESTORE":
            def select_original_appcontainer_effect(actual_executor, plan, receipt, action):
                if actual_executor is not executor or record["executor"] is not executor:
                    raise ExecutionContractError(
                        "HOST_CHANGE_APPCONTAINER_OWNER_BINDING_MISMATCH",
                        "RESTORE must use the exact fresh executor retained by this SCM request",
                        safe_retry=False,
                    )
                from . import _windows_appcontainer_lifecycle as appcontainer_lifecycle
                return appcontainer_lifecycle.select_original_profile_effect(
                    daemon=self, request=request, record=record,
                    executor=executor, plan=plan, receipt=receipt, action=action,
                )

            executor._on_select_original_appcontainer_profile_effect = (
                select_original_appcontainer_effect
            )
        if (executor.profile.sha256 != request.profile_sha256
                or executor.provider is not request.provider
                or executor.authority is not request.authority):
            raise ExecutionContractError("HOST_CONTROL_EXECUTOR_BINDING_MISMATCH",
                                         "native executor did not retain the exact daemon/profile/provider binding")
        if request.phase == "APPLY":
            from ._windows_t037_qualification import enroll_executor
            enroll_executor(self, request, record, executor)
            return executor.apply(request.plan, approval=request.approval)
        if request.phase == "RESTORE":
            return executor.restore(request.plan, request.receipt,
                                    authorization_ref=request.authorization_ref)
        raise ExecutionContractError("HOST_CONTROL_PHASE_UNSUPPORTED", "internal host-control phase is unsupported")

    def _retain_appcontainer_profile_effect(self, *, request, record, executor,
                                            admission, action, subject):
        """Root one original CREATE effect before entering its native SDK call."""
        from . import _windows_appcontainer_lifecycle as lifecycle

        if (record.get("request") is not request or record.get("executor") is not executor
                or self._retained_host_control_executors.get(record.get("key")) is not record):
            raise ExecutionContractError(
                "HOST_CHANGE_APPCONTAINER_OWNER_BINDING_MISMATCH",
                "the original host-control request/executor must remain retained before profile CREATE",
                safe_retry=False,
            )
        if executor.software_only:
            effect = lifecycle.create_software_test_profile_effect(
                daemon=self, request=request, record=record, executor=executor,
                admission=admission, action=action, subject=subject,
                test_token=executor._software_test_seal,
            )
        else:
            effect = lifecycle.create_native_profile_effect(
                daemon=self, request=request, record=record, executor=executor,
                admission=admission, action=action, subject=subject,
            )
        if getattr(executor.api, "_appcontainer_profile_effect", None) is not None:
            raise ExecutionContractError(
                "HOST_CHANGE_APPCONTAINER_OWNER_UNKNOWN",
                "an original API already retains a profile effect", safe_retry=False,
            )
        lifecycle.root_profile_effect(self, effect)
        executor.api._appcontainer_profile_effect = effect
        effect.require_rooted(executor.api)
        return effect

    def _reconcile_original_host_control_executor(self, original_request, original_executor,
                                                 *, original_preflight_owner=None):
        """Private cleanup reconciliation only; never retry apply/restore or alter Store UNKNOWN."""
        from ._windows_owned_resources import registry_for
        records = [record for record in self._retained_host_control_executors.values()
                   if record["request"] is original_request and record["executor"] is original_executor]
        if len(records) != 1:
            effects = [effect for effect in getattr(self, "_retained_appcontainer_profile_effects", {}).values()
                       if effect.request is original_request and effect.executor is original_executor]
            if not records and len(effects) == 1:
                effects[0].reconcile_original_native_resources(original_request, original_executor)
                return
            raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "original retained request/executor identity required", safe_retry=False)
        if original_executor is None:
            from ._windows_host_preflight_owner import confirmed_original_cleanup
            cause = records[0]["first_cause"]
            seen = set()
            bound = False
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if getattr(cause, "_original_preflight_owner", None) is original_preflight_owner:
                    bound = True
                cause = cause.__cause__ or cause.__context__
            if not bound or not confirmed_original_cleanup(original_preflight_owner):
                raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "exact original preflight cleanup is not confirmed", safe_retry=False)
            self._retained_host_control_executors.pop(records[0]["key"])
            return
        registry = registry_for(original_executor.api)
        from ._windows_service_sid import original_preflights_terminal
        if registry.owner is not original_executor.api or registry.unresolved() or not original_preflights_terminal(original_executor.api):
            raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "original native resources remain unresolved", safe_retry=False)
        effects = [effect for effect in getattr(self, "_retained_appcontainer_profile_effects", {}).values()
                   if effect.request is original_request and effect.executor is original_executor]
        if len(effects) > 1:
            raise ExecutionContractError("HOST_CONTROL_OWNER_UNKNOWN", "multiple original profile effects share one executor", safe_retry=False)
        if effects:
            effects[0].reconcile_original_native_resources(original_request, original_executor)
        self._retained_host_control_executors.pop(records[0]["key"])

    def _dispatch_admitted(self, request):
        try:
            if not isinstance(request, dict):
                raise ExecutionContractError("INVALID_REQUEST", "request must be an object")
            operation = request.get("operation")
            arguments, execution = request.get("arguments", {}), request.get("execution", {})
            if not isinstance(operation, str) or not isinstance(arguments, dict) or not isinstance(execution, dict):
                raise ExecutionContractError("INVALID_REQUEST", "invalid operation/arguments/execution")
            operation = SESSION_ALIASES.get(operation, operation)
            operation = ARTIFACT_READ_ALIASES.get(operation, operation)
            nested_operation = operation
            nested_arguments = arguments
            for _ in range(8):
                if nested_operation in {"host.change.apply", "host.change.restore",
                                        "host_change_apply", "host_change_restore"}:
                    raise ExecutionContractError(
                        "HOST_CONTROL_INTERNAL_ONLY",
                        "host mutations are accepted only through the trusted in-process SCM issuer",
                    )
                if nested_operation not in {"registry_call", "operation_call"}:
                    break
                inner = nested_arguments.get("operation_id") if isinstance(nested_arguments, dict) else None
                inner_args = nested_arguments.get("arguments") if isinstance(nested_arguments, dict) else None
                if not isinstance(inner, str) or not isinstance(inner_args, dict):
                    break
                nested_operation, nested_arguments = inner, inner_args
            if nested_operation in {"code.inspect_run", "code_inspect_run"}:
                project_id = execution.get("project_id")
                if not isinstance(project_id, str) or not project_id.strip():
                    raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "code.inspect_run requires execution.project_id")
            if nested_operation in {"model.inspect", "model_inspect"} and isinstance(nested_arguments, dict):
                self._validate_model_inspect_refresh_binding(
                    nested_operation, nested_arguments, execution,
                )
            if nested_operation == "result.at_points" and isinstance(nested_arguments, dict):
                # This request-dependent unit rule must fail before durable
                # operation/job admission, not only later inside the adapter.
                from ._g3_results import validate_native_default_unit_requests
                point_spec = nested_arguments.get("spec")
                if isinstance(point_spec, Mapping):
                    validate_native_default_unit_requests(point_spec.get("expressions"), point_spec.get("units"))
            if operation in ARTIFACT_CONTROL_READS:
                return self._dispatch_artifact_control_read(operation, arguments, execution)
            if operation in {"experiment.stage_define", "experiment_stage_define"}:
                return self._dispatch_experiment_stage_define(arguments, execution)
            if operation in {"experiment.stage_run", "experiment_stage_run"}:
                return self._dispatch_experiment_stage_run(arguments, execution)
            timeouts = self._timeouts(execution)
            if operation in SESSION_OPERATIONS:
                return self._dispatch_session_control(operation, arguments, execution)
            if operation in DESKTOP_OPERATIONS:
                return self._dispatch_desktop_control(operation, arguments, execution)
            if operation == "job.resume":
                return self._dispatch_catalog_job_resume(arguments, execution=execution, timeouts=timeouts)
            if operation in CACHED_JOB_ACTIONS:
                return self._dispatch_catalog_job_control(operation, arguments, execution=execution)
            if operation in CONTROL_READS:
                if operation in {"job_reconcile", "job.reconcile"}:
                    return self._dispatch_job_reconcile(arguments, execution=execution)
                if operation in {"job_cancel", "job.cancel"} and arguments.get("force_stop") is True:
                    return self._dispatch_job_cancel(arguments, execution=execution)
                if operation in {"job_cancel", "job.cancel"}:
                    # Legacy ordinary cancel: same explicit gate as the
                    # canonical/nested branch in _dispatch_catalog_job_control_impl.
                    # The outer envelope project is the only authority — a
                    # project_id inside domain arguments is never consulted —
                    # and it must be authorized for the HOST_CONTROL cancel
                    # effect before any job content is read or written.
                    cancel_project_id = execution.get("project_id")
                    if not isinstance(cancel_project_id, str) or not cancel_project_id:
                        raise ExecutionContractError(
                            "PROJECT_IDENTITY_REQUIRED",
                            "ordinary job.cancel requires outer execution.project_id",
                        )
                    self.project_authority.authorize_operation(cancel_project_id, "host_control")
                    return self._control_read(operation, arguments, scoped_project_id=cancel_project_id)
                if operation in _SCOPED_LEGACY_JOB_READS:
                    project_id = _authorize_cached_job_read(self.project_authority, execution)
                    return self._control_read(operation, arguments, scoped_project_id=project_id)
                return self._control_read(operation, arguments)
            if operation in EXPERIMENT_DURABLE_READS:
                return self._dispatch_experiment_durable_read(operation, arguments, execution)
            if operation in {"registry_call", "operation_call"}:
                cached = self._cached_registry_control(operation, arguments, execution=execution)
                if cached is not None:
                    return cached
            if operation == "runtime_poc_v64":
                raise ExecutionContractError("UNSUPPORTED_OPERATION", "historical one-shot probe is disabled in the managed backend")
            from ._g2_registry import NODE_ACTIONS, validate_call
            unit_a_actions = NODE_ACTIONS | {"api.describe", "api.invoke", "checkpoint.branch", "api.probe", "checkpoint.diff", "model.compare"}
            unit_a_aliases = {name.replace(".", "_"): name for name in unit_a_actions}
            operation = unit_a_aliases.get(operation, operation)
            nested_a = operation in {"registry_call", "operation_call"} and arguments.get("operation_id") in unit_a_actions
            if operation in {"registry_call", "operation_call"} and arguments.get("operation_id") in unit_a_aliases:
                raise ExecutionContractError("INVALID_REQUEST", "Unit A fallback operation_id must be canonical")
            if operation in unit_a_actions or nested_a:
                scoped_operation = arguments["operation_id"] if nested_a else operation
                if nested_a:
                    if set(arguments) != {"operation_id", "arguments"} or not isinstance(arguments.get("arguments"), dict):
                        raise ExecutionContractError("INVALID_REQUEST", "Unit A fallback requires exact operation_id/arguments object")
                    body = arguments["arguments"]
                    if scoped_operation == "api.invoke":
                        from ._g2_public_api import routed_arguments
                        routed_arguments(operation, arguments)
                else:
                    body = arguments
                scoped = dict(body)
                identities = ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id")
                for field in identities:
                    # The outer envelope is authoritative, including absence.
                    if field in body and body[field] != execution.get(field):
                        raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"Unit A {field} conflicts with the execution envelope")
                    if field in execution:
                        scoped[field] = execution[field]
                validate_call(scoped_operation, scoped)
                clean = {key: value for key, value in body.items() if key not in identities}
                arguments = {"operation_id": scoped_operation, "arguments": clean} if nested_a else clean
            managed_model_actions = {
                "model.list", "model.create", "model.load", "model.tree", "model.save",
                "model.clone", "model.close", "code.recipe_register", "code.recipe_run",
                "export.report", "export.evidence_bundle",
            }
            if operation in managed_model_actions:
                # Keep the frozen action schemas authoritative for domain
                # arguments while making production identity/revision binding
                # explicit in the outer execution envelope.  The catalog's
                # historical model_ref string is metadata-only; the managed
                # route accepts only the exact structured ModelRef.
                from ._g2_registry import validate_call
                scoped = dict(arguments)
                identity_fields = ("project_id", "session_id", "model_ref", "expected_revision",
                                   "idempotency_key", "request_id")
                for field in identity_fields:
                    if field in scoped and field in execution and scoped[field] != execution[field]:
                        code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "MODEL_IDENTITY_MISMATCH"
                        raise ExecutionContractError(code, f"{operation} {field} conflicts with the execution envelope")
                    if field in execution:
                        scoped[field] = execution[field]
                validate_call(operation, scoped)
                for name in ("project_id", "session_id"):
                    value = execution.get(name)
                    if not isinstance(value, str) or not value:
                        raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", f"{operation} requires execution.{name}")
                if operation not in {"model.list", "model.create", "model.load"}:
                    raw_ref = execution.get("model_ref")
                    if not isinstance(raw_ref, Mapping):
                        raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", f"{operation} requires an exact outer ModelRef")
                    try:
                        from ._execution_contract import model_ref_from_mapping
                        model_ref_from_mapping(dict(raw_ref))
                    except Exception as exc:
                        raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{operation} ModelRef is malformed") from exc
                    revision = execution.get("expected_revision")
                    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                        raise ExecutionContractError("REVISION_CONFLICT", f"{operation} requires a non-negative execution.expected_revision")
                if operation in {"model.save", "model.clone", "model.close",
                                 "code.recipe_register", "code.recipe_run", "model.create", "model.load",
                                 "export.report", "export.evidence_bundle"}:
                    key = execution.get("idempotency_key")
                    if not isinstance(key, str) or not key:
                        raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires execution.idempotency_key")
                arguments = {key: value for key, value in arguments.items() if key not in identity_fields}
            if operation == "artifact.publish":
                # This is project-scoped HOST_CONTROL.  Keep all identity in
                # the outer envelope; the artifact list and destination are
                # validated against the frozen catalog before durable queue
                # admission, and no model/session is selected implicitly.
                from ._g2_registry import validate_call
                scoped = dict(arguments)
                identity_fields = ("project_id", "idempotency_key", "request_id")
                for field in identity_fields:
                    if field in scoped and field in execution and scoped[field] != execution[field]:
                        code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "PROJECT_IDENTITY_MISMATCH"
                        raise ExecutionContractError(code, f"artifact.publish {field} conflicts with the outer execution envelope")
                    if field in execution:
                        scoped[field] = execution[field]
                if not isinstance(execution.get("project_id"), str) or not execution["project_id"]:
                    raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "artifact.publish requires outer execution.project_id")
                if not isinstance(execution.get("idempotency_key"), str) or not execution["idempotency_key"]:
                    raise ExecutionContractError("INVALID_REQUEST", "artifact.publish requires outer execution.idempotency_key")
                if execution.get("session_id") is not None or execution.get("model_ref") is not None or execution.get("expected_revision") is not None:
                    raise ExecutionContractError("INVALID_REQUEST", "artifact.publish is project-scoped and cannot select a session or model")
                validate_call(operation, scoped)
                arguments = {key: value for key, value in arguments.items() if key not in identity_fields}
            delivery_actions = {"model.dependencies", "model.package", "model.rebuild_target"}
            if operation in delivery_actions:
                # These three G3 model actions have a stricter additive managed
                # wire than their frozen historical schemas. Validate identity,
                # revision and operation arguments before durable queue admission.
                from ._g2_registry import validate_call
                scoped = dict(arguments)
                identities = ("project_id", "session_id", "model_ref", "expected_revision",
                              "idempotency_key", "request_id")
                for field in identities:
                    if field in scoped and field in execution and scoped[field] != execution[field]:
                        raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{operation} {field} conflicts with the outer execution envelope")
                    if field not in scoped and field in execution:
                        scoped[field] = execution[field]
                validate_call(operation, scoped)
                arguments = {key: value for key, value in arguments.items() if key not in identities}
            from ._g3_w21 import ALIASES
            operation = ALIASES.get(operation, operation)
            operation = {"artifact_register": "artifact.register", "geometry_import": "geometry.import"}.get(operation, operation)
            operation = {
                "project_create": "project.create", "project_inspect": "project.inspect",
                "project_contract_set": "project.contract_set", "project_policy_set": "project.policy_set",
                "project_permissions": "project.permissions", "project_state_export": "project.state_export",
            }.get(operation, operation)
            if operation == "plot_render":
                operation = "plot.render"
            if operation.startswith("validate_"):
                operation = operation.replace("validate_", "validate.", 1)
            if operation in PROJECT_OPERATIONS:
                return self._dispatch_project_control(operation, arguments, execution, timeouts)
            if operation == "artifact.register":
                from ._g2_registry import validate_call
                validate_call(operation, arguments)
                project_id = arguments.get("project_id")
                idempotency_key = arguments.get("idempotency_key")
                if execution.get("project_id") not in (None, project_id):
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "artifact.register project_id differs from the execution envelope")
                if execution.get("idempotency_key") not in (None, idempotency_key):
                    raise ExecutionContractError("IDEMPOTENCY_CONFLICT", "artifact.register idempotency_key differs from the execution envelope")
                body_request_id = arguments.get("request_id")
                if execution.get("request_id") not in (None, body_request_id) and body_request_id is not None:
                    raise ExecutionContractError("INVALID_REQUEST", "artifact.register request_id differs from the execution envelope")
                execution = {
                    **execution,
                    "project_id": project_id,
                    "idempotency_key": idempotency_key,
                    **({"request_id": body_request_id} if body_request_id is not None else {}),
                }
            if operation in {"metric.define", "metric.list", "metric.evaluate", "metric.remove", "metric.compare"}:
                from ._g2_registry import validate_call
                identity_fields = ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id")
                scoped = dict(arguments)
                normalized_execution = dict(execution)
                for field in identity_fields:
                    body_value = scoped.get(field)
                    outer_value = normalized_execution.get(field)
                    if body_value is not None and outer_value is not None and body_value != outer_value:
                        code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "MODEL_IDENTITY_MISMATCH"
                        raise ExecutionContractError(code, f"metric {field} differs between arguments and execution envelope")
                    value = outer_value if outer_value is not None else body_value
                    if value is not None:
                        scoped[field] = value
                        normalized_execution[field] = value
                validate_call(operation, scoped)
                if normalized_execution.get("project_id") != scoped.get("project_id"):
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "metric project_id must match the execution envelope")
                arguments = {key: value for key, value in arguments.items() if key not in identity_fields}
                execution = normalized_execution
            if operation == "geometry.import":
                from ._g2_registry import validate_call
                scoped = dict(arguments)
                for identity in ("project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"):
                    if identity not in scoped and identity in execution:
                        scoped[identity] = execution[identity]
                if scoped.get("project_id") != execution.get("project_id"):
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "geometry.import project_id must match the execution envelope")
                validate_call(operation, scoped)
                for identity in ("session_id", "expected_revision", "idempotency_key"):
                    if identity in arguments and identity in execution and arguments[identity] != execution[identity]:
                        raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"geometry.import {identity} differs from the execution envelope")
            if operation in {"model.adopt", "model.inspect"}:
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(arguments))
                if present:
                    raise ExecutionContractError(
                        "INVALID_REQUEST",
                        f"{operation} identity belongs in the outer execution envelope: {', '.join(present)}",
                    )
                from ._g2_registry import validate_call
                validate_call(operation, arguments)
                if not isinstance(execution.get("session_id"), str) or not execution["session_id"]:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", f"{operation} requires execution.session_id")
                if operation == "model.inspect" and not isinstance(execution.get("model_ref"), dict):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model.inspect requires execution.model_ref")
            if operation == "study.run":
                nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
                present = sorted(nested_identity.intersection(arguments))
                if present:
                    raise ExecutionContractError("INVALID_REQUEST", "study.run identity belongs in the outer execution envelope: " + ", ".join(present))
                from ._g2_registry import validate_call
                validate_call(operation, arguments)
                if not isinstance(execution.get("session_id"), str) or not execution["session_id"]:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "study.run requires execution.session_id")
                if not isinstance(execution.get("model_ref"), dict):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "study.run requires execution.model_ref")
                revision = execution.get("expected_revision")
                if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                    raise ExecutionContractError("REVISION_CONFLICT", "study.run requires a non-negative execution.expected_revision")
            if (
                operation not in self.backend.registry
                and operation not in {"registry_call", "operation_call", "model_adopt", "model_inspect", "model.adopt", "model.inspect", "artifact.register"}
                and operation != "code.execute_java"
                and operation not in _g3_operations()
                and operation not in unit_a_actions
            ):
                raise ExecutionContractError("UNSUPPORTED_OPERATION", f"operation is not registered: {operation}")
            session_context = self._execution_session_context(execution)
            from contextlib import nullcontext
            session_scope = use_session_context(session_context) if session_context is not None else nullcontext()
            with session_scope:
                self._authorize_project_execution(operation, arguments, execution)
                if isinstance(execution.get("project_id"), str) and execution["project_id"]:
                    timeouts = self.project_authority.apply_timeout_caps(execution["project_id"], timeouts)
                if operation == "server_connect" and self.service is None and not (os.environ.get("COMSOL_ROOT") and (os.environ.get("COMSOL_JAVA_HOME") or os.environ.get("JAVA_HOME"))):
                    raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "COMSOL_ROOT and COMSOL_JAVA_HOME must be configured")
            if operation == "plot.render":
                from ._g2_registry import validate_call
                validate_call(operation, arguments, allow_unbound_identity=True)
            runtime_binding = self._runtime_binding_for_request(session_context, execution)
            request_id = execution.get("request_id") or str(uuid4())
            key = execution.get("idempotency_key") or str(uuid4())
            if not isinstance(request_id, str) or not isinstance(key, str) or not key:
                raise ExecutionContractError("INVALID_REQUEST", "request and idempotency identifiers must be strings")
            execution = {**execution, "request_id": request_id, "idempotency_key": key}
            digest_operation, digest_arguments = operation, arguments
            if operation in {"registry_call", "operation_call"}:
                nested_operation = arguments.get("operation_id")
                nested_arguments = arguments.get("arguments", {})
                if isinstance(nested_operation, str) and isinstance(nested_arguments, dict):
                    # The wrapper is a transport adapter, not a distinct
                    # semantic operation. Bind direct and nested entrypoints
                    # to one idempotency identity.
                    digest_operation, digest_arguments = nested_operation, nested_arguments
            digest = canonical_request_hash(
                digest_operation, digest_arguments, execution.get("model_ref"), execution.get("expected_revision"),
                **({"project_id": execution["project_id"]} if isinstance(execution.get("project_id"), str) else {}),
                session_id=execution.get("session_id"), queue_timeout_s=timeouts["queue_timeout_s"],
                execution_timeout_s=timeouts["execution_timeout_s"], no_progress_warning_s=timeouts["no_progress_warning_s"],
            )
            # Authorization references are transient control inputs. Bind
            # their digests to the idempotency identity and persisted metadata,
            # but never store the raw references in operation or job records.
            persisted_arguments = dict(arguments)
            persisted_execution = dict(execution)
            if operation in {"runtime.license_checkout", "runtime.render_probe", "model.close", "artifact.publish"}:
                persisted_arguments.pop("authorization_ref_sha256", None)
                persisted_execution.pop("authorization_ref_sha256", None)
                authorization_hashes = []
                for location, mapping in (("arguments", persisted_arguments), ("execution", persisted_execution)):
                    authorization_ref = mapping.pop("authorization_ref", None)
                    if authorization_ref is not None:
                        if isinstance(authorization_ref, str):
                            encoded_ref = authorization_ref.encode("utf-8")
                        else:
                            encoded_ref = json.dumps(
                                authorization_ref, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False,
                            ).encode("utf-8")
                        authorization_sha256 = hashlib.sha256(encoded_ref).hexdigest()
                        mapping["authorization_ref_sha256"] = authorization_sha256
                        authorization_hashes.append((location, authorization_sha256))
                if authorization_hashes:
                    # Keep the exact control location in the idempotency
                    # identity without persisting either raw authorization ref.
                    auth_identity = "\0".join(f"{where}:{value}" for where, value in authorization_hashes)
                    digest = hashlib.sha256(f"{digest}\0authorization_refs:{auth_identity}".encode("utf-8")).hexdigest()
            with self._admission_lock:
                refusal = self._worker_admission_refusal()
                if refusal is not None:
                    return refusal
                with self.lock:
                    record_metadata = {"operation": operation, "arguments": persisted_arguments,
                                       "execution": persisted_execution}
                    if runtime_binding is not None:
                        record_metadata["runtime_binding"] = runtime_binding
                    record, reused = self.store.begin(request_id=request_id, idempotency_key=key, request_hash=digest,
                        operation=operation, metadata=record_metadata, timeouts=timeouts)
                    if reused:
                        return record["result"] if record["result"] is not None else self._pending(record)
                    submitted = time.monotonic()
                    # The durable operation/job exists before it can enter the
                    # engine queue. Admission and generation advance are atomic
                    # with respect to the in-process quiescence snapshot.
                    self._activity_generation += 1
                    # Legacy/default work has no process-attested session
                    # context and therefore shares the scheduler's one
                    # global-exclusive unknown lane with registered unknown
                    # endpoints.  It must never bypass that gate via the
                    # historical single-worker queue.
                    try:
                        future = self.session_scheduler.submit(
                            session_context, self._execute, record, operation, arguments,
                            execution, timeouts, submitted,
                        )
                    except SessionSchedulerClosed:
                        refused = self._error(
                            "WORKER_RETIRED_OR_UNKNOWN",
                            "the selected Worker/server lane is fenced and cannot accept new work",
                            data={"engine_dispatched": False}, safe_retry=False,
                        )
                        return self._finish(record, refused, "FAILED")
                    except SessionIdentityConflict:
                        refused = self._error(
                            "SESSION_IDENTITY_CONFLICT",
                            "selected model endpoint conflicts with an existing scheduler identity",
                            data={"engine_dispatched": False}, safe_retry=False,
                        )
                        return self._finish(record, refused, "FAILED")
            try:
                return future.result(timeout=timeouts["rpc_timeout_s"])
            except SessionSchedulerClosed:
                refused = self._error(
                    "WORKER_RETIRED_OR_UNKNOWN",
                    "the selected Worker/server lane was fenced before this request dispatched",
                    data={"engine_dispatched": False}, safe_retry=False,
                )
                return self._finish(record, refused, "FAILED")
            except FutureTimeout:
                return self._pending(record, rpc_wait_expired=True)
        except (ExecutionContractError, IdempotencyConflict) as exc:
            return self._exception(exc)
        except Exception as exc:
            self._log_exception()
            return self._error("EXECUTION_STATE_UNKNOWN", "control could not establish the request state", type=type(exc).__name__)

    def _cached_registry_control(self, outer_operation: str, outer_arguments: dict[str, Any], *, execution: dict[str, Any]) -> dict[str, Any] | None:
        """Route supported nested job controls to the cached store directly.

        Other registry actions retain the existing ManagedBackend path.  The
        execution envelope is intentionally not copied into nested arguments:
        job controls are project/control-plane operations, not model writes.
        """
        if not isinstance(outer_arguments, dict):
            raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} arguments must be an object")
        extra_outer = sorted(set(outer_arguments) - {"operation_id", "arguments"})
        if extra_outer and str(outer_arguments.get("operation_id", "")).startswith("job."):
            raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
        inner_operation = outer_arguments.get("operation_id")
        if isinstance(inner_operation, str):
            inner_operation = SESSION_ALIASES.get(inner_operation, inner_operation)
            inner_operation = ARTIFACT_READ_ALIASES.get(inner_operation, inner_operation)
        if extra_outer and inner_operation in DESKTOP_OPERATIONS:
            raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
        if inner_operation in ARTIFACT_CONTROL_READS:
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_artifact_control_read(inner_operation, inner_arguments, execution)
        if inner_operation in SESSION_OPERATIONS:
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_session_control(inner_operation, inner_arguments, execution)
        if inner_operation in EXPERIMENT_DURABLE_READS:
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_experiment_durable_read(inner_operation, inner_arguments, execution)
        if inner_operation in {"experiment.stage_define", "experiment_stage_define"}:
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_experiment_stage_define(inner_arguments, execution)
        if inner_operation in {"experiment.stage_run", "experiment_stage_run"}:
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_experiment_stage_run(inner_arguments, execution)
        if inner_operation == "solver.log_read":
            if extra_outer:
                raise ExecutionContractError("INVALID_REQUEST", f"{outer_operation} has unsupported arguments: {', '.join(extra_outer)}")
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_catalog_job_control(inner_operation, inner_arguments, execution=execution)
        if inner_operation in PROJECT_OPERATIONS:
            inner_arguments = outer_arguments.get("arguments", {})
            if not isinstance(inner_arguments, dict):
                raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
            return self._dispatch_project_control(
                inner_operation, inner_arguments, execution, self._timeouts(execution),
            )
        if not isinstance(inner_operation, str) or not inner_operation.startswith("job."):
            if inner_operation in DESKTOP_OPERATIONS:
                inner_arguments = outer_arguments.get("arguments", {})
                if not isinstance(inner_arguments, dict):
                    raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
                return self._dispatch_desktop_control(inner_operation, inner_arguments, execution)
            return None
        inner_arguments = outer_arguments.get("arguments", {})
        if not isinstance(inner_arguments, dict):
            raise ExecutionContractError("INVALID_REQUEST", "registry call arguments must be an object")
        if inner_operation == "job.resume":
            return self._dispatch_catalog_job_resume(
                inner_arguments, execution=execution, timeouts=self._timeouts(execution),
            )
        if inner_operation in {"model.adopt", "model.inspect"}:
            nested_identity = {"project_id", "session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
            present = sorted(nested_identity.intersection(inner_arguments))
            if present:
                raise ExecutionContractError(
                    "INVALID_REQUEST",
                    f"{inner_operation} identity belongs in the outer execution envelope: {', '.join(present)}",
                )

        return self._dispatch_catalog_job_control(inner_operation, inner_arguments, execution=execution)

    def _dispatch_artifact_control_read(
        self, operation: str, arguments: dict[str, Any], execution: dict[str, Any],
    ) -> dict[str, Any]:
        """Route bounded registered-artifact reads around the Worker queue."""
        from ._g2_artifact_reads import dispatch

        return dispatch(self, operation, arguments, execution)

    @staticmethod
    def _experiment_record_sha256(record: Mapping[str, Any]) -> str:
        payload = {key: value for key, value in record.items() if key != "sha256"}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()

    @staticmethod
    def _experiment_operation_project(operation_record: Mapping[str, Any], project_id: str) -> bool:
        """Require a producer operation's durable metadata to prove project ownership."""
        metadata = operation_record.get("metadata")
        job_metadata = operation_record.get("job_metadata")
        if not isinstance(metadata, Mapping) or not isinstance(job_metadata, Mapping):
            return False
        claims: list[str] = []
        operation_claims: list[str] = []
        argument_sources = [metadata.get("arguments")]
        outer_arguments = metadata.get("arguments")
        if (operation_record.get("operation") in {"registry_call", "operation_call"}
                and isinstance(outer_arguments, Mapping)):
            argument_sources.append(outer_arguments.get("arguments"))
        for source in (metadata, metadata.get("execution"), *argument_sources):
            if isinstance(source, Mapping) and "project_id" in source:
                value = source.get("project_id")
                if not isinstance(value, str) or not value:
                    return False
                operation_claims.append(value)
                claims.append(value)
        for source in (job_metadata, job_metadata.get("execution"), job_metadata.get("arguments")):
            if isinstance(source, Mapping) and "project_id" in source:
                value = source.get("project_id")
                if not isinstance(value, str) or not value:
                    return False
                claims.append(value)
        # A job copy may corroborate an operation record, but cannot create
        # project ownership when the authoritative operation metadata omitted it.
        return bool(operation_claims) and all(value == project_id for value in claims)

    @staticmethod
    def _experiment_producer_arguments(operation_record: Mapping[str, Any]) -> tuple[str | None, Mapping[str, Any] | None]:
        """Resolve direct and registry-fallback producer metadata to one action."""
        metadata = operation_record.get("metadata")
        if not isinstance(metadata, Mapping):
            return None, None
        row_operation = operation_record.get("operation")
        recorded_operation = metadata.get("operation")
        if recorded_operation not in (None, row_operation):
            return None, None
        arguments = metadata.get("arguments")
        if not isinstance(arguments, Mapping):
            return None, None
        if row_operation in {"registry_call", "operation_call"}:
            nested_operation = arguments.get("operation_id")
            nested_arguments = arguments.get("arguments")
            if isinstance(nested_operation, str) and isinstance(nested_arguments, Mapping):
                return nested_operation, nested_arguments
            return None, None
        return row_operation if isinstance(row_operation, str) else None, arguments

    @staticmethod
    def _experiment_operation_status(operation_record: Mapping[str, Any] | None) -> str:
        if not isinstance(operation_record, Mapping):
            return "UNKNOWN"
        status = operation_record.get("status")
        job_status = operation_record.get("job_status")
        if not isinstance(status, str) or not isinstance(job_status, str) or status != job_status:
            return "UNKNOWN"
        if status in {"UNKNOWN", "RECONCILING", "RUNNING", "QUEUED"}:
            return "UNKNOWN" if status in {"UNKNOWN", "RECONCILING"} else status
        if status in TERMINAL:
            return status
        return "UNKNOWN"

    @staticmethod
    def _experiment_failure_summary(status: str, record: Mapping[str, Any] | None) -> dict[str, Any]:
        failure_states = {"FAILED", "UNKNOWN", "EXECUTION_STATE_UNKNOWN", "CANCELLED", "EXPIRED", "LOST"}
        if status not in failure_states:
            return {"state": "NOT_APPLICABLE", "code": None, "message": None}
        sources: list[Any] = []
        if isinstance(record, Mapping):
            sources.extend(record.get(key) for key in ("error", "failure_reason"))
            result = record.get("result")
            if isinstance(result, Mapping):
                sources.append(result.get("error"))
                job_metadata = record.get("job_metadata")
                if isinstance(job_metadata, Mapping):
                    sources.append(job_metadata.get("error"))
            sources.append(record.get("completion_status"))
        for value in sources:
            if isinstance(value, str) and value.strip():
                return {"state": "REPORTED", "code": None, "message": value.strip()}
            if isinstance(value, Mapping):
                code = value.get("code") if isinstance(value.get("code"), str) else None
                message = value.get("message") if isinstance(value.get("message"), str) else None
                if code or message:
                    return {"state": "REPORTED", "code": code, "message": message}
        return {"state": "NOT_RECORDED", "code": None, "message": None}

    @staticmethod
    def _experiment_cache_summary(case_data: Mapping[str, Any] | None) -> dict[str, Any]:
        if not isinstance(case_data, Mapping):
            return {"state": "NOT_RECORDED", "hit": None, "policy": None}
        hit = case_data.get("cache_hit")
        if type(hit) is not bool:
            return {"state": "UNKNOWN", "hit": None, "policy": None}
        policy = case_data.get("cache_policy")
        return {
            "state": "HIT" if hit else "MISS",
            "hit": hit,
            "policy": policy if isinstance(policy, str) else None,
        }

    @staticmethod
    def _experiment_parameters_match(actual: Any, planned: Any) -> bool:
        """Match W21's flat finite-number grid values without Python bool coercion."""
        if not isinstance(actual, Mapping) or not isinstance(planned, Mapping) or not planned:
            return False
        if set(actual) != set(planned):
            return False
        for name, expected in planned.items():
            if not isinstance(name, str) or not name:
                return False
            observed = actual[name]
            if (isinstance(expected, bool) or not isinstance(expected, (int, float))
                    or isinstance(observed, bool) or not isinstance(observed, (int, float))):
                return False
            try:
                expected_number = float(expected)
                observed_number = float(observed)
            except (OverflowError, ValueError):
                return False
            if not math.isfinite(expected_number) or not math.isfinite(observed_number):
                return False
            if expected_number != observed_number:
                return False
        return True

    @staticmethod
    def _valid_experiment_case_data(
        value: Any,
        case_id: str,
        expected_ordinal: int,
        planned_parameters: Mapping[str, Any],
    ) -> bool:
        if (not isinstance(value, Mapping) or value.get("case_id") != case_id
                or not isinstance(value.get("status"), str) or not value["status"]):
            return False
        if ("case_ordinal" in value
                and (type(value["case_ordinal"]) is not int or value["case_ordinal"] != expected_ordinal)):
            return False
        if "parameters" not in value:
            # W21 may record a case as NOT_RUN after its budget is exhausted.
            # Such a marker has no execution parameters; all other result rows
            # must carry the exact frozen parameter point.
            return value.get("status") == "NOT_RUN"
        return ControlDaemon._experiment_parameters_match(value.get("parameters"), planned_parameters)

    @staticmethod
    def _normalized_experiment_case_data(value: Mapping[str, Any], expected_ordinal: int) -> dict[str, Any]:
        """Normalize only the allowed historical omission for read comparison."""
        normalized = dict(value)
        normalized["case_ordinal"] = expected_ordinal
        return normalized

    @staticmethod
    def _experiment_case_rows(
        record: Mapping[str, Any] | None,
        planned_cases: Mapping[str, tuple[int, Mapping[str, Any]]],
    ) -> dict[str, dict[str, Any]] | None:
        if not isinstance(record, Mapping):
            return None
        rows = record.get("cases")
        if not isinstance(rows, list):
            return None
        result: dict[str, dict[str, Any]] = {}
        seen_ordinals: set[int] = set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("case_id"), str) or not row["case_id"]:
                return None
            case_id = row["case_id"]
            plan = planned_cases.get(case_id)
            if plan is None:
                return None
            expected_ordinal, planned_parameters = plan
            if not ControlDaemon._valid_experiment_case_data(
                    row, case_id, expected_ordinal, planned_parameters):
                return None
            ordinal = row.get("case_ordinal")
            if ordinal is not None and ordinal in seen_ordinals:
                return None
            if ordinal is not None:
                seen_ordinals.add(ordinal)
            if case_id in result:
                return None
            result[case_id] = row
        return result

    @staticmethod
    def _metric_evaluation_sha256(record: Mapping[str, Any]) -> str:
        payload = {key: value for key, value in record.items() if key != "sha256"}
        return hashlib.sha256(json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")).hexdigest()

    @staticmethod
    def _verify_experiment_observation_artifact(
        *,
        project_workspace: str,
        project_id: str,
        observation: Mapping[str, Any],
        reference: Mapping[str, Any],
        attempt_id: str,
        solution_identity_sha256: str | None = None,
    ) -> None:
        """Verify observation bytes under the authorized project workspace.

        OperationStore snapshots contain provenance metadata, not the content
        file itself.  A matching hash string in SQLite is therefore not enough:
        reopen the canonical per-project JSON path, reject symlinks, and hash
        the actual regular file through ArtifactStore's pinned reader.
        """
        def refuse() -> ExecutionContractError:
            return ExecutionContractError(
                "EXPERIMENT_STATE_UNKNOWN",
                "durable observation artifact failed project, type, content, or hash verification",
            )

        try:
            from ._artifact_store import ArtifactStore, MAX_CHUNK_BYTES, _read_pinned_chunk

            observation_id = observation.get("observation_id")
            record_sha = observation.get("sha256")
            artifact = observation.get("artifact")
            if (set(reference) != {"observation_id", "sha256"}
                    or not isinstance(observation_id, str)
                    or re.fullmatch(r"obs_[0-9a-f]{32}", observation_id) is None
                    or reference.get("observation_id") != observation_id
                    or not isinstance(record_sha, str)
                    or re.fullmatch(r"[0-9a-f]{64}", record_sha) is None
                    or reference.get("sha256") != record_sha
                    or not isinstance(artifact, Mapping)
                    or artifact.get("sha256") != record_sha
                    or artifact.get("format") != "json"
                    or type(artifact.get("byte_size")) is not int
                    or artifact.get("byte_size", 0) <= 0
                    or not isinstance(project_id, str) or not project_id
                    or not isinstance(attempt_id, str) or not attempt_id):
                raise refuse()

            summary = artifact.get("evaluation_summary")
            if (not isinstance(summary, Mapping)
                    or summary.get("dataset") != observation.get("dataset")
                    or summary.get("solution") != observation.get("solution")):
                raise refuse()

            store = ArtifactStore(Path(project_workspace))
            relative_path = f"observations/{observation_id}.json"
            expected_path = store.resolve_safe_path(relative_path, allow_overwrite=True)
            stored_path = artifact.get("file_path")
            if (not isinstance(stored_path, str) or not Path(stored_path).is_absolute()
                    or Path(stored_path) != expected_path):
                raise refuse()

            expected_size = artifact["byte_size"]
            chunk_length = min(MAX_CHUNK_BYTES, expected_size)
            chunk = _read_pinned_chunk(expected_path, offset=0, length=chunk_length)
            if (chunk.get("whole_file_sha256") != record_sha
                    or chunk.get("file_size") != expected_size
                    or len(chunk.get("data_bytes", b"")) != chunk_length):
                raise refuse()

            # Small observation payloads can also be semantically checked from
            # the exact bytes that were hashed.  For larger arrays the whole-file
            # digest and the hash-bound record already cover every serialized
            # byte without loading an unbounded duplicate into memory.
            if expected_size <= MAX_CHUNK_BYTES:
                payload = json.loads(chunk["data_bytes"])
                metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
                values = payload.get("values") if isinstance(payload, Mapping) else None
                if (not isinstance(payload, Mapping)
                        or not isinstance(payload.get("spec"), Mapping)
                        or not isinstance(metadata, Mapping)
                        or values is None
                        or metadata.get("dataset") != observation.get("dataset")
                        or metadata.get("solution") != observation.get("solution")
                        or metadata.get("case_attempt_id") != attempt_id
                        or metadata.get("case_solution_identity_sha256") != solution_identity_sha256
                        or summary.get("expressions") != metadata.get("expressions")
                        or summary.get("complex_mode") != metadata.get("complex_mode")
                        or summary.get("is_complex") != metadata.get("is_complex")):
                    raise refuse()
        except ExecutionContractError as exc:
            if exc.code == "EXPERIMENT_STATE_UNKNOWN":
                raise
            raise refuse() from exc
        except (OSError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise refuse() from exc

    @staticmethod
    def _experiment_payload_sha256(value: Mapping[str, Any]) -> str:
        return hashlib.sha256(json.dumps(dict(value), sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()

    @staticmethod
    def _find_operation_result_payload(operation_record: Mapping[str, Any], run_id: str) -> Mapping[str, Any] | None:
        pending: list[Any] = [operation_record.get("result")]
        visited: set[int] = set()
        while pending:
            value = pending.pop()
            if not isinstance(value, Mapping) or id(value) in visited:
                continue
            visited.add(id(value))
            if value.get("run_id") == run_id and value.get("kind") == "w21experiment_run":
                return value
            for key in ("data", "result", "payload"):
                child = value.get(key)
                if isinstance(child, Mapping):
                    pending.append(child)
        return None

    def _verify_experiment_case_metric_association(
        self,
        *,
        snapshot: Mapping[str, Any],
        project_id: str,
        project_workspace: str,
        experiment_id: str,
        case_id: str,
        design: Mapping[str, Any],
        run: Mapping[str, Any],
        run_producer: Mapping[str, Any],
        case_record: Mapping[str, Any] | None,
        case_data: Mapping[str, Any],
        expected_ordinal: int,
        planned_parameters: Mapping[str, Any],
    ) -> None:
        """Cross-check a case evaluation through its attempt, producer, and W17 artifacts."""
        association = case_data.get("metric_evaluation")
        metric_refs = design.get("definition", {}).get("metric_evaluations", [])
        if not metric_refs:
            if association is not None:
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case contains an unplanned metric association")
            return
        if case_data.get("status") != "COMPLETED" or not isinstance(association, Mapping):
            if association is not None or case_data.get("status") == "COMPLETED":
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "completed metric case has no valid evaluation association")
            return
        if case_record is None:
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric case association has no per-case durable artifact")
        if not snapshot.get("metric_version_snapshot_valid"):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "frozen metric version record is unavailable or corrupt")
        metric_snapshots = design.get("metric_definition_snapshots")
        if (not isinstance(metric_snapshots, list)
                or metric_snapshots != snapshot.get("metric_definition_versions")):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "experiment metric snapshots differ from their immutable project versions")

        run_id = run.get("run_id")
        producer_id = run.get("producer")
        attempt_id = association.get("case_attempt_id")
        evaluation_id = association.get("evaluation_id")
        evaluation_hash = association.get("sha256")
        evaluation = snapshot.get("evaluations", {}).get(case_id)
        attempt = snapshot.get("attempts", {}).get(case_id)
        if (not isinstance(run_id, str) or not run_id
                or not isinstance(producer_id, str) or not producer_id
                or not isinstance(attempt_id, str) or not attempt_id.startswith("att_")
                or not isinstance(evaluation_id, str) or not evaluation_id.startswith("mev_")
                or not isinstance(evaluation_hash, str) or len(evaluation_hash) != 64
                or not isinstance(evaluation, Mapping)
                or not isinstance(attempt, Mapping)):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case metric association is missing its durable attempt or evaluation")

        attempt_hash = self._experiment_record_sha256(attempt)
        if (attempt.get("kind") != "w21experiment_case_attempt"
                or attempt.get("attempt_id") != attempt_id
                or attempt.get("experiment_id") != experiment_id
                or attempt.get("run_id") != run_id
                or attempt.get("case_id") != case_id
                or type(attempt.get("case_ordinal")) is not int
                or attempt.get("case_ordinal") != expected_ordinal
                or attempt.get("project_id") != project_id
                or attempt.get("session_id") != run.get("session_id")
                or attempt.get("model_ref") != run.get("model_ref")
                or attempt.get("model_revision") != run.get("model_revision")
                or attempt.get("producer") != producer_id
                or attempt.get("design_sha256") != design.get("sha256")
                or not self._experiment_parameters_match(attempt.get("parameters"), planned_parameters)
                or attempt.get("sha256") != attempt_hash
                or case_data.get("case_attempt_id") != attempt_id):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case attempt does not match the frozen case, run, or Worker binding")

        if (case_record.get("project_id") != project_id
                or case_record.get("session_id") != run.get("session_id")
                or case_record.get("model_revision") != run.get("model_revision")
                or case_record.get("model_ref") != run.get("model_ref")
                or case_record.get("producer") != producer_id):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case artifact does not match its project, session, revision, and producer")
        if (run.get("project_id") != project_id
                or run.get("session_id") != run.get("model_ref", {}).get("session_id")
                or type(run.get("model_revision")) is not int or run.get("model_revision") < 0):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "run artifact has no exact admitted session and revision binding")

        evaluation_binding = evaluation.get("case_binding")
        if not isinstance(evaluation_binding, Mapping):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric evaluation has no case binding")
        if (evaluation.get("kind") != "w17_metric_evaluation"
                or evaluation.get("evaluation_id") != evaluation_id
                or evaluation.get("project_id") != project_id
                or evaluation.get("created_model_ref") != run.get("model_ref")
                or evaluation.get("created_revision") != run.get("model_revision")
                or evaluation.get("producer") != producer_id
                or evaluation.get("evaluation_source") != "experiment.run_case_same_worker_callback"
                or evaluation.get("sha256") != evaluation_hash
                or evaluation.get("sha256") != self._metric_evaluation_sha256(evaluation)
                or evaluation.get("case_binding_sha256") != self._metric_evaluation_sha256(evaluation_binding)
                or evaluation_binding.get("attempt_id") != attempt_id
                or evaluation_binding.get("attempt_sha256") != attempt.get("sha256")
                or attempt.get("units") != evaluation_binding.get("units")
                or evaluation_binding.get("experiment_id") != experiment_id
                or evaluation_binding.get("run_id") != run_id
                or evaluation_binding.get("case_id") != case_id
                or type(evaluation_binding.get("case_ordinal")) is not int
                or evaluation_binding.get("case_ordinal") != expected_ordinal
                or evaluation_binding.get("project_id") != project_id
                or evaluation_binding.get("session_id") != run.get("session_id")
                or evaluation_binding.get("model_ref") != run.get("model_ref")
                or evaluation_binding.get("model_revision") != run.get("model_revision")
                or evaluation_binding.get("producer") != producer_id
                or evaluation_binding.get("design_sha256") != design.get("sha256")
                or not self._experiment_parameters_match(evaluation_binding.get("parameters"), planned_parameters)
                or not self._experiment_parameters_match(evaluation_binding.get("planned_parameters"), planned_parameters)
                or evaluation_binding.get("validation_status") != "PASS"):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric evaluation integrity or case binding is inconsistent")

        sample = case_data.get("sample")
        solve = case_data.get("solve")
        parameter_readback = case_data.get("parameter_readback")
        solution_indices = case_data.get("solution_indices")
        if (not isinstance(sample, Mapping) or not isinstance(solve, Mapping)
                or not isinstance(parameter_readback, Mapping)
                or not isinstance(solution_indices, Mapping)
                or sample.get("case_attempt_id") != attempt_id
                or solve.get("case_attempt_id") != attempt_id
                or parameter_readback.get("case_attempt_id") != attempt_id
                or parameter_readback.get("value_comparison") != "native_scalar_in_frozen_declared_unit_with_rel_tol_1e-12"
                or solution_indices != evaluation_binding.get("solution_indices")
                or solution_indices.get("binding_complete") is not True
                or solution_indices.get("solution") != evaluation_binding.get("solution")
                or solution_indices.get("time_values") != evaluation_binding.get("solution_identity", {}).get("times")
                or sample.get("dataset") != evaluation_binding.get("dataset")
                or sample.get("solution") != evaluation_binding.get("solution")
                or parameter_readback != evaluation_binding.get("parameter_readback")
                or case_data.get("units") != evaluation_binding.get("units")
                or case_data.get("solve") is None
                or evaluation_binding.get("solve_result_sha256") != self._experiment_payload_sha256(solve)
                or evaluation_binding.get("solve_status") != solve.get("status")
                or not isinstance(evaluation_binding.get("solution_identity"), Mapping)
                or evaluation_binding.get("solution_identity_sha256") != self._experiment_payload_sha256(
                    evaluation_binding.get("solution_identity")
                )):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric case evidence does not bind the recorded solve, parameters, and solution")

        readback_rows = parameter_readback.get("parameters")
        if not isinstance(readback_rows, list):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric case parameter readback is malformed")
        readback_by_name = {row.get("name"): row for row in readback_rows if isinstance(row, Mapping)}
        if (set(readback_by_name) != set(planned_parameters)
                or len(readback_by_name) != len(readback_rows)):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric case parameter readback names do not match the frozen grid")
        for name, expected in planned_parameters.items():
            row = readback_by_name[name]
            value = row.get("case_value_readback")
            observed = value.get("value") if isinstance(value, Mapping) else None
            expected_unit = attempt["units"].get(name)
            observed_unit = value.get("unit") if isinstance(value, Mapping) else None
            tolerance = value.get("relative_tolerance") if isinstance(value, Mapping) else None
            expression = repr(float(expected)) + "[" + expected_unit + "]" if isinstance(expected_unit, str) else None
            if (row.get("case_attempt_id") != attempt_id
                    or row.get("expression") != expression
                    or not isinstance(row.get("evaluated"), Mapping)
                    or isinstance(observed, bool) or not isinstance(observed, (int, float))
                    or not math.isfinite(float(observed))
                    or isinstance(expected, bool) or not isinstance(expected, (int, float))
                    or not math.isfinite(float(expected))
                    or isinstance(tolerance, bool) or tolerance != 1e-12
                    or observed_unit != ("1" if expected_unit in {"1", "dimensionless"} else expected_unit)
                    or not math.isclose(float(observed), float(expected), rel_tol=1e-12, abs_tol=0.0)
                    or not isinstance(value.get("source"), str) or not value.get("source")):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "native case parameter value differs from the frozen parameter attempt")

        source_ref = evaluation_binding.get("sample_observation_ref")
        source_observation = (
            snapshot.get("observations", {}).get(source_ref.get("observation_id"))
            if isinstance(source_ref, Mapping) else None
        )
        case_source_ref = case_data.get("observation_ref")
        if (not isinstance(source_ref, Mapping) or source_ref != case_source_ref
                or not isinstance(source_observation, Mapping)
                or source_observation.get("kind") != "w17_observation"
                or source_observation.get("project_id") != project_id
                or source_observation.get("producer") != producer_id
                or source_observation.get("model_ref") != run.get("model_ref")
                or source_observation.get("dataset") != evaluation_binding.get("dataset")
                or source_observation.get("solution") != evaluation_binding.get("solution")
                or source_observation.get("source_identity") != evaluation_binding.get("solution_identity")
                or source_observation.get("sha256") != source_ref.get("sha256")):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case source observation does not match its native solution identity")
        self._verify_experiment_observation_artifact(
            project_workspace=project_workspace,
            project_id=project_id,
            observation=source_observation,
            reference=source_ref,
            attempt_id=attempt_id,
        )

        metric_by_id = {row.get("metric_id"): row for row in metric_snapshots if isinstance(row, Mapping)}
        items = evaluation.get("items")
        if (not isinstance(items, list) or len(items) != len(metric_refs)
                or len({item.get("metric_id") for item in items if isinstance(item, Mapping)}) != len(items)):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric evaluation item set differs from the frozen experiment definition")
        observation_refs = []
        for item in items:
            if not isinstance(item, Mapping):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric evaluation item is malformed")
            definition_record = metric_by_id.get(item.get("metric_id"))
            observation_ref = item.get("observation_ref")
            observation = (
                snapshot.get("observations", {}).get(observation_ref.get("observation_id"))
                if isinstance(observation_ref, Mapping) else None
            )
            if (not isinstance(definition_record, Mapping)
                    or item.get("definition_version") != definition_record.get("version")
                    or item.get("definition_sha256") != definition_record.get("definition_sha256")
                    or item.get("definition") != definition_record.get("definition")
                    or item.get("case_attempt_id") != attempt_id
                    or item.get("case_attempt_sha256") != attempt.get("sha256")
                    or item.get("case_solution_identity_sha256") != evaluation_binding.get("solution_identity_sha256")
                    or item.get("dataset") != evaluation_binding.get("dataset")
                    or item.get("solution") != evaluation_binding.get("solution")
                    or not isinstance(observation, Mapping)
                    or observation.get("kind") != "w17_observation"
                    or observation.get("project_id") != project_id
                    or observation.get("producer") != producer_id
                    or observation.get("model_ref") != run.get("model_ref")
                    or observation.get("dataset") != evaluation_binding.get("dataset")
                    or observation.get("solution") != evaluation_binding.get("solution")
                    or observation.get("source_identity") != evaluation_binding.get("solution_identity")
                    or not isinstance(observation_ref.get("sha256"), str)
                    or observation.get("sha256") != observation_ref.get("sha256")):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric item or observation artifact is not bound to the frozen metric and case solution")
            self._verify_experiment_observation_artifact(
                project_workspace=project_workspace,
                project_id=project_id,
                observation=observation,
                reference=observation_ref,
                attempt_id=attempt_id,
                solution_identity_sha256=evaluation_binding.get("solution_identity_sha256"),
            )
            observation_refs.append({"metric_id": item["metric_id"], "observation_id": observation_ref["observation_id"],
                                     "sha256": observation_ref["sha256"]})

        expected_refs = [
            {key: row[key] for key in ("metric_id", "version", "definition_sha256")}
            for row in metric_snapshots
        ]
        if (association.get("evaluation_id") != evaluation_id
                or association.get("case_binding_sha256") != evaluation.get("case_binding_sha256")
                or association.get("case_attempt_id") != attempt_id
                or association.get("metric_definition_refs") != expected_refs
                or association.get("observation_artifact_refs") != observation_refs):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case-to-metric artifact reference differs from its immutable evaluation")

        run_result = self._find_operation_result_payload(run_producer, run_id)
        if (run_result is None
                or run_result.get("sha256") != run.get("sha256")
                or self._experiment_record_sha256(run_result) != run.get("sha256")):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "metric association is not present in the recorded run producer result")
        run_case_rows = run_result.get("cases")
        matching_rows = [row for row in run_case_rows if isinstance(row, Mapping) and row.get("case_id") == case_id] if isinstance(run_case_rows, list) else []
        if len(matching_rows) != 1 or matching_rows[0] != case_data:
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case artifact differs from the run producer's persisted case association")

    def _verify_experiment_case_model_artifact(
        self,
        *,
        snapshot: Mapping[str, Any],
        project_id: str,
        project_workspace: str,
        experiment_id: str,
        case_id: str,
        design: Mapping[str, Any],
        run: Mapping[str, Any] | None,
        run_producer: Mapping[str, Any] | None,
        case_record: Mapping[str, Any] | None,
        case_data: Mapping[str, Any],
        expected_ordinal: int,
        planned_parameters: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Verify saved case MPH bytes and exact attempt binding on public reads."""
        artifact = case_data.get("case_model_artifact")
        if artifact is None:
            return {"status": "NOT_AVAILABLE", "reason_code": "NO_SAME_WORKER_MODEL_COPY",
                    "restore_status": "NOT_AVAILABLE"}

        def refuse() -> ExecutionContractError:
            return ExecutionContractError(
                "EXPERIMENT_STATE_UNKNOWN",
                "durable case model artifact failed project, attempt, solution, type, or byte hash verification",
            )

        try:
            from ._artifact_store import ArtifactStore, MAX_CHUNK_BYTES, _read_pinned_chunk

            if not isinstance(artifact, Mapping) or not isinstance(run, Mapping):
                raise refuse()
            attempt = snapshot.get("attempts", {}).get(case_id)
            if not isinstance(attempt, Mapping):
                raise refuse()
            attempt_id = attempt.get("attempt_id")
            attempt_sha = self._experiment_record_sha256(attempt)
            if (attempt.get("kind") != "w21experiment_case_attempt"
                    or not isinstance(attempt_id, str) or re.fullmatch(r"att_[0-9a-f]{32}", attempt_id) is None
                    or attempt.get("experiment_id") != experiment_id
                    or attempt.get("run_id") != run.get("run_id")
                    or attempt.get("case_id") != case_id
                    or type(attempt.get("case_ordinal")) is not int
                    or attempt.get("case_ordinal") != expected_ordinal
                    or attempt.get("project_id") != project_id
                    or attempt.get("session_id") != run.get("session_id")
                    or attempt.get("model_ref") != run.get("model_ref")
                    or attempt.get("model_revision") != run.get("model_revision")
                    or attempt.get("producer") != run.get("producer")
                    or attempt.get("design_sha256") != design.get("sha256")
                    or not self._experiment_parameters_match(attempt.get("parameters"), planned_parameters)
                    or attempt.get("sha256") != attempt_sha
                    or case_data.get("case_attempt_id") != attempt_id):
                raise refuse()

            expected_metric_refs = [
                {key: row[key] for key in ("metric_id", "version", "definition_sha256")}
                for row in design.get("metric_definition_snapshots", [])
                if isinstance(row, Mapping)
            ]
            if (attempt.get("metric_definition_refs") != expected_metric_refs
                    or (case_record is not None and (
                        case_record.get("project_id") != project_id
                        or case_record.get("session_id") != run.get("session_id")
                        or case_record.get("model_ref") != run.get("model_ref")
                        or case_record.get("model_revision") != run.get("model_revision")
                        or case_record.get("producer") != run.get("producer")))):
                raise refuse()

            producer_status = self._experiment_operation_status(run_producer)
            if producer_status == "SUCCEEDED":
                run_result = self._find_operation_result_payload(run_producer, run.get("run_id"))
                rows = run_result.get("cases") if isinstance(run_result, Mapping) else None
                matching = ([row for row in rows if isinstance(row, Mapping) and row.get("case_id") == case_id]
                            if isinstance(rows, list) else [])
                if (not isinstance(run_result, Mapping)
                        or run_result.get("sha256") != run.get("sha256")
                        or self._experiment_record_sha256(run_result) != run.get("sha256")
                        or len(matching) != 1 or dict(matching[0]) != dict(case_data)):
                    raise refuse()
            elif run.get("status") != "RUNNING":
                raise refuse()

            common = {
                "schema_version": 1,
                "kind": "w21_experiment_case_model_artifact",
                "project_id": project_id,
                "experiment_id": experiment_id,
                "run_id": run.get("run_id"),
                "case_id": case_id,
                "case_ordinal": expected_ordinal,
                "attempt_id": attempt_id,
                "attempt_sha256": attempt_sha,
                "producer": run.get("producer"),
                "session_id": run.get("session_id"),
                "model_ref": run.get("model_ref"),
                "model_revision": run.get("model_revision"),
                "design_sha256": design.get("sha256"),
                "study": design.get("study"),
                "parameters": planned_parameters,
                "units": attempt.get("units"),
                "revision_scope": "run_admission_revision; exact case solution is separately bound below",
                "format": "mph",
                "save_copy": True,
                "save_api": "RemoteModel.save(path, saveCopy=True)",
                "verification": "ATOMIC_MPH_ZIP_CRC_AND_SHA256",
            }
            if any(artifact.get(key) != value for key, value in common.items()):
                raise refuse()

            if artifact.get("status") == "SAVE_FAILED":
                reason_code = artifact.get("reason_code")
                stage = artifact.get("stage")
                if (not isinstance(reason_code, str) or not reason_code
                        or artifact.get("restore_status") != "NOT_AVAILABLE"
                        or stage is not None and not isinstance(stage, str)
                        or "relative_path" in artifact or "file_sha256" in artifact
                        or "file_size" in artifact):
                    raise refuse()
                return {"status": "SAVE_FAILED", "reason_code": reason_code,
                        "stage": stage, "restore_status": "NOT_AVAILABLE"}

            if artifact.get("status") != "SAVED_HASH_VERIFIED_RELOAD_UNVERIFIED":
                raise refuse()
            if artifact.get("restore_status") != "NOT_RELOAD_VERIFIED":
                raise refuse()
            sample = case_data.get("sample")
            solve = case_data.get("solve")
            parameter_readback = case_data.get("parameter_readback")
            solution_indices = case_data.get("solution_indices")
            identity = artifact.get("solution_identity")
            identity_sha = artifact.get("solution_identity_sha256")
            if (not isinstance(sample, Mapping) or not isinstance(solve, Mapping)
                    or not isinstance(parameter_readback, Mapping)
                    or not isinstance(solution_indices, Mapping)
                    or not isinstance(identity, Mapping)
                    or not isinstance(identity_sha, str)
                    or re.fullmatch(r"[0-9a-f]{64}", identity_sha) is None
                    or identity_sha != self._experiment_payload_sha256(identity)
                    or identity != case_data.get("case_solution_identity")
                    or identity_sha != case_data.get("case_solution_identity_sha256")
                    or identity.get("solution") != sample.get("solution")
                    or identity.get("study") != attempt.get("study")
                    or sample.get("case_attempt_id") != attempt_id
                    or sample.get("dataset") != artifact.get("dataset")
                    or sample.get("solution") != artifact.get("solution")
                    or artifact.get("solution_indices") != solution_indices
                    or solution_indices.get("binding_complete") is not True
                    or solution_indices.get("solution") != sample.get("solution")
                    or solve.get("case_attempt_id") != attempt_id
                    or parameter_readback.get("case_attempt_id") != attempt_id
                    or artifact.get("parameter_readback_sha256") != self._experiment_payload_sha256(parameter_readback)
                    or artifact.get("parameters") != attempt.get("parameters")
                    or artifact.get("units") != attempt.get("units")):
                raise refuse()

            source_ref = artifact.get("sample_observation_ref")
            case_ref = case_data.get("observation_ref")
            observation = (
                snapshot.get("observations", {}).get(source_ref.get("observation_id"))
                if isinstance(source_ref, Mapping) else None
            )
            if (not isinstance(source_ref, Mapping) or source_ref != case_ref
                    or not isinstance(observation, Mapping)
                    or observation.get("kind") != "w17_observation"
                    or observation.get("project_id") != project_id
                    or observation.get("producer") != run.get("producer")
                    or observation.get("model_ref") != run.get("model_ref")
                    or observation.get("dataset") != sample.get("dataset")
                    or observation.get("solution") != sample.get("solution")
                    or observation.get("source_identity") != identity):
                raise refuse()
            self._verify_experiment_observation_artifact(
                project_workspace=project_workspace,
                project_id=project_id,
                observation=observation,
                reference=source_ref,
                attempt_id=attempt_id,
                solution_identity_sha256=None,
            )

            run_id = run.get("run_id")
            relative_path = f"w21/experiment_cases/{experiment_id}/{run_id}/{case_id}/{attempt_id}.mph"
            file_sha = artifact.get("file_sha256")
            file_size = artifact.get("file_size")
            if (artifact.get("relative_path") != relative_path
                    or not isinstance(file_sha, str)
                    or re.fullmatch(r"[0-9a-f]{64}", file_sha) is None
                    or type(file_size) is not int or file_size <= 0):
                raise refuse()
            store = ArtifactStore(Path(project_workspace))
            expected_path = store.resolve_safe_path(relative_path, allow_overwrite=True)
            pinned = _read_pinned_chunk(expected_path, offset=0,
                                        length=min(MAX_CHUNK_BYTES, file_size))
            if (pinned.get("whole_file_sha256") != file_sha
                    or pinned.get("file_size") != file_size
                    or len(pinned.get("data_bytes", b"")) != min(MAX_CHUNK_BYTES, file_size)
                    or not pinned.get("data_bytes", b"").startswith(b"PK\x03\x04")):
                raise refuse()
            return {
                "status": "SAVED_HASH_VERIFIED_RELOAD_UNVERIFIED",
                "relative_path": relative_path,
                "file_sha256": file_sha,
                "file_size": file_size,
                "format": "mph",
                "restore_status": "NOT_RELOAD_VERIFIED",
                "solution_identity_sha256": identity_sha,
            }
        except ExecutionContractError as exc:
            if exc.code == "EXPERIMENT_STATE_UNKNOWN":
                raise
            raise refuse() from exc
        except (OSError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise refuse() from exc

    @staticmethod
    def _verified_experiment_metric_value(
        evaluation: Mapping[str, Any] | None,
        metric_record: Mapping[str, Any],
        metric_ref: Mapping[str, Any],
        tuple_ref: Mapping[str, Any],
        requested_unit: str,
    ) -> dict[str, Any] | None:
        """Resolve one exact real projected metric tuple from its durable evaluation."""
        if not isinstance(evaluation, Mapping):
            return None
        definition = metric_record.get("definition")
        expected_ref = {key: metric_record.get(key) for key in ("metric_id", "version", "definition_sha256")}
        if (metric_ref != expected_ref
                or not isinstance(definition, Mapping)
                or definition.get("complex_mode") not in {"real", "imag", "abs"}
                or requested_unit != definition.get("expected_unit")):
            return None
        items = evaluation.get("items")
        if not isinstance(items, list):
            return None
        matching_items = [item for item in items if isinstance(item, Mapping)
                          and item.get("metric_id") == metric_ref.get("metric_id")]
        if len(matching_items) != 1:
            return None
        item = matching_items[0]
        if (item.get("definition_version") != metric_ref.get("version")
                or item.get("definition_sha256") != metric_ref.get("definition_sha256")
                or item.get("definition") != definition
                or item.get("complex_mode") != definition.get("complex_mode")
                or item.get("unit") != requested_unit):
            return None
        values = item.get("values")
        if not isinstance(values, list):
            return None
        selected = [row for row in values if isinstance(row, Mapping)
                    and type(row.get("outer")) is int and row.get("outer") == tuple_ref.get("outer")
                    and type(row.get("inner")) is int and row.get("inner") == tuple_ref.get("inner")]
        if len(selected) != 1:
            return None
        row = selected[0]
        value = row.get("value")
        solnum = row.get("solnum")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or type(solnum) is not int or solnum < 1:
            return None
        try:
            projected_value = float(value)
        except (OverflowError, TypeError, ValueError):
            return None
        if not math.isfinite(projected_value):
            return None
        return {
            "metric_id": metric_ref["metric_id"],
            "version": metric_ref["version"],
            "definition_sha256": metric_ref["definition_sha256"],
            "evaluation_id": evaluation.get("evaluation_id"),
            "evaluation_sha256": evaluation.get("sha256"),
            "tuple": {"outer": row["outer"], "inner": row["inner"], "solnum": solnum},
            "value": projected_value,
            "unit": requested_unit,
        }

    @classmethod
    def _experiment_best_feasible_summary(
        cls,
        *,
        design: Mapping[str, Any],
        planned_case_ids: list[str],
        case_rows: list[Mapping[str, Any]],
        evaluations: Mapping[str, Any],
    ) -> dict[str, Any]:
        definition = design.get("definition")
        if not isinstance(definition, Mapping) or ("objective" not in definition and "constraints" not in definition):
            return {"status": "NOT_DEFINED", "reason_code": "NO_FROZEN_OBJECTIVE_AND_CONSTRAINTS",
                    "case_id": None}
        objective = definition.get("objective")
        constraints = definition.get("constraints")
        references = definition.get("metric_evaluations")
        metric_records = design.get("metric_definition_snapshots")
        if (not isinstance(objective, Mapping) or not isinstance(constraints, list)
                or not isinstance(references, list) or not isinstance(metric_records, list)):
            return {"status": "UNVERIFIED", "reason_code": "FROZEN_OBJECTIVE_CONTRACT_INVALID",
                    "case_id": None}

        def valid_metric_ref(value):
            return (isinstance(value, Mapping)
                    and set(value) == {"metric_id", "version", "definition_sha256"}
                    and isinstance(value.get("metric_id"), str) and bool(value.get("metric_id"))
                    and type(value.get("version")) is int and value["version"] >= 1
                    and isinstance(value.get("definition_sha256"), str)
                    and re.fullmatch(r"[0-9a-f]{64}", value["definition_sha256"]) is not None)

        def valid_tuple(value):
            return (isinstance(value, Mapping) and set(value) == {"outer", "inner"}
                    and type(value.get("outer")) is int and value["outer"] >= 1
                    and type(value.get("inner")) is int and value["inner"] >= 1)

        if (set(objective) != {"metric_ref", "tuple", "direction", "unit"}
                or not valid_metric_ref(objective.get("metric_ref"))
                or not valid_tuple(objective.get("tuple"))
                or objective.get("direction") not in {"minimize", "maximize"}
                or not isinstance(objective.get("unit"), str) or not objective["unit"]):
            return {"status": "UNVERIFIED", "reason_code": "FROZEN_OBJECTIVE_CONTRACT_INVALID",
                    "case_id": None}
        seen_constraint_ids: set[str] = set()
        for constraint in constraints:
            if (not isinstance(constraint, Mapping)
                    or set(constraint) != {"constraint_id", "metric_ref", "tuple", "relation", "value", "unit"}
                    or not isinstance(constraint.get("constraint_id"), str)
                    or not constraint["constraint_id"] or constraint["constraint_id"] in seen_constraint_ids
                    or not valid_metric_ref(constraint.get("metric_ref"))
                    or not valid_tuple(constraint.get("tuple"))
                    or constraint.get("relation") not in {"<", "<=", ">", ">="}
                    or isinstance(constraint.get("value"), bool)
                    or not isinstance(constraint.get("value"), (int, float))
                    or not isinstance(constraint.get("unit"), str) or not constraint["unit"]):
                return {"status": "UNVERIFIED", "reason_code": "FROZEN_OBJECTIVE_CONTRACT_INVALID",
                        "case_id": None}
            try:
                if not math.isfinite(float(constraint["value"])):
                    return {"status": "UNVERIFIED", "reason_code": "FROZEN_OBJECTIVE_CONTRACT_INVALID",
                            "case_id": None}
            except (OverflowError, TypeError, ValueError):
                return {"status": "UNVERIFIED", "reason_code": "FROZEN_OBJECTIVE_CONTRACT_INVALID",
                        "case_id": None}
            seen_constraint_ids.add(constraint["constraint_id"])
        if (not references or any(not valid_metric_ref(row) for row in references)
                or any(not isinstance(row, Mapping) for row in metric_records)):
            return {"status": "UNVERIFIED", "reason_code": "FROZEN_METRIC_REFERENCE_MISMATCH",
                    "case_id": None}

        reference_keys = {(row["metric_id"], row["version"], row["definition_sha256"])
                          for row in references}
        records_by_ref = {(row.get("metric_id"), row.get("version"), row.get("definition_sha256")): row
                          for row in metric_records}
        if len(reference_keys) != len(references) or set(records_by_ref) != reference_keys:
            return {"status": "UNVERIFIED", "reason_code": "FROZEN_METRIC_REFERENCE_MISMATCH",
                    "case_id": None}

        def resolve_metric_value(evaluation, metric_ref, tuple_ref, unit):
            if not isinstance(metric_ref, Mapping) or not isinstance(tuple_ref, Mapping):
                return None
            key = (metric_ref.get("metric_id"), metric_ref.get("version"), metric_ref.get("definition_sha256"))
            if key not in reference_keys:
                return None
            return cls._verified_experiment_metric_value(
                evaluation, records_by_ref[key], metric_ref, tuple_ref, unit,
            )

        by_case = {row.get("case_id"): row for row in case_rows if isinstance(row, Mapping)}
        candidates: list[dict[str, Any]] = []
        infeasible_count = 0
        unresolved_count = 0
        not_run_count = 0
        failed_count = 0
        verified_completed_count = 0
        terminal_statuses = {"COMPLETED", "FAILED", "UNKNOWN", "EXECUTION_STATE_UNKNOWN",
                             "CANCELLED", "EXPIRED", "LOST"}
        all_terminal = len(case_rows) == len(planned_case_ids)
        for case_id in planned_case_ids:
            case = by_case.get(case_id)
            if not isinstance(case, Mapping):
                unresolved_count += 1
                not_run_count += 1
                all_terminal = False
                continue
            status = case.get("status")
            if status not in terminal_statuses:
                all_terminal = False
            if status == "FAILED":
                failed_count += 1
            if status in {"NOT_RUN", "NOT_RECORDED"}:
                not_run_count += 1
            if status != "COMPLETED" or not isinstance(case.get("metric_evaluation"), Mapping):
                unresolved_count += 1
                continue
            association = case["metric_evaluation"]
            evaluation_id = association.get("evaluation_id")
            evaluation = evaluations.get(case_id)
            if (not isinstance(evaluation, Mapping)
                    or evaluation.get("evaluation_id") != evaluation_id
                    or evaluation.get("sha256") != association.get("sha256")):
                unresolved_count += 1
                continue
            verified_completed_count += 1
            constraint_results = []
            constraint_unknown = False
            any_failed = False
            for constraint in constraints:
                if not isinstance(constraint, Mapping):
                    constraint_unknown = True
                    break
                evidence = resolve_metric_value(
                    evaluation, constraint.get("metric_ref"), constraint.get("tuple"), constraint.get("unit"),
                )
                if evidence is None:
                    constraint_unknown = True
                    constraint_results.append({"constraint_id": constraint.get("constraint_id"),
                                               "status": "UNVERIFIED"})
                    continue
                relation, bound = constraint.get("relation"), constraint.get("value")
                if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not math.isfinite(float(bound)):
                    constraint_unknown = True
                    continue
                passed = {"<": evidence["value"] < float(bound), "<=": evidence["value"] <= float(bound),
                          ">": evidence["value"] > float(bound), ">=": evidence["value"] >= float(bound)}.get(relation)
                if not isinstance(passed, bool):
                    constraint_unknown = True
                    continue
                any_failed = any_failed or not passed
                constraint_results.append({
                    "constraint_id": constraint.get("constraint_id"),
                    "status": "PASS" if passed else "FAIL",
                    "relation": relation,
                    "bound": float(bound),
                    "unit": constraint["unit"],
                    "metric_value": evidence,
                })
            if constraint_unknown:
                unresolved_count += 1
                continue
            if any_failed:
                infeasible_count += 1
                continue
            objective_evidence = resolve_metric_value(
                evaluation, objective.get("metric_ref"), objective.get("tuple"), objective.get("unit"),
            )
            if objective_evidence is None:
                unresolved_count += 1
                continue
            candidates.append({
                "case_id": case_id,
                "case_ordinal": case.get("case_ordinal"),
                "objective": objective_evidence,
                "constraints": constraint_results,
            })

        total = len(planned_case_ids)
        ranking_complete = unresolved_count == 0 and len(candidates) + infeasible_count == total
        comparison_counts = {
            "total_cases": total,
            "verified_completed_cases": verified_completed_count,
            "feasible_cases": len(candidates),
            "infeasible_cases": infeasible_count,
            "unresolved_cases": unresolved_count,
            "not_run_cases": not_run_count,
            "failed_cases": failed_count,
        }
        if candidates:
            reverse = objective.get("direction") == "maximize"
            candidates.sort(key=lambda row: ((-row["objective"]["value"] if reverse
                                               else row["objective"]["value"]),
                                              row["case_ordinal"]))
            best = candidates[0]
            return {
                "status": "FOUND",
                "reason_code": "BEST_VERIFIED_FEASIBLE_CASE",
                "case_id": best["case_id"],
                "objective": best["objective"],
                "constraints": best["constraints"],
                "comparison_scope": "verified_completed_cases",
                "ranking_complete": ranking_complete,
                "tie_break": "case_ordinal_ascending",
                "counts": comparison_counts,
            }
        if (all_terminal and total > 0 and infeasible_count == total
                and unresolved_count == 0 and not candidates):
            return {
                "status": "NONE_FEASIBLE",
                "reason_code": "ALL_TERMINAL_CASES_HAVE_VERIFIED_CONSTRAINT_FAILURES",
                "case_id": None,
                "comparison_scope": "all_planned_terminal_cases",
                "ranking_complete": True,
                "counts": comparison_counts,
            }
        return {
            "status": "UNKNOWN",
            "reason_code": "NO_VERIFIED_FEASIBLE_CASE_WITH_UNRESOLVED_CASES",
            "case_id": None,
            "comparison_scope": "verified_completed_cases",
            "ranking_complete": False,
            "counts": comparison_counts,
        }

    @staticmethod
    def _planned_experiment_cases(
        design_cases: Any,
        planned_case_ids: Any,
        definition: Mapping[str, Any],
    ) -> dict[str, tuple[int, Mapping[str, Any]]] | None:
        """Validate the durable case index against the frozen Cartesian grid."""
        if (not isinstance(planned_case_ids, list) or len(planned_case_ids) > 500
                or any(not isinstance(value, str) or not value for value in planned_case_ids)
                or len(set(planned_case_ids)) != len(planned_case_ids)
                or not isinstance(design_cases, list) or len(design_cases) > 500
                or len(design_cases) != len(planned_case_ids)
                or not isinstance(definition, Mapping)
                or definition.get("sampling") != {"kind": "cartesian_grid"}):
            return None
        parameters = definition.get("parameters")
        if not isinstance(parameters, Mapping) or not parameters:
            return None
        names = sorted(parameters)
        values_by_name: list[list[float]] = []
        for name in names:
            values = parameters[name]
            if (not isinstance(name, str) or not name or not isinstance(values, list) or not values
                    or any(isinstance(value, bool) or not isinstance(value, (int, float))
                           for value in values)):
                return None
            try:
                normalized_values = [float(value) for value in values]
            except (OverflowError, ValueError):
                return None
            if any(not math.isfinite(value) for value in normalized_values):
                return None
            if len(set(normalized_values)) != len(normalized_values):
                return None
            values_by_name.append(normalized_values)
        if math.prod(len(values) for values in values_by_name) > 500:
            return None
        remaining_grid = set(itertools.product(*values_by_name))
        if len(remaining_grid) != len(planned_case_ids):
            return None

        planned: dict[str, tuple[int, Mapping[str, Any]]] = {}
        for ordinal, (row, case_id) in enumerate(zip(design_cases, planned_case_ids), 1):
            row_parameters = row.get("parameters") if isinstance(row, Mapping) else None
            if (not isinstance(row, Mapping) or row.get("case_id") != case_id
                    or ("case_ordinal" in row
                        and (type(row["case_ordinal"]) is not int or row["case_ordinal"] != ordinal))
                    or not isinstance(row_parameters, Mapping) or set(row_parameters) != set(names)):
                return None
            normalized_parameters: dict[str, float] = {}
            for name in names:
                value = row_parameters[name]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None
                try:
                    normalized_value = float(value)
                except (OverflowError, ValueError):
                    return None
                if not math.isfinite(normalized_value):
                    return None
                normalized_parameters[name] = normalized_value
            grid_key = tuple(normalized_parameters[name] for name in names)
            if grid_key not in remaining_grid:
                return None
            remaining_grid.remove(grid_key)
            planned[case_id] = (ordinal, normalized_parameters)
        if remaining_grid:
            return None
        return planned

    def _dispatch_experiment_stage_define(
        self, arguments: dict[str, Any], execution: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist one immutable W21 stage plan without calling a Worker.

        Admission uses the existing per-endpoint scheduler so declaration
        revision checks cannot race an earlier accepted model write. The
        callback reads only the in-memory managed ledger and the SQLite
        revision binding; it does not invoke model snapshots or Java methods.
        """
        from ._execution_contract import canonical_request_hash, model_ref_from_mapping
        from ._stage_contract import sha256_json, validate_stage_plan_definition
        from ._operation_store import StagePlanStoreConflict
        from ._g2_registry import validate_call

        identity_fields = (
            "project_id", "session_id", "model_ref", "expected_revision",
            "idempotency_key", "request_id",
        )
        scoped_arguments = dict(arguments)
        normalized_execution = dict(execution)
        for field in identity_fields:
            body_value = scoped_arguments.get(field)
            outer_value = normalized_execution.get(field)
            if body_value is not None and outer_value is not None and body_value != outer_value:
                code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "MODEL_IDENTITY_MISMATCH"
                raise ExecutionContractError(code, f"experiment.stage_define {field} differs between arguments and execution envelope")
            value = outer_value if outer_value is not None else body_value
            if value is not None:
                scoped_arguments[field] = value
                normalized_execution[field] = value

        entry = validate_call("experiment.stage_define", scoped_arguments)
        if entry.effect.upper() != "STATE_WRITE" or entry.scope != "model":
            raise ExecutionContractError("UNSUPPORTED_OPERATION", "stage plan route has an unexpected catalog effect or scope")
        project_id = scoped_arguments.get("project_id")
        session_id = scoped_arguments.get("session_id")
        model_ref_value = scoped_arguments.get("model_ref")
        expected_revision = scoped_arguments.get("expected_revision")
        idempotency_key = scoped_arguments.get("idempotency_key")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "experiment.stage_define requires project_id")
        if not isinstance(session_id, str) or not session_id:
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "experiment.stage_define requires session_id")
        if not isinstance(model_ref_value, Mapping):
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "experiment.stage_define requires a production ModelRef object")
        model_ref = model_ref_from_mapping(model_ref_value)
        if model_ref.session_id != session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "ModelRef session_id differs from the execution session")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise ExecutionContractError("REVISION_CONFLICT", "experiment.stage_define requires a non-negative expected_revision")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ExecutionContractError("INVALID_REQUEST", "experiment.stage_define requires a non-empty idempotency_key")

        definition = validate_stage_plan_definition(scoped_arguments.get("definition"))
        request_id = scoped_arguments.get("request_id") or normalized_execution.get("request_id") or str(uuid4())
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "request_id must be a non-empty string")
        normalized_execution.update({
            "project_id": project_id,
            "session_id": session_id,
            "model_ref": model_ref.as_dict(),
            "expected_revision": expected_revision,
            "idempotency_key": idempotency_key,
            "request_id": request_id,
        })
        timeouts = self._timeouts(normalized_execution)
        operation_arguments = {"definition": definition}

        # Enforce project/model attribution and project_write policy before
        # looking up a plan key, so foreign and missing plan IDs are not an
        # enumeration channel.
        self._authorize_project_execution("experiment.stage_define", operation_arguments, normalized_execution)
        timeouts = self.project_authority.apply_timeout_caps(project_id, timeouts)
        digest = canonical_request_hash(
            "experiment.stage_define", operation_arguments, model_ref.as_dict(), expected_revision,
            project_id=project_id, session_id=session_id,
            queue_timeout_s=timeouts["queue_timeout_s"],
            execution_timeout_s=timeouts["execution_timeout_s"],
            no_progress_warning_s=timeouts["no_progress_warning_s"],
        )
        persisted_execution = {
            key: value for key, value in normalized_execution.items()
            if key not in {"rpc_timeout_s", "queue_timeout_s", "execution_timeout_s", "no_progress_warning_s"}
        }
        record_metadata = {
            "operation": "experiment.stage_define",
            "arguments": operation_arguments,
            "execution": persisted_execution,
            "effect": "STATE_WRITE",
            "engine_dispatched": False,
        }
        with self.lock:
            record, reused = self.store.begin(
                request_id=request_id,
                idempotency_key=idempotency_key,
                request_hash=digest,
                operation="experiment.stage_define",
                metadata=record_metadata,
                timeouts=timeouts,
            )
            if reused:
                return record["result"] if record.get("result") is not None else self._pending(record)
            submitted = time.monotonic()

        try:
            context = self._execution_session_context(normalized_execution)
        except ExecutionContractError as exc:
            result = self._exception(exc)
            return self._finish(record, result, "FAILED")

        def register_definition() -> dict[str, Any]:
            try:
                admission = _claim_stage_callback(self, record, timeouts, submitted)
                if admission is not None:
                    return admission
                # Recheck policy and revision after scheduler admission, when
                # preceding accepted model writes have completed.
                self._authorize_project_execution("experiment.stage_define", operation_arguments, normalized_execution)
                backend = context.backend if context is not None else self._default_backend
                service = context.service if context is not None else getattr(backend, "service", None)
                if service is None or getattr(service, "ledger", None) is None:
                    raise ExecutionContractError("SESSION_NOT_CONNECTED", "stage definition requires a current managed model ledger")
                if context is not None and (context.project_id != project_id or context.session_id != session_id):
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "stage definition session context differs from its project binding")
                if service.ledger.session_id != session_id:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "ModelRef session does not match the selected managed ledger")
                state = service.ledger._state_for(model_ref)
                if state.active_operation_id is not None:
                    raise ExecutionContractError("ENGINE_BUSY", "model has an active operation; stage plan was not registered")
                if state.dirty:
                    raise ExecutionContractError("REVISION_CONFLICT", "model requires reconciliation before stage plan definition")
                if state.revision != expected_revision:
                    raise ExecutionContractError("REVISION_CONFLICT", "expected_revision does not match the current managed model revision")
                revision_key = backend._model_project_key(model_ref.as_dict())
                revision_record = self.store.get_metadata("revisions", revision_key)
                if (not isinstance(revision_record, Mapping)
                        or revision_record.get("model_ref") != model_ref.as_dict()
                        or revision_record.get("project_id") != project_id
                        or revision_record.get("attribution") != "PROJECT_BOUND"
                        or revision_record.get("revision") != state.revision
                        or revision_record.get("dirty") is not False):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "durable revision binding does not match the selected project ModelRef")

                plan_payload: dict[str, Any] = {
                    "schema_version": 1,
                    "kind": "w21_stage_plan",
                    "project_id": project_id,
                    "model_ref": model_ref.as_dict(),
                    "plan_id": definition["plan_id"],
                    "declaration_revision": state.revision,
                    "definition": definition,
                    "definition_sha256": sha256_json(definition),
                    "declaration_status": "DECLARED_UNVERIFIED",
                    "declaration_evidence": {
                        "schema_and_internal_plan_consistency": "VALIDATED",
                        "study_solution_variable_existence": "NOT_CHECKED",
                        "mapping_method_execution": "NOT_CHECKED",
                        "worker_rpc_performed": False,
                        "solve_started": False,
                    },
                }
                plan_payload["sha256"] = sha256_json(plan_payload)
                stored, created = self.store.register_stage_plan(
                    project_id=project_id,
                    model_ref=model_ref.as_dict(),
                    plan_record=plan_payload,
                )
                data = {
                    "plan_id": stored["plan_id"],
                    "project_id": project_id,
                    "model_ref": stored["model_ref"],
                    "stable_model_identity": {
                        "session_id": model_ref.session_id,
                        "server_instance_id": model_ref.server_instance_id,
                        "model_tag": model_ref.model_tag,
                        "generation": model_ref.generation,
                    },
                    "declaration_revision": stored["declaration_revision"],
                    "definition_sha256": stored["definition_sha256"],
                    "sha256": stored["sha256"],
                    "stage_ids": [stage["stage_id"] for stage in stored["definition"]["stages"]],
                    "registration": "CREATED" if created else "IDEMPOTENT_EXISTING",
                    "declaration_status": stored["declaration_status"],
                    "declaration_evidence": stored["declaration_evidence"],
                    "worker_rpc_performed": False,
                    "solve_started": False,
                }
                result = {
                    "success": True,
                    "data": data,
                    "execution": {
                        "project_id": project_id,
                        "session_id": session_id,
                        "model_ref": model_ref.as_dict(),
                        "revision": state.revision,
                        "engine_dispatched": False,
                    },
                }
                return self._finish(record, result, "SUCCEEDED")
            except StagePlanStoreConflict as exc:
                error = ExecutionContractError(exc.code, str(exc))
                return self._finish(record, self._exception(error), "FAILED")
            except ExecutionContractError as exc:
                return self._finish(record, self._exception(exc), "FAILED")
            except Exception as exc:
                self._log_exception()
                unknown = self._error(
                    "EXECUTION_STATE_UNKNOWN",
                    "stage plan registration state could not be established; inspect the original job; "
                    "do not retry execution while unresolved; the same idempotency key and payload "
                    "can retrieve the recorded result without re-execution",
                    engine_dispatched=False,
                    safe_retry=False,
                    type=type(exc).__name__,
                )
                return self._finish(record, unknown, "UNKNOWN")

        try:
            future = self.session_scheduler.submit(context, register_definition)
        except SessionSchedulerClosed:
            result = self._error(
                "SESSION_BINDING_FENCED",
                "selected model session is fenced and cannot admit a stage definition",
                data={"engine_dispatched": False},
                safe_retry=False,
            )
            return self._finish(record, result, "FAILED")
        except SessionIdentityConflict:
            result = self._error(
                "SESSION_IDENTITY_CONFLICT",
                "selected model endpoint conflicts with an existing scheduler identity",
                data={"engine_dispatched": False},
                safe_retry=False,
            )
            return self._finish(record, result, "FAILED")
        try:
            return future.result(timeout=timeouts["rpc_timeout_s"])
        except FutureTimeout:
            active_attempt = self.store.get_stage_attempt_for_operation(project_id, model_ref.as_dict(), record["operation_id"])
            return self._pending(record, rpc_wait_expired=True,
                                 engine_dispatched=bool(active_attempt and active_attempt["engine_dispatched"]),
                                 stage_attempt=active_attempt)

    def _dispatch_experiment_stage_run(
        self, arguments: dict[str, Any], execution: dict[str, Any],
    ) -> dict[str, Any]:
        """Bind one stage attempt, then require backend-owned native admission."""
        from ._execution_contract import canonical_request_hash, model_ref_from_mapping
        from ._stage_contract import canonical_json
        from ._g2_registry import validate_call

        identity_fields = (
            "project_id", "session_id", "model_ref", "expected_revision",
            "idempotency_key", "request_id",
        )
        scoped = dict(arguments)
        normalized_execution = dict(execution)
        for field in identity_fields:
            body_value = scoped.get(field)
            outer_value = normalized_execution.get(field)
            if body_value is not None and outer_value is not None and body_value != outer_value:
                code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "MODEL_IDENTITY_MISMATCH"
                raise ExecutionContractError("IDEMPOTENCY_CONFLICT" if code == "IDEMPOTENCY_CONFLICT" else code,
                                             f"experiment.stage_run {field} differs between arguments and execution envelope")
            value = outer_value if outer_value is not None else body_value
            if value is not None:
                scoped[field] = value
                normalized_execution[field] = value
        if scoped.get("source_attempt_id") is None:
            scoped.pop("source_attempt_id", None)
        if scoped.get("source") is None:
            scoped.pop("source", None)
        entry = validate_call("experiment.stage_run", scoped)
        if entry.effect.upper() != "COMPUTE" or entry.scope != "model":
            raise ExecutionContractError("UNSUPPORTED_OPERATION", "stage run route has an unexpected catalog effect or scope")

        project_id = scoped.get("project_id")
        session_id = scoped.get("session_id")
        model_ref_value = scoped.get("model_ref")
        stage_id = scoped.get("stage_id")
        expected_revision = scoped.get("expected_revision")
        idempotency_key = scoped.get("idempotency_key")
        source_attempt_id = scoped.get("source_attempt_id")
        source = scoped.get("source")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "experiment.stage_run requires project_id")
        if not isinstance(session_id, str) or not session_id:
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "experiment.stage_run requires session_id")
        if not isinstance(model_ref_value, Mapping):
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "experiment.stage_run requires a production ModelRef object")
        model_ref = model_ref_from_mapping(model_ref_value)
        if model_ref.session_id != session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "ModelRef session_id differs from the execution session")
        if not isinstance(stage_id, str) or not stage_id:
            raise ExecutionContractError("INVALID_REQUEST", "stage_id must be a non-empty string")
        if source_attempt_id is not None and (not isinstance(source_attempt_id, str) or not source_attempt_id):
            raise ExecutionContractError("INVALID_REQUEST", "source_attempt_id must be a non-empty string when supplied")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise ExecutionContractError("REVISION_CONFLICT", "experiment.stage_run requires a non-negative expected_revision")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ExecutionContractError("INVALID_REQUEST", "experiment.stage_run requires a non-empty idempotency_key")

        request_id = scoped.get("request_id") or normalized_execution.get("request_id") or str(uuid4())
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "request_id must be a non-empty string")
        normalized_execution.update({
            "project_id": project_id, "session_id": session_id,
            "model_ref": model_ref.as_dict(), "expected_revision": expected_revision,
            "idempotency_key": idempotency_key, "request_id": request_id,
        })
        self._authorize_project_execution("experiment.stage_run", scoped, normalized_execution)
        timeouts = self.project_authority.apply_timeout_caps(project_id, self._timeouts(normalized_execution))

        operation_arguments = {key: scoped[key] for key in ("stage_id", "source_attempt_id", "source") if key in scoped}
        digest = canonical_request_hash(
            "experiment.stage_run", operation_arguments, model_ref.as_dict(), expected_revision,
            project_id=project_id, session_id=session_id,
            queue_timeout_s=timeouts["queue_timeout_s"], execution_timeout_s=timeouts["execution_timeout_s"],
            no_progress_warning_s=timeouts["no_progress_warning_s"],
        )
        persisted_execution = {
            key: value for key, value in normalized_execution.items()
            if key not in {"rpc_timeout_s", "queue_timeout_s", "execution_timeout_s", "no_progress_warning_s"}
        }
        metadata = {
            "operation": "experiment.stage_run", "arguments": operation_arguments,
            "execution": persisted_execution, "effect": "COMPUTE",
            "engine_dispatched": False,
        }

        def pending_attempt_details() -> dict[str, Any]:
            try:
                rows = self.store.list_stage_attempts(
                    project_id, model_ref.as_dict(), stage_id=stage_id,
                )
            except Exception:
                return {
                    "engine_dispatched": None,
                    "stage_attempt_id": None,
                    "stage_attempt_status": "UNKNOWN",
                }
            matched = next(
                (row for row in reversed(rows)
                 if row.get("operation_id") == record["operation_id"]
                 and row.get("idempotency_key") == idempotency_key),
                None,
            )
            return {
                "engine_dispatched": matched.get("engine_dispatched") if matched is not None else None,
                "stage_attempt_id": matched.get("attempt_id") if matched else None,
                "stage_attempt_status": matched.get("status") if matched else None,
            }

        with self.lock:
            record, reused = self.store.begin(
                request_id=request_id, idempotency_key=idempotency_key, request_hash=digest,
                operation="experiment.stage_run", metadata=metadata, timeouts=timeouts,
            )
            if reused:
                if record.get("result") is not None:
                    return record["result"]
                return self._pending(record, reused_pending=True, **pending_attempt_details())
            submitted = time.monotonic()

        try:
            context = self._execution_session_context(normalized_execution)
        except ExecutionContractError as exc:
            return self._finish(record, self._exception(exc), "FAILED")

        def preflight_and_record() -> dict[str, Any]:
            attempt: dict[str, Any] | None = None
            try:
                admission = _claim_stage_callback(self, record, timeouts, submitted)
                if admission is not None:
                    return admission
                self._authorize_project_execution("experiment.stage_run", scoped, normalized_execution)
                backend = context.backend if context is not None else self._default_backend
                service = context.service if context is not None else getattr(backend, "service", None)
                if service is None or getattr(service, "ledger", None) is None:
                    raise ExecutionContractError("SESSION_NOT_CONNECTED", "stage_run requires a current managed model ledger")
                if context is not None and (context.project_id != project_id or context.session_id != session_id):
                    raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "stage_run session context differs from its project binding")
                if service.ledger.session_id != session_id:
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "ModelRef session does not match the selected managed ledger")
                state = service.ledger._state_for(model_ref)
                if state.active_operation_id is not None:
                    raise ExecutionContractError("ENGINE_BUSY", "model has an active operation; stage was not admitted")
                if state.dirty:
                    raise ExecutionContractError("REVISION_CONFLICT", "model requires reconciliation before stage execution")
                if state.revision != expected_revision:
                    raise ExecutionContractError("REVISION_CONFLICT", "expected_revision does not match the current managed model revision")
                revision_key = backend._model_project_key(model_ref.as_dict())
                revision_record = self.store.get_metadata("revisions", revision_key)
                if (not isinstance(revision_record, Mapping)
                        or revision_record.get("model_ref") != model_ref.as_dict()
                        or revision_record.get("project_id") != project_id
                        or revision_record.get("attribution") != "PROJECT_BOUND"
                        or revision_record.get("revision") != state.revision
                        or revision_record.get("dirty") is not False):
                    raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "durable revision binding does not match the selected project ModelRef")

                resolved = self.store.resolve_stage(project_id, model_ref.as_dict(), stage_id)
                if resolved is None:
                    raise StagePlanStoreConflict("STAGE_NOT_FOUND", "stage_id is not registered in this project/model scope")
                plan, stage = resolved["plan"], resolved["stage"]
                if plan["definition"].get("version") != 2:
                    raise StagePlanStoreConflict("STAGE_PLAN_V1_DECLARATION_ONLY", "version 1 stage plans are declaration-only")
                frozen_source = stage.get("source_selection")
                if source is not None:
                    if not isinstance(frozen_source, Mapping) or frozen_source.get("kind") != "stage" \
                            or canonical_json(source) != canonical_json(frozen_source.get("selection")):
                        raise StagePlanStoreConflict("STAGE_SOURCE_SELECTION_MISMATCH", "caller source selector must exactly match the immutable stage plan")

                attempt, attempt_reused = self.store.begin_stage_attempt(
                    project_id=project_id, model_ref=model_ref.as_dict(), stage_id=stage_id,
                    expected_revision=state.revision, request_id=request_id,
                    operation_id=record["operation_id"], idempotency_key=idempotency_key,
                    request_hash=digest, source_attempt_id=source_attempt_id,
                )
                if attempt_reused:
                    # Operation-level idempotency should already have returned
                    # the authoritative result. A cross-record reuse here is
                    # a durable consistency error, never a second attempt.
                    raise StagePlanStoreConflict("STAGE_ATTEMPT_STATE_UNKNOWN", "stage attempt exists without its matching operation result")
                from ._w21_stage_backend import (
                    stage_attempt_binding, validate_native_admission,
                    is_registered_initial_state_stage,
                    initial_stage_managed_action_plan,
                    is_w21_initial_stage_runner_profile,
                )

                binding = stage_attempt_binding(attempt)
                initial_state_route = is_registered_initial_state_stage(plan, stage)
                admission_provider = getattr(backend, "stage_native_admission", None)

                def persist_admission_worker_event(event: Any, **event_context: Any) -> None:
                    if not isinstance(event, Mapping):
                        raise ExecutionContractError(
                            "WORKER_OUTPUT_BINDING_MISMATCH",
                            "initial-stage preflight emitted a malformed Worker event",
                        )
                    safe_event = self._redact_session_worker_event(dict(event))
                    readphase = event_context.get("readphase")
                    operation = event_context.get("operation")
                    child_operation_id = event_context.get("child_operation_id")
                    expected = event_context.get("expected_revision")
                    worker = getattr(backend, "worker", None)
                    worker_generation = getattr(worker, "generation", None)
                    if callable(worker_generation):
                        worker_generation = worker_generation()
                    metadata = safe_event.get("metadata")
                    sidecar = safe_event.get("w21_stage_output_binding")
                    request_id = safe_event.get("request_id")
                    request_hash = safe_event.get("request_hash")
                    kind = safe_event.get("kind")
                    if (safe_event.get("operation_id") != child_operation_id
                            or kind not in {"call", "model", "model_snapshot"}
                            or safe_event.get("phase") not in {"submitted", "observed", "unknown", "unresponsive"}
                            or not isinstance(readphase, str) or not readphase
                            or operation != "study.inspect"
                            or not isinstance(child_operation_id, str) or not child_operation_id
                            or type(expected) is not int or expected != state.revision
                            or not isinstance(metadata, Mapping)
                            or metadata.get("type") != kind
                            or metadata.get("request_id") != request_id
                            or not isinstance(request_id, str) or not request_id
                            or not isinstance(request_hash, str) or len(request_hash) != 64
                            or any(char not in "0123456789abcdef" for char in request_hash)
                            or not isinstance(sidecar, Mapping)
                            or sidecar.get("model_ref") != model_ref.as_dict()
                            or sidecar.get("worker_generation") != worker_generation
                            or sidecar.get("child_operation_id") != child_operation_id
                            or sidecar.get("operation") != operation
                            or sidecar.get("readphase") != readphase
                            or (kind == "call" and (
                                not isinstance(metadata.get("handle"), str) or not metadata.get("handle")
                                or metadata.get("generation") != worker_generation
                                or not isinstance(metadata.get("method"), str)
                                or not isinstance(metadata.get("args"), list)))
                            or (kind in {"model", "model_snapshot"}
                                and metadata.get("tag") != model_ref.model_tag)):
                        raise ExecutionContractError(
                            "WORKER_OUTPUT_BINDING_MISMATCH",
                            "initial-stage preflight Worker event differs from the exact managed Study read",
                        )
                    safe_event["w21_stage_preflight"] = {
                        "attempt_id": binding["attempt_id"], "readphase": readphase,
                        "operation": operation, "child_operation_id": child_operation_id,
                        "expected_revision": expected,
                    }
                    self.store.add_event(record["job_id"], "worker_request", safe_event)

                if callable(admission_provider) and initial_state_route:
                    admission = admission_provider(
                        binding=binding, plan=plan, stage=stage,
                        event_callback=persist_admission_worker_event,
                        authorize_callback=self._authorize_project_execution,
                    )
                elif callable(admission_provider):
                    admission = admission_provider(binding=binding, plan=plan, stage=stage)
                else:
                    admission = None
                native_admitted, admission_missing = validate_native_admission(
                    admission, binding, initial_state=initial_state_route,
                )
                internal_action_plan = (initial_stage_managed_action_plan(plan, stage)
                                        if initial_state_route else None)
                if initial_state_route and native_admitted:
                    expected_cap = 12 if is_w21_initial_stage_runner_profile(plan, stage) else None
                    if (not isinstance(internal_action_plan, list)
                            or admission.get("managed_internal_action_plan") != internal_action_plan
                            or admission.get("planned_internal_read_count") != len(internal_action_plan)
                            or admission.get("internal_read_cap") != expected_cap
                            or (expected_cap is not None and len(internal_action_plan) > expected_cap)):
                        native_admitted = False
                        admission_missing = [*admission_missing,
                            "exact registered-plan managed observation sequence/budget"]
                if not native_admitted:
                    admission_summary = {
                        "kind": "native-stage-admission",
                        "status": (admission.get("status") if isinstance(admission, Mapping)
                                   else "UNVERIFIED"),
                        "producer": admission.get("producer") if isinstance(admission, Mapping) else None,
                        "binding_verified": isinstance(admission, Mapping) and admission.get("binding") == binding,
                        "facts": dict(admission.get("facts", {})) if isinstance(admission, Mapping)
                                 and isinstance(admission.get("facts"), Mapping) else {},
                        "missing": admission_missing,
                        "initial_state_route": initial_state_route,
                        "evidence_refs": list(admission.get("evidence_refs", []))
                            if isinstance(admission, Mapping) else [],
                    }
                    evidence = [{
                        "kind": "pre-solve-admission",
                        "status": "NOT_DISPATCHED_UNVERIFIED",
                        "worker_rpc_performed": bool(initial_state_route and admission is not None),
                        "solve_started": False,
                        "reason": ("managed backend cannot prove the registered initial-stage preflight"
                                   if initial_state_route else
                                   "managed backend cannot prove the exact target field/unit/mesh/frame profile"),
                    }, admission_summary]
                    attempt = self.store.update_stage_attempt(
                        project_id, model_ref.as_dict(), attempt["attempt_id"], expected_version=attempt["version"],
                        status="NOT_DISPATCHED_UNVERIFIED", engine_dispatched=False,
                        execution_status="NOT_DISPATCHED", acceptance_status="UNVERIFIED",
                        evidence=evidence,
                        result={"mapping_status": "UNVERIFIED", "continuity": "NOT_RUN", "conservation": "NOT_RUN",
                                "native_admission": "UNVERIFIED"},
                    )
                    result = self._error(
                        "STAGE_PROFILE_UNVERIFIED",
                        ("stage execution was refused before Worker dispatch because the managed backend could not verify the exact registered initial Study"
                         if initial_state_route else
                         "stage execution was refused before Worker dispatch because the managed backend could not produce complete, exact-bound native field/unit/mesh/frame evidence"),
                        data={
                            "stage_id": stage_id,
                            "plan_id": plan["plan_id"],
                            "plan_sha256": plan["sha256"],
                            "attempt": attempt,
                            "execution_status": "NOT_DISPATCHED",
                            "acceptance_status": "UNVERIFIED",
                            "missing_evidence": ([
                                "managed study.inspect of the exact registered initial Study"
                            ] if initial_state_route else [
                                "target Variables belongs to the uniquely attached SolverSequence for study_target",
                                "source and target variable identity plus native unit readback",
                                "exact source/target mesh and declared frame identity",
                                "saved output SolutionSpec tuple and same-time continuity or conservation readback",
                            ]),
                            "native_admission_missing": admission_missing,
                            "worker_rpc_performed": bool(initial_state_route and admission is not None),
                            "solve_started": False,
                            "engine_dispatched": False,
                        },
                        engine_dispatched=False,
                        safe_retry=False,
                    )
                    result["execution"] = {
                        "project_id": project_id, "session_id": session_id,
                        "model_ref": model_ref.as_dict(), "revision": state.revision,
                        "engine_dispatched": False,
                    }
                    return self._finish(record, result, "FAILED")

                return self._execute_admitted_experiment_stage(
                    record=record, attempt=attempt, stage=stage, plan=plan, backend=backend,
                    service=service, project_id=project_id, session_id=session_id,
                    model_ref=model_ref.as_dict(), normalized_execution=normalized_execution,
                    binding=binding, initial_state_route=initial_state_route,
                    native_admission=admission,
                )
            except StagePlanStoreConflict as exc:
                result = self._error(exc.code, str(exc), data={
                    "stage_id": stage_id, "engine_dispatched": False,
                    "stage_attempt_created": attempt is not None,
                })
                return self._finish(record, result, "FAILED")
            except ExecutionContractError as exc:
                return self._finish(record, self._exception(exc), "FAILED")
            except Exception as exc:
                self._log_exception()
                confirmed_pre_dispatch = False
                if attempt is not None:
                    attempt_id = attempt["attempt_id"]
                    try:
                        attempt = self.store.update_stage_attempt(
                            project_id, model_ref.as_dict(), attempt_id,
                            expected_version=attempt["version"], status="UNKNOWN",
                            engine_dispatched=False, execution_status="UNKNOWN",
                            acceptance_status="UNKNOWN",
                            evidence=[*attempt["evidence"], {"kind": "control-state", "error_type": type(exc).__name__}],
                            result={"reason": "durable no-dispatch completion could not be established"},
                        )
                        confirmed_pre_dispatch = True
                    except Exception:
                        try:
                            attempt = self.store.get_stage_attempt(project_id, model_ref.as_dict(), attempt_id)
                        except Exception:
                            attempt = None
                observed_dispatch = (
                    True if attempt is not None and attempt.get("engine_dispatched") is True
                    else False if confirmed_pre_dispatch else None
                )
                result = self._error(
                    "EXECUTION_STATE_UNKNOWN",
                    "stage attempt control state could not be established; inspect the original job; "
                    "do not retry execution while unresolved; the same matching request and idempotency key "
                    "can retrieve a recorded result without re-execution",
                    data={"stage_id": stage_id, "engine_dispatched": observed_dispatch,
                          "attempt": attempt}, safe_retry=False,
                    type=type(exc.__cause__ if isinstance(exc, _StageUnknownReportingFailure)
                              and exc.__cause__ is not None else exc).__name__,
                )
                return self._finish(record, result, "UNKNOWN")

        try:
            future = self.session_scheduler.submit(context, preflight_and_record)
        except SessionSchedulerClosed:
            result = self._error("SESSION_BINDING_FENCED", "selected model session is fenced and cannot admit a stage attempt",
                                 data={"engine_dispatched": False}, safe_retry=False)
            return self._finish(record, result, "FAILED")
        except SessionIdentityConflict:
            result = self._error("SESSION_IDENTITY_CONFLICT", "selected model endpoint conflicts with an existing scheduler identity",
                                 data={"engine_dispatched": False}, safe_retry=False)
            return self._finish(record, result, "FAILED")
        try:
            # The public stage_run call is only a bounded synchronous wait on
            # the original durable operation.  Its actual execution budget is
            # carried unchanged by the scheduler task; do not wait longer
            # than the API's short RPC window or cancel/replace the Future.
            return future.result(timeout=min(timeouts["rpc_timeout_s"], 5.0))
        except FutureTimeout:
            return self._pending(record, rpc_wait_expired=True, **pending_attempt_details())

    def _execute_admitted_experiment_stage(
        self, *, record: Mapping[str, Any], attempt: dict[str, Any], stage: Mapping[str, Any],
        plan: Mapping[str, Any], backend: Any, service: Any, project_id: str,
        session_id: str, model_ref: dict[str, Any], normalized_execution: dict[str, Any],
        binding: Mapping[str, Any], initial_state_route: bool = False,
        native_admission: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one backend-admitted stage through normal COMPUTE and save tickets.

        This path is deliberately dormant for the current production backend:
        its native admission facts are UNVERIFIED. Test-only fake backends can
        exercise the durable dispatch/save mechanics without asserting native
        COMSOL acceptance.
        """
        from ._execution_contract import canonical_project_path
        from ._execution_contract import model_ref_from_mapping
        from ._stage_contract import canonical_json, sha256_json
        from ._w21_stage_backend import (
            StageWorkerDispatchGate, validate_output_readback, hash_saved_artifact,
            validate_initial_output_readback, validate_initial_output_acceptance,
            INITIAL_OUTPUT_ACCEPTANCE_SCOPE,
        )

        segments = stage.get("study_target", {}).get("segments", [])
        if (not isinstance(segments, list) or len(segments) != 1
                or not isinstance(segments[0], Mapping)
                or segments[0].get("collection") != "study"
                or not isinstance(segments[0].get("tag"), str)
                or not segments[0]["tag"]):
            evidence = [*attempt["evidence"], {
                "kind": "pre-solve-admission", "status": "NOT_DISPATCHED_UNVERIFIED",
                "reason": "only one explicitly resolved study tag is supported by this stage route",
                "worker_rpc_performed": False,
            }]
            attempt = self.store.update_stage_attempt(
                project_id, model_ref, attempt["attempt_id"], expected_version=attempt["version"],
                status="NOT_DISPATCHED_UNVERIFIED", engine_dispatched=False,
                execution_status="NOT_DISPATCHED", acceptance_status="UNVERIFIED",
                evidence=evidence, result={"reason": "unsupported study target path"},
            )
            result = self._error("STAGE_TARGET_UNSUPPORTED", "stage target must identify exactly one study tag",
                                 data={"attempt": attempt, "engine_dispatched": False}, safe_retry=False)
            return self._finish(record, result, "FAILED")

        study_tag = segments[0]["tag"]
        ledger_model_ref = model_ref_from_mapping(model_ref)
        expected_revision = attempt["expected_revision"]
        solve_request_id = f"{attempt['attempt_id']}:solve"
        save_request_id = f"{attempt['attempt_id']}:save"
        solve_idempotency = f"{attempt['idempotency_key']}:solve"
        save_idempotency = f"{attempt['idempotency_key']}:save"
        solve_operation_id = record["operation_id"]
        worker_dispatch_gate = StageWorkerDispatchGate(
            operation_id=solve_operation_id, model_tag=model_ref["model_tag"],
            study_tag=study_tag,
        )
        output_worker_events: list[dict[str, Any]] = []
        def current_revision(wanted: int) -> None:
            state = service.ledger._state_for(ledger_model_ref)
            if state.dirty or state.revision != wanted:
                raise ExecutionContractError(
                    "REVISION_CONFLICT",
                    "stage callback revision changed before its bound Worker request",
                )

        def validate_backend_reply(reply: Any, *, minimum_revision: int, phase: str) -> int:
            if not isinstance(reply, Mapping) or not isinstance(reply.get("execution"), Mapping):
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"stage {phase} reply has no execution identity")
            reply_execution = reply["execution"]
            backend_binding = backend.model_project_binding(model_ref) if callable(
                getattr(backend, "model_project_binding", None)) else None
            state = service.ledger._state_for(ledger_model_ref)
            revision = reply_execution.get("revision")
            if (reply_execution.get("model_ref") != model_ref
                    or reply_execution.get("session_id") != session_id
                    or reply_execution.get("project_id") != project_id
                    or not isinstance(backend_binding, Mapping)
                    or backend_binding.get("project_id") != project_id
                    or backend_binding.get("attribution") != "PROJECT_BOUND"
                    or type(revision) is not int or revision < minimum_revision
                    or revision != state.revision or state.dirty
                    or reply_execution.get("dirty") is True):
                raise ExecutionContractError(
                    "MODEL_IDENTITY_MISMATCH",
                    f"stage {phase} reply does not match its exact project/ModelRef/session/revision binding",
                )
            return revision

        def store_worker_event(event: Any, *, request_id: str, phase: str, revision: int,
                               readphase: str | None = None, operation: str | None = None,
                               child_operation_id: str | None = None,
                               expected_revision: int | None = None) -> None:
            if not isinstance(event, Mapping):
                return
            safe_event = self._redact_session_worker_event(dict(event))
            if phase == "output":
                stage_output = {
                    "stage_run_operation_id": solve_operation_id,
                    "readphase": readphase,
                    "operation": operation,
                    "child_operation_id": child_operation_id,
                    "expected_revision": expected_revision,
                }
                safe_event["w21_stage_output"] = stage_output
                # Persist the exact Worker event synchronously in the same
                # stage job before returning to the Worker callback. In
                # particular, a submitted event is durable before its RPC is
                # sent; output reads do not pass through the solve/save gate.
                self.store.add_event(record["job_id"], "worker_request", safe_event)
                output_worker_events.append({"context": stage_output, "event": safe_event})
                worker = getattr(backend, "worker", None)
                try:
                    worker_generation = getattr(worker, "generation", None)
                    if callable(worker_generation):
                        worker_generation = worker_generation()
                except Exception:
                    worker_generation = None
                metadata = safe_event.get("metadata")
                model_binding = safe_event.get("w21_stage_output_binding")
                kind = safe_event.get("kind")
                event_request_id = safe_event.get("request_id")
                event_request_hash = safe_event.get("request_hash")
                if (safe_event.get("operation_id") != child_operation_id
                        or kind not in {"call", "model", "model_snapshot"}
                        or not isinstance(operation, str) or not operation
                        or not isinstance(readphase, str) or not readphase):
                    raise ExecutionContractError(
                        "WORKER_OUTPUT_BINDING_MISMATCH",
                        "stage output Worker event differs from its managed child operation",
                    )
                if (not isinstance(metadata, Mapping)
                        or metadata.get("type") != kind
                        or metadata.get("request_id") != event_request_id
                        or not isinstance(event_request_id, str) or not event_request_id
                        or not isinstance(event_request_hash, str) or len(event_request_hash) != 64
                        or any(char not in "0123456789abcdef" for char in event_request_hash)
                        or not isinstance(model_binding, Mapping)
                        or model_binding.get("model_ref") != model_ref
                        or model_binding.get("model_tag") != model_ref.get("model_tag")
                        or model_binding.get("worker_generation") != worker_generation
                        or type(worker_generation) is not int or worker_generation < 1
                        or model_binding.get("child_operation_id") != child_operation_id
                        or model_binding.get("operation") != operation
                        or model_binding.get("readphase") != readphase):
                    raise ExecutionContractError(
                        "WORKER_OUTPUT_BINDING_MISMATCH",
                        "stage output Worker event lacks the exact model/generation/child binding",
                    )
                if kind == "call":
                    if (metadata.get("generation") != worker_generation
                            or not isinstance(metadata.get("handle"), str) or not metadata.get("handle")
                            or not isinstance(metadata.get("method"), str) or not metadata.get("method")
                            or not isinstance(metadata.get("args"), list)):
                        raise ExecutionContractError(
                            "WORKER_OUTPUT_BINDING_MISMATCH",
                            "stage output call event has no exact receiver/generation/method",
                        )
                elif metadata.get("tag") != model_ref.get("model_tag"):
                    raise ExecutionContractError(
                        "WORKER_OUTPUT_BINDING_MISMATCH",
                        "stage output model command names a different bound model tag",
                    )
                if safe_event.get("phase") == "submitted":
                    current_revision(expected_revision)
                return
            self.store.add_event(record["job_id"], "worker_request", safe_event)
            try:
                dispatch = worker_dispatch_gate.observe(
                    event, phase=phase, stage_request_id=request_id,
                    backend_binding=event.get("w21_backend_binding"),
                )
            except Exception as exc:
                raise ExecutionContractError(
                    "WORKER_STAGE_BINDING_MISMATCH",
                    f"actual Worker RPC does not match the bound stage {phase}: {type(exc).__name__}: {exc}",
                ) from exc
            if dispatch is None:
                return
            if dispatch.get("dispatch") != phase:
                raise ExecutionContractError(
                    "WORKER_STAGE_BINDING_MISMATCH",
                    "actual Worker mutation does not match the active stage phase",
                )
            current_revision(revision)
            current = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
            if phase == "solve":
                if current is None or current.get("status") != "DISPATCH_INTENT":
                    raise StagePlanStoreConflict("STAGE_ATTEMPT_STATE_UNKNOWN", "stage dispatch intent changed before Worker submission")
                status = "RUNNING"
                dispatched = True
                execution_status = "RUNNING"
            else:
                if current is None or current.get("status") != "RUNNING" or not current.get("engine_dispatched"):
                    raise StagePlanStoreConflict("STAGE_ATTEMPT_STATE_UNKNOWN", "stage save submission has no dispatched solve attempt")
                status = "RUNNING"
                dispatched = True
                execution_status = "RUNNING"
            self.store.update_stage_attempt(
                project_id, model_ref, attempt["attempt_id"], expected_version=current["version"],
                status=status, engine_dispatched=dispatched, execution_status=execution_status,
                acceptance_status="NOT_EVALUATED",
                evidence=[*current["evidence"], {
                    "kind": "worker-dispatch", "operation": "run_study" if phase == "solve" else "save_model",
                    "phase": "submitted", "stage_request_id": request_id,
                    "worker_request_id": dispatch["worker_request_id"],
                    "worker_request_hash": dispatch.get("worker_request_hash"),
                    "worker_receiver": dispatch["worker_receiver"],
                    "worker_generation": dispatch["worker_generation"],
                    "worker_method": dispatch["worker_method"],
                    "worker_args": dispatch["worker_args"], "revision": revision,
                }],
                result={"solve": "DISPATCHED" if phase == "solve" else "SUCCEEDED",
                        "output_readback": "NOT_RUN", "saved_artifact": "NOT_RUN" if phase == "solve" else "DISPATCHED"},
            )

        def unknown_result(exc: Exception) -> dict[str, Any]:
            current = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
            details = _stage_failure_cause_details(exc)
            if current is not None and current["status"] in {"DISPATCH_INTENT", "RUNNING"}:
                try:
                    self.store.update_stage_attempt(
                        project_id, model_ref, attempt["attempt_id"], expected_version=current["version"],
                        status="UNKNOWN", engine_dispatched=current["engine_dispatched"],
                        execution_status="UNKNOWN", acceptance_status="UNKNOWN",
                        evidence=[*current["evidence"], {
                            "kind": "stage-interruption", "phase": "after-dispatch-intent",
                            "error_type": type(exc).__name__,
                            "error_code": getattr(exc, "code", None),
                            "error_message": str(exc)[:300],
                            "cause": details,
                        }],
                        result={"reason": "stage response, output, or saved artifact hash is unresolved"},
                    )
                except Exception:
                    pass
            final_attempt = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
            result = self._error(
                "EXECUTION_STATE_UNKNOWN",
                "stage dispatch or output persistence was interrupted; the durable attempt is not replayable",
                data={"attempt": final_attempt,
                      "engine_dispatched": final_attempt["engine_dispatched"] if final_attempt is not None else None},
                safe_retry=False, type=type(exc).__name__,
            )
            return self._finish(record, result, "UNKNOWN")

        try:
            attempt = self.store.update_stage_attempt(
                project_id, model_ref, attempt["attempt_id"], expected_version=attempt["version"],
                status="DISPATCH_INTENT", engine_dispatched=False,
                execution_status="DISPATCH_INTENT", acceptance_status="NOT_EVALUATED",
                evidence=[*attempt["evidence"], *([{
                    "kind": "native-stage-admission",
                    "status": native_admission.get("status"),
                    "producer": native_admission.get("producer"),
                    "binding": dict(native_admission.get("binding", {})),
                    "initial_state_route": "registered_first_stage",
                    "facts": dict(native_admission.get("facts", {})),
                    "study_readback": dict(native_admission.get("study_readback", {})),
                    "revision_chain": list(native_admission.get("revision_chain", [])),
                    "managed_internal_action_plan": list(native_admission.get("managed_internal_action_plan", [])),
                    "planned_internal_read_count": native_admission.get("planned_internal_read_count"),
                    "internal_read_cap": native_admission.get("internal_read_cap"),
                    "evidence_refs": list(native_admission.get("evidence_refs", [])),
                }] if initial_state_route and isinstance(native_admission, Mapping) else []), {
                    "kind": "dispatch-intent", "operation": "run_study",
                    "study_tag": study_tag, "revision": expected_revision,
                    "binding_sha256": sha256_json(dict(binding)),
                }],
                result={"solve": "INTENT_RECORDED", "output_readback": "NOT_RUN", "saved_artifact": "NOT_RUN"},
            )
            project = self.project_authority.get_project(project_id)
            if not isinstance(project, Mapping) or not isinstance(project.get("workspace"), str):
                raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "stage project workspace is unavailable")
            solve_execution = dict(normalized_execution)
            solve_execution.update({
                "project_id": project_id, "session_id": session_id, "model_ref": model_ref,
                "expected_revision": expected_revision, "request_id": solve_request_id,
                "idempotency_key": solve_idempotency,
                "_w21_stage_marker": {
                    "attempt_id": attempt["attempt_id"], "phase": "solve",
                    "project_id": project_id, "model_ref": dict(model_ref),
                    "expected_revision": expected_revision, "request_id": solve_request_id,
                    "operation_id": solve_operation_id, "binding_sha256": sha256_json(dict(binding)),
                    "study_tag": study_tag,
                },
            })
            solve_arguments = {"study_tag": study_tag}
            self._authorize_project_execution("run_study", solve_arguments, solve_execution)
            workspace_binding = self.project_authority.bind_project_workspace(project)
            with backend.project_root_scope(workspace_binding, project_id=project_id):
                # Intent is committed above before entering the only solve call.
                solve_result = backend.invoke(
                    "run_study", solve_arguments, solve_execution, solve_operation_id,
                    lambda event: store_worker_event(event, request_id=solve_request_id,
                                                     phase="solve", revision=expected_revision),
                )
                if not isinstance(solve_result, Mapping) or solve_result.get("success") is not True:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage solve returned no verified success envelope")
                current = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
                if current is None or current.get("status") != "RUNNING" or not current.get("engine_dispatched"):
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage solve returned without durable Worker submission evidence")
                solve_revision = validate_backend_reply(
                    solve_result, minimum_revision=expected_revision, phase="solve",
                )

                output_reader = getattr(backend, "stage_output_readback", None)
                output_readback = (output_reader(
                    binding=dict(binding), stage=dict(stage), plan=dict(plan),
                    stage_run_operation_id=solve_operation_id, model_revision=solve_revision,
                    solve_result=dict(solve_result),
                    event_callback=lambda event, **context: store_worker_event(
                        event, request_id=str(context.get("child_operation_id") or ""),
                        phase="output", revision=int(context.get("expected_revision", solve_revision)),
                        readphase=context.get("readphase"), operation=context.get("operation"),
                        child_operation_id=context.get("child_operation_id"),
                        expected_revision=context.get("expected_revision"),
                    ),
                    authorize_callback=self._authorize_project_execution,
                ) if callable(output_reader) else None)

                def validate_output_revision_chain(value: Any) -> int:
                    state = service.ledger._state_for(ledger_model_ref)
                    if state.dirty:
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output left the model ledger dirty")
                    if not isinstance(value, Mapping) or value.get("contract") != "w21-stage-output-readback/v1":
                        if output_worker_events or state.revision != solve_revision:
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output events have no returned revision chain")
                        return solve_revision
                    chain = value.get("revision_chain")
                    if not isinstance(chain, list):
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output revision chain is malformed")
                    from ._g3_ops import EFFECTS as g3_effects
                    cursor = solve_revision
                    seen_operations: set[str] = set()
                    seen_managed_operations: set[str] = set()
                    actual_by_operation: dict[str, list[dict[str, Any]]] = {}
                    for captured in output_worker_events:
                        context = captured.get("context")
                        event = captured.get("event")
                        if not isinstance(context, Mapping) or not isinstance(event, Mapping):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "durable stage output event is malformed")
                        operation_id = context.get("child_operation_id")
                        if not isinstance(operation_id, str):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "durable stage output event has no child operation")
                        actual_by_operation.setdefault(operation_id, []).append(captured)
                    for step in chain:
                        if not isinstance(step, Mapping):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output revision step is malformed")
                        operation = step.get("operation")
                        readphase = step.get("readphase")
                        child_operation_id = step.get("child_operation_id")
                        managed_operation_id = step.get("managed_operation_id")
                        request_id = step.get("request_id")
                        request_hash = step.get("request_hash")
                        managed_request_id = step.get("managed_request_id")
                        revision_witness = step.get("revision_witness")
                        expected = step.get("expected_revision")
                        revision = step.get("revision")
                        effect = g3_effects.get(operation) if isinstance(operation, str) else None
                        private_xmesh_ticket = (
                            initial_state_route and operation == "solver.inspect"
                            and readphase == "initial-stage-active-variables-xmesh"
                        )
                        if private_xmesh_ticket:
                            effect = "EVALUATE"
                        delta = 0 if effect == "READ" else 1 if effect == "EVALUATE" else None
                        ticket_required = delta == 1
                        if (delta is None or not isinstance(readphase, str) or not readphase
                                or not isinstance(child_operation_id, str)
                                or child_operation_id in seen_operations
                                or (ticket_required and (not isinstance(managed_operation_id, str)
                                    or not managed_operation_id or managed_operation_id in seen_managed_operations
                                    or not isinstance(request_hash, str) or len(request_hash) != 64
                                    or any(char not in "0123456789abcdef" for char in request_hash)
                                    or managed_request_id != step.get("child_request_id")
                                    or revision_witness != "managed-evaluate-ticket"))
                                or (not ticket_required and (managed_operation_id is not None
                                    or managed_request_id is not None or request_hash is not None
                                    or revision_witness != "service-inspect-no-ticket"))
                                or request_id != step.get("child_request_id")
                                or not isinstance(request_id, str)
                                or expected != cursor or type(revision) is not int
                                or revision != cursor + delta):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output ticket/revision sequence is invalid")
                        seen_operations.add(child_operation_id)
                        if ticket_required:
                            seen_managed_operations.add(managed_operation_id)
                        submitted = [item for item in actual_by_operation.get(child_operation_id, [])
                                     if item["event"].get("phase") == "submitted"]
                        if any(item["context"].get("operation") != operation
                               or item["context"].get("readphase") != readphase
                               or item["context"].get("expected_revision") != expected
                               or item["context"].get("stage_run_operation_id") != solve_operation_id
                               for item in actual_by_operation.get(child_operation_id, [])):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output readphase/operation differs from its durable Worker event")
                        returned_workers = step.get("worker_requests")
                        if not isinstance(returned_workers, list) or not returned_workers or len(submitted) != len(returned_workers):
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output child RPC evidence is incomplete")
                        actual_workers = []
                        for item in submitted:
                            event = item["event"]
                            metadata = event.get("metadata")
                            metadata = metadata if isinstance(metadata, Mapping) else {}
                            model_binding = event.get("w21_stage_output_binding")
                            model_binding = model_binding if isinstance(model_binding, Mapping) else {}
                            actual_workers.append({
                                "worker_request_id": event.get("request_id"),
                                "worker_request_hash": event.get("request_hash"),
                                "worker_kind": event.get("kind"),
                                "worker_model_tag": metadata.get("tag") if event.get("kind") in {"model", "model_snapshot"} else None,
                                "worker_method": metadata.get("method"),
                                "worker_receiver": metadata.get("handle"),
                                "worker_generation": model_binding.get("worker_generation"),
                                "phase": "submitted",
                            })
                        normalized_returned = [{key: row.get(key) for key in (
                            "worker_request_id", "worker_request_hash", "worker_kind",
                            "worker_model_tag", "worker_method", "worker_receiver",
                            "worker_generation", "phase")}
                            for row in returned_workers if isinstance(row, Mapping)]
                        if len(normalized_returned) != len(returned_workers) or normalized_returned != actual_workers:
                            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output RPC id/hash differs from persisted Worker events")
                        cursor = revision
                    if set(actual_by_operation) != seen_operations:
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output has unbound Worker events")
                    output_revision = value.get("output_revision")
                    if (type(output_revision) is not int or output_revision != cursor
                            or state.revision != cursor
                            or value.get("solve_revision") != solve_revision
                            or value.get("model_revision") != solve_revision
                            or value.get("stage_run_operation_id") != solve_operation_id
                            or value.get("binding") != dict(binding)):
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output revision chain does not match the live managed ledger")
                    backend_binding = backend.model_project_binding(model_ref) if callable(
                        getattr(backend, "model_project_binding", None)) else None
                    if (not isinstance(backend_binding, Mapping)
                            or backend_binding.get("attribution") != "PROJECT_BOUND"
                            or backend_binding.get("project_id") != project_id
                            or service.ledger._state_for(ledger_model_ref).ref.as_dict() != model_ref):
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output ModelRef/project binding changed")
                    return output_revision

                output_revision = validate_output_revision_chain(output_readback)
                if initial_state_route:
                    output_valid, output_missing = validate_initial_output_readback(
                        output_readback, binding=binding, stage=stage,
                        stage_run_operation_id=solve_operation_id, model_revision=solve_revision,
                    )
                    # Initial-state plans intentionally have no successor-only
                    # continuity/conservation checks; mapped output proof is
                    # the scoped initial acceptance contract.
                    checks_passed = output_valid
                else:
                    output_valid, output_missing, checks_passed = validate_output_readback(
                        output_readback, binding=binding, stage_run_operation_id=solve_operation_id,
                        model_revision=solve_revision, target_selection=stage["target_selection"],
                        checks=stage["checks"],
                    )

                mesh_snapshot_readback = None
                if initial_state_route and output_valid:
                    action_plan = (native_admission.get("managed_internal_action_plan")
                                   if isinstance(native_admission, Mapping) else None)
                    output_chain = output_readback.get("revision_chain") if isinstance(output_readback, Mapping) else None
                    preflight_row = self.store.get_metadata(
                        "artifacts", f"w21-initial-stage-preflight:{attempt['attempt_id']}",
                    )
                    preflight_chain = preflight_row.get("revision_chain") if isinstance(preflight_row, Mapping) else None
                    planned_count = len(preflight_chain) + len(output_chain) + 1 \
                        if isinstance(preflight_chain, list) and isinstance(output_chain, list) else -1
                    action_cap = preflight_row.get("internal_read_cap") if isinstance(preflight_row, Mapping) else None
                    if (not isinstance(action_plan, list) or planned_count != len(action_plan)
                            or action_plan[-1:] != ["mesh.inspect:post-stage"]
                            or (action_cap is not None and (action_cap != 12 or planned_count > action_cap))):
                        raise ExecutionContractError(
                            "STAGE_PROFILE_UNVERIFIED",
                            "post-solve observations leave no exact mesh-inspect action budget",
                            stage="pre_dispatch",
                        )
                    association = output_readback.get("solution_mesh_association")
                    dataset_identity = output_readback.get("dataset_identity")
                    mesh_reader = getattr(backend, "stage_mesh_snapshot_readback", None)
                    if (not callable(mesh_reader) or not isinstance(association, Mapping)
                            or not isinstance(dataset_identity, Mapping)):
                        output_valid = False
                        output_missing = [*output_missing, "actual associated current mesh snapshot"]
                        checks_passed = False
                    else:
                        mesh_snapshot_readback = mesh_reader(
                            project_id=project_id, model_ref=model_ref,
                            attempt_id=attempt["attempt_id"], phase="post-stage",
                            model_revision=output_revision,
                            component=dataset_identity["component"],
                            mesh=association["mesh_tag"], geometry=dataset_identity["geometry"],
                            event_callback=lambda event, **context: store_worker_event(
                                event, request_id=str(context.get("child_operation_id") or ""),
                                phase="output", revision=int(context.get("expected_revision", output_revision)),
                                readphase=context.get("readphase"), operation=context.get("operation"),
                                child_operation_id=context.get("child_operation_id"),
                                expected_revision=context.get("expected_revision"),
                            ),
                        )

                save_path = f"stage_outputs/{attempt['attempt_id']}.mph"
                target_path = canonical_project_path(project["workspace"], save_path)
                worker_dispatch_gate.save_target_path = str(target_path)
                save_arguments = {"path": save_path}
                save_execution = dict(normalized_execution)
                save_execution.update({
                    "project_id": project_id, "session_id": session_id, "model_ref": model_ref,
                    "expected_revision": output_revision, "request_id": save_request_id,
                    "idempotency_key": save_idempotency,
                    "_w21_stage_marker": {
                        "attempt_id": attempt["attempt_id"], "phase": "save",
                        "project_id": project_id, "model_ref": dict(model_ref),
                        "expected_revision": output_revision, "request_id": save_request_id,
                        "operation_id": solve_operation_id, "binding_sha256": sha256_json(dict(binding)),
                        "save_path": save_path, "save_target_path": str(target_path),
                    },
                })
                self._authorize_project_execution("save_model", save_arguments, save_execution)
                current = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
                if current is None or current["status"] != "RUNNING":
                    raise ExecutionContractError("STAGE_ATTEMPT_STATE_UNKNOWN", "stage attempt changed before output save")
                current = self.store.update_stage_attempt(
                    project_id, model_ref, attempt["attempt_id"], expected_version=current["version"],
                    status="RUNNING", engine_dispatched=True, execution_status="RUNNING",
                    acceptance_status="NOT_EVALUATED",
                    evidence=[*current["evidence"], {
                        "kind": "save-intent", "operation": "save_model",
                        "relative_path": save_path, "revision": output_revision,
                    }],
                    result={"solve": "SUCCEEDED", "output_readback": "VERIFIED" if output_valid else "UNVERIFIED",
                            "output_missing": output_missing, "saved_artifact": "SAVE_INTENT"},
                )
                current_revision(output_revision)
                save_result = backend.invoke(
                    "save_model", save_arguments, save_execution, solve_operation_id,
                    lambda event: store_worker_event(event, request_id=save_request_id,
                                                     phase="save", revision=output_revision),
                )
                if not isinstance(save_result, Mapping) or save_result.get("success") is not True:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage save returned no verified success envelope")
                save_revision = validate_backend_reply(
                    save_result, minimum_revision=output_revision, phase="save",
                )
                save_data = save_result.get("data")
                saved_value = save_data.get("saved_path") if isinstance(save_data, Mapping) else None
                observed_path = canonical_project_path(project["workspace"], saved_value) if isinstance(saved_value, str) else None
                if observed_path != target_path or not target_path.is_file() or target_path.stat().st_size <= 0:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output file path or saved bytes could not be verified")
                artifact_sha256, artifact_size = hash_saved_artifact(target_path)
                if not isinstance(artifact_sha256, str) or len(artifact_sha256) != 64 or artifact_size <= 0:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "stage output hash is malformed")
                final_state = service.ledger._state_for(ledger_model_ref)
                if final_state.dirty or final_state.revision != save_revision:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "model revision changed while hashing the saved stage output")

                current = self.store.get_stage_attempt(project_id, model_ref, attempt["attempt_id"])
                if current is None or current["status"] != "RUNNING":
                    raise ExecutionContractError("STAGE_ATTEMPT_STATE_UNKNOWN", "stage attempt changed before result finalization")
                final_revision = save_revision
                output_tuple = output_readback.get("output_tuple") if isinstance(output_readback, Mapping) else None
                observed_checks = output_readback.get("checks") if isinstance(output_readback, Mapping) else None
                artifact = {"path": str(target_path), "sha256": artifact_sha256, "size": artifact_size}
                output_evidence = {
                    "kind": "stage-output-readback",
                    "status": "VERIFIED" if output_valid else "UNVERIFIED",
                    "checks_status": "PASS" if output_valid and checks_passed else
                                     "FAIL" if output_valid else "UNVERIFIED",
                    "missing": output_missing,
                    "output_revision": output_revision,
                    "revision_chain": output_readback.get("revision_chain", [])
                        if isinstance(output_readback, Mapping) else [],
                    "output_tuple": dict(output_tuple) if isinstance(output_tuple, Mapping) else None,
                    "checks": [
                        {key: item.get(key) for key in ("check_id", "status", "observed_error", "reference_scale", "unit")}
                        for item in observed_checks if isinstance(item, Mapping)
                    ] if isinstance(observed_checks, list) else [],
                    "target_selection_sha256": sha256_json(stage["target_selection"]),
                }
                initial_native_evidence = None
                if initial_state_route and output_valid and isinstance(mesh_snapshot_readback, Mapping):
                    preflight_reference = (native_admission.get("evidence_refs", [])[0]
                                           if isinstance(native_admission, Mapping)
                                           and isinstance(native_admission.get("evidence_refs"), list)
                                           and native_admission.get("evidence_refs") else None)
                    preflight_artifact_id = (preflight_reference.get("artifact_id")
                                             if isinstance(preflight_reference, Mapping) else None)
                    preflight_record = (self.store.get_metadata("artifacts", preflight_artifact_id)
                                        if isinstance(preflight_artifact_id, str) else None)
                    job_record = self.store.operation_job(solve_operation_id)
                    job_id = job_record.get("job_id") if isinstance(job_record, Mapping) else None
                    job_event_snapshot = (
                        self.store.collect_job_event_snapshot(job_id)
                        if isinstance(job_id, str) and job_id else None
                    )
                    fetched_job_event_rows = (
                        job_event_snapshot.get("events", [])
                        if isinstance(job_event_snapshot, Mapping) else []
                    )
                    worker_event_rows = [item for item in fetched_job_event_rows
                                         if isinstance(item, Mapping) and item.get("event") == "worker_request"]
                    worker_event_collection = {
                        key: value for key, value in job_event_snapshot.items()
                        if key != "events"
                    } if isinstance(job_event_snapshot, Mapping) else {
                        "schema": "operation-store-job-event-snapshot/v1",
                        "job_id": job_id,
                        "status": "INCOMPLETE",
                        "complete": False,
                        "issues": ["exact stage-run job id is unavailable"],
                    }
                    worker_event_collection.update({
                        # Retain explicit legacy aliases as a compact summary;
                        # acceptance recomputes the complete v1 page receipt.
                        "limit": worker_event_collection.get("page_size"),
                        "sentinel_checked": bool(
                            isinstance(worker_event_collection.get("terminal_sentinel"), Mapping)
                            and worker_event_collection["terminal_sentinel"].get("checked") is True
                        ),
                        "fetched_job_event_count": worker_event_collection.get("fetched_event_count", 0),
                        "worker_request_event_count": len(worker_event_rows),
                        "overflow_sentinel_count": (
                            worker_event_collection.get("terminal_sentinel", {}).get("count", 0)
                            if isinstance(worker_event_collection.get("terminal_sentinel"), Mapping)
                            else 0
                        ),
                    })
                    output_evidence["worker_event_collection"] = dict(worker_event_collection)
                    submitted_rpc_ids = {
                        item.get("metadata", {}).get("request_id")
                        for item in worker_event_rows
                        if isinstance(item.get("metadata"), Mapping)
                        and item["metadata"].get("phase") == "submitted"
                        and isinstance(item["metadata"].get("request_id"), str)
                    }
                    output_chain = output_readback.get("revision_chain", [])
                    preflight_chain = preflight_record.get("revision_chain", []) \
                        if isinstance(preflight_record, Mapping) else []
                    internal_read_count = len(preflight_chain) + len(output_chain) + 1
                    internal_action_plan = (preflight_record.get("managed_internal_action_plan")
                                            if isinstance(preflight_record, Mapping) else None)
                    mesh_artifact_ref = mesh_snapshot_readback.get("artifact_ref")
                    mesh_artifact_id = (mesh_artifact_ref.get("artifact_id")
                                        if isinstance(mesh_artifact_ref, Mapping) else None)
                    mesh_artifact_record = (self.store.get_metadata("artifacts", mesh_artifact_id)
                                            if isinstance(mesh_artifact_id, str) else None)
                    solve_save_dispatches = [dict(item) for item in current.get("evidence", [])
                        if isinstance(item, Mapping) and item.get("kind") == "worker-dispatch"]
                    expected_worker_ids = {
                        request.get("worker_request_id")
                        for step in [*(preflight_chain if isinstance(preflight_chain, list) else []),
                                     *(output_chain if isinstance(output_chain, list) else [])]
                        if isinstance(step, Mapping) and isinstance(step.get("worker_requests"), list)
                        for request in step["worker_requests"] if isinstance(request, Mapping)
                    }
                    expected_worker_ids.update(
                        request.get("request_id") for request in (
                            mesh_artifact_record.get("worker_requests", [])
                            if isinstance(mesh_artifact_record, Mapping) else []
                        ) if isinstance(request, Mapping) and request.get("phase") == "submitted"
                    )
                    expected_worker_ids.update(
                        request.get("worker_request_id") for request in solve_save_dispatches
                    )
                    auxiliary_worker_ids = [
                        item.get("metadata", {}).get("request_id")
                        for item in worker_event_rows
                        if isinstance(item.get("metadata"), Mapping)
                        and item["metadata"].get("phase") == "submitted"
                        and isinstance(item["metadata"].get("request_id"), str)
                        and item["metadata"].get("request_id") not in expected_worker_ids
                    ]
                    dispatch_epochs = {
                        item.get("worker_generation") for item in solve_save_dispatches
                        if type(item.get("worker_generation")) is int
                    }
                    worker_epoch = next(iter(dispatch_epochs)) if len(dispatch_epochs) == 1 else None
                    initial_native_evidence = {
                        "schema": "w21-initial-output-acceptance/v1",
                        "scope": INITIAL_OUTPUT_ACCEPTANCE_SCOPE,
                        "stage_attempt_binding": dict(binding),
                        "stage_run_operation_id": solve_operation_id,
                        "solve_revision": solve_revision,
                        "output_revision": output_revision,
                        "native_output_readback": dict(output_readback),
                        "initial_stage_preflight": {
                            "artifact_id": preflight_artifact_id,
                            "record": dict(preflight_record) if isinstance(preflight_record, Mapping) else None,
                        },
                        "mesh_snapshot_readback": dict(mesh_snapshot_readback),
                        "mesh_snapshot_artifact_record": (
                            dict(mesh_artifact_record) if isinstance(mesh_artifact_record, Mapping) else None
                        ),
                        "solve_save_dispatches": solve_save_dispatches,
                        "job_event_rows": [dict(item) for item in fetched_job_event_rows],
                        "worker_event_rows": [dict(item) for item in worker_event_rows],
                        "worker_job_id": job_id,
                        "worker_epoch": worker_epoch,
                        "worker_event_collection": dict(worker_event_collection),
                        "worker_auxiliary_requests": [
                            {"worker_request_id": request_id} for request_id in auxiliary_worker_ids
                        ],
                        "managed_internal_action_plan": list(internal_action_plan)
                            if isinstance(internal_action_plan, list) else None,
                        "internal_read_cap": preflight_record.get("internal_read_cap")
                            if isinstance(preflight_record, Mapping) else None,
                        "internal_read_count": internal_read_count,
                        "raw_worker_rpc_count": len(submitted_rpc_ids),
                        "saved_artifact": dict(artifact),
                        "saved_artifact_observed_sha256": artifact_sha256,
                    }
                    # Make the evidence object match its durable JSON form before
                    # validating, persisting, and returning it. In particular,
                    # integer keys in inner_indices_by_outer become JSON strings.
                    initial_native_evidence = json.loads(canonical_json(initial_native_evidence))
                    initial_acceptance_valid, initial_acceptance_missing = validate_initial_output_acceptance(
                        initial_native_evidence, binding=binding, stage=stage,
                        stage_run_operation_id=solve_operation_id,
                        solve_revision=solve_revision, output_revision=output_revision,
                        observed_artifact_sha256=artifact_sha256,
                    )
                    if initial_acceptance_valid:
                        try:
                            current = self.store.update_stage_attempt(
                                project_id, model_ref, attempt["attempt_id"],
                                expected_version=current["version"],
                                status="RUNNING", engine_dispatched=True,
                                execution_status="RUNNING", acceptance_status="NOT_EVALUATED",
                                evidence=[*current["evidence"], output_evidence, {
                                    "kind": "saved-stage-artifact", **artifact,
                                    "model_revision": save_revision,
                                }],
                                result={"solve": "SUCCEEDED", "output_readback": "VERIFIED",
                                        "saved_artifact": artifact, "acceptance": "PENDING_INITIAL_OUTPUT_VALIDATION"},
                            )
                            accepted_attempt = self.store.finalize_initial_stage_output_acceptance(
                                project_id, model_ref, attempt["attempt_id"],
                                expected_version=current["version"],
                                native_evidence=initial_native_evidence,
                                result={
                                    "solve": "SUCCEEDED", "output_readback": "VERIFIED",
                                    "saved_artifact": artifact,
                                    "acceptance": "INITIAL_OUTPUT_ACCEPTED",
                                    "acceptance_scope": INITIAL_OUTPUT_ACCEPTANCE_SCOPE,
                                },
                            )
                        except StagePlanStoreConflict as exc:
                            raise ExecutionContractError(
                                exc.code, str(exc), stage="post_dispatch",
                            ) from exc
                        accepted_result = {
                            "success": True,
                            "data": {
                                "stage_id": accepted_attempt["stage_id"],
                                "attempt": accepted_attempt,
                                "execution_status": "SOLVE_SUCCEEDED",
                                "acceptance_status": "INITIAL_OUTPUT_ACCEPTED",
                                "acceptance_scope": INITIAL_OUTPUT_ACCEPTANCE_SCOPE,
                                "initial_output_acceptance": {
                                    "status": "PASS",
                                    "scope": INITIAL_OUTPUT_ACCEPTANCE_SCOPE,
                                    "attempt_id": accepted_attempt["attempt_id"],
                                    "output_tuple": output_readback.get("output_tuple"),
                                    "saved_artifact": artifact,
                                    "native_evidence": initial_native_evidence,
                                },
                                "output_readback_status": "VERIFIED",
                                "internal_read_count": internal_read_count,
                                "raw_worker_rpc_count": len(submitted_rpc_ids),
                                "saved_artifact": artifact,
                                "engine_dispatched": True,
                            },
                            "execution": {
                                "project_id": project_id, "session_id": session_id,
                                "model_ref": model_ref, "revision": save_revision,
                                "engine_dispatched": True,
                            },
                        }
                        return self._finish(record, accepted_result, "SUCCEEDED")
                    # Preserve the final rejection reasons on the same durable
                    # evidence row returned with the partial attempt. The
                    # initial readback list above predates this native
                    # acceptance decision, so merge without duplicate reasons.
                    output_missing = list(dict.fromkeys(
                        [*output_missing, *initial_acceptance_missing]
                    ))
                    output_evidence["missing"] = list(output_missing)
                attempt = self.store.update_stage_attempt(
                    project_id, model_ref, attempt["attempt_id"], expected_version=current["version"],
                    status="SUCCEEDED_PARTIAL", engine_dispatched=True,
                    execution_status="SOLVE_SUCCEEDED", acceptance_status="PARTIAL",
                    evidence=[*current["evidence"], output_evidence, {
                        "kind": "saved-stage-artifact", **artifact, "model_revision": final_revision,
                    }],
                    result={
                        "solve": "SUCCEEDED", "output_readback": "VERIFIED" if output_valid else "UNVERIFIED",
                        "checks_status": "PASS" if output_valid and checks_passed else
                                        "FAIL" if output_valid else "UNVERIFIED",
                        "output_missing": output_missing, "saved_artifact": artifact,
                        "acceptance": "PARTIAL", "acceptance_reason": "scientific stage acceptance remains unverified",
                    },
                )
                result = self._error(
                    "STAGE_ACCEPTANCE_UNVERIFIED",
                    "the stage solve and saved artifact are recorded, but this route does not certify scientific acceptance",
                    data={
                        "stage_id": attempt["stage_id"], "attempt": attempt,
                        "execution_status": "SOLVE_SUCCEEDED", "acceptance_status": "PARTIAL",
                        "output_readback_status": "VERIFIED" if output_valid else "UNVERIFIED",
                        "checks_status": "PASS" if output_valid and checks_passed else
                                         "FAIL" if output_valid else "UNVERIFIED",
                        "output_missing": output_missing, "saved_artifact": artifact,
                        "engine_dispatched": True,
                    },
                    engine_dispatched=True, safe_retry=False,
                )
                result["execution"] = {
                    "project_id": project_id, "session_id": session_id, "model_ref": model_ref,
                    "revision": final_revision, "engine_dispatched": True,
                }
                return self._finish(record, result, "FAILED")
        except Exception as exc:
            try:
                return unknown_result(exc)
            except (StagePlanStoreConflict, ExecutionContractError) as reporting_exc:
                raise _StageUnknownReportingFailure("stage UNKNOWN reporting failed") from reporting_exc

    def _dispatch_experiment_durable_read(
        self, operation: str, arguments: dict[str, Any], execution: dict[str, Any],
    ) -> dict[str, Any]:
        """Read project-owned W21 experiment records without Worker or queue access."""
        from . import _g2_registry

        entry = _g2_registry.validate_call(operation, arguments)
        if entry.effect.upper() != "READ" or entry.scope != "project":
            raise ExecutionContractError("UNSUPPORTED_OPERATION", "experiment durable read has an unexpected catalog scope")
        project_id = arguments.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("INVALID_REQUEST", "project_id is required")
        if execution.get("project_id") not in (None, project_id):
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "experiment project_id differs from the execution envelope")
        experiment_id = arguments.get("experiment_id")
        case_id = arguments.get("case_id") if operation == "experiment.case_result" else None
        if not isinstance(experiment_id, str) or not experiment_id:
            raise ExecutionContractError("INVALID_REQUEST", "experiment_id is required")
        if operation == "experiment.case_result" and (not isinstance(case_id, str) or not case_id):
            raise ExecutionContractError("INVALID_REQUEST", "case_id is required")

        # Authorize the caller's declared project before any artifact lookup;
        # foreign IDs and absent IDs therefore share the same response.
        authorized_project = self.project_authority.authorize_operation(project_id, "inspect")
        project_workspace = authorized_project.get("workspace")
        if not isinstance(project_workspace, str) or not project_workspace:
            raise ExecutionContractError("PROJECT_STATE_UNKNOWN", "authorized project workspace is unavailable")
        snapshot = self.store.read_experiment_snapshot(project_id, experiment_id, case_id=case_id)
        design = snapshot.get("design")
        if not isinstance(design, dict):
            raise ExecutionContractError("EXPERIMENT_NOT_FOUND", "experiment was not found")

        design_project = design.get("project_id")
        if design_project is not None and design_project != project_id:
            raise ExecutionContractError("EXPERIMENT_NOT_FOUND", "experiment was not found")
        if (type(design.get("schema_version")) is not int or design.get("schema_version") != 1
                or design.get("kind") != "w21experiment"
                or design.get("experiment_id") != experiment_id
                or not isinstance(design.get("sha256"), str)
                or design.get("sha256") != self._experiment_record_sha256(design)
                or not isinstance(design.get("definition"), dict)
                or design.get("definition_sha256") != hashlib.sha256(
                    json.dumps(design["definition"], sort_keys=True, allow_nan=False).encode("utf-8")
                ).hexdigest()):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment design failed identity or integrity validation")
        if (not snapshot.get("metric_version_snapshot_valid")
                or design.get("metric_definition_snapshots", []) != snapshot.get("metric_definition_versions")):
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment metric version snapshot failed project/version validation")

        producer_id = design.get("producer")
        producer = snapshot.get("operations", {}).get(producer_id) if isinstance(producer_id, str) else None
        producer_operation, producer_arguments = (
            self._experiment_producer_arguments(producer) if isinstance(producer, Mapping) else (None, None)
        )
        if (not isinstance(producer, dict) or producer_operation != "experiment.design"
                or not isinstance(producer_arguments, Mapping)
                or not self._experiment_operation_project(producer, project_id)
                or producer_arguments.get("definition") != design["definition"]):
            # When the record itself omitted project_id, do not infer that it
            # belongs to the caller merely because its opaque id was supplied.
            raise ExecutionContractError("EXPERIMENT_NOT_FOUND", "experiment was not found")
        design_status = self._experiment_operation_status(producer)
        if design_status != "SUCCEEDED":
            design_status = "UNKNOWN"

        planned_case_ids = snapshot.get("planned_case_ids")
        design_cases = design.get("cases")
        planned_cases = self._planned_experiment_cases(
            design_cases, planned_case_ids, design["definition"],
        )
        if planned_cases is None:
            raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment case index is malformed")

        run = snapshot.get("run")
        run_producer: dict[str, Any] | None = None
        run_status = "NOT_RUN"
        run_case_rows: dict[str, dict[str, Any]] = {}
        run_id = None
        if run is not None:
            if (not isinstance(run, dict) or type(run.get("schema_version")) is not int
                    or run.get("schema_version") != 1
                    or run.get("kind") != "w21experiment_run"
                    or run.get("experiment_id") != experiment_id
                    or run.get("design_sha256") != design.get("sha256")
                    or not isinstance(run.get("run_id"), str) or not run["run_id"]
                    or not isinstance(run.get("sha256"), str)
                    or run.get("sha256") != self._experiment_record_sha256(run)):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment run failed identity or integrity validation")
            if run.get("project_id") is not None and run.get("project_id") != project_id:
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment run project binding is inconsistent")
            run_id = run["run_id"]
            run_producer_id = run.get("producer")
            run_producer = snapshot.get("operations", {}).get(run_producer_id) if isinstance(run_producer_id, str) else None
            run_producer_operation, run_producer_arguments = (
                self._experiment_producer_arguments(run_producer)
                if isinstance(run_producer, Mapping) else (None, None)
            )
            if (not isinstance(run_producer, dict) or run_producer_operation != "experiment.run"
                    or not isinstance(run_producer_arguments, Mapping)
                    or not self._experiment_operation_project(run_producer, project_id)
                    or run_producer_arguments.get("experiment_id") != experiment_id):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment run producer binding is inconsistent")
            if (design.get("model_ref") is not None and run.get("model_ref") != design.get("model_ref")):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment model lineage is inconsistent")
            run_case_rows = self._experiment_case_rows(run, planned_cases)
            if run_case_rows is None or not set(run_case_rows).issubset(set(planned_case_ids)):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable experiment run case index is malformed")
            run_status = self._experiment_operation_status(run_producer)
            if run_status == "SUCCEEDED":
                declared = run.get("status")
                if declared not in {"COMPLETE", "PARTIAL", "FAILED", "EXECUTION_STATE_UNKNOWN"}:
                    run_status = "UNKNOWN"
                elif declared == "EXECUTION_STATE_UNKNOWN":
                    run_status = "UNKNOWN"
                else:
                    run_status = declared
            elif run_status == "FAILED":
                # The durable producer job is authoritative if a callback
                # failed before it could replace the initial RUNNING artifact.
                run_status = "FAILED"
            elif run_status in {"QUEUED", "RUNNING"}:
                declared = run.get("status")
                run_status = declared if declared == "RUNNING" else "UNKNOWN"

        # A queued experiment.run has no run artifact until its callback claims
        # the immutable single-run key.  Observe only operations whose exact
        # project and experiment arguments are both durably attributable.
        matching_run_attempts: list[dict[str, Any]] = []
        ambiguous_run_attempt = False
        if run is None:
            candidates = snapshot.get("run_operations", [])
            if not isinstance(candidates, list):
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable run-attempt snapshot is malformed")
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                candidate_operation, args = self._experiment_producer_arguments(candidate)
                metadata = candidate.get("metadata")
                if candidate_operation != "experiment.run" or not isinstance(args, Mapping) or args.get("experiment_id") != experiment_id:
                    continue
                if not self._experiment_operation_project(candidate, project_id):
                    metadata_project_claims = []
                    for source in (metadata, metadata.get("execution") if isinstance(metadata, Mapping) else None,
                                   args, candidate.get("job_metadata")):
                        if isinstance(source, Mapping) and "project_id" in source:
                            metadata_project_claims.append(source.get("project_id"))
                    if (candidate.get("operation") in {"registry_call", "operation_call"}
                            and isinstance(metadata, Mapping) and isinstance(metadata.get("arguments"), Mapping)
                            and "project_id" in metadata["arguments"].get("arguments", {})):
                        metadata_project_claims.append(metadata["arguments"]["arguments"].get("project_id"))
                    if not metadata_project_claims:
                        ambiguous_run_attempt = True
                    continue
                matching_run_attempts.append(candidate)
            if ambiguous_run_attempt:
                run_status = "UNKNOWN"
            elif matching_run_attempts:
                statuses = [self._experiment_operation_status(row) for row in matching_run_attempts]
                if any(status == "UNKNOWN" for status in statuses):
                    run_status = "UNKNOWN"
                elif any(status == "RUNNING" for status in statuses):
                    run_status = "RUNNING"
                elif any(status == "QUEUED" for status in statuses):
                    run_status = "QUEUED"
                elif any(status == "SUCCEEDED" for status in statuses):
                    # A completed producer without the run artifact it should
                    # have durably written is an inconsistent record.
                    run_status = "UNKNOWN"
                else:
                    terminal_statuses = set(statuses)
                    run_status = next(iter(terminal_statuses)) if len(terminal_statuses) == 1 else "UNKNOWN"

        if operation == "experiment.case_result":
            if case_id not in planned_case_ids:
                raise ExecutionContractError("CASE_NOT_FOUND", "case was not found in this experiment")
            case_record = snapshot.get("cases", {}).get(case_id)
            case_data: dict[str, Any] | None = None
            record_source = None
            model_artifact_summary = {"status": "NOT_AVAILABLE", "reason_code": "NO_SAME_WORKER_MODEL_COPY",
                                      "restore_status": "NOT_AVAILABLE"}
            expected_ordinal, planned_parameters = planned_cases[case_id]
            if case_record is not None:
                if (not isinstance(run, dict) or not isinstance(case_record, dict)
                        or case_record.get("kind") != "w21experiment_case"
                        or case_record.get("experiment_id") != experiment_id
                        or case_record.get("run_id") != run_id
                        or case_record.get("producer") != run.get("producer")
                        or case_record.get("sha256") != self._experiment_record_sha256(case_record)
                        or not self._valid_experiment_case_data(
                            case_record.get("case"), case_id, expected_ordinal, planned_parameters,
                        )):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case result failed identity or integrity validation")
                if case_record.get("project_id") is not None and case_record.get("project_id") != project_id:
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case result project binding is inconsistent")
                if (case_record.get("model_ref") is not None and run is not None
                        and case_record.get("model_ref") != run.get("model_ref")):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case model lineage is inconsistent")
                case_data = case_record["case"]
                recorded_by_run = run_case_rows.get(case_id)
                if (recorded_by_run is not None
                        and self._normalized_experiment_case_data(recorded_by_run, expected_ordinal)
                        != self._normalized_experiment_case_data(case_data, expected_ordinal)):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case result disagrees across durable W21 records")
                self._verify_experiment_case_metric_association(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id,
                    case_id=case_id, design=design, run=run, run_producer=run_producer,
                    case_record=case_record, case_data=case_data,
                    expected_ordinal=expected_ordinal, planned_parameters=planned_parameters,
                )
                model_artifact_summary = self._verify_experiment_case_model_artifact(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id, case_id=case_id, design=design, run=run,
                    run_producer=run_producer, case_record=case_record, case_data=case_data,
                    expected_ordinal=expected_ordinal, planned_parameters=planned_parameters,
                )
                record_source = "case_artifact"
            elif case_id in run_case_rows:
                # The finalized run artifact is itself a hash-bound durable
                # result. Older stores may have the aggregate but no per-case
                # row, so preserve and label that compatible representation.
                case_data = run_case_rows[case_id]
                self._verify_experiment_case_metric_association(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id,
                    case_id=case_id, design=design, run=run, run_producer=run_producer,
                    case_record=None, case_data=case_data,
                    expected_ordinal=expected_ordinal, planned_parameters=planned_parameters,
                )
                model_artifact_summary = self._verify_experiment_case_model_artifact(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id, case_id=case_id, design=design, run=run,
                    run_producer=run_producer, case_record=None, case_data=case_data,
                    expected_ordinal=expected_ordinal, planned_parameters=planned_parameters,
                )
                record_source = "run_artifact"
            return {
                "success": True,
                "data": {
                    "project_id": project_id,
                    "experiment_id": experiment_id,
                    "case_id": case_id,
                    "case_ordinal": expected_ordinal,
                    "status": (case_data.get("status") if isinstance(case_data, Mapping)
                               else "UNKNOWN" if run_status == "UNKNOWN"
                               else "NOT_RECORDED"),
                    "run_status": run_status,
                    "result": case_data,
                    "record_source": record_source,
                    "case_model_artifact": model_artifact_summary,
                },
            }

        case_summaries = []
        best_feasible_rows = []
        for case_id in planned_case_ids:
            ordinal, planned_parameters = planned_cases[case_id]
            result_row = snapshot.get("cases", {}).get(case_id)
            case_data = None
            source = None
            if isinstance(result_row, dict):
                if (result_row.get("kind") != "w21experiment_case"
                        or result_row.get("experiment_id") != experiment_id
                        or result_row.get("run_id") != run_id
                        or result_row.get("producer") != (run.get("producer") if isinstance(run, dict) else None)
                        or result_row.get("sha256") != self._experiment_record_sha256(result_row)
                        or not self._valid_experiment_case_data(
                            result_row.get("case"), case_id, ordinal, planned_parameters,
                        )):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case index failed identity or integrity validation")
                if result_row.get("project_id") is not None and result_row.get("project_id") != project_id:
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case project binding is inconsistent")
                if (result_row.get("model_ref") is not None and isinstance(run, dict)
                        and result_row.get("model_ref") != run.get("model_ref")):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable case model lineage is inconsistent")
                case_data = result_row["case"]
                if (case_id in run_case_rows
                        and self._normalized_experiment_case_data(run_case_rows[case_id], ordinal)
                        != self._normalized_experiment_case_data(case_data, ordinal)):
                    raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "case result disagrees across durable W21 records")
                self._verify_experiment_case_metric_association(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id,
                    case_id=case_id, design=design, run=run, run_producer=run_producer,
                    case_record=result_row, case_data=case_data,
                    expected_ordinal=ordinal, planned_parameters=planned_parameters,
                )
                source = "case_artifact"
            elif case_id in run_case_rows:
                case_data = run_case_rows[case_id]
                self._verify_experiment_case_metric_association(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id,
                    case_id=case_id, design=design, run=run, run_producer=run_producer,
                    case_record=None, case_data=case_data,
                    expected_ordinal=ordinal, planned_parameters=planned_parameters,
                )
                source = "run_artifact"
            case_status = (
                case_data.get("status") if isinstance(case_data, Mapping)
                else "UNKNOWN" if run_status == "UNKNOWN"
                else "NOT_RECORDED"
            )
            model_artifact_summary = (
                self._verify_experiment_case_model_artifact(
                    snapshot=snapshot, project_id=project_id, project_workspace=project_workspace,
                    experiment_id=experiment_id, case_id=case_id, design=design, run=run,
                    run_producer=run_producer, case_record=result_row if isinstance(result_row, Mapping) else None,
                    case_data=case_data, expected_ordinal=ordinal, planned_parameters=planned_parameters,
                )
                if isinstance(case_data, Mapping)
                else {"status": "NOT_AVAILABLE", "reason_code": "NO_SAME_WORKER_MODEL_COPY",
                      "restore_status": "NOT_AVAILABLE"}
            )
            case_summaries.append({
                "case_id": case_id,
                "case_ordinal": ordinal,
                "status": case_status,
                "parameters": planned_parameters,
                "record_source": source,
                "failure_reason": self._experiment_failure_summary(case_status, case_data),
                "cache": self._experiment_cache_summary(case_data),
                "case_model_artifact": model_artifact_summary,
            })
            best_feasible_rows.append({
                "case_id": case_id,
                "case_ordinal": ordinal,
                "status": case_status,
                "metric_evaluation": case_data.get("metric_evaluation") if isinstance(case_data, Mapping) else None,
            })

        case_cache_hits = sum(row["cache"]["hit"] is True for row in case_summaries)
        case_cache_misses = sum(row["cache"]["hit"] is False for row in case_summaries)
        cache_unknown = len(case_summaries) - case_cache_hits - case_cache_misses
        if not isinstance(run, dict):
            cache_state = "NOT_RUN" if run_status == "NOT_RUN" else "UNAVAILABLE"
        elif cache_unknown == 0:
            cache_state = "COMPLETE"
        elif case_cache_hits or case_cache_misses:
            cache_state = "PARTIAL"
        else:
            cache_state = "UNAVAILABLE"
        if isinstance(run, dict) and "cache_hits" in run:
            recorded_hits = run.get("cache_hits")
            if type(recorded_hits) is not int or recorded_hits < case_cache_hits:
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable run cache summary is malformed or inconsistent")
            if cache_unknown == 0 and recorded_hits != case_cache_hits:
                raise ExecutionContractError("EXPERIMENT_STATE_UNKNOWN", "durable run cache hit count disagrees with its case records")
        cache_summary = {
            "state": cache_state,
            "hits": case_cache_hits,
            "misses": case_cache_misses,
            "unknown_cases": cache_unknown,
            "total_cases": len(case_summaries),
        }
        failure_states = {"FAILED", "UNKNOWN", "EXECUTION_STATE_UNKNOWN", "CANCELLED", "EXPIRED", "LOST"}
        if run_status not in failure_states:
            run_failure_reason = self._experiment_failure_summary(run_status, None)
        else:
            reported_case_failure = next((row["failure_reason"] for row in case_summaries
                                          if row["failure_reason"]["state"] == "REPORTED"), None)
            if reported_case_failure is not None:
                run_failure_reason = reported_case_failure
            elif isinstance(run, dict):
                run_failure_reason = self._experiment_failure_summary(run_status, run)
            else:
                failed_attempts = [row for row in matching_run_attempts
                                   if self._experiment_operation_status(row) in failure_states]
                if len(failed_attempts) == 1:
                    run_failure_reason = self._experiment_failure_summary(
                        run_status, failed_attempts[0],
                    )
                elif len(failed_attempts) > 1:
                    run_failure_reason = {"state": "AMBIGUOUS", "code": None, "message": None}
                else:
                    run_failure_reason = self._experiment_failure_summary(run_status, None)

        best_feasible = self._experiment_best_feasible_summary(
            design=design,
            planned_case_ids=planned_case_ids,
            case_rows=best_feasible_rows,
            evaluations=snapshot.get("evaluations", {}),
        )

        if run_status == "NOT_RUN" and design_status != "SUCCEEDED":
            overall_status = "UNKNOWN"
        elif run_status == "NOT_RUN":
            overall_status = "DESIGNED"
        else:
            overall_status = run_status
        return {
            "success": True,
            "data": {
                "project_id": project_id,
                "experiment_id": experiment_id,
                "status": overall_status,
                "design_status": design_status,
                "design": {
                    "study": design.get("study"),
                    "sampling_profile": design.get("sampling_profile"),
                    "definition_sha256": design.get("definition_sha256"),
                    "budget": design.get("budget"),
                    "case_count": len(planned_case_ids),
                },
                "run": ({
                    "run_id": run_id,
                    "status": run_status,
                    "completion_status": run.get("completion_status"),
                    "effective_budget": run.get("effective_budget"),
                    "budget": run.get("budget"),
                    "recorded_case_count": len(run_case_rows),
                    "failure_reason": run_failure_reason,
                    "cache_summary": cache_summary,
                } if isinstance(run, dict) else {
                    "status": run_status,
                    "attempt_count": len(matching_run_attempts),
                    "failure_reason": run_failure_reason,
                    "cache_summary": cache_summary,
                }),
                "cases": case_summaries,
                "best_feasible": best_feasible,
                "result_scope": "durable snapshot only; no current ModelRef validation, Worker RPC, or engine-queue admission",
            },
        }

    def _dispatch_desktop_control(self, operation: str, arguments: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        """Validate catalog shape, then use the durable Desktop coordinator."""
        from . import _g2_registry

        routed = dict(arguments)
        for field in ("project_id", "idempotency_key", "request_id"):
            if operation == "desktop.status" and field == "idempotency_key":
                continue
            if field not in execution:
                continue
            if (field in routed and routed[field] != execution[field]
                    and not (field == "request_id" and routed[field] == "")):
                raise ExecutionContractError("INVALID_REQUEST", f"Desktop {field} differs from the execution envelope")
            if field not in routed or (field == "request_id" and routed[field] == ""):
                routed[field] = execution[field]
        _g2_registry.validate_call(
            operation,
            routed,
            allow_coordinator_only=True,
        )
        frozen = json.dumps(routed, sort_keys=True, allow_nan=False)
        semantic = {k: v for k, v in routed.items() if k not in {"request_id", "idempotency_key"}}
        scope = {"operation": operation, "arguments_json": frozen,
                 "hash": canonical_request_hash(operation, semantic, None, None, project_id=routed["project_id"])}
        token = self._desktop_request_scope.set(scope)
        try:
            try:
                result = self.desktop.dispatch(operation, routed)
            except Exception as exc:
                # Coordinator terminal persistence can itself fail after load.
                # Keep authoritative parent status distinct from target readiness.
                if operation != "desktop.migrate_standalone" or not scope.get("attempt"):
                    raise
                attempt, capture, record = scope["attempt"], scope["capture"], scope["record"]
                self.session_scheduler.submit(capture["runtime"], self._desktop_freeze_owned_attempt,
                                              capture, record, attempt, exc).result()
                try:
                    parent = self.store.get_operation(record["operation_id"])
                    status = parent.get("status") if parent else "UNOBSERVED"
                except Exception:
                    status = "UNOBSERVED"
                return self._desktop_non_ready_result(None, str(exc), status, attempt)
            if operation == "desktop.migrate_standalone":
                try:
                    return self._desktop_finish_attempt(result, scope)
                except Exception as exc:
                    return self._desktop_non_ready_result(result, str(exc), "UNOBSERVED")
            return result
        finally:
            self._desktop_request_scope.reset(token)

    def _authorize_desktop(self, project_id: str, permission: str) -> bool:
        """Map catalog Desktop permissions to host-owned capability grants."""
        if not isinstance(project_id, str) or not project_id:
            return False
        service = self.backend.service
        if permission == "READ" and service is None:
            # The control endpoint is same-user, loopback-only, and bearer
            # authenticated. A read-only platform status query does not need a
            # COMSOL session; connected sessions still use the ledger grant.
            return True
        if service is None:
            return False
        permissions = getattr(getattr(service, "ledger", None), "permissions", None)
        if not isinstance(permissions, set):
            return False
        required = {"READ": "inspect", "PROJECT_WRITE": "project_write",
                    "HOST_CONTROL": "host_control", "TRUSTED_CODE": "trusted_code"}.get(permission)
        return required is not None and required in permissions

    def _desktop_parent_claim(self, context, *, migration=False):
        if context is None:
            raise DesktopOperationError("OWNER_UNVERIFIED", "store-issued Desktop claim is required", safe_retry=False)
        record = self.store.get_operation(context.operation_id)
        job = self.store.operation_job(context.operation_id)
        if (not isinstance(record, Mapping) or not isinstance(job, Mapping)
                or record.get("status") != "RUNNING" or job.get("status") != "RUNNING"
                or job.get("job_id") != context.job_id or job.get("operation_id") != context.operation_id
                or any(record.get(k) != getattr(context, k) for k in
                       ("operation_id", "operation", "request_id", "idempotency_key", "request_hash"))
                or record.get("metadata", {}).get("project_id") != context.project_id):
            raise DesktopOperationError("OWNER_UNVERIFIED", "exact Desktop operation/job claim is not active", safe_retry=False)
        record = {**record, "job_id": job["job_id"]}
        if migration:
            scope = self._desktop_request_scope.get()
            if (scope is None or context.operation != "desktop.migrate_standalone"
                    or scope["hash"] != context.request_hash or scope["operation"] != context.operation):
                raise DesktopOperationError("OWNER_UNVERIFIED", "no matching private migration request scope", safe_retry=False)
            with self.desktop._operation_lock:
                if context.operation_id not in self.desktop._active_operations:
                    raise DesktopOperationError("OWNER_UNVERIFIED", "migration is not locally owned", safe_retry=False)
        return record

    def _desktop_capture_backend(self, project_id, session_id, *, load=False):
        try:
            runtime = self.session_registry.get(project_id, session_id)
        except SessionContextMissing:
            runtime = None
        if runtime is None:
            # Only an explicit original default READ may use the legacy lane.
            backend = self._default_backend
            service = backend.service
            if (load or (project_id, session_id) in self._session_backends
                    or self.session_lifecycle.get(project_id, session_id) is not None
                    or service is None or service.ledger.session_id != session_id):
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "existing registered target is required", safe_retry=False)
            return {"runtime": None, "backend": backend, "service": service,
                    "worker": backend.worker, "project": project_id, "session": session_id,
                    "server": service.ledger.server_instance_id, "endpoint": backend.endpoint_key}
        backend, service, worker = runtime.backend, runtime.service, runtime.worker
        capture = {"runtime": runtime, "backend": backend, "service": service, "worker": worker,
                   "client": runtime.client, "project": project_id, "session": session_id,
                   "epoch": runtime.worker_epoch, "instance": runtime.worker_instance_id,
                   "server": getattr(getattr(service, "ledger", None), "server_instance_id", None),
                   "endpoint": getattr(backend, "endpoint_key", None)}
        with self.session_registry._lock:
            capture["selected_pointers"] = [(ctx, ctx.current_model, ctx.current_model_origin, ctx.current_model_path)
                    for ctx in self.session_registry._contexts.values()]
        from . import _server
        capture["legacy_pointer"] = (_server._current_model, _server._current_model_origin, _server._current_model_path)
        self._desktop_recheck_backend(capture)
        return capture

    @staticmethod
    def _desktop_check_pointers(capture):
        from . import _server
        pointers = capture.get("selected_pointers") or []
        legacy = capture.get("legacy_pointer")
        if (any(ctx.current_model is not ptr or ctx.current_model_origin != origin or ctx.current_model_path != path
                for ctx, ptr, origin, path in pointers)
                or (legacy is not None and (legacy[0] is not _server._current_model
                    or legacy[1:] != (_server._current_model_origin, _server._current_model_path)))):
            raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "managed selected pointer changed", safe_retry=False)

    def _desktop_recheck_backend(self, capture, *, health=False):
        runtime, backend, service = capture["runtime"], capture["backend"], capture["service"]
        if runtime is None:
            if (backend is not self._default_backend or backend.service is not service
                    or service is None or service.ledger.session_id != capture["session"]
                    or service.ledger.server_instance_id != capture["server"]
                    or backend.endpoint_key != capture["endpoint"]):
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "legacy read binding changed", safe_retry=False)
            return
        key = (capture["project"], capture["session"])
        try:
            registered = self.session_registry.get(*key)
            lifecycle = self.session_lifecycle.get(*key)
        except Exception as exc:
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "registered binding is unavailable", safe_retry=False) from exc
        identity = getattr(backend, "worker_identity", None)
        if (registered is not runtime or runtime.backend is not backend or runtime.service is not service
                or runtime.worker is not capture["worker"] or runtime.client is not capture["client"]
                or backend is None or service is None or capture["worker"] is None or capture["client"] is None
                or self._session_backends.get(key) is not backend
                or self._session_worker_handles.get(key) is not capture["worker"]
                or backend.worker is not capture["worker"] or backend.service is not service
                or runtime.worker_epoch != capture["epoch"] or runtime.worker_instance_id != capture["instance"]
                or runtime.client_retired or not runtime.client_connected
                or runtime.project_root.resolve() != backend.project_root.resolve()
                or service.ledger.session_id != capture["session"] or service.ledger.server_instance_id != capture["server"]
                or backend.endpoint_key != capture["endpoint"]
                or not isinstance(identity, Mapping)
                or identity.get("worker_instance_id") != capture["instance"]
                or identity.get("connection_epoch") != capture["epoch"]
                or identity.get("server_instance_id") != capture["server"]
                or not isinstance(lifecycle, Mapping) or lifecycle.get("state") != "CONNECTED"
                or lifecycle.get("client_state") != "CONNECTED"
                or lifecycle.get("worker_instance_id") != capture["instance"]
                or lifecycle.get("worker_epoch") != capture["epoch"]
                or lifecycle.get("server_instance_id") != capture["server"]):
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "captured registered Worker binding changed or is unknown", safe_retry=False)
        if health:
            observed = capture["worker"].health()
            if (not isinstance(observed, Mapping) or observed.get("connected") is not True
                    or observed.get("instance_id") != capture["instance"]
                    or observed.get("generation") != capture["epoch"]
                    or observed.get("server") != capture["endpoint"]):
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "actual existing Worker health differs", safe_retry=False)

    def _desktop_attempt_rows(self, project):
        offset = 0
        while True:
            page = self.store.list_jobs(offset=offset, limit=100, project_id=project)
            for job in page:
                attempt = job.get("metadata", {}).get("desktop_copy_load")
                if isinstance(attempt, Mapping):
                    yield job, attempt
            offset += len(page)
            if not page or offset >= page.total:
                break

    def _desktop_save_attempt(self, record, attempt):
        job = self.store.job(record["job_id"])
        if not job or job.get("operation_id") != record["operation_id"]:
            raise DesktopOperationError("OWNER_UNVERIFIED", "attempt parent job disappeared", safe_retry=False)
        self.store.update_job(record["job_id"], job["status"], {"desktop_copy_load": json.loads(json.dumps(attempt))})
        if self.store.job(record["job_id"]).get("metadata", {}).get("desktop_copy_load") != attempt:
            raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "attempt persistence readback disagrees", safe_retry=False)

    def _desktop_file_witness(self, project, path):
        from ._artifact_store import ArtifactStore
        workspace = self.project_authority.authorize_operation(project, "project_write")["workspace"]
        actual = ArtifactStore(Path(workspace)).resolve_safe_path(str(path), allow_overwrite=True)
        if not Path(path).is_absolute() or actual != Path(path) or actual.is_symlink() or not actual.is_file():
            raise DesktopOperationError("SAVE_COPY_UNVERIFIED", "copy must be an exact confined regular file", safe_retry=False)
        st = actual.stat(follow_symlinks=False)
        return {"path": str(actual), "size": st.st_size, "sha256": hashlib.sha256(actual.read_bytes()).hexdigest(),
                "dev": st.st_dev, "ino": st.st_ino, "mtime_ns": st.st_mtime_ns}

    def _desktop_owned_ref_guard(self, capture, raw_ref=None, operation=None, *, ignore_parent=None):
        # Durable attempt state is independent of a possibly stale clean revision row.
        attempts = [a for _j, a in self._desktop_attempt_rows(capture["project"])]
        attempts += list(self._desktop_unpersisted_attempts.values())
        for a in attempts:
            if a.get("session") != capture["session"] or a.get("parent_id") == ignore_parent:
                continue
            if a.get("state") == "READY":
                continue
            tag = (a.get("model_ref") or {}).get("model_tag") or a.get("planned_tag")
            # The registered receiver server is authoritative. A forged server
            # or generation in a ref must not reach legacy tag selection first.
            target = (isinstance(raw_ref, Mapping) and capture["server"] == a.get("server")
                      and raw_ref.get("model_tag") == tag)
            unbound_selection = operation in {"model_load", "model.load", "model_adopt", "model.adopt", "load_visible_main_model", "load_current_main_model"}
            if (raw_ref is None and operation is None) or target or unbound_selection:
                raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "owned copy-load attempt is unresolved; no alias, adoption or new-key retry", safe_retry=False)

    def _desktop_ref_readiness(self, capture, attempt, *, provisional=False):
        from ._execution_contract import model_ref_from_mapping
        self._desktop_recheck_backend(capture, health=True)
        self._desktop_check_pointers(capture)
        ref = model_ref_from_mapping(attempt["model_ref"])
        service, backend = capture["service"], capture["backend"]
        state = service.ledger._state_for(ref)
        key = backend._model_project_key(ref.as_dict())
        row = self.store.get_metadata("revisions", key)
        session = self.store.get_metadata("sessions", ref.session_id) or {}
        saved = session.get("models", {}).get(ref.model_tag)
        identity = session.get("worker_identity") or {}
        active = attempt["parent_id"] if provisional else None
        if (ref.session_id != capture["session"] or ref.server_instance_id != capture["server"]
                or state.dirty or state.active_operation_id != active or state.revision != attempt["revision"]
                or state.fingerprint != attempt["fingerprint"] or not state.fingerprint
                or service.ledger.model_ownership.get(ref.model_tag) != "mcp_owned"
                or backend.model_project_binding(ref.as_dict()) != {"attribution": "PROJECT_BOUND", "project_id": capture["project"]}
                or not isinstance(row, Mapping) or row.get("model_ref") != ref.as_dict()
                or row.get("dirty") is not False or row.get("active_operation_id") != active
                or row.get("revision") != state.revision or row.get("fingerprint") != state.fingerprint
                or not isinstance(saved, Mapping) or saved.get("ref") != ref.as_dict()
                or saved.get("dirty") is not False or saved.get("active_operation_id") != active
                or saved.get("ownership") != "mcp_owned" or saved.get("retired") is not False
                or saved.get("revision") != state.revision or saved.get("fingerprint") != state.fingerprint
                or session.get("server_instance_id") != capture["server"]
                or identity.get("server_instance_id") != capture["server"]
                or identity.get("worker_instance_id") != capture["instance"]
                or identity.get("connection_epoch") != capture["epoch"]):
            raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "exact owned target readiness is not established", safe_retry=False)
        return state

    def _desktop_freeze_owned_attempt(self, capture, record, attempt, cause):
        errors = list(attempt.get("secondary_errors") or [])
        observed = {"type": type(cause).__name__, "message": str(cause)}
        if attempt.get("cause"):
            errors.append({"stage": "subsequent_tail", **observed})
        else:
            attempt["cause"] = observed
        attempt.update(state="NON_READY", durable_guard="UNVERIFIED")
        ledger = capture["service"].ledger
        tag = attempt.get("planned_tag")
        state = ledger._models.get(tag) if tag else None
        if (state is not None and state.ref.as_dict() == attempt.get("model_ref")
                and (ledger.model_ownership.get(tag) == "mcp_owned"
                     or attempt.get("actual_owned_tag_verified") is True)):
            state.dirty, state.fingerprint, state.active_operation_id = True, None, record["operation_id"]
        try:
            self._desktop_recheck_backend(capture)
            capture["backend"].persist()
        except Exception as exc:
            errors.append({"stage": "fence_persist", "type": type(exc).__name__, "message": str(exc)})
        try:
            # Even when revision persistence fails, the separate admitted attempt guards writes/restart.
            attempt["secondary_errors"] = errors
            self._desktop_save_attempt(record, attempt)
            attempt["durable_guard"] = "ATTEMPT_NON_READY_RECORDED"
            self._desktop_save_attempt(record, attempt)
        except Exception as exc:
            errors.append({"stage": "attempt_persist", "type": type(exc).__name__, "message": str(exc)})
            self._desktop_unpersisted_attempts[record["operation_id"]] = json.loads(json.dumps(attempt))
        attempt["secondary_errors"] = errors

    def _desktop_queued_load_copy(self, arguments, parent, capture, scope, witness):
        from ._execution_contract import model_ref_from_mapping
        self._desktop_recheck_backend(capture, health=True)
        self._desktop_parent_claim(parent)
        original = json.loads(scope["arguments_json"])
        if (scope["hash"] != parent.request_hash or scope["operation"] != parent.operation
                or arguments.get("project_id") != parent.project_id
                or arguments.get("target_session_id") != capture["session"]
                or arguments.get("target_session_id") != original.get("target_session_id")
                or arguments.get("load_mode") != "save_copy"
                or arguments.get("model_path") != witness["path"]
                or arguments.get("source_sha256") != witness["sha256"]):
            raise DesktopOperationError("OWNER_UNVERIFIED", "queued load provenance differs from exact parent request", safe_retry=False)
        with self.desktop._operation_lock:
            if parent.operation_id not in self.desktop._active_operations:
                raise DesktopOperationError("OWNER_UNVERIFIED", "queued migration owner disappeared", safe_retry=False)
        self._desktop_owned_ref_guard(capture, ignore_parent=parent.operation_id)
        if self._desktop_file_witness(parent.project_id, arguments["model_path"]) != witness:
            raise DesktopOperationError("SAVE_COPY_UNVERIFIED", "copy changed while queued", safe_retry=False)
        backend, service, client = capture["backend"], capture["service"], capture["client"]
        record = {**self.store.get_operation(parent.operation_id), "job_id": parent.job_id}
        attempt = {"parent_id": parent.operation_id, "job_id": parent.job_id, "request_hash": parent.request_hash,
                   "project": parent.project_id, "session": capture["session"], "server": capture["server"],
                   "worker_instance": capture["instance"], "epoch": capture["epoch"], "copy": witness,
                   "state": "ADMITTED", "planned_tag": None, "model_ref": None}
        self._desktop_save_attempt(record, attempt)
        scope["attempt"], scope["capture"], scope["record"] = attempt, capture, record
        pre_models = dict(service.ledger._models)
        try:
            with backend.context(parent.operation_id, self._session_worker_event_callback(record)):
                before = client.tags()
                if not isinstance(before, (list, tuple)) or any(not isinstance(t, str) or not t for t in before) or len(set(before)) != len(before):
                    raise ValueError("native tag inventory is malformed")
                tag = client.uniquetag("w25copy")
                if not isinstance(tag, str) or not tag or tag in before or tag in service.ledger._models or tag in service.ledger._generations or tag in capture["runtime"].owned_model_tags:
                    raise ValueError("unique tag is not actual fresh")
                persisted = self.store.get_metadata("sessions", capture["session"]) or {}
                if tag in persisted.get("models", {}) or any((row.get("model_ref") or {}).get("model_tag") == tag
                        and (row.get("model_ref") or {}).get("server_instance_id") == capture["server"]
                        for row in self.store.list_metadata("revisions")):
                    raise ValueError("unique tag has a persisted prior identity")
                attempt.update(planned_tag=tag, state="LOADING", native_tags_before=list(before))
                self._desktop_save_attempt(record, attempt)
                loaded = client.load(witness["path"], tag=tag)
                returned = loaded.java.tag()
                after = client.tags()
                attempt["returned_tag"], attempt["native_tags_after"] = returned, list(after)
                if returned != tag or len(set(after)) != len(after) or set(after) != set(before) | {tag}:
                    raise ValueError("returned tag or exact native delta differs")
                attempt["actual_owned_tag_verified"] = True
                bound = service.bind_model(tag, ownership="mcp_owned")
                raw = bound.get("execution", {}).get("model_ref")
                ref = model_ref_from_mapping(raw)
                state = service.ledger._state_for(ref)
                if ref.session_id != capture["session"] or ref.server_instance_id != capture["server"] or ref.model_tag != tag or state.dirty or state.revision != 0:
                    raise ValueError("bound identity or initial state differs")
                attempt.update(model_ref=ref.as_dict(), revision=state.revision, fingerprint=state.fingerprint, state="PROVISIONAL")
                state.active_operation_id = parent.operation_id
                backend._bind_model_project(ref.as_dict(), parent.project_id)
                capture["runtime"].owned_model_tags.add(tag)
                backend.persist()
                self._desktop_ref_readiness(capture, attempt, provisional=True)
                self._desktop_save_attempt(record, attempt)
                if self._desktop_file_witness(parent.project_id, witness["path"]) != witness:
                    raise ValueError("copy changed after load")
                self._desktop_check_pointers(capture)
                return {"success": True, "data": {"model_ref": ref.as_dict(), "model_tag": tag,
                        "server_endpoint": capture["endpoint"], "fingerprint": state.fingerprint,
                        "revision": state.revision, "Desktop_model_binding": "UNVERIFIED_BY_MANAGED_INSPECTION_ALONE",
                        "fingerprint_coverage": "UNKNOWN", "cas_guarantee": "NONE"}}
        except Exception as exc:
            # bind_model may have inserted its exact state before inspect/_emit raises.
            tag = attempt.get("planned_tag")
            state = service.ledger._models.get(tag) if tag else None
            if state is not None and tag not in pre_models:
                attempt["model_ref"] = state.ref.as_dict()
            elif attempt.get("actual_owned_tag_verified") and tag not in pre_models:
                ref = service.ledger.bind_model(tag, ownership="mcp_owned", fingerprint=None)
                attempt["model_ref"] = ref.as_dict()
            self._desktop_freeze_owned_attempt(capture, record, attempt, exc)
            raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "copy-load has owned partial or unobserved effects; original cause: " + str(exc), side_effect_started=True, safe_retry=False) from exc

    def _desktop_finish_attempt(self, result, scope):
        attempt, capture, record = scope.get("attempt"), scope.get("capture"), scope.get("record")
        if attempt is None and isinstance(result, Mapping) and isinstance(result.get("data"), Mapping) and result["data"].get("target_model_ref"):
            identifier = result.get("execution", {}).get("operation_id")
            record = self.store.get_operation(identifier) if identifier else None
            job = self.store.operation_job(identifier) if identifier else None
            if record and job:
                record = {**record, "job_id": job["job_id"]}
                attempt = job.get("metadata", {}).get("desktop_copy_load")
                if not isinstance(attempt, Mapping):
                    # This is a new incomplete-readiness observation, not a
                    # reconstruction of the missing original admission record.
                    raw = result["data"]["target_model_ref"]
                    attempt = {"parent_id": identifier, "job_id": job["job_id"], "request_hash": record["request_hash"],
                               "project": record["metadata"]["project_id"], "session": raw["session_id"],
                               "server": raw["server_instance_id"], "planned_tag": raw["model_tag"], "model_ref": raw,
                               "state": "NON_READY", "cause": {"type": "MissingAttemptProvenance", "message": "stored admitted copy-load provenance is absent"},
                               "provenance_scope": "STORED_TERMINAL_TARGET_ONLY_ORIGINAL_ATTEMPT_NOT_RECONSTRUCTED"}
                if attempt:
                    try:
                        capture = self._desktop_capture_backend(record["metadata"]["project_id"], attempt["session"], load=True)
                    except Exception as exc:
                        observed = {"type": type(exc).__name__, "message": str(exc)}
                        attempt = json.loads(json.dumps(attempt))
                        if not attempt.get("cause"):
                            attempt["cause"] = observed
                        else:
                            attempt.setdefault("secondary_errors", []).append({"stage": "replay_capture", **observed})
                        attempt.update(state="NON_READY", durable_guard="UNVERIFIED")
                        try:
                            self._desktop_save_attempt(record, attempt)
                            attempt["durable_guard"] = "ATTEMPT_NON_READY_RECORDED"
                            self._desktop_save_attempt(record, attempt)
                        except Exception as secondary:
                            attempt.setdefault("secondary_errors", []).append({"stage": "replay_attempt_persist", "type": type(secondary).__name__, "message": str(secondary)})
                            self._desktop_unpersisted_attempts[record["operation_id"]] = attempt
                        return self._desktop_non_ready_result(result, str(exc), record.get("status"), attempt)
                    if attempt.get("model_ref") != result["data"]["target_model_ref"]:
                        return self._desktop_non_ready_result(result, "stored exact targetref differs", record.get("status"))
            else:
                return self._desktop_non_ready_result(result, "stored parent operation/job proof is absent",
                                                      record.get("status") if record else "UNOBSERVED")
        if attempt is None:
            return result
        try:
            return self.session_scheduler.submit(capture["runtime"], self._desktop_finalize_owned, result, capture, record, attempt).result()
        except Exception as exc:
            # The callback fences ordinary finalization failures before it releases the
            # session lane. This fallback covers admission/submission failures before it ran.
            if not attempt.pop("_finalization_fenced_in_lane", False):
                self._desktop_freeze_owned_attempt(capture, record, attempt, exc)
            try:
                parent = self.store.get_operation(record["operation_id"])
                parent_status = parent.get("status") if parent else "UNOBSERVED"
            except Exception:
                parent_status = "UNOBSERVED"
            return self._desktop_non_ready_result(result, str(exc), parent_status, attempt)

    def _desktop_finalize_owned(self, result, capture, record, attempt):
        try:
            self._desktop_recheck_backend(capture)
            parent = self.store.get_operation(record["operation_id"])
            job = self.store.operation_job(record["operation_id"])
            if not parent or not job or parent.get("status") != "SUCCEEDED" or job.get("status") != "SUCCEEDED" or result.get("success") is not True:
                raise ValueError("actual parent terminal/witness is not SUCCEEDED")
            if attempt.get("state") == "READY":
                self._desktop_ref_readiness(capture, attempt)
                return result
            if attempt.get("state") != "PROVISIONAL":
                raise ValueError("owned attempt remains non-ready")
            state = self._desktop_ref_readiness(capture, attempt, provisional=True)
            state.active_operation_id = None
            capture["backend"].persist()
            self._desktop_ref_readiness(capture, attempt)
            attempt["state"] = "READY"
            self._desktop_save_attempt(record, attempt)
            return result
        except Exception as exc:
            # READY publication, its readback and any final recheck share this serial
            # callback. Persist NON_READY while the same session lane is still held.
            self._desktop_freeze_owned_attempt(capture, record, attempt, exc)
            attempt["_finalization_fenced_in_lane"] = True
            raise

    @staticmethod
    def _desktop_non_ready_result(original, cause, parent_status, attempt=None):
        return {"success": False, "data": {"target_readiness": "NON_READY", "parent_persisted_status": parent_status,
                "original_parent_result": original, "owned_attempt": attempt},
                "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": cause, "safe_retry": False}}

    def _desktop_engine_queue(self, operation, arguments, model_ref, context):
        from ._execution_contract import model_ref_from_mapping
        if operation == "model.load":
            if context is None or self._desktop_request_scope.get() is None:
                return self._reject_unavailable_desktop_engine_route(operation)
            self._desktop_parent_claim(context, migration=True)
            scope = self._desktop_request_scope.get()
            original = json.loads(scope["arguments_json"])
            if (model_ref is not None or arguments.get("load_mode") != "save_copy"
                    or arguments.get("project_id") != context.project_id
                    or arguments.get("target_session_id") != original.get("target_session_id")
                    or Path(arguments.get("model_path", "")) != Path(original["save_policy"]["destination_path"]).expanduser().resolve()
                    or original["save_policy"].get("mode") != "save_copy" or original["save_policy"].get("overwrite") is not False):
                raise DesktopOperationError("OWNER_UNVERIFIED", "copy-load differs from original migration request", safe_retry=False)
            capture = self._desktop_capture_backend(context.project_id, arguments["target_session_id"], load=True)
            self._desktop_owned_ref_guard(capture, ignore_parent=context.operation_id)
            witness = self._desktop_file_witness(context.project_id, arguments["model_path"])
            if witness["sha256"] != arguments.get("source_sha256"):
                raise DesktopOperationError("SAVE_COPY_UNVERIFIED", "copy SHA differs from Coordinator receipt", safe_retry=False)
            return self.session_scheduler.submit(capture["runtime"], self._desktop_queued_load_copy, dict(arguments), context, capture, scope, witness).result()
        if operation not in {"desktop.binding.resolve", "desktop.binding.inspect",
                             "desktop.binding.label_get", "desktop.binding.label_set"}:
            return self._reject_unavailable_desktop_engine_route(operation)
        if operation == "desktop.binding.resolve":
            try:
                model_ref = model_ref_from_mapping(json.loads(arguments["model_ref_id"]))
            except (ValueError, TypeError, KeyError):
                return self._reject_unavailable_desktop_engine_route(operation)
        if model_ref is None:
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "typed ModelRef is required", safe_retry=True)
        self._desktop_parent_claim(context)
        capture = self._desktop_capture_backend(context.project_id, model_ref.session_id)
        scope = self._desktop_request_scope.get()
        try:
            return self.session_scheduler.submit(capture["runtime"], self._desktop_queued_read, operation, arguments, model_ref, context, capture, scope).result()
        except Exception as exc:
            attempt = scope.get("attempt") if scope is not None else None
            if (context.operation == "desktop.migrate_standalone" and attempt is not None
                    and attempt.get("parent_id") == context.operation_id
                    and attempt.get("model_ref") == model_ref.as_dict()):
                self.session_scheduler.submit(scope["capture"]["runtime"], self._desktop_freeze_owned_attempt,
                                              scope["capture"], scope["record"], attempt, exc).result()
                raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "post-load private inspection failed: " + str(exc),
                                            side_effect_started=True, safe_retry=False) from exc
            raise

    def _desktop_before_model_dispatch(self, operation, execution, arguments):
        context = active_session_context()
        if context is None:
            return
        attempts = [a for _j, a in self._desktop_attempt_rows(context.project_id)
                    if a.get("session") == context.session_id and a.get("state") != "READY"]
        attempts += [a for a in self._desktop_unpersisted_attempts.values() if a.get("session") == context.session_id]
        if not attempts:
            return
        capture = self._desktop_capture_backend(context.project_id, context.session_id, load=True)
        self._desktop_owned_ref_guard(capture, execution.get("model_ref") or arguments.get("model_ref"), operation)

    def _desktop_queued_read(self, operation, arguments, model_ref, context, capture, request_scope):
        self._desktop_recheck_backend(capture, health=capture["runtime"] is not None)
        backend = capture["backend"]
        # A native save/load or Shell provider still needs an approved single-
        # claim substep. Never substitute generic model.load/Java dispatch.
        if operation not in {"desktop.binding.resolve", "desktop.binding.inspect",
                             "desktop.binding.label_get", "desktop.binding.label_set"}:
            return self._reject_unavailable_desktop_engine_route(operation)
        from ._execution_contract import model_ref_from_mapping
        if operation == "desktop.binding.resolve":
            try:
                raw = json.loads(arguments["model_ref_id"])
            except (ValueError, TypeError, KeyError):
                return self._reject_unavailable_desktop_engine_route(operation)
            if not isinstance(raw, dict):
                return self._reject_unavailable_desktop_engine_route(operation)
            model_ref = model_ref_from_mapping(raw)
        if model_ref is None:
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "current typed ModelRef is required", safe_retry=True)
        project_id = arguments.get("project_id")
        if context.project_id != project_id:
            raise DesktopOperationError("PROJECT_IDENTITY_MISMATCH", "Desktop claim project differs", safe_retry=True)
        record = self._desktop_parent_claim(context)
        if (not isinstance(record, Mapping) or record.get("status") != "RUNNING"
                or record.get("idempotency_key") != context.idempotency_key
                or record.get("request_hash") != context.request_hash
                or record.get("request_id") != context.request_id
                or record.get("operation") != context.operation
                or record.get("metadata", {}).get("project_id") != project_id):
            raise DesktopOperationError("OWNER_UNVERIFIED", "Desktop callback has no exact active durable claim", safe_retry=True)
        service = backend.service
        if service is None or not backend.endpoint_key:
            return self._reject_unavailable_desktop_engine_route(operation)
        required_authority = "host_control" if operation == "desktop.binding.label_set" else "inspect"
        self.project_authority.authorize_operation(project_id, required_authority)
        attributed = backend.model_project_binding(model_ref.as_dict())
        if attributed.get("attribution") != "PROJECT_BOUND" or attributed.get("project_id") != project_id:
            raise DesktopOperationError("MODEL_IDENTITY_MISMATCH", "typed model is not attributed to this project", safe_retry=True)
        state = service.ledger._state_for(model_ref)
        same_parent = (context.operation == "desktop.migrate_standalone" and request_scope is not None
                       and request_scope.get("hash") == context.request_hash
                       and (request_scope.get("attempt") or {}).get("state") == "PROVISIONAL"
                       and (request_scope.get("attempt") or {}).get("model_ref") == model_ref.as_dict()
                       and state.active_operation_id == context.operation_id)
        if same_parent:
            with self.desktop._operation_lock:
                same_parent = context.operation_id in self.desktop._active_operations
        if state.dirty or (state.active_operation_id is not None and not same_parent):
            refusal = DesktopOperationError("EXECUTION_STATE_UNKNOWN", "managed model requires reconciliation or has an active operation", safe_retry=False)
            # This guard runs before any engine/Worker dispatch, so the refusal
            # is determinate even though it advertises an unsafe retry.
            refusal.stage = "validation"
            raise refusal
        if operation in {"desktop.binding.label_get", "desktop.binding.label_set"}:
            expected_revision = arguments.get("expected_revision")
            if type(expected_revision) is not int or expected_revision != state.revision:
                raise DesktopOperationError("REVISION_CONFLICT", "active-model label challenge requires the exact current ModelRef revision", safe_retry=True)
            if service.ledger.model_ownership.get(model_ref.model_tag) != "mcp_owned":
                refusal = DesktopOperationError("MODEL_OWNERSHIP_UNVERIFIED", "active-model label challenge is limited to an MCP-owned reversible copy", safe_retry=False)
                # This guard runs before any engine/Worker dispatch, so the refusal
                # is determinate even though it advertises an unsafe retry.
                refusal.stage = "validation"
                raise refusal
            if operation == "desktop.binding.label_set":
                label = arguments.get("label")
                if (set(arguments) != {"project_id", "expected_revision", "label"}
                        or not isinstance(label, str) or not label or len(label) > 96 or "\x00" in label):
                    raise DesktopOperationError("INVALID_REQUEST", "active-model challenge label is malformed", safe_retry=True)
            elif set(arguments) != {"project_id", "expected_revision"}:
                raise DesktopOperationError("INVALID_REQUEST", "label-get route contains unsupported fields", safe_retry=True)
        # inspect_evidence validates epoch and freshly reads the adapter's
        # validated V1 fingerprint components (or reports coverage UNKNOWN)
        # and external counter. It neither creates a Desktop binding nor proves
        # complete model/dirty state preservation or COMSOL atomic CAS.
        with backend.context(context.operation_id, self._session_worker_event_callback(record)):
            evidence = service.inspect_evidence(model_ref)
        if service.ledger._state_for(model_ref).dirty:
            raise DesktopOperationError("EXECUTION_STATE_UNKNOWN", "external model change requires explicit reconciliation", safe_retry=False)
        snapshot = evidence.get("model_snapshot", {})
        actual_ref = evidence.get("execution", {}).get("model_ref")
        if (actual_ref != model_ref.as_dict() or snapshot.get("model_tag") != model_ref.model_tag
                or snapshot.get("server_instance_id") != model_ref.server_instance_id
                or not isinstance(snapshot.get("fingerprint"), str) or not snapshot["fingerprint"]):
            raise DesktopOperationError("MODEL_IDENTITY_MISMATCH", "fresh managed snapshot differs from typed reference", safe_retry=True)
        if operation in {"desktop.binding.label_get", "desktop.binding.label_set"}:
            if backend.worker is None:
                raise DesktopOperationError("WORKER_BINDING_MISMATCH", "active-model label challenge requires the exact persistent Worker", safe_retry=True)
            label = arguments.get("label")
            set_label = operation == "desktop.binding.label_set"
            with backend.context(context.operation_id, self._session_worker_event_callback(record)):
                reply = service.execute_legacy(
                    "api_invoke",
                    lambda _args: self._desktop_label_callback(backend, model_ref, label, set_label=set_label),
                    {"method": "label", "revision": expected_revision, "label": label if set_label else None},
                    model_ref=model_ref,
                    expected_revision=expected_revision if set_label else None,
                    request_id=str(uuid4()),
                    session_id=model_ref.session_id,
                    effect="host_control" if set_label else "inspect",
                )
            if reply.get("success") is not True:
                # A classified non-success envelope can carry the service's own
                # structured UNKNOWN decision: an active or unresolved Worker
                # request, an unobserved post-dispatch state, or an explicitly
                # unsafe retry. That evidence has to reach the caller unchanged.
                # Folding it into the generic binding failure below would
                # advertise a safe retry for engine work whose outcome is not
                # known, and would discard the original code and message.
                reply_exec = reply.get("execution") if isinstance(reply.get("execution"), Mapping) else {}
                reply_data = reply.get("data") if isinstance(reply.get("data"), Mapping) else {}
                reply_error = reply.get("error") if isinstance(reply.get("error"), Mapping) else {}
                # An explicit FAILED envelope that also proves nothing was
                # dispatched is a determinate refusal, not an unresolved state:
                # the service rejected the label operation before any Worker
                # call, so an unsafe retry stays unsafe without fencing the
                # parent job as UNKNOWN.
                reply_determinate_pre_dispatch = (
                    reply_exec.get("status") == "FAILED"
                    and (reply_error.get("stage") == "validation"
                         or reply_data.get("engine_dispatched") is False)
                    and reply_data.get("execution_state_unknown") is not True
                    and reply_error.get("execution_state_unknown") is not True
                    and reply_error.get("code") != "EXECUTION_STATE_UNKNOWN")
                if (reply_exec.get("status") == "UNKNOWN"
                        or reply_data.get("execution_state_unknown") is True
                        or reply_error.get("execution_state_unknown") is True
                        or reply_error.get("code") == "EXECUTION_STATE_UNKNOWN"
                        or (reply_error.get("safe_retry") is False
                            and not reply_determinate_pre_dispatch)):
                    unknown_code = reply_error.get("code")
                    if not isinstance(unknown_code, str) or not unknown_code:
                        unknown_code = "EXECUTION_STATE_UNKNOWN"
                    unknown_message = reply_error.get("message")
                    if not isinstance(unknown_message, str) or not unknown_message:
                        unknown_message = "Worker active-model label operation left an unresolved engine state"
                    raise DesktopOperationError(
                        unknown_code, unknown_message,
                        category=MODEL_BINDING_UNKNOWN, side_effect_started=True, safe_retry=False)
                if reply_determinate_pre_dispatch and reply_error.get("safe_retry") is False:
                    refusal = DesktopOperationError(
                        str(reply_error.get("code") or "MODEL_BINDING_UNKNOWN"),
                        str(reply_error.get("message") or "Worker active-model label operation was refused before dispatch"),
                        category=MODEL_BINDING_UNKNOWN, side_effect_started=False, safe_retry=False)
                    refusal.stage = "validation"
                    raise refusal
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "Worker did not complete the exact active-model label operation", category=MODEL_BINDING_UNKNOWN, side_effect_started=set_label, safe_retry=not set_label)
            response_data = reply.get("data") if isinstance(reply.get("data"), Mapping) else {}
            returned_label = response_data.get("active_model_label")
            if not isinstance(returned_label, str) or (set_label and returned_label != label):
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "Worker active-model label operation lacks exact readback", category=MODEL_BINDING_UNKNOWN, side_effect_started=set_label, safe_retry=not set_label)
            reply_execution = reply.get("execution") if isinstance(reply.get("execution"), Mapping) else {}
            return {"success": True, "data": {
                "model_ref": model_ref.as_dict(), "server_endpoint": backend.endpoint_key,
                "model_tag": model_ref.model_tag, "fingerprint": snapshot["fingerprint"],
                "revision": reply_execution.get("revision", state.revision),
                "active_model_label": returned_label,
                "model_ownership": service.ledger.model_ownership.get(model_ref.model_tag),
                "operation": operation,
            }, "execution": dict(reply_execution)}
        return {"success": True, "data": {
            "model_ref": actual_ref, "server_endpoint": backend.endpoint_key,
            "model_tag": model_ref.model_tag, "fingerprint": snapshot["fingerprint"],
            "revision": evidence["execution"].get("revision"),
            "fingerprint_coverage": snapshot.get("coverage"),
            "cas_guarantee": snapshot.get("cas_guarantee"),
            "Desktop_model_binding": "UNVERIFIED_BY_MANAGED_INSPECTION_ALONE",
        }}

    @staticmethod
    def _desktop_label_callback(backend, model_ref, label, *, set_label):
        """Fixed internal Worker route for one Model.label getter/setter only."""
        model = backend.worker.client().model(model_ref.model_tag)
        if set_label:
            model.label(label)
            readback = model.label()
            if readback != label:
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "Worker Model.label setter did not read back the exact value", side_effect_started=True, safe_retry=False)
        else:
            readback = model.label()
        if not isinstance(readback, str) or not readback:
            raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "Worker Model.label returned no exact string", side_effect_started=set_label, safe_retry=not set_label)
        return {"success": True, "data": {"active_model_label": readback}}

    @staticmethod
    def _reject_unavailable_desktop_engine_route(operation: str) -> dict[str, Any]:
        return {"success": False, "data": {"engine_dispatched": False}, "error": {
            "code": "UNSUPPORTED_CONTROL", "message": f"managed Desktop engine route is unavailable: {operation}",
            "stage": "validation", "safe_retry": True,
        }}

    @staticmethod
    def _resolve_desktop_action(project_id, action):
        raise DesktopOperationError("UNSUPPORTED_CONTROL", "no observed versioned COMSOL action selector profile", safe_retry=True)

    def _resolve_desktop_artifact(self, project_id, artifact_id):
        from ._artifact_store import resolve_registered_artifact, local_artifact_host_identity, local_engine_host_identity
        from ._desktop_service import TrustedSourceArtifact
        project = self.project_authority.authorize_operation(project_id, "trusted_code")
        service = self.backend.service
        if service is None or not self.backend.endpoint_key:
            raise DesktopOperationError("UNSUPPORTED_CONTROL", "no exact managed endpoint for registered source provenance", safe_retry=True)
        record = resolve_registered_artifact(
            project["workspace"], self.store, artifact_id, project_id=project_id,
            current_host_identity=local_artifact_host_identity(),
            current_engine_host_identity=local_engine_host_identity(self.backend.endpoint_key),
            current_server_instance_id=service.ledger.server_instance_id,
            max_size_bytes=512 * 1024,
        )
        registration = self.store.get_metadata("artifacts", artifact_id)
        if (not isinstance(registration, Mapping)
                or registration.get("artifact_id") != record.get("artifact_id")
                or registration.get("sha256") != record.get("sha256")
                or registration.get("size") != record.get("size")
                or registration.get("path") != record.get("relative_path")
                or registration.get("role") != "java-source"
                or registration.get("artifact_type") != "text/x-java-source"):
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "desktop.shell_execute requires a registered java-source artifact", category=BLOCKED_PERMISSION, safe_retry=True)
        from ._artifact_store import _assert_pinned_artifact_stable, _open_pinned_artifact
        path = Path(record["path"])
        handle, before = _open_pinned_artifact(path)
        try:
            if int(before.st_size) != record.get("size") or before.st_size > 512 * 1024:
                raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "registered Java source size changed or exceeds the Desktop bound", category=BLOCKED_PERMISSION, safe_retry=True)
            chunks = []
            count = 0
            while True:
                block = handle.read(64 * 1024)
                if not block:
                    break
                count += len(block)
                if count > 512 * 1024:
                    raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "registered Java source exceeds the Desktop bound", category=BLOCKED_PERMISSION, safe_retry=True)
                chunks.append(block)
            content = b"".join(chunks)
            _assert_pinned_artifact_stable(path, before, os.fstat(handle.fileno()))
        finally:
            handle.close()
        if len(content) != record["size"] or hashlib.sha256(content).hexdigest() != record["sha256"]:
            raise DesktopOperationError("SOURCE_ARTIFACT_UNVERIFIED", "registered Java source bytes failed same-handle SHA-256 readback", category=BLOCKED_PERMISSION, safe_retry=True)
        return TrustedSourceArtifact(record["artifact_id"], record["sha256"], record["size"],
                                     "registered-project-artifact:" + project_id, content)

    def _publish_desktop_capture(self, project_id, context, value):
        """Publish exact captured bytes through the existing project artifact store."""
        from ._artifact_store import (
            local_artifact_host_identity,
            local_engine_host_identity,
            publish_parameter_table_bytes_no_clobber,
            register_project_artifact,
        )

        record = self._desktop_parent_claim(context)
        if record.get("operation") != "desktop.capture" or record.get("metadata", {}).get("project_id") != project_id:
            raise DesktopOperationError("OWNER_UNVERIFIED", "capture publication has no exact active desktop.capture claim", safe_retry=False)
        if not isinstance(value, Mapping):
            raise DesktopOperationError("CAPTURE_UNVERIFIED", "capture publication requires a typed byte receipt", side_effect_started=True, safe_retry=False)
        payload = value.get("image_bytes")
        digest = value.get("sha256")
        model_ref = value.get("model_ref")
        width, height = value.get("width"), value.get("height")
        if (not isinstance(payload, bytes) or not payload or len(payload) > 64 * 1024 * 1024
                or not isinstance(digest, str) or hashlib.sha256(payload).hexdigest() != digest
                or not isinstance(model_ref, Mapping)
                or value.get("target_identity_fingerprint") != value.get("window_identity_fingerprint")
                or type(width) is not int or type(height) is not int
                or width <= 0 or height <= 0 or width > 8192 or height > 8192 or width * height > 12_000_000
                or value.get("scope") != "target_window" or value.get("region") != "window"):
            raise DesktopOperationError("CAPTURE_UNVERIFIED", "capture bytes, scope, or bound ModelRef failed publication preflight", side_effect_started=True, safe_retry=False)
        try:
            from ._execution_contract import model_ref_from_mapping
            ref = model_ref_from_mapping(dict(model_ref))
            capture = self._desktop_capture_backend(project_id, ref.session_id)
            service = capture["service"]
            if (service is None or service.ledger._state_for(ref).dirty
                    or service.ledger.model_ownership.get(ref.model_tag) != "mcp_owned"):
                raise DesktopOperationError("MODEL_BINDING_UNKNOWN", "capture ModelRef is not a clean MCP-owned project model", safe_retry=False)
            binding = capture["backend"].model_project_binding(ref.as_dict())
            if binding.get("attribution") != "PROJECT_BOUND" or binding.get("project_id") != project_id:
                raise DesktopOperationError("MODEL_IDENTITY_MISMATCH", "capture ModelRef is not bound to the requested project", safe_retry=False)
            project = self.project_authority.authorize_operation(project_id, "project_write")
            host_identity = local_artifact_host_identity()
            engine_identity = local_engine_host_identity(capture["backend"].endpoint_key)
        except DesktopOperationError:
            raise
        except Exception as exc:
            raise DesktopOperationError("CAPTURE_REGISTRATION_UNKNOWN", f"capture project/runtime binding could not be verified: {type(exc).__name__}", side_effect_started=True, safe_retry=False) from exc
        suffix = ".png" if value.get("format") == "PNG" else ".bmp" if value.get("format") == "BMP" else None
        if suffix is None:
            raise DesktopOperationError("CAPTURE_FORMAT_UNSUPPORTED", "only PNG or BMP window capture bytes can be registered", side_effect_started=True, safe_retry=False)
        source_relative = "desktop-capture-" + hashlib.sha256(context.operation_id.encode("utf-8")).hexdigest()[:32] + suffix
        try:
            workspace_binding = self.project_authority.bind_project_workspace(project)
        except Exception as exc:
            raise DesktopOperationError("CAPTURE_REGISTRATION_UNKNOWN", f"capture project/runtime binding could not be verified: {type(exc).__name__}", side_effect_started=True, safe_retry=False) from exc
        with capture["backend"].project_root_scope(workspace_binding, project_id=project_id) as root:
            expected_project_identity = tuple(workspace_binding.identity)
            published = publish_parameter_table_bytes_no_clobber(
                root, source_relative, payload,
                expected_project_identity=expected_project_identity,
            )
            if published.get("sha256") != digest or published.get("size_bytes") != len(payload):
                raise DesktopOperationError("CAPTURE_REGISTRATION_UNKNOWN", "project publisher did not verify captured bytes", side_effect_started=True, safe_retry=False)
            registered = register_project_artifact(
                root, self.store, source_relative,
                project_id=project_id,
                role="desktop_capture",
                classification="project_private",
                host_identity=host_identity,
                engine_host_identity=engine_identity,
                request_id=context.request_id,
                registering_operation_id=context.operation_id,
                artifact_type="image/png" if suffix == ".png" else "image/bmp",
                format_version="desktop-window-capture/1",
                provenance_fields={
                    "window_identity_fingerprint": value.get("window_identity_fingerprint"),
                    "target_model_ref": ref.as_dict(),
                    "capture_region": "window",
                    "capture_scope": "target_window",
                    "capture_profile_id": value.get("profile_id"),
                    "width": width,
                    "height": height,
                    "format": value.get("format"),
                },
                project_root_binding=workspace_binding,
                expected_project_identity=expected_project_identity,
            )
            if (registered.get("sha256") != digest or registered.get("size") != len(payload)
                    or registered.get("artifact_id") != digest):
                raise DesktopOperationError("CAPTURE_REGISTRATION_UNKNOWN", "registered capture receipt differs from exact source bytes", side_effect_started=True, safe_retry=False)
            return {"artifact_id": registered["artifact_id"], "sha256": digest, "size": len(payload),
                    "path": registered["path"], "role": registered["role"],
                    "classification": registered["classification"],
                    "window_identity_fingerprint": value.get("window_identity_fingerprint"),
                    "target_model_ref": ref.as_dict()}

    def _authorize_desktop_save_copy(self, project_id, destination):
        from ._artifact_store import ArtifactStore
        try:
            project = self.project_authority.authorize_operation(project_id, "project_write")
            path = ArtifactStore(Path(project["workspace"])).resolve_safe_path(str(destination), allow_overwrite=False)
            return path == destination and destination.is_absolute() and not destination.exists()
        except (ExecutionContractError, OSError, ValueError, TypeError):
            return False

    def _publish_desktop_save_copy(self, project_id, context, stage_root, stage_path,
                                   destination, stage_receipt):
        """No-clobber publish a native Save Copy from verified private staging."""
        from ._artifact_store import ArtifactStore, publish_project_file_no_clobber

        record = self._desktop_parent_claim(context, migration=True)
        if (record.get("operation") != "desktop.migrate_standalone"
                or record.get("metadata", {}).get("project_id") != project_id):
            raise DesktopOperationError("OWNER_UNVERIFIED", "save-copy publication has no exact active migration claim", safe_retry=False)
        if (not isinstance(stage_receipt, Mapping)
                or not isinstance(stage_receipt.get("sha256"), str)
                or type(stage_receipt.get("size_bytes")) is not int
                or not isinstance(stage_receipt.get("file_identity"), Mapping)
                or not isinstance(stage_receipt.get("stage_root_identity"), Mapping)):
            raise DesktopOperationError("SAVE_COPY_UNVERIFIED", "save-copy publication requires the pinned stage hash, size and security identities", side_effect_started=True, safe_retry=False)
        scope = self._desktop_request_scope.get()
        try:
            request = json.loads(scope["arguments_json"])
            requested_destination = Path(request["save_policy"]["destination_path"]).expanduser().resolve(strict=False)
            project = self.project_authority.authorize_operation(project_id, "project_write")
            root = Path(project["workspace"]).resolve(strict=True)
            final_path = ArtifactStore(root).resolve_safe_path(str(destination), allow_overwrite=False)
            relative = final_path.relative_to(root).as_posix()
        except DesktopOperationError:
            raise
        except Exception as exc:
            raise DesktopOperationError("SAVE_COPY_PATH_REJECTED", "project authority could not bind the requested Save Copy destination", safe_retry=False) from exc
        if (requested_destination != destination or final_path != destination
                or destination.exists() or destination.is_symlink()):
            raise DesktopOperationError("SAVE_COPY_PATH_REJECTED", "final Save Copy destination is not the exact new project-authorized request path", safe_retry=False)
        try:
            published = publish_project_file_no_clobber(
                root, relative, stage_path,
                expected_sha256=stage_receipt["sha256"],
                expected_size=stage_receipt["size_bytes"],
                owned_source_root=stage_root,
                expected_source_identity=stage_receipt["file_identity"],
                expected_source_root_identity=stage_receipt["stage_root_identity"],
            )
            # Publication has just created this exact leaf through the pinned
            # no-clobber publisher; allow it for readback, then bind the digest
            # and handle identity to the publication receipt below.
            resolved = ArtifactStore(root).resolve_safe_path(relative, allow_overwrite=True)
            from ._artifact_store import _hash_regular_artifact
            digest, file_identity = _hash_regular_artifact(resolved)
            if (digest != stage_receipt["sha256"] or file_identity["size"] != stage_receipt["size_bytes"]
                    or file_identity["device"] != published.get("file_identity", {}).get("device")
                    or file_identity["inode"] != published.get("file_identity", {}).get("inode")):
                raise DesktopOperationError("SAVE_COPY_PUBLISH_UNKNOWN", "published final path does not name the exact no-clobber bytes", side_effect_started=True, safe_retry=False)
        except DesktopOperationError:
            raise
        except Exception as exc:
            raise DesktopOperationError("SAVE_COPY_PUBLISH_UNKNOWN", f"ArtifactStore Save Copy publication did not reach a verified outcome ({type(exc).__name__})", side_effect_started=True, safe_retry=False) from exc
        return {
            "path": str(destination), "sha256": published["sha256"],
            "size_bytes": published["size_bytes"],
            "file_identity": published.get("file_identity"),
            "publication": "ARTIFACTSTORE_NO_CLOBBER",
            "operation_id": context.operation_id,
            "request_id": context.request_id,
            "project_id": project_id,
            "relative_path": relative,
        }

    def _dispatch_catalog_job_control(self, inner_operation: str, inner_arguments: dict[str, Any], *, execution: dict[str, Any]) -> dict[str, Any]:
        return self._dispatch_catalog_job_control_impl(
            inner_operation, inner_arguments, execution=execution,
        )

    @staticmethod
    def _session_jdk_tools(jdk_home: Path, *, platform_name: str | None = None) -> tuple[Path, Path]:
        """Return platform-correct Java Worker tools from JavaWorkerPaths."""
        from ._java_worker import JavaWorkerPaths
        paths = JavaWorkerPaths(Path("."), Path(jdk_home), platform_name=platform_name)
        return paths.executable("java"), paths.executable("javac")

    def _resolve_session_runtime(self, runtime_id: str, project_id: str, session_id: str,
                                 project_root: Path) -> SessionRuntimeConfig:
        """Resolve only this host's exact, locally inspected COMSOL install."""
        from ._java_worker import JavaWorkerPaths
        from ._runtime_installation import inspect_installation

        state_root = runtime_state_root(self.home, platform_name=platform.system())
        if state_root.is_symlink():
            raise ExecutionContractError("PERMISSION_DENIED", "session runtime state root cannot be a symlink")
        private_mkdir(state_root, parents=True, exist_ok=True)
        if self.session_runtime_resolver is not None:
            try:
                runtime = self.session_runtime_resolver(runtime_id, project_id, session_id, project_root, state_root)
            except Exception as exc:
                raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "trusted session runtime resolution failed") from exc
            if not isinstance(runtime, SessionRuntimeConfig) or runtime.runtime_id != runtime_id:
                raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "runtime resolver returned a mismatched local runtime")
            return runtime

        try:
            installation = inspect_installation(runtime_id)["installation"]
        except Exception as exc:
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "runtime_id does not identify an inspected local COMSOL installation") from exc
        if installation.get("runtime_id") != runtime_id or installation.get("metadata_only") is not True:
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "local COMSOL installation identity is not exact")
        version = installation.get("version")
        if not isinstance(version, Mapping) or version.get("status") != "OBSERVED" or not isinstance(version.get("value"), str):
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "local COMSOL version metadata is unavailable")

        configured_java = os.environ.get("COMSOL_JAVA_HOME") or os.environ.get("JAVA_HOME")
        candidates: list[Path] = []
        if configured_java:
            candidates.append(Path(configured_java).expanduser())
        else:
            target_arch = platform.machine().lower()
            target_arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(target_arch, target_arch)
            for entry in installation.get("bundled_java", []):
                if not isinstance(entry, Mapping):
                    continue
                arch = entry.get("architecture", {}).get("values", []) if isinstance(entry.get("architecture"), Mapping) else []
                if target_arch in arch and isinstance(entry.get("home"), str):
                    candidates.append(Path(entry["home"]))
            if len(candidates) != 1:
                raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "configure one trusted JDK with java and javac")
        valid_jdks = []
        for candidate in candidates:
            try:
                home = candidate.resolve(strict=True)
                java_executable, javac_executable = self._session_jdk_tools(home)
                if home.is_dir() and java_executable.is_file() and javac_executable.is_file():
                    valid_jdks.append(home)
            except OSError:
                continue
        if len(valid_jdks) != 1:
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "trusted JDK home with java and javac is unavailable or ambiguous")

        session_home = session_state_directory(state_root, project_id, session_id)
        preferences = session_home / "preferences"
        if preferences.is_symlink():
            raise ExecutionContractError("PERMISSION_DENIED", "per-session preferences directory cannot be a symlink")
        private_mkdir(preferences, parents=True, exist_ok=True)
        installation_root = Path(installation["root"]).resolve(strict=True)
        paths = JavaWorkerPaths(installation_root, valid_jdks[0], preferences, project_root=project_root)
        try:
            paths.validate()
            classpath, _manifest_hash, _jar_count, _jar_hash = paths.classpath()
        except Exception as exc:
            raise ExecutionContractError("RUNTIME_CONFIGURATION_REQUIRED", "COMSOL Worker classpath or JDK validation failed") from exc
        return SessionRuntimeConfig(
            runtime_id=runtime_id,
            comsol_version=version["value"],
            installation_root=installation_root,
            java_executable=paths.executable("java").resolve(strict=True),
            classpath=tuple(Path(item) for item in classpath.split(paths.classpath_separator) if item),
            preferences_dir=preferences.resolve(),
            session_state_root=state_root.resolve(),
        )

    def _resolve_session_credentials(self, credentials_ref: str | None) -> dict[str, str]:
        """Resolve an opaque trusted reference into request-local credentials."""
        if credentials_ref is None:
            return {}
        if not isinstance(credentials_ref, str) or not credentials_ref.strip():
            raise ExecutionContractError("AUTHORIZATION_REQUIRED", "session credential reference is unavailable")
        if self.session_credentials_resolver is None:
            raise ExecutionContractError("AUTHORIZATION_REQUIRED", "credentials_ref has no trusted local resolver")
        try:
            credentials = self.session_credentials_resolver(credentials_ref)
        except Exception as exc:
            raise ExecutionContractError("AUTHORIZATION_REQUIRED", "trusted credentials reference could not be resolved") from exc
        if (not isinstance(credentials, Mapping)
                or set(credentials) - {"user", "password"}
                or any(not isinstance(credentials.get(name, ""), str) for name in ("user", "password"))):
            raise ExecutionContractError("AUTHORIZATION_REQUIRED", "trusted credentials resolver returned an invalid secret record")
        return {name: credentials.get(name, "") for name in ("user", "password")}

    def _quarantine_session_context(self, project_id: str, session_id: str,
                                    context: SessionRuntimeContext | None) -> None:
        """Block future admission and remove one context without canceling accepted work."""
        if context is None:
            return
        try:
            self.session_scheduler.close_session_binding_admission(context)
        except SessionSchedulerClosed:
            # A closed scheduler already rejects every new task. Accepted work
            # remains owned by its Futures and is allowed to drain.
            pass
        self._remove_session_context(project_id, session_id, expected=context)

    @staticmethod
    def _redact_session_worker_event(value):
        secret_names = {"password", "user", "credentials_ref", "authorization_ref", "token"}
        if isinstance(value, Mapping):
            return {
                str(key): ("[REDACTED]" if str(key).casefold() in secret_names
                           else ControlDaemon._redact_session_worker_event(item))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [ControlDaemon._redact_session_worker_event(item) for item in value]
        if isinstance(value, tuple):
            return [ControlDaemon._redact_session_worker_event(item) for item in value]
        return value

    @staticmethod
    def _server_process_lifecycle_record(handle: ManagedServerHandle) -> dict[str, Any]:
        identity = handle.process_identity
        endpoint = handle.endpoint
        if identity is None or endpoint is None:
            raise OwnedServerError("owned Server has no complete process/listener identity", handle=handle, uncertain=True)
        return {
            "pid": identity.pid,
            "birth": identity.birth,
            "executable": identity.executable,
            "runtime_id": handle.runtime_id,
            "endpoint": {"host": endpoint.address, "port": endpoint.port},
        }

    def _owned_server_handle(self, project_id: str, session_id: str,
                             lifecycle: Mapping[str, Any]) -> tuple[ManagedServerHandle, OwnedServerProcessIdentity]:
        key = (project_id, session_id)
        handle = self._session_server_handles.get(key)
        if not isinstance(handle, ManagedServerHandle):
            raise OwnedServerError("the daemon no longer retains the exact owned Server Popen handle", uncertain=True)
        if (lifecycle.get("server_ownership") != "mcp_managed"
                or lifecycle.get("server_state") != "MCP_MANAGED"
                or not isinstance(lifecycle.get("server_process_identity"), Mapping)):
            raise OwnedServerError("durable lifecycle does not prove MCP Server ownership", handle=handle, uncertain=True)
        durable_identity = dict(lifecycle["server_process_identity"])
        if durable_identity != self._server_process_lifecycle_record(handle):
            raise OwnedServerError("durable Server identity differs from the retained process handle", handle=handle, uncertain=True)
        try:
            identity = self.session_server_launcher.verify(handle)
        except OwnedServerError:
            raise
        except Exception as exc:
            raise OwnedServerError("owned Server process/listener readback failed", handle=handle, uncertain=True) from exc
        return handle, identity

    @staticmethod
    def _endpoint_may_alias_owned_listener(host: Any, port: Any,
                                           listener: CanonicalSocket) -> bool:
        """Conservatively match local aliases without resolving or probing DNS.

        Owned COMSOL Servers bind only to loopback. When a caller supplies a
        hostname for the same port, its local/remote resolution cannot be
        established without a network lookup, so treat it as a possible local
        alias and fail closed. Literal non-loopback addresses remain distinct.
        """
        if type(port) is not int or port != listener.port or not isinstance(host, str) or not host.strip():
            return False
        normalized = host.strip().strip("[]").rstrip(".").casefold()
        try:
            owned = ipaddress.ip_address(listener.address)
        except ValueError:
            return True
        try:
            requested = ipaddress.ip_address(normalized)
        except ValueError:
            return owned.is_loopback or owned.is_unspecified
        if requested == owned:
            return True
        requested_local = requested.is_loopback or requested.is_unspecified
        owned_local = owned.is_loopback or owned.is_unspecified
        if requested.version == 6 and requested.ipv4_mapped is not None:
            requested_local = requested_local or requested.ipv4_mapped.is_loopback
        return requested_local and owned_local

    def _owned_server_endpoint_conflict(self, project_id: str, session_id: str,
                                         host: str, port: int) -> bool | None:
        """Whether another live/durable MCP-owned endpoint may accept this attach.

        The owner identity is intentionally not returned to the caller: projects
        are independent authorization boundaries.
        """
        target_key = (project_id, session_id)
        for key, handle in self._session_server_handles.items():
            if key == target_key or not isinstance(handle, ManagedServerHandle) or handle.endpoint is None:
                continue
            if self._endpoint_may_alias_owned_listener(host, port, handle.endpoint):
                return True
        try:
            rows = self.store.list_metadata("sessions")
        except Exception:
            return None
        for metadata in rows:
            if not isinstance(metadata, Mapping):
                return None
            lifecycle = metadata.get("lifecycle")
            if not isinstance(lifecycle, Mapping):
                continue
            key = (lifecycle.get("project_id"), lifecycle.get("session_id"))
            if (key == target_key or lifecycle.get("server_ownership") != "mcp_managed"
                    or lifecycle.get("state") in {"STOPPED", "LOST"}):
                continue
            endpoint = lifecycle.get("endpoint")
            if not isinstance(endpoint, Mapping) or endpoint.get("port") != port:
                continue
            owner_host = endpoint.get("host")
            if not isinstance(owner_host, str):
                return None
            try:
                owner_socket = CanonicalSocket(owner_host, port)
            except (TypeError, ValueError):
                # A hostname in a persisted owned endpoint is not
                # independently trustworthy; the matching port is ambiguous.
                return True
            if self._endpoint_may_alias_owned_listener(host, port, owner_socket):
                return True
        return False

    def _other_session_binding_uses_owned_server(self, owner_key: tuple[str, str],
                                                  identity: OwnedServerProcessIdentity) -> bool | None:
        """Check all durable session rows and retained handles before Server stop."""
        try:
            rows = self.store.list_metadata("sessions")
        except Exception:
            return None
        lifecycle_rows: dict[tuple[str, str], Mapping[str, Any]] = {}
        for metadata in rows:
            if not isinstance(metadata, Mapping):
                return None
            raw = metadata.get("lifecycle")
            if not isinstance(raw, Mapping):
                continue
            project_id, session_id = raw.get("project_id"), raw.get("session_id")
            if isinstance(project_id, str) and isinstance(session_id, str):
                lifecycle_rows[(project_id, session_id)] = raw
        candidate_keys = set(lifecycle_rows) | set(self._session_worker_handles)
        for key in candidate_keys:
            if key == owner_key:
                continue
            raw = lifecycle_rows.get(key)
            try:
                lifecycle = self.session_lifecycle.get(*key)
            except Exception:
                endpoint = raw.get("endpoint") if isinstance(raw, Mapping) else None
                if isinstance(endpoint, Mapping):
                    host, port = endpoint.get("host"), endpoint.get("port")
                    for listener in identity.listener_sockets:
                        if self._endpoint_may_alias_owned_listener(host, port, listener):
                            return True
                return None
            context = None
            try:
                context = self.session_registry.get(*key)
            except SessionContextMissing:
                pass
            except Exception:
                return None
            if lifecycle is None:
                if key in self._session_worker_handles or context is not None:
                    return None
                continue
            matched = False
            peer = context.endpoint.observed_peer if context is not None else None
            if isinstance(peer, CanonicalSocket):
                matched = identity.attests_peer(peer)
            else:
                endpoint = lifecycle.get("endpoint")
                if isinstance(endpoint, Mapping):
                    matched = any(
                        self._endpoint_may_alias_owned_listener(
                            endpoint.get("host"), endpoint.get("port"), listener,
                        ) for listener in identity.listener_sockets
                    )
            if not matched:
                continue
            has_retained_handle = key in self._session_worker_handles
            active_state = lifecycle.get("state") in {"CONNECTING", "CONNECTED", "UNKNOWN", "STOPPING"}
            active_client = lifecycle.get("client_state") in {"CONNECTED", "UNKNOWN"}
            another_owner = (lifecycle.get("server_ownership") == "mcp_managed"
                             and lifecycle.get("state") not in {"STOPPED", "LOST"})
            if has_retained_handle or context is not None or active_state or active_client or another_owner:
                return True
        return False

    def _mark_owned_server_unknown_for_close(self, lifecycle: Mapping[str, Any]) -> None:
        """Persist conservative state when close cannot prove the Server is retired."""
        try:
            unknown = self._updated_session_lifecycle(
                lifecycle, state="UNKNOWN",
                client_state=lifecycle.get("client_state", "UNKNOWN"),
                worker_instance_id=lifecycle.get("worker_instance_id"),
                worker_epoch=lifecycle.get("worker_epoch"),
                server_instance_id=lifecycle.get("server_instance_id"),
                server_state="MCP_MANAGED", server_ownership="mcp_managed",
                server_process_identity=lifecycle.get("server_process_identity"),
            )
            self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
        except Exception:
            pass

    def _authorize_server_control(self, project_id: str, authorization_ref: str | None = None) -> str | None:
        self.project_authority.authorize_operation(project_id, "host_control")
        if authorization_ref is None:
            return None
        self._server_control_authorization_ref_digest(authorization_ref)
        verifier = self.project_authority.authorization_verifier
        if verifier is not None:
            try:
                accepted = verifier(project_id, authorization_ref)
            except Exception as exc:
                raise ExecutionContractError("AUTHORIZATION_STATE_UNKNOWN", "Server control authorization could not be verified") from exc
            if accepted is not True:
                raise ExecutionContractError("AUTHORIZATION_REQUIRED", "Server control authorization was not accepted")
        return hashlib.sha256(authorization_ref.encode("utf-8")).hexdigest()

    @staticmethod
    def _server_control_authorization_ref_digest(authorization_ref: str | None, *, required: bool = True) -> str | None:
        if authorization_ref is None and not required:
            return None
        if (not isinstance(authorization_ref, str) or not authorization_ref.strip()
                or len(authorization_ref) > 512 or any(ord(char) < 32 for char in authorization_ref)):
            raise ExecutionContractError("AUTHORIZATION_REQUIRED", "authorization_ref is malformed")
        return hashlib.sha256(authorization_ref.encode("utf-8")).hexdigest()

    def _managed_stop_provider(self):
        from ._host_scoped_provider import HostScopedProvider
        provider = self._scoped_host_provider
        return provider if type(provider) is HostScopedProvider else None

    def _uses_original_windows_t037_managed_stop_mode(self, factory: Any) -> bool:
        """Limit stop-origin enrollment to this daemon's configured Windows SCM lane."""
        if (self._managed_stop_provider() is None or self._windows_t037_profile is None
                or factory is None):
            return False
        launcher_platform = getattr(self.session_server_launcher, "platform_name", None)
        return (
            launcher_platform in {"win32", "nt", "windows"}
            and getattr(self, "_windows_t037_scm_binding", None) is not None
            and getattr(self, "_windows_t037_scm_runtime", None) is not None
        )

    def _authorize_managed_stop_effect(self, project_id: str, session_id: str,
                                       authorization_ref: str, handle: ManagedServerHandle, *,
                                       allow_never_resumed: bool = False):
        """Check one exact live origin immediately before its stop effect."""
        from ._managed_stop_origin import ManagedStopOriginError

        provider = self._managed_stop_provider()
        origin = self._managed_stop_origins.get((project_id, session_id))
        if provider is None or origin is None:
            raise ManagedStopOriginError("scoped stop has no retained original SCM/T037 lifetime root")
        if origin.provider is not provider:
            raise ManagedStopOriginError("scoped stop provider differs from the original lifetime root")
        origin.validate_for_stop(self, handle, allow_never_resumed=allow_never_resumed)
        self.project_authority.authorize_operation(project_id, "host_control")
        try:
            accepted = provider.verify_scope(project_id, "session.stop", origin.scope, authorization_ref)
        except ExecutionContractError:
            raise
        except Exception as exc:
            raise ExecutionContractError(
                "AUTHORIZATION_STATE_UNKNOWN", "scoped Server-stop authorization could not be revalidated",
                safe_retry=False, stage="pre_dispatch",
            ) from exc
        if accepted is not True:
            raise ExecutionContractError(
                "AUTHORIZATION_REQUIRED", "session.stop is not covered by the exact live managed-origin grant",
                safe_retry=False, stage="pre_dispatch",
            )
        return origin, origin.audit_digests(authorization_ref)

    def _dispatch_session_start(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        project_id, runtime_id = routed["project_id"], routed["runtime_id"]
        self._authorize_server_control(project_id)
        options, resources = routed.get("options", {}), routed.get("resources", {})
        if not isinstance(options, Mapping) or not isinstance(resources, Mapping):
            raise ExecutionContractError("INVALID_REQUEST", "session.start options and resources must be objects")
        if options or resources:
            raise ExecutionContractError(
                "UNSUPPORTED_OPERATION",
                "session.start currently accepts only empty options/resources until versioned launch semantics are defined",
            )
        request_id = routed.get("request_id") or execution.get("request_id") or str(uuid4())
        idempotency_key = routed["idempotency_key"]
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "session.start request_id must be a non-empty string")
        session_id = "session-" + uuid4().hex
        t037_factory = None
        if self._windows_t037_profile is not None:
            # T037 configuration is an opt-in security boundary. It must
            # refuse before the durable job and before the launcher creates
            # private directories or calls a process API when its policy is
            # not natively verified.
            self._require_t037_policy("session.start", runtime_id=runtime_id)
            from ._windows_t037 import (
                ERROR_POLICY_UNVERIFIED, PROFILE_SCHEMA_V2, PROFILE_SCHEMA_V3,
                PROFILE_SCHEMA_V4, WindowsT037ProfileV2,
            )
            profile = self._windows_t037_profile
            profile_schema = getattr(profile, "wrapper_schema", None)
            if (type(profile) is not WindowsT037ProfileV2
                    or profile_schema not in (PROFILE_SCHEMA_V2, PROFILE_SCHEMA_V3, PROFILE_SCHEMA_V4)):
                raise ExecutionContractError(
                    ERROR_POLICY_UNVERIFIED, "session.start requires a recognized T037 wrapper schema",
                    stage="validation", details={"policy_state": "UNVERIFIED",
                        "reason_codes": ["T037_PROFILE_SCHEMA_UNVERIFIED"], "dispatch_performed": False},
                )
            t037_factory = self._new_t037_session_factory(project_id, session_id)
            if profile_schema != PROFILE_SCHEMA_V4:
                try:
                    t037_factory.preflight()
                except BaseException:
                    self._discard_empty_t037_session_factory((project_id, session_id))
                    raise
        from ._execution_contract import canonical_request_hash
        semantic_arguments = {"runtime_id": runtime_id, "options": {}, "resources": {}}
        request_hash = canonical_request_hash(
            "session.start", semantic_arguments, None, None, project_id=project_id,
        )
        try:
            record, reused = self.store.begin(
                request_id=request_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                operation="session.start",
                metadata={"project_id": project_id, "session_id": session_id,
                          "runtime_id": runtime_id, "arguments": semantic_arguments},
                timeouts=self._timeouts(execution),
            )
        except IdempotencyConflict as exc:
            self._discard_empty_t037_session_factory((project_id, session_id))
            raise ExecutionContractError("IDEMPOTENCY_CONFLICT", str(exc)) from exc
        except BaseException:
            self._discard_empty_t037_session_factory((project_id, session_id))
            raise
        if reused:
            self._discard_empty_t037_session_factory((project_id, session_id))
            return record["result"] if record.get("result") is not None else self._pending(
                record, session_id=record.get("metadata", {}).get("session_id"),
            )
        if record["metadata"]["session_id"] != session_id:
            raise ExecutionContractError("T037_POLICY_UNVERIFIED", "durable session differs from the original factory binding")
        self._start_session_mutation_record(record, operation="session.start", session_id=session_id)
        key = (project_id, session_id)
        lifecycle = None
        handle = None
        startup_observations_recorded = 0
        startup_observation_persist_error_type = None

        def record_startup_observation(payload: Mapping[str, Any]) -> None:
            nonlocal startup_observations_recorded, startup_observation_persist_error_type
            from ._process_diagnostics import sanitize_startup_observation

            try:
                observation = sanitize_startup_observation(payload)
                if (observation["project_id"] != project_id
                        or observation["session_id"] != session_id
                        or observation["runtime_id"] != runtime_id):
                    raise ValueError("startup observation binding differs from the active request")
                metadata = {
                    "schema": observation["schema"],
                    "event": observation["event"],
                    "observed_at_utc": observation["observed_at_utc"],
                    "project_id": project_id,
                    "session_id": session_id,
                    "runtime_id": runtime_id,
                    "request_id": record["request_id"],
                    "idempotency_key": record["idempotency_key"],
                    "request_hash": record["request_hash"],
                    "operation_id": record["operation_id"],
                    "job_id": record["job_id"],
                    **{field: observation[field] for field in (
                        "pid", "birth", "exit_code", "exception_type", "errno", "winerror",
                        "error_category",
                    )},
                }
                self.store.add_event(record["job_id"], "SessionServerStartupObservation", metadata)
                startup_observations_recorded += 1
            except Exception as exc:
                startup_observation_persist_error_type = type(exc).__name__
                raise

        if t037_factory is not None and profile_schema == PROFILE_SCHEMA_V4:
            try:
                project = self.project_authority.get_project(project_id)
                project_root = Path(project["workspace"]).resolve(strict=True)
                runtime = self._resolve_session_runtime(runtime_id, project_id, session_id, project_root)
                self._session_runtime_configs[key] = runtime
                from ._windows_t037_qualification import bind_project_factory
                bind_project_factory(self, t037_factory, record, runtime)
                t037_factory.preflight()
            except ExecutionContractError as exc:
                return self._finish_session_start(record, self._exception(exc), "FAILED")
            except Exception as exc:
                return self._finish_session_start(record, self._error(
                    "T037_POLICY_UNVERIFIED", "original PROJECT preflight did not complete",
                    cause_type=type(exc).__name__, safe_retry=False), "FAILED")

        with self._session_connect_lock:
            if self._closing:
                return self._finish_session_start(record, self._error(
                    "CONTROL_DAEMON_CLOSING", "control daemon is closing before Server birth",
                    data={"session_id": session_id, "server_birth_performed": False}, safe_retry=False,
                ), "FAILED")
            try:
                unresolved = [row for row in self.session_lifecycle.list_for_project(project_id)
                              if row.get("runtime_id") == runtime_id
                              and row.get("endpoint") is None
                              and row.get("state") in {"STARTING", "STOPPING", "UNKNOWN"}]
                if unresolved:
                    return self._finish_session_start(record, self._error(
                        "SERVER_OWNERSHIP_UNKNOWN",
                        "an earlier owned Server birth has no resolved endpoint; no replacement will be started",
                        data={"session_id": session_id, "unresolved_session_id": unresolved[0]["session_id"],
                              "server_birth_performed": False}, safe_retry=False,
                    ), "FAILED")
                project = self.project_authority.get_project(project_id)
                project_root = Path(project["workspace"]).resolve(strict=True)
                runtime = self._session_runtime_configs.get(key)
                if runtime is None:
                    runtime = self._resolve_session_runtime(runtime_id, project_id, session_id, project_root)
                    self._session_runtime_configs[key] = runtime
                lifecycle = self.session_lifecycle.save(new_lifecycle_record(
                    project_id=project_id, session_id=session_id, state="STARTING",
                    runtime_id=runtime.runtime_id, endpoint=None,
                    client_state="DISCONNECTED", server_state="UNKNOWN", server_ownership="unknown",
                ))
            except ExecutionContractError as exc:
                return self._finish_session_start(record, self._exception(exc), "FAILED")
            except Exception as exc:
                return self._finish_session_start(record, self._error(
                    "RUNTIME_CONFIGURATION_REQUIRED", "local COMSOL Server runtime could not be resolved",
                    data={"session_id": session_id, "server_birth_performed": False},
                    cause_type=type(exc).__name__, safe_retry=True,
                ), "FAILED")

            try:
                launch_options = {"observation_sink": record_startup_observation}
                if t037_factory is not None:
                    launch_options["process_factory"] = t037_factory
                if self._uses_original_windows_t037_managed_stop_mode(t037_factory):
                    from ._managed_stop_origin import create_original_managed_stop_origin
                    origin = create_original_managed_stop_origin(
                        self, project_id=project_id, session_id=session_id,
                        start_record=record, runtime=runtime,
                        factory=t037_factory, launcher=self.session_server_launcher,
                    )
                    if key in self._managed_stop_origins:
                        raise ExecutionContractError(
                            "MANAGED_STOP_ORIGIN_UNKNOWN", "session already retains an original stop-origin root",
                            safe_retry=False, stage="pre_dispatch",
                        )
                    self._managed_stop_origins[key] = origin
                    launch_options["owner_handoff"] = origin.launcher_handoff
                handle = self.session_server_launcher.start(runtime, project_id, session_id,
                                                            **launch_options)
                if not isinstance(handle, ManagedServerHandle):
                    raise OwnedServerError("Server launcher returned an untrusted handle")
                self._session_server_handles[key] = handle
                identity = self.session_server_launcher.verify(handle)
                if (handle.runtime_id != runtime.runtime_id or handle.endpoint is None
                        or identity.pid != handle.process.pid):
                    raise OwnedServerError("Server launcher identity differs from the inspected runtime", handle=handle, uncertain=True)
                endpoint = {"host": handle.endpoint.address, "port": handle.endpoint.port}
                self._session_process_identities[key] = identity
                lifecycle = self.session_lifecycle.save(new_lifecycle_record(
                    project_id=project_id, session_id=session_id, state="DISCONNECTED",
                    runtime_id=runtime.runtime_id, endpoint=endpoint,
                    client_state="DISCONNECTED", server_state="MCP_MANAGED", server_ownership="mcp_managed",
                    server_process_identity=self._server_process_lifecycle_record(handle),
                    health={"status": "HEALTHY", "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "source": "exact-process-birth+loopback-listener"},
                ), expected_revision=lifecycle["revision"])
                return self._finish_session_start(record, {"success": True, "data": {
                    "project_id": project_id, "session_id": session_id,
                    "runtime_id": runtime.runtime_id, "comsol_version": runtime.comsol_version,
                    "endpoint": endpoint, "server_ownership": "mcp_managed",
                    "server_process_identity": lifecycle["server_process_identity"],
                    "loopback_only_verified": True,
                    "server_listener_sockets": [
                        {"address": item.address, "port": item.port} for item in identity.listener_sockets
                    ],
                    "client_state": "DISCONNECTED",
                }}, "SUCCEEDED")
            except Exception as exc:
                if isinstance(exc, OwnedServerError):
                    handle = exc.handle or handle
                startup_error_summary: dict[str, Any] = {}
                if isinstance(exc, OwnedServerError):
                    exception_type = getattr(exc, "startup_exception_type", None)
                    if (isinstance(exception_type, str)
                            and _CONTROL_DAEMON_SAFE_TYPE_RE.fullmatch(exception_type)):
                        startup_error_summary["startup_exception_type"] = exception_type
                    for source, target in (("startup_errno", "startup_errno"),
                                           ("startup_winerror", "startup_winerror")):
                        value = getattr(exc, source, None)
                        if type(value) is int and -(2**31) <= value < 2**32:
                            startup_error_summary[target] = value
                    startup_error_summary["diagnostic_persistence_failed"] = (
                        getattr(exc, "diagnostic_persistence_failed", False) is True
                    )
                if handle is not None:
                    self._session_server_handles[key] = handle
                    try:
                        self._record_retained_native_child(record, key, handle)
                    except Exception as native_persist_exc:
                        startup_error_summary["native_ownership_persist_error_type"] = type(native_persist_exc).__name__
                    endpoint = ({"host": handle.endpoint.address, "port": handle.endpoint.port}
                                if handle.endpoint is not None else None)
                    durable_process = None
                    owner, server_state = "unknown", "UNKNOWN"
                    identity = handle.process_identity
                    if identity is not None and endpoint is not None:
                        try:
                            durable_process = self._server_process_lifecycle_record(handle)
                            owner, server_state = "mcp_managed", "MCP_MANAGED"
                        except Exception:
                            durable_process = None
                    lifecycle_persist_error_type = None
                    try:
                        unknown = new_lifecycle_record(
                            project_id=project_id, session_id=session_id, state="UNKNOWN",
                            runtime_id=runtime.runtime_id, endpoint=endpoint,
                            client_state="UNKNOWN", server_state=server_state, server_ownership=owner,
                            server_process_identity=durable_process,
                        )
                        lifecycle = self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
                    except Exception as lifecycle_exc:
                        lifecycle_persist_error_type = type(lifecycle_exc).__name__
                    return self._finish_session_start(record, self._error(
                        "EXECUTION_STATE_UNKNOWN", "Server process was created but exact startup/registration proof is incomplete",
                        data={"session_id": session_id, "state": "UNKNOWN", "server_handle_preserved": True,
                              "server_pid": getattr(handle.process, "pid", None),
                              "server_birth_performed": True,
                              "startup_observations_recorded": startup_observations_recorded,
                              "startup_observation_persist_error_type": startup_observation_persist_error_type,
                              **startup_error_summary,
                              "lifecycle_persist_error_type": lifecycle_persist_error_type},
                        execution_state_unknown=True, safe_retry=False,
                    ), "UNKNOWN")
                lifecycle_persist_error_type = None
                try:
                    failed = new_lifecycle_record(
                        project_id=project_id, session_id=session_id, state="STOPPED",
                        runtime_id=runtime.runtime_id, endpoint=None,
                        client_state="DISCONNECTED", server_state="STOPPED", server_ownership="unknown",
                    )
                    self.session_lifecycle.save(failed, expected_revision=lifecycle["revision"])
                except Exception as lifecycle_exc:
                    lifecycle_persist_error_type = type(lifecycle_exc).__name__
                return self._finish_session_start(record, self._error(
                    "SERVER_START_FAILED", "owned COMSOL Server did not start before any child handle was created",
                    data={"session_id": session_id, "server_birth_performed": False,
                          "startup_observations_recorded": startup_observations_recorded,
                          "startup_observation_persist_error_type": startup_observation_persist_error_type,
                          **startup_error_summary,
                          "lifecycle_persist_error_type": lifecycle_persist_error_type},
                    cause_type=type(exc).__name__, safe_retry=True,
                ), "FAILED")

    def _finish_session_start(self, record, result, status):
        """Finish a start result only as confirmed by the persistent operation row."""
        try:
            return self._finish(record, result, status)
        except Exception as finish_error:
            try:
                job = self.store.job(record["job_id"])
            except Exception as readback_error:
                raise finish_error from readback_error
            operation = job.get("operation") if isinstance(job, Mapping) else None
            persisted = job.get("result") if isinstance(job, Mapping) else None
            if (isinstance(job, Mapping) and job.get("job_id") == record["job_id"]
                    and job.get("operation_id") == record["operation_id"]
                    and job.get("status") == status
                    and isinstance(operation, Mapping) and operation.get("status") == status
                    and isinstance(persisted, Mapping)
                    and isinstance(persisted.get("execution"), Mapping)
                    and persisted["execution"].get("request_id") == record["request_id"]
                    and persisted["execution"].get("operation_id") == record["operation_id"]
                    and persisted["execution"].get("idempotency_key") == record["idempotency_key"]
                    and persisted["execution"].get("job_id") == record["job_id"]):
                return dict(persisted)
            raise finish_error

    def _dispatch_session_stop(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        project_id, session_id = routed["project_id"], routed["session_id"]
        authorization_ref = routed.get("authorization_ref")
        scoped_provider = self._managed_stop_provider()
        if scoped_provider is not None:
            self.project_authority.authorize_operation(project_id, "host_control")
            authorization_digest = self._server_control_authorization_ref_digest(authorization_ref)
        else:
            authorization_digest = self._authorize_server_control(project_id, authorization_ref)
        record, reused = self._begin_session_mutation("session.stop", routed, execution)
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(record, session_id=session_id)
        self._start_session_mutation_record(record, operation="session.stop", session_id=session_id)
        with self._session_connect_lock:
            try:
                lifecycle = self.session_lifecycle.get(project_id, session_id)
            except SessionLifecycleProjectConflict as exc:
                return self._finish(record, self._error("PROJECT_IDENTITY_MISMATCH", str(exc)), "FAILED")
            if lifecycle is None:
                return self._finish(record, self._error("SESSION_NOT_FOUND", "session lifecycle record not found"), "FAILED")
            key = (project_id, session_id)
            retained_handle = self._session_server_handles.get(key)
            if scoped_provider is not None and retained_handle is not None:
                process = getattr(retained_handle, "process", None)
                try:
                    from ._windows_t037 import is_native_suspended_child
                    native_cleanup_candidate = is_native_suspended_child(process)
                except Exception:
                    native_cleanup_candidate = False
                native_already_terminal = (
                    native_cleanup_candidate and retained_handle.retired is True
                    and getattr(process, "_closed", False) is True
                    and type(getattr(process, "returncode", None)) is int
                )
                if native_cleanup_candidate and not native_already_terminal:
                    try:
                        origin, audit = self._authorize_managed_stop_effect(
                            project_id, session_id, authorization_ref, retained_handle,
                            allow_never_resumed=True,
                        )
                        self.store.add_event(record["job_id"], "ManagedStopAuthorization", {
                            "project_id": project_id, "session_id": session_id,
                            "request_id": record["request_id"],
                            "operation_id": record["operation_id"],
                            "origin_state": origin.handoff_state, **audit,
                        })
                    except ExecutionContractError as exc:
                        unknown = exc.code == "MANAGED_STOP_ORIGIN_UNKNOWN"
                        return self._finish(record, self._exception(exc), "UNKNOWN" if unknown else "FAILED")
                    except Exception as exc:
                        return self._finish(record, self._error(
                            "MANAGED_STOP_AUDIT_UNAVAILABLE", "scoped stop authorization audit could not be persisted",
                            data={"session_id": session_id, "server_stopped": False},
                            cause_type=type(exc).__name__, safe_retry=False,
                        ), "FAILED")
            native_result = self._stop_retained_native_server(record, lifecycle, key, retained_handle, authorization_digest)
            if native_result is not None:
                return native_result
            if lifecycle["state"] == "STOPPED":
                return self._finish(record, {"success": True, "data": {
                    "project_id": project_id, "session_id": session_id,
                    "state": "STOPPED", "already_stopped": True, "server_stopped": True,
                }}, "SUCCEEDED")
            if lifecycle.get("server_ownership") != "mcp_managed":
                return self._finish(record, self._error(
                    "SERVER_OWNERSHIP_MISMATCH", "session.stop never terminates a shared or user-owned Server",
                    data={"session_id": session_id, "server_ownership": lifecycle.get("server_ownership"),
                          "server_stopped": False}, safe_retry=False,
                ), "FAILED")
            key = (project_id, session_id)
            if lifecycle["state"] in {"UNKNOWN", "STOPPING"}:
                return self._finish(record, self._error(
                    "EXECUTION_STATE_UNKNOWN", "session has an unresolved lifecycle state; Server remains running",
                    data={"session_id": session_id, "state": lifecycle.get("state"),
                          "client_state": lifecycle.get("client_state"),
                          "server_stopped": False}, execution_state_unknown=True,
                ), "UNKNOWN")
            if (lifecycle["state"] != "DISCONNECTED"
                    or lifecycle.get("client_state") not in {"DISCONNECTED", "RETIRED"}):
                return self._finish(record, self._error(
                    "SESSION_CLIENT_NOT_RETIRED", "disconnect and, when present, retire the Worker before session.stop",
                    data={"session_id": session_id, "state": lifecycle.get("state"),
                          "client_state": lifecycle.get("client_state"), "server_stopped": False},
                    safe_retry=True,
                ), "FAILED")
            if key in self._session_worker_handles:
                return self._finish(record, self._error(
                    "WORKER_BINDING_UNKNOWN", "session.stop requires the retained Worker handle to be retired first",
                    data={"session_id": session_id, "server_stopped": False,
                          "worker_handle_preserved": True}, safe_retry=False,
                ), "FAILED")
            pending = self._session_has_unresolved_jobs(
                project_id, session_id, excluding_operation_id=record["operation_id"],
            )
            if pending:
                return self._finish(record, self._error(
                    "SESSION_BINDING_BUSY", "owned Server has unresolved accepted work and remains running",
                    data={"session_id": session_id, "unresolved_job_ids": [job["job_id"] for job in pending],
                          "server_stopped": False}, safe_retry=False,
                ), "FAILED")
            try:
                handle, identity = self._owned_server_handle(project_id, session_id, lifecycle)
            except OwnedServerError as exc:
                return self._finish(record, self._error(
                    "SERVER_OWNERSHIP_UNKNOWN", str(exc),
                    data={"session_id": session_id, "server_handle_preserved": True,
                          "server_stopped": False}, execution_state_unknown=True,
                ), "UNKNOWN")
            other_binding = self._other_session_binding_uses_owned_server(key, identity)
            if other_binding is not False:
                unknown = other_binding is None
                return self._finish(record, self._error(
                    "SERVER_ENDPOINT_BINDING_UNKNOWN" if unknown else "SERVER_ENDPOINT_IN_USE",
                    "other known session bindings could not be ruled out; owned Server remains running"
                    if unknown else "another known session may still use this owned Server",
                    data={"session_id": session_id, "server_stopped": False,
                          "engine_dispatched": False},
                    execution_state_unknown=unknown, safe_retry=not unknown,
                ), "UNKNOWN" if unknown else "FAILED")
            if scoped_provider is not None:
                try:
                    origin, audit = self._authorize_managed_stop_effect(
                        project_id, session_id, authorization_ref, handle,
                    )
                    self.store.add_event(record["job_id"], "ManagedStopAuthorization", {
                        "project_id": project_id, "session_id": session_id,
                        "request_id": record["request_id"],
                        "operation_id": record["operation_id"],
                        "origin_state": origin.handoff_state, **audit,
                    })
                except ExecutionContractError as exc:
                    unknown = exc.code == "MANAGED_STOP_ORIGIN_UNKNOWN"
                    return self._finish(record, self._exception(exc), "UNKNOWN" if unknown else "FAILED")
                except Exception as exc:
                    return self._finish(record, self._error(
                        "MANAGED_STOP_AUDIT_UNAVAILABLE", "scoped stop authorization audit could not be persisted",
                        data={"session_id": session_id, "server_stopped": False},
                        cause_type=type(exc).__name__, safe_retry=False,
                    ), "FAILED")
            stopping = self._updated_session_lifecycle(
                lifecycle, state="STOPPING", client_state=lifecycle["client_state"],
                worker_instance_id=lifecycle["worker_instance_id"],
                worker_epoch=lifecycle["worker_epoch"],
                server_instance_id=lifecycle["server_instance_id"],
            )
            lifecycle = self.session_lifecycle.save(stopping, expected_revision=lifecycle["revision"])
            try:
                stop_evidence = self.session_server_launcher.stop(handle)
                if (not isinstance(stop_evidence, Mapping) or stop_evidence.get("server_stopped") is not True
                        or stop_evidence.get("child_reaped") is not True
                        or stop_evidence.get("listener_absent") is not True
                        or stop_evidence.get("pid") != identity.pid
                        or stop_evidence.get("birth") != identity.birth):
                    raise OwnedServerError("Server stop adapter returned incomplete exact-exit evidence",
                                           handle=handle, uncertain=True)
                self._close_t037_session_factory(key)
                stopped = self._updated_session_lifecycle(
                    lifecycle, state="STOPPED", client_state=lifecycle["client_state"],
                    worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                    server_instance_id=None, server_state="STOPPED", server_ownership="unknown",
                    server_process_identity=None,
                )
                lifecycle = self.session_lifecycle.save(stopped, expected_revision=lifecycle["revision"])
                self._session_server_handles.pop(key, None)
                self._session_runtime_configs.pop(key, None)
                self._session_process_identities.pop(key, None)
            except Exception as exc:
                try:
                    unknown = self._updated_session_lifecycle(
                        lifecycle, state="UNKNOWN", client_state=lifecycle["client_state"],
                        worker_instance_id=lifecycle["worker_instance_id"],
                        worker_epoch=lifecycle["worker_epoch"],
                        server_instance_id=lifecycle["server_instance_id"],
                    )
                    self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
                except Exception:
                    pass
                return self._finish(record, self._error(
                    "EXECUTION_STATE_UNKNOWN", "owned Server stop/reap could not be fully confirmed; exact handle retained",
                    data={"session_id": session_id, "server_handle_preserved": True,
                          "server_stopped": False, "cause_type": type(exc).__name__},
                    execution_state_unknown=True,
                ), "UNKNOWN")
            digest = authorization_digest
            return self._finish(record, {"success": True, "data": {
                "project_id": project_id, "session_id": session_id,
                "state": "STOPPED", "server_stopped": True,
                "stop_evidence": dict(stop_evidence),
                "authorization_ref_sha256": digest,
                "worker_client_state": lifecycle["client_state"],
            }}, "SUCCEEDED")

    def _dispatch_session_connect(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        from ._execution_contract import canonical_request_hash

        project_id = routed["project_id"]
        idempotency_key = routed["idempotency_key"]
        request_id = routed.get("request_id") or execution.get("request_id") or str(uuid4())
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", "session.connect request_id must be a non-empty string")
        requested_session_id = routed.get("session_id")
        if requested_session_id is not None and (
            not isinstance(requested_session_id, str) or not requested_session_id.strip()
        ):
            raise ExecutionContractError("INVALID_REQUEST", "session.connect session_id must be a non-empty string")
        endpoint = routed["endpoint"]
        host, port = endpoint.get("host"), endpoint.get("port")
        if not isinstance(host, str) or not host.strip() or type(port) is not int or not 1 <= port <= 65535:
            raise ExecutionContractError("INVALID_REQUEST", "session.connect endpoint is malformed")
        credentials_ref = routed.get("credentials_ref")
        if credentials_ref is not None and (not isinstance(credentials_ref, str) or not credentials_ref.strip()):
            raise ExecutionContractError("INVALID_REQUEST", "credentials_ref must be a non-empty trusted reference")

        t037_factory = None
        if self._windows_t037_profile is not None:
            self._require_t037_policy("session.connect")
            if requested_session_id is None:
                raise ExecutionContractError(
                    "T037_POLICY_UNVERIFIED",
                    "T037 session.connect requires the exact daemon-owned Server session identity",
                    stage="validation", details={"dispatch_performed": False},
                )
            t037_factory = self._session_t037_process_factories.get((project_id, requested_session_id))
            if t037_factory is None:
                raise ExecutionContractError(
                    "T037_POLICY_UNVERIFIED",
                    "T037 session.connect has no retained same-session Server/Worker Job binding",
                    stage="validation", details={"dispatch_performed": False},
                )
            t037_factory.preflight()

        self.project_authority.authorize_operation(project_id, "project_write")
        timeouts = self._timeouts(execution)
        semantic_arguments = {key: value for key, value in routed.items()
                              if key not in {"idempotency_key", "request_id", "credentials_ref"}}
        if credentials_ref is not None:
            semantic_arguments["credentials_ref_sha256"] = hashlib.sha256(credentials_ref.encode("utf-8")).hexdigest()
        request_hash = canonical_request_hash(
            "session.connect", semantic_arguments, None, None,
            project_id=project_id,
        )
        session_id = requested_session_id or ("session-" + uuid4().hex)
        metadata = {
            "project_id": project_id,
            "session_id": session_id,
            "runtime_id": routed["runtime_id"],
            "endpoint": {"host": host, "port": port},
            "credentials_configured": credentials_ref is not None,
        }
        try:
            record, reused = self.store.begin(
                request_id=request_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                operation="session.connect",
                metadata=metadata,
                timeouts=timeouts,
            )
        except IdempotencyConflict as exc:
            raise ExecutionContractError("IDEMPOTENCY_CONFLICT", str(exc)) from exc
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(record, session_id=record.get("metadata", {}).get("session_id"))

        session_id = record["metadata"]["session_id"]
        project_record = self.project_authority.get_project(project_id)
        project_root = Path(project_record["workspace"]).resolve(strict=True)
        with self._session_connect_lock:
            if self._closing:
                return self._finish(record, self._error(
                    "CONTROL_DAEMON_CLOSING",
                    "session connect was admitted before shutdown but reached the birth gate after close began",
                    data={"project_id": project_id, "session_id": session_id,
                          "engine_dispatched": False, "worker_birth_performed": False},
                    safe_retry=False,
                ), "FAILED")
            key = (project_id, session_id)
            existing_lifecycle = None
            owned_server_handle = None
            owned_process = None
            server_ownership = "shared"
            server_state = "SHARED"
            server_process_record = None
            if requested_session_id is not None:
                try:
                    existing_lifecycle = self.session_lifecycle.get(project_id, session_id)
                except SessionLifecycleProjectConflict as exc:
                    return self._finish(record, self._error("PROJECT_IDENTITY_MISMATCH", str(exc)), "FAILED")
                if existing_lifecycle is None:
                    return self._finish(record, self._error(
                        "SESSION_NOT_FOUND", "explicit session_id must name a prior session.start lifecycle",
                        data={"session_id": session_id, "engine_dispatched": False}, safe_retry=False,
                    ), "FAILED")
                if (existing_lifecycle.get("server_ownership") != "mcp_managed"
                        or existing_lifecycle.get("server_state") != "MCP_MANAGED"
                        or existing_lifecycle.get("runtime_id") != routed["runtime_id"]
                        or existing_lifecycle.get("endpoint") != {"host": host, "port": port}
                        or existing_lifecycle.get("state") != "DISCONNECTED"
                        or existing_lifecycle.get("client_state") != "DISCONNECTED"):
                    return self._finish(record, self._error(
                        "SERVER_OWNERSHIP_MISMATCH",
                        "explicit session_id does not identify a disconnected, matching MCP-managed endpoint",
                        data={"session_id": session_id, "engine_dispatched": False}, safe_retry=False,
                    ), "FAILED")
                if key in self._session_worker_handles:
                    return self._finish(record, self._error(
                        "WORKER_BINDING_UNKNOWN", "prior Worker handle must be reconnected or retired before a new attach",
                        data={"session_id": session_id, "engine_dispatched": False,
                              "worker_handle_preserved": True}, safe_retry=False,
                    ), "FAILED")
                try:
                    owned_server_handle, owned_process = self._owned_server_handle(
                        project_id, session_id, existing_lifecycle,
                    )
                    server_ownership = "mcp_managed"
                    server_state = "MCP_MANAGED"
                    server_process_record = dict(existing_lifecycle["server_process_identity"])
                except OwnedServerError as exc:
                    return self._finish(record, self._error(
                        "SERVER_OWNERSHIP_UNKNOWN", str(exc),
                        data={"session_id": session_id, "engine_dispatched": False,
                              "server_handle_preserved": True}, execution_state_unknown=True,
                    ), "UNKNOWN")
            active = [row for row in self.session_lifecycle.list_for_project(project_id)
                      if row.get("endpoint") == {"host": host, "port": port}
                      and row.get("session_id") != session_id
                      and row.get("state") in {"CONNECTING", "CONNECTED", "UNKNOWN", "STOPPING"}]
            if requested_session_id is None:
                owned_targets = [row for row in self.session_lifecycle.list_for_project(project_id)
                                 if row.get("endpoint") == {"host": host, "port": port}
                                 and row.get("server_ownership") == "mcp_managed"
                                 and row.get("state") not in {"STOPPED", "LOST"}]
                if owned_targets:
                    return self._finish(record, self._error(
                        "SESSION_ID_REQUIRED", "attach to a session.start Server with its exact session_id",
                        data={"session_id": owned_targets[0]["session_id"], "engine_dispatched": False},
                        safe_retry=False,
                    ), "FAILED")
            owned_conflict = self._owned_server_endpoint_conflict(project_id, session_id, host, port)
            if owned_conflict is not False:
                unknown = owned_conflict is None
                return self._finish(record, self._error(
                    "SERVER_ENDPOINT_OWNERSHIP_UNKNOWN" if unknown else "SERVER_ENDPOINT_OWNERSHIP_CONFLICT",
                    "daemon could not prove that this endpoint is independent of an owned Server"
                    if unknown else "endpoint is reserved by another daemon-owned session",
                    data={"engine_dispatched": False, "worker_birth_performed": False},
                    execution_state_unknown=unknown, safe_retry=False,
                ), "UNKNOWN" if unknown else "FAILED")
            if active:
                result = self._error("SESSION_ALREADY_ACTIVE", "an active or uncertain session already targets this endpoint",
                                     data={"session_id": session_id, "existing_session_id": active[0]["session_id"],
                                           "engine_dispatched": False}, safe_retry=False)
                self.store.update_job(record["job_id"], "RUNNING")
                return self._finish(record, result, "FAILED")

            self.store.update_job(record["job_id"], "RUNNING", {"session_id": session_id, "engine_dispatched": False})
            self.store.add_event(record["job_id"], "RUNNING", {"operation_id": record["operation_id"], "session_id": session_id})
            if existing_lifecycle is None:
                lifecycle = self.session_lifecycle.save(new_lifecycle_record(
                    project_id=project_id, session_id=session_id, state="CONNECTING",
                    runtime_id=routed["runtime_id"], endpoint={"host": host, "port": port},
                    client_state="DISCONNECTED", server_state="SHARED", server_ownership="shared",
                ))
            else:
                lifecycle = self.session_lifecycle.save(self._updated_session_lifecycle(
                    existing_lifecycle, state="CONNECTING", client_state="DISCONNECTED",
                    worker_instance_id=existing_lifecycle.get("worker_instance_id"),
                    worker_epoch=None, server_instance_id=None,
                ), expected_revision=existing_lifecycle["revision"])

            def connection_lifecycle(state: str, client_state: str, *, worker_id=None,
                                     epoch=None, server_id=None, health=None):
                return new_lifecycle_record(
                    project_id=project_id, session_id=session_id, state=state,
                    runtime_id=routed["runtime_id"], endpoint={"host": host, "port": port},
                    client_state=client_state, server_state=server_state,
                    server_ownership=server_ownership,
                    worker_instance_id=worker_id, worker_epoch=epoch,
                    server_instance_id=server_id,
                    server_process_identity=server_process_record,
                    health=health,
                )
            backend = None
            worker = None
            attached = None
            dispatched = False
            try:
                self.project_authority.authorize_operation(project_id, "project_write")
                runtime = self._session_runtime_configs.get(key) if owned_server_handle is not None else None
                if runtime is None:
                    if owned_server_handle is not None:
                        raise ExecutionContractError(
                            "RUNTIME_CONFIGURATION_REQUIRED",
                            "daemon no longer retains the exact runtime configuration for this owned Server",
                        )
                    runtime = self._resolve_session_runtime(routed["runtime_id"], project_id, session_id, project_root)
                self._session_runtime_configs[(project_id, session_id)] = runtime
                credentials = self._resolve_session_credentials(credentials_ref)
                self._session_credentials_refs[(project_id, session_id)] = credentials_ref
                private_home = session_state_directory(runtime.session_state_root, project_id, session_id)
                backend = ManagedBackend(
                    private_home / "backend", self.store,
                    registry=self._default_backend.registry,
                    project_root=project_root,
                    session_worker_factory=self.session_worker_factory,
                    session_peer_observer=self.session_peer_observer,
                    host_permission_ceiling=self._default_backend.host_permission_ceiling,
                )
                backend.project_authorizer = self.project_authority.authorize_operation
                backend.scoped_host_provider = self._scoped_host_provider
                self._session_backends[(project_id, session_id)] = backend

                def worker_event(event):
                    self.store.add_event(record["job_id"], "worker_request", self._redact_session_worker_event(event))

                attached = backend.connect_session(
                    runtime=runtime, project_id=project_id, session_id=session_id,
                    host=host, port=port, operation_id=record["operation_id"],
                    request_id=request_id, event_callback=worker_event,
                    credentials=credentials, rpc_timeout_s=timeouts["rpc_timeout_s"],
                    project_permissions=project_record.get("policy", {}).get("permissions", []),
                    server_ownership=server_ownership, owned_process=owned_process,
                    owned_server_handle=owned_server_handle,
                    worker_process_factory=t037_factory,
                )
                dispatched = True
                worker = attached["worker"]
                self._session_worker_handles[(project_id, session_id)] = worker
                self._remember_session_worker_child((project_id, session_id), worker)
                reply = attached["reply"]
                from ._java_worker import _structured_worker_unknown
                if _structured_worker_unknown(reply):
                    raise SessionConnectFailure(
                        "EXECUTION_STATE_UNKNOWN", "Worker connect result is unresolved",
                        safe_retry=False, uncertain=True, dispatched=True, worker=worker, reply=reply,
                    )
                peer = attached["peer"]
                identity = attached["worker_identity"]
                endpoint_identity = SessionEndpointIdentity(
                    host, port, reply["generation"], observed_peer=peer, owned_process=owned_process,
                )
                context = SessionRuntimeContext(
                    project_id=project_id, session_id=session_id, project_root=project_root,
                    runtime=runtime, endpoint=endpoint_identity, backend=backend,
                    worker_instance_id=reply["instance_id"], worker=worker,
                    service=backend.service, client=worker.client(),
                    server_handle=owned_server_handle.process if owned_server_handle is not None else None,
                    process_identity=owned_process,
                    remote_client_factory=worker.client, server_ownership=server_ownership,
                    client_connected=True, connected_host=host, connected_port=port,
                    server_started_by_mcp=(server_ownership == "mcp_managed"),
                    health_snapshot={"status": "HEALTHY", "source": "worker-connect-reply+observed-peer"},
                )
                self.session_registry.register(context)
                lifecycle = self.session_lifecycle.save(connection_lifecycle(
                    "CONNECTED", "CONNECTED", worker_id=reply["instance_id"],
                    epoch=reply["generation"], server_id=attached["server_instance_id"],
                    health={"status": "HEALTHY", "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "source": "worker-connect-reply+observed-peer"},
                ), expected_revision=lifecycle["revision"])
                result = {"success": True, "data": {
                    "project_id": project_id, "session_id": session_id,
                    "runtime_id": runtime.runtime_id, "endpoint": {"host": host, "port": port},
                    "observed_peer": {"address": peer.address, "port": peer.port},
                    "worker_instance_id": reply["instance_id"], "worker_epoch": reply["generation"],
                    "server_instance_id": attached["server_instance_id"],
                    "remote_engine_version": reply["engine_version"],
                    "remote_engine_build": identity["remote_engine_build"],
                    "remote_engine_build_source": identity["remote_engine_build_source"],
                    "server_ownership": server_ownership, "credentials_configured": credentials_ref is not None,
                }}
                return self._finish(record, result, "SUCCEEDED")
            except SessionConnectFailure as exc:
                worker = exc.worker or worker
                dispatched = dispatched or exc.dispatched
                if worker is not None:
                    self._session_worker_handles[(project_id, session_id)] = worker
                from ._windows_t037 import is_native_retained_child
                native_process = getattr(worker, "_process", None)
                if is_native_retained_child(native_process) and native_process._owner is worker:
                    persistence_error = None
                    try:
                        self._record_retained_native_child(record, (project_id, session_id), worker)
                        self._remember_session_worker_child((project_id, session_id), worker)
                        lifecycle = self.session_lifecycle.save(connection_lifecycle("UNKNOWN", "UNKNOWN"),
                            expected_revision=lifecycle["revision"])
                    except Exception as native_persist_exc:
                        persistence_error = type(native_persist_exc).__name__
                    return self._finish(record, self._error("EXECUTION_STATE_UNKNOWN", "native Worker birth/cleanup is uncertain; actual owner retained",
                        data={"session_id": session_id, "engine_dispatched": bool(dispatched),
                              "worker_handle_preserved": True, "child_effect_possible": True,
                              "ownership_persist_error_type": persistence_error},
                        execution_state_unknown=True, safe_retry=False), "UNKNOWN")
                runtime_meta = exc.runtime_metadata or {}
                remote_reply = exc.reply or {}
                from ._java_worker import _structured_worker_unknown
                verified_reply = {} if _structured_worker_unknown(remote_reply) else remote_reply
                verified_runtime = {} if _structured_worker_unknown(runtime_meta) else runtime_meta
                self._bind_session_job_to_worker(
                    record, project_id=project_id, session_id=session_id,
                    worker_instance_id=verified_reply.get("instance_id") or verified_runtime.get("instance_id"),
                    worker_epoch=verified_reply.get("generation") or verified_runtime.get("generation"),
                )
                uncertain = exc.uncertain
                retirement_error = None
                worker_retired = worker is None
                if not uncertain and worker is not None:
                    try:
                        # PersistentJavaWorker.close() returns only after its
                        # exact child has exited. A raised close leaves the
                        # handle live/unknown and must block any replacement.
                        worker.close()
                        worker_retired = True
                    except Exception as close_exc:
                        retirement_error = close_exc
                        uncertain = True
                if uncertain:
                    if worker is not None:
                        # Preserve exact Popen/PID/birth identity whenever the
                        # uncertain attach still has a live child. Recovery may
                        # use it for a read-only classification, but never
                        # upgrades an identity that this path could not verify.
                        self._remember_session_worker_child((project_id, session_id), worker)
                    state = "UNKNOWN"
                    client_state = "CONNECTED" if verified_reply.get("connected") is True or verified_runtime.get("connected") is True else "UNKNOWN"
                    worker_id = verified_reply.get("instance_id") or verified_runtime.get("instance_id")
                    epoch = verified_reply.get("generation") or verified_runtime.get("generation")
                    server_id = None
                    if verified_reply.get("connected") is True and isinstance(verified_reply.get("engine_version"), str):
                        peer = verified_reply.get("observed_peer")
                        if isinstance(peer, Mapping):
                            try:
                                server_id = ManagedBackend._session_server_instance_id(
                                    CanonicalSocket(peer["address"], peer["port"]), verified_reply,
                                )
                            except Exception:
                                server_id = None
                    lifecycle = self.session_lifecycle.save(connection_lifecycle(
                        state, client_state,
                        worker_id=worker_id if isinstance(worker_id, str) else None,
                        epoch=epoch if type(epoch) is int and epoch > 0 else None,
                        server_id=server_id,
                    ), expected_revision=lifecycle["revision"])
                    failure_code = exc.code if exc.uncertain else "EXECUTION_STATE_UNKNOWN"
                    failure_message = (str(exc) if exc.uncertain else
                                       "session Worker retirement could not be confirmed after a pre-connect failure")
                    result = self._error(failure_code, failure_message, data={
                        "project_id": project_id, "session_id": session_id,
                        "state": "UNKNOWN", "engine_dispatched": dispatched,
                        "safe_retry": False, "worker_handle_preserved": worker is not None,
                        **({"worker_close_failure_type": type(retirement_error).__name__}
                           if retirement_error is not None else {}),
                    }, safe_retry=False, execution_state_unknown=True)
                    return self._finish(record, result, "UNKNOWN")

                lifecycle = self.session_lifecycle.save(connection_lifecycle(
                    "DISCONNECTED", "DISCONNECTED",
                ), expected_revision=lifecycle["revision"])
                if worker is not None:
                    if worker_retired:
                        self._session_worker_handles.pop((project_id, session_id), None)
                result = self._error(exc.code, str(exc), data={
                    "project_id": project_id, "session_id": session_id,
                    "state": "DISCONNECTED", "engine_dispatched": dispatched,
                    "safe_retry": exc.safe_retry,
                }, safe_retry=exc.safe_retry)
                return self._finish(record, result, "FAILED")
            except ExecutionContractError as exc:
                if dispatched and attached is not None:
                    worker = attached["worker"]
                    self._session_worker_handles[(project_id, session_id)] = worker
                    reply = attached["reply"]
                    self._bind_session_job_to_worker(
                        record, project_id=project_id, session_id=session_id,
                        worker_instance_id=reply.get("instance_id"),
                        worker_epoch=reply.get("generation"),
                    )
                    lifecycle = self.session_lifecycle.save(connection_lifecycle(
                        "UNKNOWN", "CONNECTED", worker_id=reply.get("instance_id"),
                        epoch=reply.get("generation"), server_id=attached.get("server_instance_id"),
                    ), expected_revision=lifecycle["revision"])
                    result = self._error(
                        "EXECUTION_STATE_UNKNOWN",
                        "Worker attached, but durable session registration failed; preserve this Worker for reconciliation",
                        data={"project_id": project_id, "session_id": session_id,
                              "state": "UNKNOWN", "engine_dispatched": True,
                              "worker_handle_preserved": True, "cause_code": exc.code},
                        execution_state_unknown=True,
                    )
                    return self._finish(record, result, "UNKNOWN")
                lifecycle = self.session_lifecycle.save(connection_lifecycle(
                    "DISCONNECTED", "DISCONNECTED",
                ), expected_revision=lifecycle["revision"])
                result = self._exception(exc)
                return self._finish(record, result, "FAILED")
            except Exception as exc:
                if worker is not None:
                    self._session_worker_handles[(project_id, session_id)] = worker
                from ._windows_t037 import is_native_retained_child
                native_process = getattr(worker, "_process", None)
                if is_native_retained_child(native_process) and native_process._owner is worker:
                    persistence_error = None
                    try:
                        self._record_retained_native_child(record, (project_id, session_id), worker)
                        self._remember_session_worker_child((project_id, session_id), worker)
                        lifecycle = self.session_lifecycle.save(connection_lifecycle("UNKNOWN", "UNKNOWN"),
                            expected_revision=lifecycle["revision"])
                    except Exception as native_persist_exc:
                        persistence_error = type(native_persist_exc).__name__
                    return self._finish(record, self._error("EXECUTION_STATE_UNKNOWN", "native Worker birth/cleanup is uncertain; actual owner retained",
                        data={"session_id": session_id, "engine_dispatched": bool(dispatched),
                              "worker_handle_preserved": True, "child_effect_possible": True,
                              "ownership_persist_error_type": persistence_error},
                        execution_state_unknown=True, safe_retry=False), "UNKNOWN")
                if dispatched:
                    try:
                        runtime_meta = worker.runtime_metadata() if worker is not None else {}
                    except Exception:
                        runtime_meta = {}
                    self._bind_session_job_to_worker(
                        record, project_id=project_id, session_id=session_id,
                        worker_instance_id=runtime_meta.get("instance_id"),
                        worker_epoch=runtime_meta.get("generation"),
                    )
                    lifecycle = self.session_lifecycle.save(connection_lifecycle(
                        "UNKNOWN", "UNKNOWN",
                    ), expected_revision=lifecycle["revision"])
                    result = self._error("EXECUTION_STATE_UNKNOWN", "session connect completed without durable identity confirmation",
                                         data={"session_id": session_id, "engine_dispatched": True,
                                               "worker_handle_preserved": worker is not None},
                                         execution_state_unknown=True)
                    return self._finish(record, result, "UNKNOWN")
                self._log_exception()
                lifecycle = self.session_lifecycle.save(connection_lifecycle(
                    "DISCONNECTED", "DISCONNECTED",
                ), expected_revision=lifecycle["revision"])
                result = self._error("RUNTIME_CONFIGURATION_REQUIRED", "session Worker configuration failed before connect dispatch",
                                     data={"session_id": session_id, "engine_dispatched": False},
                                     cause_type=type(exc).__name__, safe_retry=True)
                return self._finish(record, result, "FAILED")

    def _begin_session_mutation(self, operation: str, routed: dict[str, Any],
                                execution: dict[str, Any]):
        """Persist one project/session lifecycle mutation before Worker RPC."""
        project_id, session_id = routed["project_id"], routed["session_id"]
        idempotency_key = routed["idempotency_key"]
        request_id = routed.get("request_id") or execution.get("request_id") or str(uuid4())
        if not isinstance(request_id, str) or not request_id:
            raise ExecutionContractError("INVALID_REQUEST", f"{operation} request_id must be a non-empty string")
        persisted_arguments = {
            key: value for key, value in routed.items()
            if key not in {"idempotency_key", "request_id", "authorization_ref"}
        }
        semantic_arguments = dict(persisted_arguments)
        if "authorization_ref" in routed:
            reference = routed["authorization_ref"]
            if not isinstance(reference, str) or not reference.strip() or len(reference) > 512:
                raise ExecutionContractError("AUTHORIZATION_REQUIRED", "authorization_ref is malformed")
            persisted_arguments["authorization_ref_sha256"] = hashlib.sha256(reference.encode("utf-8")).hexdigest()
            semantic_arguments["authorization_ref_sha256"] = persisted_arguments["authorization_ref_sha256"]
        request_hash = canonical_request_hash(
            operation, semantic_arguments, None, None, project_id=project_id,
        )
        try:
            record, reused = self.store.begin(
                request_id=request_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                operation=operation,
                metadata={
                    "operation": operation,
                    "project_id": project_id,
                    "session_id": session_id,
                    "arguments": persisted_arguments,
                    "execution": {"project_id": project_id, "session_id": session_id},
                },
                timeouts=self._timeouts(execution),
            )
        except IdempotencyConflict as exc:
            raise ExecutionContractError("IDEMPOTENCY_CONFLICT", str(exc)) from exc
        return record, reused

    def _start_session_mutation_record(self, record, *, operation: str, session_id: str) -> None:
        self.store.update_job(record["job_id"], "RUNNING", {
            "control_plane": True,
            "operation": operation,
            "session_id": session_id,
            "engine_dispatched": False,
        })
        self.store.add_event(record["job_id"], "RUNNING", {
            "operation_id": record["operation_id"],
            "session_id": session_id,
            "engine_dispatched": False,
        })

    def _session_jobs_for_project(self, project_id: str) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.store.list_jobs(offset=offset, limit=1000, project_id=project_id)
            jobs.extend(page)
            if len(page) < 1000:
                return jobs
            offset += len(page)

    @staticmethod
    def _job_belongs_to_session(job: Mapping[str, Any], project_id: str, session_id: str) -> bool:
        metadata = job.get("metadata")
        if not isinstance(metadata, Mapping):
            return False
        binding = metadata.get("runtime_binding")
        if isinstance(binding, Mapping) and (
            binding.get("project_id") == project_id and binding.get("session_id") == session_id
        ):
            return True
        for value in (metadata, metadata.get("execution"), metadata.get("arguments")):
            if isinstance(value, Mapping) and (
                value.get("project_id") == project_id and value.get("session_id") == session_id
            ):
                return True
        return False

    def _session_has_unresolved_jobs(self, project_id: str, session_id: str,
                                     *, excluding_operation_id: str | None = None) -> list[dict[str, Any]]:
        return [
            job for job in self._session_jobs_for_project(project_id)
            if job.get("operation_id") != excluding_operation_id
            and self._job_belongs_to_session(job, project_id, session_id)
            and job.get("status") not in TERMINAL
            and not self._job_quiescence_proven(job)
        ]

    def _session_recovery_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        """Verify the append-only proof used to release one session job gate."""
        if self._is_artifact_register_job(job):
            return False
        job_id = job.get("job_id")
        operation_id = job.get("operation_id")
        metadata = job.get("metadata")
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping)
                or metadata.get("reconciled_quiescent") is not True):
            return False
        binding = metadata.get("runtime_binding")
        execution = metadata.get("execution")
        if not isinstance(binding, Mapping) or binding.get("kind") != "registered_session" or not isinstance(execution, Mapping):
            return False
        operation = job.get("operation")
        if (job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or not isinstance(operation, Mapping)
                or operation.get("status") not in {"UNKNOWN", "RECONCILING"}):
            return False
        result = job.get("result")
        if not isinstance(result, Mapping):
            return False
        try:
            current_result_digest = session_recovery_evidence_sha256({
                "source_result": self._redact_session_worker_event(dict(result)),
            })
        except Exception:
            return False
        try:
            event = self.store.session_recovery_resolution(job_id)
        except Exception:
            return False
        if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
            return False
        proof = dict(event["metadata"])
        supplied_digest = proof.pop("evidence_sha256", None)
        if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                or session_recovery_evidence_sha256(proof) != supplied_digest):
            return False
        pointer = metadata.get("session_recovery_resolution")
        proof_binding = proof.get("worker_binding")
        source_ref = execution.get("model_ref")
        return bool(
            isinstance(pointer, Mapping)
            and isinstance(source_ref, Mapping)
            and pointer.get("event_id") == event.get("id")
            and pointer.get("evidence_sha256") == supplied_digest
            and proof.get("schema_version") == 1
            and proof.get("source_job_id") == job_id
            and proof.get("source_operation_id") == operation_id
            and proof.get("source_status") == job.get("status")
            and proof.get("source_operation_status") == operation.get("status")
            and proof.get("source_result_sha256") == current_result_digest
            and proof.get("source_status") in {"UNKNOWN", "RECONCILING"}
            and proof.get("resolution_scope") == "WORKER_REQUEST_QUIESCENCE_ONLY"
            and proof.get("replay_performed") is False
            and proof.get("new_worker_created") is False
            and proof.get("outcome_resolution") == "UNVERIFIED_HISTORICAL_UNKNOWN"
            and isinstance(proof_binding, Mapping)
            and all(proof_binding.get(key) == binding.get(key) for key in (
                "kind", "project_id", "session_id", "worker_instance_id", "worker_epoch",
            ))
            and proof.get("model_ref") == source_ref
            and isinstance(proof.get("model_revision"), Mapping)
            and proof.get("model_revision", {}).get("observed_revision") == pointer.get("model_revision")
            and pointer.get("worker_binding") == proof_binding
        )

    def _session_lifecycle_recovery_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        """Validate one atomic, request-quiescence-only lifecycle resolution."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        metadata, operation = job.get("metadata"), job.get("operation")
        if (isinstance(operation, Mapping)
                and operation.get("operation") == "session.start"):
            return self._session_start_lifecycle_recovery_resolution_is_valid(job)
        if (isinstance(operation, Mapping) and operation.get("operation") == "session.connect"
                and isinstance(metadata, Mapping)
                and isinstance(metadata.get("session_lifecycle_recovery_resolution"), Mapping)
                and metadata["session_lifecycle_recovery_resolution"].get("resolution_scope")
                    == _ABANDONED_CONNECT_SCOPE):
            return self._session_connect_abandonment_resolution_is_valid(job)
        if (isinstance(operation, Mapping) and operation.get("operation") == "session.stop"
                and isinstance(metadata, Mapping)
                and isinstance(metadata.get("session_lifecycle_recovery_resolution"), Mapping)
                and metadata["session_lifecycle_recovery_resolution"].get("resolution_scope")
                    == _ABANDONED_STOP_SCOPE):
            return self._session_stop_abandonment_resolution_is_valid(job)
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping) or not isinstance(operation, Mapping)
                or metadata.get("reconciled_quiescent") is not True
                or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("operation") not in {
                    "session.connect", "session.disconnect", "session.reconnect",
                }):
            return False
        result = job.get("result")
        if not isinstance(result, Mapping):
            return False
        try:
            result_digest = session_recovery_evidence_sha256({"source_result": dict(result)})
            event = self.store.session_lifecycle_recovery_resolution(job_id)
        except Exception:
            return False
        if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
            return False
        proof = dict(event["metadata"])
        supplied_digest = proof.pop("evidence_sha256", None)
        if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                or session_recovery_evidence_sha256(proof) != supplied_digest):
            return False
        pointer = metadata.get("session_lifecycle_recovery_resolution")
        transition = proof.get("lifecycle_transition")
        target = transition.get("target_lifecycle") if isinstance(transition, Mapping) else None
        try:
            target_record = validate_lifecycle_record(target) if isinstance(target, Mapping) else None
        except Exception:
            target_record = None
        worker_observation = proof.get("worker_observation")
        source_session = metadata.get("session_id")
        source_project = metadata.get("project_id")
        source_operation = operation.get("operation")
        original_binding = proof.get("original_worker_binding")
        binding = metadata.get("runtime_binding")
        binding_matches = (
            isinstance(binding, Mapping) and binding.get("kind") == "registered_session"
            and isinstance(original_binding, Mapping)
            and original_binding.get("kind") == "registered_session"
            and original_binding.get("project_id") == binding.get("project_id") == source_project
            and original_binding.get("session_id") == binding.get("session_id") == source_session
            and original_binding.get("worker_instance_id") == binding.get("worker_instance_id")
            and original_binding.get("worker_epoch") == binding.get("worker_epoch")
            and type(original_binding.get("worker_epoch")) is int
            and original_binding.get("worker_epoch") > 0
        )
        scope = proof.get("resolution_scope")
        classification = proof.get("classification")
        request_observations = proof.get("request_observations")
        terminal_replies = proof.get("terminal_reply_identities")
        if (not isinstance(worker_observation, Mapping)
                or worker_observation.get("remote_engine_health_claim") is not False
                or not isinstance(request_observations, list)
                or not isinstance(terminal_replies, list)
                or not binding_matches):
            return False
        arguments = metadata.get("arguments") if isinstance(metadata.get("arguments"), Mapping) else {}
        retire_requested = source_operation == "session.disconnect" and arguments.get("retire_worker") is True
        reconnect_baseline = proof.get("reconnect_baseline")
        expected_kinds: list[str]
        if source_operation == "session.connect":
            expected_kinds = ["connect"]
        elif source_operation == "session.disconnect":
            expected_kinds = ([] if retire_requested and not terminal_replies else ["disconnect"])
        else:
            if (not isinstance(reconnect_baseline, Mapping)
                    or type(reconnect_baseline.get("detach_required")) is not bool
                    or reconnect_baseline.get("operation_id") != operation_id
                    or reconnect_baseline.get("project_id") != source_project
                    or reconnect_baseline.get("session_id") != source_session
                    or reconnect_baseline.get("worker_instance_id") != original_binding.get("worker_instance_id")
                    or reconnect_baseline.get("worker_epoch") != original_binding.get("worker_epoch")
                    or not isinstance(reconnect_baseline.get("observed_peer"), Mapping)):
                return False
            expected_kinds = (["disconnect", "connect"]
                              if reconnect_baseline.get("detach_required") else ["connect"])
        if [item.get("kind") for item in terminal_replies if isinstance(item, Mapping)] != expected_kinds:
            return False
        if len(terminal_replies) != len(expected_kinds) or len(request_observations) != len(expected_kinds):
            return False
        expected_request_ids = []
        if source_operation == "session.connect":
            expected_request_ids = [operation.get("request_id")]
        elif source_operation == "session.disconnect":
            expected_request_ids = ([] if not expected_kinds else [f"{operation_id}:disconnect"])
        else:
            expected_request_ids = ([f"{operation_id}:disconnect", f"{operation_id}:connect"]
                                    if reconnect_baseline.get("detach_required")
                                    else [f"{operation_id}:connect"])
        for index, (reply, observation, kind, request_id) in enumerate(zip(
                terminal_replies, request_observations, expected_kinds, expected_request_ids)):
            if (not isinstance(reply, Mapping) or not isinstance(observation, Mapping)
                    or reply.get("kind") != kind or reply.get("status") != "SUCCEEDED"
                    or reply.get("request_id") != request_id
                    or reply.get("worker_instance_id") != original_binding.get("worker_instance_id")
                    or type(reply.get("worker_epoch")) is not int or reply.get("worker_epoch") < 1
                    or not isinstance(reply.get("reply_sha256"), str) or len(reply["reply_sha256"]) != 64
                    or observation.get("request_id") != request_id
                    or observation.get("kind") != kind
                    or observation.get("source_operation_id") != operation_id
                    or observation.get("status") != "SUCCEEDED"
                    or observation.get("terminal") is not True
                    or observation.get("request_id_match") is not True
                    or observation.get("request_type_match") is not True
                    or not isinstance(observation.get("reply_sha256"), str)
                    or len(observation["reply_sha256"]) != 64):
                return False
        if scope == "SESSION_LIFECYCLE_RPC_TERMINAL_QUIESCENCE":
            if source_operation in {"session.connect", "session.reconnect"}:
                connection = proof.get("connection_observation")
                if (not isinstance(connection, Mapping)
                        or classification != "CONNECTED_EXACT_REPLY_WORKER_AND_PEER"
                        or worker_observation.get("state") != "LIVE_EXACT"
                        or worker_observation.get("runtime_pid_matches") is not True
                        or worker_observation.get("process_birth_matches") is not True
                        or type(worker_observation.get("pid")) is not int
                        or worker_observation.get("pid") <= 1
                        or type(worker_observation.get("start_epoch_ms")) is not int
                        or worker_observation.get("start_epoch_ms") <= 0
                        or target_record.get("state") != "CONNECTED"
                        or target_record.get("client_state") != "CONNECTED"
                        or target_record.get("worker_instance_id") != original_binding.get("worker_instance_id")
                        or target_record.get("worker_epoch") != connection.get("worker_epoch")
                        or target_record.get("server_instance_id") != connection.get("server_instance_id")
                        or connection.get("worker_instance_id") != original_binding.get("worker_instance_id")
                        or connection.get("remote_health_claim") is not False
                        or not isinstance(connection.get("endpoint"), Mapping)
                        or connection.get("endpoint") != target_record.get("endpoint")
                        or not isinstance(connection.get("observed_peer"), Mapping)
                        or connection.get("observed_peer", {}).get("port") != target_record.get("endpoint", {}).get("port")
                        or not isinstance(connection.get("remote_engine_version"), str)
                        or not connection.get("remote_engine_version")
                        or not isinstance(connection.get("connect_reply_sha256"), str)
                        or connection.get("connect_reply_sha256") != terminal_replies[-1].get("reply_sha256")
                        or worker_observation.get("instance_id") != connection.get("worker_instance_id")
                        or worker_observation.get("generation") != connection.get("worker_epoch")
                        or worker_observation.get("connected") is not True):
                    return False
                remote_build = connection.get("remote_engine_build")
                expected_build_source = "remote-connect-reply" if isinstance(remote_build, str) and remote_build else "NOT_REPORTED"
                if (connection.get("remote_engine_build_source") != expected_build_source
                        or (remote_build is None and terminal_replies[-1].get("engine_build") is not None)
                        or (remote_build is not None and terminal_replies[-1].get("engine_build") != remote_build)
                        or terminal_replies[-1].get("server") != (
                            f"{connection['endpoint']['host']}:{connection['endpoint']['port']}"
                        )
                        or terminal_replies[-1].get("engine_version") != connection.get("remote_engine_version")):
                    return False
                if source_operation == "session.connect":
                    if terminal_replies[0].get("worker_epoch") != original_binding.get("worker_epoch"):
                        return False
                else:
                    detach_required = reconnect_baseline.get("detach_required")
                    if (connection.get("reconnect_detach_required") is not detach_required
                            or (detach_required and (
                                terminal_replies[0].get("connected") is not False
                                or terminal_replies[0].get("worker_epoch") <= original_binding.get("worker_epoch")
                                or terminal_replies[-1].get("worker_epoch") <= terminal_replies[0].get("worker_epoch")
                            ))
                            or (not detach_required and terminal_replies[-1].get("worker_epoch") <= original_binding.get("worker_epoch"))
                            or connection.get("observed_peer") != reconnect_baseline.get("observed_peer")
                            or (isinstance(reconnect_baseline.get("remote_engine_version"), str)
                                and reconnect_baseline.get("remote_engine_version")
                                != connection.get("remote_engine_version"))
                            or (isinstance(reconnect_baseline.get("remote_engine_build"), str)
                                and reconnect_baseline.get("remote_engine_build")
                                and reconnect_baseline.get("remote_engine_build")
                                != connection.get("remote_engine_build"))):
                        return False
            else:
                reply = terminal_replies[0] if terminal_replies else None
                if (source_operation != "session.disconnect" or not isinstance(reply, Mapping)
                        or reply.get("connected") is not False
                        or reply.get("worker_epoch") <= original_binding.get("worker_epoch")
                        or reply.get("worker_epoch") != target_record.get("worker_epoch")
                        or reply.get("worker_instance_id") != target_record.get("worker_instance_id")):
                    return False
                exited = classification == "DISCONNECT_TERMINAL_WORKER_EXITED_NO_RETIREMENT_PROOF"
                if exited:
                    if (target_record.get("state") != "UNKNOWN"
                            or target_record.get("client_state") != "UNKNOWN"
                            or worker_observation.get("state") != "EXITED_EXACT_UNREAPED"
                            or type(worker_observation.get("pid")) is not int
                            or worker_observation.get("pid") <= 1
                            or type(worker_observation.get("start_epoch_ms")) is not int
                            or worker_observation.get("start_epoch_ms") <= 0):
                        return False
                elif (classification != "DISCONNECTED_EXACT_WORKER_EPOCH"
                      or worker_observation.get("state") != "LIVE_EXACT"
                      or worker_observation.get("runtime_pid_matches") is not True
                      or worker_observation.get("process_birth_matches") is not True
                      or type(worker_observation.get("pid")) is not int
                      or worker_observation.get("pid") <= 1
                      or type(worker_observation.get("start_epoch_ms")) is not int
                      or worker_observation.get("start_epoch_ms") <= 0
                      or target_record.get("state") != "DISCONNECTED"
                      or target_record.get("client_state") != "DISCONNECTED"
                      or worker_observation.get("instance_id") != reply.get("worker_instance_id")
                      or worker_observation.get("generation") != reply.get("worker_epoch")
                      or worker_observation.get("connected") is not False):
                    return False
        elif scope == "SESSION_WORKER_RETIRED_EXACT":
            close_hash = proof.get("worker_close_event_sha256")
            reaped_hash = proof.get("worker_close_reaped_event_sha256")
            try:
                events = self._session_job_events(job_id)
                close_events = [item for item in events if item.get("event") == "WorkerCloseStarted"]
                reaped_events = [item for item in events if item.get("event") == "WorkerCloseReaped"]
            except Exception:
                return False
            if (not retire_requested or classification != "EXACT_WORKER_RETIRED"
                    or len(close_events) != 1 or not isinstance(close_events[0].get("metadata"), Mapping)
                    or len(reaped_events) != 1 or not isinstance(reaped_events[0].get("metadata"), Mapping)
                    or not isinstance(close_hash, str) or len(close_hash) != 64
                    or not isinstance(reaped_hash, str) or len(reaped_hash) != 64
                    or session_recovery_evidence_sha256({
                        "worker_close_started": dict(close_events[0]["metadata"]),
                    }) != close_hash
                    or session_recovery_evidence_sha256({
                        "worker_close_reaped": dict(reaped_events[0]["metadata"]),
                    }) != reaped_hash):
                return False
            close = close_events[0]["metadata"]
            reaped = reaped_events[0]["metadata"]
            if (close.get("operation_id") != operation_id
                    or close.get("project_id") != source_project
                    or close.get("session_id") != source_session
                    or close.get("worker_close_started") is not True
                    or close.get("pre_close_client_state") != "DISCONNECTED"
                    or close.get("pre_close_worker_epoch") != close.get("worker_epoch")
                    or close.get("worker_instance_id") != original_binding.get("worker_instance_id")
                    or target_record.get("state") != "DISCONNECTED"
                    or target_record.get("client_state") != "RETIRED"
                    or target_record.get("worker_instance_id") != close.get("worker_instance_id")
                    or target_record.get("worker_epoch") != close.get("worker_epoch")
                    or target_record.get("server_instance_id") is not None
                    or worker_observation.get("state") != "EXITED_EXACT"
                    or worker_observation.get("wait_confirmed") is not True
                    or worker_observation.get("exact_popen_handle") is not True
                    or worker_observation.get("wait_evidence_source") != "persisted_worker_close_reaped_event"
                    or worker_observation.get("pid") != close.get("pid")
                    or worker_observation.get("start_epoch_ms") != close.get("start_epoch_ms")
                    or reaped.get("operation_id") != operation_id
                    or reaped.get("project_id") != source_project
                    or reaped.get("session_id") != source_session
                    or reaped.get("worker_instance_id") != close.get("worker_instance_id")
                    or reaped.get("worker_epoch") != close.get("worker_epoch")
                    or reaped.get("pid") != close.get("pid")
                    or reaped.get("start_epoch_ms") != close.get("start_epoch_ms")
                    or reaped.get("worker_close_started_sha256") != close_hash
                    or reaped.get("wait_confirmed") is not True
                    or reaped.get("exact_popen_handle") is not True
                    or type(reaped.get("exit_code")) is not int
                    or reaped.get("wait_returncode") != reaped.get("exit_code")
                    or worker_observation.get("exit_code") != reaped.get("exit_code")
                    or worker_observation.get("wait_returncode") != reaped.get("wait_returncode")):
                return False
            if close.get("disconnect_rpc_dispatched") is True:
                reply = terminal_replies[0] if len(terminal_replies) == 1 else None
                if (not isinstance(reply, Mapping) or reply.get("kind") != "disconnect"
                        or reply.get("request_id") != close.get("disconnect_request_id")
                        or reply.get("worker_epoch") != close.get("worker_epoch")
                        or reply.get("reply_sha256") != close.get("disconnect_reply_sha256")):
                    return False
            elif (close.get("disconnect_rpc_dispatched") is not False
                  or terminal_replies or request_observations
                  or close.get("disconnect_request_id") is not None
                  or close.get("disconnect_reply_sha256") is not None
                  or close.get("worker_epoch") != original_binding.get("worker_epoch")):
                return False
        else:
            return False
        return bool(
            isinstance(target_record, Mapping)
            and isinstance(transition, Mapping)
            and isinstance(pointer, Mapping)
            and pointer.get("event_id") == event.get("id")
            and pointer.get("evidence_sha256") == supplied_digest
            and pointer.get("project_id") == source_project
            and pointer.get("session_id") == source_session
            and pointer.get("lifecycle_revision") == target_record.get("revision")
            and proof.get("schema_version") == 1
            and proof.get("source_job_id") == job_id
            and proof.get("source_operation_id") == operation_id
            and proof.get("source_operation") == source_operation
            and proof.get("source_status") == job.get("status")
            and proof.get("source_operation_status") == operation.get("status")
            and proof.get("source_result_sha256") == result_digest
            and proof.get("source_status") in {"UNKNOWN", "RECONCILING"}
            and scope in {"SESSION_LIFECYCLE_RPC_TERMINAL_QUIESCENCE", "SESSION_WORKER_RETIRED_EXACT"}
            and proof.get("replay_performed") is False
            and proof.get("new_worker_created") is False
            and isinstance(worker_observation, Mapping)
            and binding_matches
            and target_record.get("project_id") == source_project
            and target_record.get("session_id") == source_session
            and transition.get("from_state") == "UNKNOWN"
            and type(transition.get("from_revision")) is int
            and type(transition.get("to_revision")) is int
            and transition.get("from_revision") + 1 == transition.get("to_revision")
            and target_record.get("revision") == transition.get("to_revision")
            and proof.get("project_id") == source_project
            and proof.get("session_id") == source_session
        )

    def _session_start_lifecycle_recovery_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        """Validate a current-host quiescence disposition for one old start."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        metadata, operation = job.get("metadata"), job.get("operation")
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping) or not isinstance(operation, Mapping)
                or operation.get("operation") != "session.start"
                or job.get("status") != "UNKNOWN" or operation.get("status") != "UNKNOWN"
                or metadata.get("reconciled_quiescent") is not True):
            return False
        result = job.get("result")
        if not isinstance(result, Mapping) or result.get("success") is not False:
            return False
        try:
            result_digest = session_recovery_evidence_sha256({"source_result": dict(result)})
            event = self.store.session_lifecycle_recovery_resolution(job_id)
        except Exception:
            return False
        if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
            return False
        proof = dict(event["metadata"])
        supplied_digest = proof.pop("evidence_sha256", None)
        if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                or session_recovery_evidence_sha256(proof) != supplied_digest):
            return False
        required = {
            "schema_version", "source_job_id", "source_operation_id",
            "source_request_id", "source_idempotency_key", "source_request_hash",
            "session_recovery_operation_id", "session_recovery_job_id",
            "session_recovery_request_id", "session_recovery_idempotency_key",
            "project_id", "session_id", "runtime_id", "source_operation",
            "source_status", "source_operation_status", "source_result_sha256",
            "original_unknown_reason", "startup_observations_sha256",
            "observed_at_utc", "control_daemon_identity", "process_inventory",
            "listener_inventory", "resolution_scope", "classification",
            "replay_performed", "new_worker_created", "lifecycle_transition",
        }
        if set(proof) != required:
            return False
        source_result = dict(result)
        source_execution = source_result.get("execution")
        source_request_id = operation.get("request_id")
        source_key = operation.get("idempotency_key")
        source_hash = operation.get("request_hash")
        source_project = metadata.get("project_id")
        source_session = metadata.get("session_id")
        runtime_id = metadata.get("runtime_id")
        if (not isinstance(source_execution, Mapping)
                or source_execution.get("request_id") != source_request_id
                or source_execution.get("operation_id") != operation_id
                or source_execution.get("request_hash") != source_hash
                or source_execution.get("idempotency_key") != source_key
                or source_execution.get("job_id") != job_id):
            return False
        control = proof.get("control_daemon_identity")
        processes = proof.get("process_inventory")
        listeners = proof.get("listener_inventory")
        transition = proof.get("lifecycle_transition")
        pointer = metadata.get("session_lifecycle_recovery_resolution")
        target = transition.get("target_lifecycle") if isinstance(transition, Mapping) else None
        try:
            target_record = validate_lifecycle_record(target) if isinstance(target, Mapping) else None
        except Exception:
            target_record = None
        if (not isinstance(control, Mapping)
                or set(control) != {"pid", "process_start_epoch_ms", "singleton_lock_held"}
                or type(control.get("pid")) is not int or control.get("pid", 0) <= 1
                or type(control.get("process_start_epoch_ms")) is not int
                or control.get("process_start_epoch_ms", 0) <= 0
                or control.get("singleton_lock_held") is not True
                or not isinstance(processes, Mapping)
                or set(processes) != {
                    "status", "candidate_count", "unresolved_candidate_count",
                    "task_owned_match_count", "canonical_engine_match_count",
                    "startup_pid_count", "startup_pid_live_count", "startup_pid_unresolved_count",
                }
                or processes.get("status") != "COMPLETE"
                or any(type(processes.get(key)) is not int or processes[key] < 0 for key in (
                    "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_count", "startup_pid_live_count",
                    "startup_pid_unresolved_count",
                ))
                or any(processes.get(key) != 0 for key in (
                    "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_live_count",
                    "startup_pid_unresolved_count",
                ))
                or not isinstance(listeners, Mapping)
                or set(listeners) != {
                    "status", "rows_scanned", "owner_query_unresolved_count",
                    "task_owned_match_count", "canonical_engine_match_count",
                }
                or listeners.get("status") != "COMPLETE"
                or any(type(listeners.get(key)) is not int or listeners[key] < 0 for key in (
                    "rows_scanned", "owner_query_unresolved_count", "task_owned_match_count",
                    "canonical_engine_match_count",
                ))
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count",
                    "canonical_engine_match_count",
                ))
                or not isinstance(transition, Mapping)
                or not isinstance(pointer, Mapping)
                or target_record is None):
            return False
        if (proof.get("schema_version") != 1
                or proof.get("source_job_id") != job_id
                or proof.get("source_operation_id") != operation_id
                or proof.get("source_request_id") != source_request_id
                or proof.get("source_idempotency_key") != source_key
                or proof.get("source_request_hash") != source_hash
                or proof.get("source_operation") != "session.start"
                or proof.get("source_status") != "UNKNOWN"
                or proof.get("source_operation_status") != "UNKNOWN"
                or proof.get("source_result_sha256") != result_digest
                or proof.get("project_id") != source_project
                or proof.get("session_id") != source_session
                or proof.get("runtime_id") != runtime_id
                or proof.get("resolution_scope") != "ABANDONED_UNKNOWN_START_CURRENT_HOST_QUIESCENCE"
                or proof.get("classification") != "ABANDONED_UNKNOWN_START_CURRENT_HOST_QUIESCENCE"
                or proof.get("replay_performed") is not False
                or proof.get("new_worker_created") is not False
                or not isinstance(proof.get("observed_at_utc"), str)
                or not isinstance(proof.get("original_unknown_reason"), str)
                or not proof["original_unknown_reason"]):
            return False
        try:
            recovery_operation = self.store.get_operation(proof["session_recovery_operation_id"])
            recovery_job = self.store.operation_job(proof["session_recovery_operation_id"])
        except Exception:
            return False
        if (not isinstance(recovery_operation, Mapping) or not isinstance(recovery_job, Mapping)
                or recovery_operation.get("operation") != "session.recover"
                or recovery_operation.get("request_id") != proof["session_recovery_request_id"]
                or recovery_operation.get("idempotency_key") != proof["session_recovery_idempotency_key"]
                or recovery_job.get("job_id") != proof["session_recovery_job_id"]
                or recovery_job.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}
                or recovery_operation.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}):
            return False
        recovery_metadata = recovery_job.get("metadata")
        if (not isinstance(recovery_metadata, Mapping)
                or recovery_metadata.get("project_id") != source_project
                or recovery_metadata.get("session_id") != source_session):
            return False
        try:
            startup_events = [item for item in self._session_job_events(job_id)
                              if item.get("event") == "SessionServerStartupObservation"]
            startup_digest = session_recovery_evidence_sha256({
                "startup_observations": [
                    {"id": int(item["id"]), "metadata": item["metadata"]}
                    for item in startup_events
                ],
            })
        except Exception:
            return False
        if proof.get("startup_observations_sha256") != startup_digest:
            return False
        lifecycle_transition = transition
        return bool(
            pointer.get("event_id") == event.get("id")
            and pointer.get("evidence_sha256") == supplied_digest
            and pointer.get("project_id") == source_project
            and pointer.get("session_id") == source_session
            and pointer.get("lifecycle_revision") == target_record.get("revision")
            and pointer.get("resolution_scope") == proof.get("resolution_scope")
            and lifecycle_transition.get("from_state") == "UNKNOWN"
            and type(lifecycle_transition.get("from_revision")) is int
            and type(lifecycle_transition.get("to_revision")) is int
            and lifecycle_transition.get("from_revision") + 1 == lifecycle_transition.get("to_revision")
            and target_record.get("revision") == lifecycle_transition.get("to_revision")
            and target_record.get("project_id") == source_project
            and target_record.get("session_id") == source_session
            and target_record.get("runtime_id") == runtime_id
            and target_record.get("state") == "STOPPED"
            and target_record.get("endpoint") is None
            and target_record.get("client_state") == "DISCONNECTED"
            and target_record.get("server_state") == "STOPPED"
            and target_record.get("server_ownership") == "unknown"
            and target_record.get("server_process_identity") is None
            and target_record.get("health") == {"status": "UNKNOWN", "observed_at": None, "source": None}
        )

    @staticmethod
    def _session_job_contains_model_ref(value: Any) -> bool:
        if isinstance(value, Mapping):
            for key, child in value.items():
                if key == "model_ref" and child is not None:
                    return True
                if key == "model_refs" and child:
                    return True
                if ControlDaemon._session_job_contains_model_ref(child):
                    return True
        elif isinstance(value, (list, tuple)):
            return any(ControlDaemon._session_job_contains_model_ref(child) for child in value)
        return False

    def _session_connect_history_before_recovery(self, project_id: str, session_id: str,
                                                recovery_job_id: str, *,
                                                allowed_operations: set[str] | frozenset[str] | None = None,
                                                include_operation_identity: bool = False,
                                                ) -> tuple[list[dict[str, Any]] | None, str | None, str | None]:
        """Snapshot only session jobs older than this recovery, so later sessions do not rewrite it."""
        jobs = self._session_jobs_for_project(project_id)
        positions = [index for index, item in enumerate(jobs) if item.get("job_id") == recovery_job_id]
        if len(positions) != 1:
            return None, None, "RECOVERY_JOB_ORDER_UNAVAILABLE"
        history = [item for item in jobs[positions[0] + 1:]
                   if self._job_belongs_to_session(item, project_id, session_id)]
        allowed = (allowed_operations if allowed_operations is not None else {
            "session.start", "session.connect", "session.recover", "session.inspect", "session.health",
        })
        for item in history:
            operation = item.get("operation")
            name = operation.get("operation") if isinstance(operation, Mapping) else None
            if name not in allowed:
                return None, None, "SESSION_HAS_DEPENDENT_OPERATION"
            if self._session_job_contains_model_ref((item.get("metadata"), item.get("result"), operation)):
                return None, None, "SESSION_HAS_MODEL_REF"
        snapshot = [{
            "job_id": item.get("job_id"), "operation_id": item.get("operation_id"),
            "operation": (item.get("operation") or {}).get("operation")
                if isinstance(item.get("operation"), Mapping) else None,
            "status": item.get("status"),
            "metadata_sha256": session_recovery_evidence_sha256({"metadata": {
                key: value for key, value in (item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}).items()
                if key not in {"reconciled_quiescent", "session_lifecycle_recovery_resolution"}
            }}),
            "result_sha256": session_recovery_evidence_sha256({"result": item.get("result")}),
        } for item in history]
        if include_operation_identity:
            for item, entry in zip(history, snapshot):
                operation = item.get("operation")
                if not isinstance(operation, Mapping):
                    return None, None, "SESSION_OPERATION_IDENTITY_UNAVAILABLE"
                entry.update({key: operation.get(key) for key in (
                    "status", "request_id", "idempotency_key", "request_hash",
                )})
        return history, session_recovery_evidence_sha256({"session_history": snapshot}), None

    def _session_connect_terminal_failure(self, job: Mapping[str, Any]
                                          ) -> tuple[dict[str, Any] | None, str | None]:
        """Read exactly one durable submitted/observed failed connect RPC; never poll or replay it."""
        operation = job.get("operation")
        metadata = job.get("metadata")
        result = job.get("result")
        if (job.get("status") not in {"UNKNOWN", "RECONCILING"} or not isinstance(operation, Mapping)
                or operation.get("operation") != "session.connect"
                or operation.get("status") != job.get("status")
                or not isinstance(metadata, Mapping) or not isinstance(result, Mapping)
                or result.get("success") is not False):
            return None, "CONNECT_SOURCE_NOT_EXACT_UNKNOWN"
        execution = result.get("execution")
        if (not isinstance(execution, Mapping)
                or any(execution.get(key) != operation.get(key)
                       for key in ("request_id", "operation_id", "request_hash", "idempotency_key"))
                or execution.get("job_id") != job.get("job_id")):
            return None, "CONNECT_RESULT_BINDING_MISMATCH"
        error = result.get("error")
        data = result.get("data")
        if (not isinstance(error, Mapping) or error.get("execution_state_unknown") is not True
                or not isinstance(data, Mapping) or data.get("engine_dispatched") is not True):
            return None, "CONNECT_RESULT_NOT_DISPATCHED_UNKNOWN"
        binding = metadata.get("runtime_binding")
        project_id, session_id = metadata.get("project_id"), metadata.get("session_id")
        if (not isinstance(binding, Mapping) or binding.get("kind") != "registered_session"
                or binding.get("project_id") != project_id or binding.get("session_id") != session_id
                or not isinstance(binding.get("worker_instance_id"), str)
                or type(binding.get("worker_epoch")) is not int or binding["worker_epoch"] < 1):
            return None, "CONNECT_WORKER_BINDING_UNAVAILABLE"
        request_id = operation.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return None, "CONNECT_REQUEST_ID_UNAVAILABLE"
        events = self._session_job_events(str(job.get("job_id")))
        worker_events = [item for item in events if item.get("event") == "worker_request"]
        submitted = [item for item in worker_events
                     if isinstance(item.get("metadata"), Mapping)
                     and item["metadata"].get("phase") == "submitted"]
        observed = [item for item in worker_events
                    if isinstance(item.get("metadata"), Mapping)
                    and item["metadata"].get("phase") == "observed"]
        if len(worker_events) != 2 or len(submitted) != 1 or len(observed) != 1:
            return None, "CONNECT_WORKER_EVENT_COUNT_NOT_EXACT"
        submitted_row, observed_row = submitted[0], observed[0]
        sub, obs = submitted_row["metadata"], observed_row["metadata"]
        reply = obs.get("reply")
        source_endpoint = metadata.get("endpoint")
        submitted_body, observed_body = sub.get("metadata"), obs.get("metadata")
        exact_request_body = lambda body: (
            isinstance(body, Mapping)
            and isinstance(source_endpoint, Mapping)
            and body.get("type") == "connect"
            and body.get("request_id") == request_id
            and body.get("host") == source_endpoint.get("host")
            and type(body.get("port")) is int
            and body.get("port") == source_endpoint.get("port")
        )
        if (sub.get("operation_id") != job.get("operation_id")
                or obs.get("operation_id") != job.get("operation_id")
                or sub.get("request_id") != request_id or obs.get("request_id") != request_id
                or sub.get("kind") != "connect" or obs.get("kind") != "connect"
                or type(submitted_row.get("id")) is not int or type(observed_row.get("id")) is not int
                or submitted_row["id"] >= observed_row["id"]
                or not exact_request_body(submitted_body) or not exact_request_body(observed_body)
                or any(submitted_body.get(key) != observed_body.get(key)
                       for key in ("type", "request_id", "host", "port"))
                or not isinstance(sub.get("request_hash"), str)
                or len(sub["request_hash"]) != 64 or obs.get("request_hash") != sub.get("request_hash")
                or not isinstance(reply, Mapping) or reply.get("request_id") != request_id
                or reply.get("type") != "connect" or reply.get("status") != "FAILED"
                or obs.get("status") != "FAILED" or not isinstance(reply.get("failure"), Mapping)
                or not isinstance(reply["failure"].get("code"), str)
                or not (reply.get("execution_state_unknown") is True
                        or reply["failure"].get("execution_state_unknown") is True)):
            return None, "CONNECT_TERMINAL_FAILURE_BINDING_MISMATCH"
        safe_reply = self._redact_session_worker_event(dict(reply))
        return {
            "request_id": request_id,
            "request_hash": sub["request_hash"],
            "submitted_event_id": submitted_row.get("id"),
            "observed_event_id": observed_row.get("id"),
            "reply_sha256": session_recovery_evidence_sha256({"worker_reply": safe_reply}),
            "failure_code": reply["failure"]["code"],
            "worker_binding": {key: binding[key] for key in (
                "kind", "project_id", "session_id", "worker_instance_id", "worker_epoch",
            )},
        }, None

    def _session_connect_start_binding(self, history: list[dict[str, Any]], *, project_id: str,
                                       session_id: str, runtime_id: str,
                                       endpoint: Mapping[str, Any],
                                       process_record: Mapping[str, Any]
                                       ) -> tuple[dict[str, Any] | None, str | None]:
        starts = [item for item in history
                  if isinstance(item.get("operation"), Mapping)
                  and item["operation"].get("operation") == "session.start"]
        if len(starts) != 1:
            return None, "EXACT_PRIOR_SUCCESSFUL_START_NOT_UNIQUE"
        start = starts[0]
        op = start.get("operation")
        meta = start.get("metadata")
        result = start.get("result")
        data = result.get("data") if isinstance(result, Mapping) else None
        if (start.get("status") != "SUCCEEDED" or not isinstance(op, Mapping)
                or op.get("status") != "SUCCEEDED" or not isinstance(meta, Mapping)
                or meta.get("project_id") != project_id or meta.get("session_id") != session_id
                or meta.get("runtime_id") != runtime_id or not isinstance(result, Mapping)
                or result.get("success") is not True or not isinstance(data, Mapping)
                or data.get("project_id") != project_id or data.get("session_id") != session_id
                or data.get("runtime_id") != runtime_id or data.get("server_ownership") != "mcp_managed"
                or data.get("endpoint") != endpoint or data.get("server_process_identity") != process_record):
            return None, "PRIOR_START_RESULT_BINDING_MISMATCH"
        start_exec = result.get("execution")
        if (not isinstance(start_exec, Mapping)
                or any(start_exec.get(key) != op.get(key)
                       for key in ("request_id", "operation_id", "request_hash", "idempotency_key"))
                or start_exec.get("job_id") != start.get("job_id")):
            return None, "PRIOR_START_REQUEST_BINDING_MISMATCH"
        events = [item for item in self._session_job_events(str(start.get("job_id")))
                  if item.get("event") == "SessionServerStartupObservation"]
        exact = [item for item in events if isinstance(item.get("metadata"), Mapping)
                 and item["metadata"].get("event") in {"BIRTH_OBSERVED", "READY"}
                 and item["metadata"].get("pid") == process_record.get("pid")
                 and item["metadata"].get("birth") == process_record.get("birth")
                 and item["metadata"].get("project_id") == project_id
                 and item["metadata"].get("session_id") == session_id
                 and item["metadata"].get("runtime_id") == runtime_id
                 and item["metadata"].get("request_id") == op.get("request_id")
                 and item["metadata"].get("operation_id") == op.get("operation_id")
                 and item["metadata"].get("job_id") == start.get("job_id")]
        if not exact:
            return None, "PRIOR_START_PROCESS_BIRTH_EVENT_MISSING"
        digest = session_recovery_evidence_sha256({
            "startup_observations": [{"id": int(item["id"]), "metadata": item["metadata"]}
                                     for item in events],
        })
        return {
            "job_id": start["job_id"], "operation_id": start["operation_id"],
            "result_sha256": session_recovery_evidence_sha256({"source_result": dict(result)}),
            "startup_observations_sha256": digest,
        }, None

    def _session_connect_abandonment_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        """Validate an append-only, no-ModelRef connect abandonment proof after daemon restart."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        metadata, operation, result = job.get("metadata"), job.get("operation"), job.get("result")
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping) or not isinstance(operation, Mapping)
                or not isinstance(result, Mapping) or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("operation") != "session.connect"
                or operation.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") != job.get("status")
                or metadata.get("reconciled_quiescent") is not True):
            return False
        try:
            event = self.store.session_lifecycle_recovery_resolution(job_id)
            result_digest = session_recovery_evidence_sha256({"source_result": dict(result)})
        except Exception:
            return False
        if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
            return False
        proof = dict(event["metadata"])
        supplied_digest = proof.pop("evidence_sha256", None)
        if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                or session_recovery_evidence_sha256(proof) != supplied_digest):
            return False
        required = {
            "schema_version", "source_job_id", "source_operation_id", "source_request_id",
            "source_idempotency_key", "source_request_hash", "session_recovery_operation_id",
            "session_recovery_job_id", "session_recovery_request_id", "session_recovery_idempotency_key",
            "project_id", "session_id", "runtime_id", "source_operation", "source_status",
            "source_operation_status", "source_result_sha256", "original_unknown_reason",
            "prior_start_job_id", "prior_start_operation_id", "prior_start_result_sha256",
            "startup_observations_sha256", "session_history_job_count", "session_history_sha256",
            "endpoint", "server_process_identity", "server_pid_observation", "connect_request",
            "observed_at_utc", "control_daemon_identity", "process_inventory", "listener_inventory",
            "worker_observation", "original_worker_binding", "request_observations",
            "terminal_reply_identities", "reconnect_baseline", "connection_observation",
            "worker_close_event_sha256", "worker_close_reaped_event_sha256", "resolution_scope",
            "classification", "replay_performed", "new_worker_created", "lifecycle_transition",
        }
        if set(proof) != required:
            return False
        source_execution = result.get("execution")
        project_id, session_id = metadata.get("project_id"), metadata.get("session_id")
        runtime_id = metadata.get("runtime_id")
        pointer = metadata.get("session_lifecycle_recovery_resolution")
        transition = proof.get("lifecycle_transition")
        target = transition.get("target_lifecycle") if isinstance(transition, Mapping) else None
        try:
            target_record = validate_lifecycle_record(target) if isinstance(target, Mapping) else None
        except Exception:
            target_record = None
        identity = proof.get("server_process_identity")
        connect_request, worker_observation = proof.get("connect_request"), proof.get("worker_observation")
        processes, listeners = proof.get("process_inventory"), proof.get("listener_inventory")
        original_binding = proof.get("original_worker_binding")
        if (not isinstance(source_execution, Mapping) or not isinstance(pointer, Mapping)
                or not isinstance(identity, Mapping) or not isinstance(connect_request, Mapping)
                or not isinstance(worker_observation, Mapping) or not isinstance(processes, Mapping)
                or not isinstance(listeners, Mapping) or not isinstance(original_binding, Mapping)
                or target_record is None):
            return False
        if (any(source_execution.get(key) != operation.get(key)
                for key in ("request_id", "operation_id", "request_hash", "idempotency_key"))
                or source_execution.get("job_id") != job_id
                or proof.get("schema_version") != 1
                or proof.get("source_job_id") != job_id or proof.get("source_operation_id") != operation_id
                or proof.get("source_request_id") != operation.get("request_id")
                or proof.get("source_idempotency_key") != operation.get("idempotency_key")
                or proof.get("source_request_hash") != operation.get("request_hash")
                or proof.get("project_id") != project_id or proof.get("session_id") != session_id
                or proof.get("runtime_id") != runtime_id or proof.get("source_operation") != "session.connect"
                or proof.get("source_status") != job.get("status")
                or proof.get("source_operation_status") != operation.get("status")
                or proof.get("source_status") not in {"UNKNOWN", "RECONCILING"}
                or proof.get("source_operation_status") not in {"UNKNOWN", "RECONCILING"}
                or proof.get("source_status") != proof.get("source_operation_status")
                or proof.get("source_result_sha256") != result_digest
                or proof.get("resolution_scope") != _ABANDONED_CONNECT_SCOPE
                or proof.get("classification") != _ABANDONED_CONNECT_SCOPE
                or proof.get("replay_performed") is not False or proof.get("new_worker_created") is not False
                or not isinstance(proof.get("observed_at_utc"), str)
                or not isinstance(proof.get("original_unknown_reason"), str)
                or not proof["original_unknown_reason"]):
            return False
        error, data = result.get("error"), result.get("data")
        if (not isinstance(error, Mapping) or error.get("execution_state_unknown") is not True
                or not isinstance(data, Mapping) or data.get("engine_dispatched") is not True
                or error.get("code") != proof.get("original_unknown_reason")):
            return False
        binding = metadata.get("runtime_binding")
        if (not isinstance(binding, Mapping) or binding != original_binding
                or binding.get("kind") != "registered_session"
                or binding.get("project_id") != project_id or binding.get("session_id") != session_id
                or identity.get("runtime_id") != runtime_id or identity.get("endpoint") != proof.get("endpoint")
                or metadata.get("endpoint") != proof.get("endpoint")):
            return False
        source_request, source_reason = self._session_connect_terminal_failure(job)
        if (source_reason is not None or not isinstance(source_request, Mapping)
                or any(connect_request.get(key) != source_request.get(key) for key in source_request)):
            return False
        recovery_operation_id = proof.get("session_recovery_operation_id")
        try:
            recovery_operation = self.store.get_operation(recovery_operation_id)
            recovery_job = self.store.operation_job(recovery_operation_id)
        except Exception:
            return False
        if (not isinstance(recovery_operation, Mapping) or not isinstance(recovery_job, Mapping)
                or recovery_operation.get("operation") != "session.recover"
                or recovery_operation.get("request_id") != proof.get("session_recovery_request_id")
                or recovery_operation.get("idempotency_key") != proof.get("session_recovery_idempotency_key")
                or recovery_job.get("job_id") != proof.get("session_recovery_job_id")
                or recovery_job.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}
                or recovery_operation.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}
                or not isinstance(recovery_job.get("metadata"), Mapping)
                or recovery_job["metadata"].get("project_id") != project_id
                or recovery_job["metadata"].get("session_id") != session_id):
            return False
        history, history_digest, history_error = self._session_connect_history_before_recovery(
            project_id, session_id, proof["session_recovery_job_id"],
        )
        if (history_error is not None or not isinstance(history, list)
                or proof.get("session_history_job_count") != len(history)
                or proof.get("session_history_sha256") != history_digest):
            return False
        connects = [item for item in history
                    if isinstance(item.get("operation"), Mapping)
                    and item["operation"].get("operation") == "session.connect"]
        if len(connects) != 1 or connects[0].get("job_id") != job_id:
            return False
        start_binding, start_error = self._session_connect_start_binding(
            history, project_id=project_id, session_id=session_id, runtime_id=runtime_id,
            endpoint=proof.get("endpoint"), process_record=identity,
        )
        if (start_error is not None or not isinstance(start_binding, Mapping)
                or start_binding.get("job_id") != proof.get("prior_start_job_id")
                or start_binding.get("operation_id") != proof.get("prior_start_operation_id")
                or start_binding.get("result_sha256") != proof.get("prior_start_result_sha256")
                or start_binding.get("startup_observations_sha256") != proof.get("startup_observations_sha256")):
            return False
        process_keys = {
            "status", "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
            "canonical_engine_match_count", "startup_pid_count", "startup_pid_live_count",
            "startup_pid_unresolved_count",
        }
        listener_keys = {"status", "rows_scanned", "owner_query_unresolved_count",
                         "task_owned_match_count", "canonical_engine_match_count"}
        if (set(processes) != process_keys or set(listeners) != listener_keys
                or processes.get("status") != "COMPLETE" or listeners.get("status") != "COMPLETE"
                or any(type(processes.get(key)) is not int or processes[key] < 0 for key in process_keys - {"status"})
                or any(type(listeners.get(key)) is not int or listeners[key] < 0 for key in listener_keys - {"status"})
                or any(processes.get(key) != 0 for key in (
                    "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_live_count", "startup_pid_unresolved_count",
                ))
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count", "canonical_engine_match_count",
                )) or processes.get("startup_pid_count", 0) < 1):
            return False
        server_pid = identity.get("pid")
        birth_match = re.fullmatch(r"start_epoch_ms:(\d+)", str(identity.get("birth")))
        pid_observation = proof.get("server_pid_observation")
        if (not isinstance(server_pid, int) or server_pid <= 1 or birth_match is None
                or not isinstance(pid_observation, Mapping)
                or pid_observation != {"state": "EXITED_EXACT", "pid": server_pid,
                                       "birth": identity.get("birth")}):
            return False
        control = proof.get("control_daemon_identity")
        if (not isinstance(control, Mapping)
                or set(control) != {"pid", "process_start_epoch_ms", "singleton_lock_held"}
                or type(control.get("pid")) is not int or control["pid"] <= 1
                or type(control.get("process_start_epoch_ms")) is not int or control["process_start_epoch_ms"] <= 0
                or control.get("singleton_lock_held") is not True
                or worker_observation != {"state": "NO_HOST_PROCESS_CANDIDATE", "remote_engine_health_claim": False}
                or proof.get("request_observations") != [{
                    "request_id": connect_request.get("request_id"), "kind": "connect",
                    "source_operation_id": operation_id, "status": "FAILED", "terminal": True,
                    "request_id_match": True, "request_type_match": True,
                    "reply_sha256": connect_request.get("reply_sha256"),
                }]
                or proof.get("terminal_reply_identities") != [{
                    "request_id": connect_request.get("request_id"), "kind": "connect", "status": "FAILED",
                    "worker_instance_id": binding.get("worker_instance_id"),
                    "worker_epoch": binding.get("worker_epoch"),
                    "failure_code": connect_request.get("failure_code"),
                    "reply_sha256": connect_request.get("reply_sha256"),
                }]
                or proof.get("reconnect_baseline") is not None
                or proof.get("connection_observation") is not None
                or proof.get("worker_close_event_sha256") is not None
                or proof.get("worker_close_reaped_event_sha256") is not None):
            return False
        transition = proof["lifecycle_transition"]
        if (not isinstance(transition, Mapping) or target_record.get("state") != "STOPPED"
                or target_record.get("project_id") != project_id
                or target_record.get("session_id") != session_id
                or target_record.get("runtime_id") != runtime_id
                or target_record.get("client_state") != "DISCONNECTED"
                or target_record.get("server_state") != "STOPPED"
                or target_record.get("server_ownership") != "unknown"
                or target_record.get("endpoint") is not None or target_record.get("worker_instance_id") is not None
                or target_record.get("worker_epoch") is not None or target_record.get("server_instance_id") is not None
                or target_record.get("server_process_identity") is not None
                or target_record.get("health") != {"status": "UNKNOWN", "observed_at": None, "source": None}
                or transition.get("from_state") != "UNKNOWN"
                or type(transition.get("from_revision")) is not int
                or transition.get("to_revision") != transition.get("from_revision") + 1
                or target_record.get("revision") != transition.get("to_revision")):
            return False
        return bool(
            pointer.get("event_id") == event.get("id")
            and pointer.get("evidence_sha256") == supplied_digest
            and pointer.get("project_id") == project_id and pointer.get("session_id") == session_id
            and pointer.get("lifecycle_revision") == target_record.get("revision")
            and pointer.get("resolution_scope") == _ABANDONED_CONNECT_SCOPE
            and transition.get("from_revision") >= 1
        )

    def _session_abandoned_stop_predecessors(
        self, history: list[dict[str, Any]], *, source_job_id: str,
        project_id: str, session_id: str, runtime_id: str,
        endpoint: Mapping[str, Any], process_record: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Bind one stop only to its successful start/connect/retired-disconnect chain."""
        by_name: dict[str, list[dict[str, Any]]] = {}
        for item in history:
            operation = item.get("operation")
            name = operation.get("operation") if isinstance(operation, Mapping) else None
            by_name.setdefault(str(name), []).append(item)
            if item.get("job_id") == source_job_id:
                if (name != "session.stop" or item.get("status") not in {"UNKNOWN", "RECONCILING"}
                        or not isinstance(operation, Mapping)
                        or operation.get("status") != item.get("status")):
                    return None, "STOP_SOURCE_HISTORY_BINDING_MISMATCH"
            elif (item.get("status") not in TERMINAL
                  or not isinstance(operation, Mapping) or operation.get("status") not in TERMINAL):
                return None, "SESSION_HISTORY_HAS_UNRESOLVED_OPERATION"
        if (len(by_name.get("session.start", [])) != 1
                or len(by_name.get("session.connect", [])) != 1
                or len(by_name.get("session.disconnect", [])) != 1
                or len(by_name.get("session.stop", [])) != 1
                or by_name["session.stop"][0].get("job_id") != source_job_id):
            return None, "STOP_PREDECESSOR_HISTORY_NOT_EXACT"

        def bound_result(item: Mapping[str, Any], expected_operation: str) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
            operation, result = item.get("operation"), item.get("result")
            execution = result.get("execution") if isinstance(result, Mapping) else None
            if (not isinstance(operation, Mapping) or operation.get("operation") != expected_operation
                    or item.get("status") != "SUCCEEDED" or operation.get("status") != "SUCCEEDED"
                    or not isinstance(result, Mapping) or result.get("success") is not True
                    or not isinstance(execution, Mapping)
                    or any(execution.get(key) != operation.get(key) for key in (
                        "request_id", "operation_id", "request_hash", "idempotency_key",
                    )) or execution.get("job_id") != item.get("job_id")):
                return None, None
            return operation, result

        start_binding, error = self._session_connect_start_binding(
            history, project_id=project_id, session_id=session_id, runtime_id=runtime_id,
            endpoint=endpoint, process_record=process_record,
        )
        if not isinstance(start_binding, Mapping):
            return None, error or "PRIOR_START_NOT_PROVEN"

        connect = by_name["session.connect"][0]
        connect_operation, connect_result = bound_result(connect, "session.connect")
        connect_meta = connect.get("metadata")
        connect_data = connect_result.get("data") if isinstance(connect_result, Mapping) else None
        if (connect_operation is None or not isinstance(connect_meta, Mapping)
                or not isinstance(connect_data, Mapping)
                or connect_meta.get("project_id") != project_id or connect_meta.get("session_id") != session_id
                or connect_meta.get("runtime_id") != runtime_id or connect_meta.get("endpoint") != endpoint
                or connect_data.get("project_id") != project_id or connect_data.get("session_id") != session_id
                or connect_data.get("runtime_id") != runtime_id or connect_data.get("endpoint") != endpoint
                or connect_data.get("server_ownership") != "mcp_managed"
                or not isinstance(connect_data.get("server_instance_id"), str)
                or not connect_data.get("server_instance_id")
                or not isinstance(connect_data.get("worker_instance_id"), str)
                or type(connect_data.get("worker_epoch")) is not int or connect_data["worker_epoch"] < 1):
            return None, "PRIOR_CONNECT_RESULT_BINDING_MISMATCH"

        disconnect = by_name["session.disconnect"][0]
        disconnect_operation, disconnect_result = bound_result(disconnect, "session.disconnect")
        disconnect_meta = disconnect.get("metadata")
        disconnect_args = disconnect_meta.get("arguments") if isinstance(disconnect_meta, Mapping) else None
        disconnect_data = disconnect_result.get("data") if isinstance(disconnect_result, Mapping) else None
        retirement = disconnect_data.get("worker_retirement") if isinstance(disconnect_data, Mapping) else None
        if (disconnect_operation is None or not isinstance(disconnect_meta, Mapping)
                or not isinstance(disconnect_args, Mapping) or disconnect_args.get("retire_worker") is not True
                or disconnect_meta.get("project_id") != project_id
                or disconnect_meta.get("session_id") != session_id
                or not isinstance(disconnect_data, Mapping)
                or disconnect_data.get("project_id") != project_id
                or disconnect_data.get("session_id") != session_id
                or disconnect_data.get("state") != "DISCONNECTED"
                or disconnect_data.get("client_state") != "RETIRED"
                or disconnect_data.get("server_stopped") is not False
                or disconnect_data.get("worker_handle_preserved") is not False
                or disconnect_data.get("engine_dispatched") is not True
                or disconnect_data.get("disconnect_rpc_dispatched") is not True
                or not isinstance(retirement, Mapping)
                or retirement.get("status") != "RETIRED"
                or retirement.get("exact_popen_handle") is not True
                or retirement.get("birth_identity_matched_before_close") is not True
                or retirement.get("child_exit_confirmed") is not True
                or retirement.get("child_reaped") is not True
                or retirement.get("admission_fence") != "RETIRED"
                or retirement.get("disconnect_rpc_dispatched") is not True
                or retirement.get("worker_close_started") is not True
                or retirement.get("worker_instance_id") != connect_data.get("worker_instance_id")
                or type(retirement.get("worker_epoch")) is not int
                or retirement.get("worker_epoch", 0) <= connect_data.get("worker_epoch", 0)):
            return None, "PRIOR_DISCONNECT_RETIREMENT_RESULT_UNPROVEN"
        retirement_process = retirement.get("process_identity")
        if (not isinstance(retirement_process, Mapping)
                or type(retirement_process.get("pid")) is not int or retirement_process["pid"] <= 1
                or type(retirement_process.get("start_epoch_ms")) is not int
                or retirement_process["start_epoch_ms"] <= 0):
            return None, "PRIOR_DISCONNECT_WORKER_IDENTITY_UNAVAILABLE"

        close_started, close_error = self._session_worker_close_started(disconnect)
        close_reaped, reaped_error = self._session_worker_close_reaped(disconnect)
        if close_error is not None or reaped_error is not None:
            return None, close_error or reaped_error or "PRIOR_DISCONNECT_RETIREMENT_EVENT_UNAVAILABLE"
        close_started_hash = session_recovery_evidence_sha256({"worker_close_started": close_started})
        close_reaped_hash = session_recovery_evidence_sha256({"worker_close_reaped": close_reaped})
        if (not isinstance(close_started, Mapping) or not isinstance(close_reaped, Mapping)
                or close_started.get("project_id") != project_id
                or close_started.get("session_id") != session_id
                or close_started.get("operation_id") != disconnect_operation.get("operation_id")
                or close_started.get("worker_close_started") is not True
                or close_started.get("pre_close_client_state") != "DISCONNECTED"
                or close_started.get("pre_close_worker_epoch") != retirement.get("worker_epoch")
                or close_started.get("worker_instance_id") != retirement.get("worker_instance_id")
                or close_started.get("worker_epoch") != retirement.get("worker_epoch")
                or close_started.get("pid") != retirement_process.get("pid")
                or close_started.get("start_epoch_ms") != retirement_process.get("start_epoch_ms")
                or close_started.get("disconnect_rpc_dispatched") is not True
                or close_started.get("disconnect_request_id") != f"{disconnect_operation.get('operation_id')}:disconnect"
                or not isinstance(close_started.get("disconnect_reply_sha256"), str)
                or len(close_started["disconnect_reply_sha256"]) != 64
                or close_reaped.get("project_id") != project_id
                or close_reaped.get("session_id") != session_id
                or close_reaped.get("operation_id") != disconnect_operation.get("operation_id")
                or close_reaped.get("worker_instance_id") != retirement.get("worker_instance_id")
                or close_reaped.get("worker_epoch") != retirement.get("worker_epoch")
                or close_reaped.get("pid") != retirement_process.get("pid")
                or close_reaped.get("start_epoch_ms") != retirement_process.get("start_epoch_ms")
                or close_reaped.get("worker_close_started_sha256") != close_started_hash
                or close_reaped.get("wait_confirmed") is not True
                or close_reaped.get("exact_popen_handle") is not True
                or type(close_reaped.get("exit_code")) is not int
                or close_reaped.get("wait_returncode") != close_reaped.get("exit_code")):
            return None, "PRIOR_DISCONNECT_RETIREMENT_EVENT_BINDING_MISMATCH"
        worker_events = [item for item in self._session_job_events(str(disconnect.get("job_id")))
                         if item.get("event") == "worker_request"]
        submissions, submission_error = self._session_job_worker_submissions(disconnect)
        if (len(worker_events) != 2 or submission_error is not None or len(submissions) != 1
                or submissions[0].get("kind") != "disconnect"
                or submissions[0].get("request_id") != close_started.get("disconnect_request_id")
                or not isinstance(submissions[0].get("request_hash"), str)
                or len(submissions[0]["request_hash"]) != 64):
            return None, "PRIOR_DISCONNECT_RPC_EVENT_BINDING_MISMATCH"
        replies, reply_error = self._session_job_observed_replies(disconnect, submissions)
        reply = replies.get(submissions[0]["request_id"]) if reply_error is None else None
        reply_data = reply.get("result") if isinstance(reply, Mapping) else None
        if (not isinstance(reply, Mapping) or reply.get("status") != "SUCCEEDED"
                or not isinstance(reply_data, Mapping) or reply_data.get("connected") is not False
                or reply_data.get("instance_id") != retirement.get("worker_instance_id")
                or reply_data.get("generation") != retirement.get("worker_epoch")
                or session_recovery_evidence_sha256({"disconnect_reply": dict(reply_data)})
                   != close_started.get("disconnect_reply_sha256")):
            return None, reply_error or "PRIOR_DISCONNECT_RPC_REPLY_UNPROVEN"
        return {
            "start_job_id": start_binding["job_id"],
            "start_operation_id": start_binding["operation_id"],
            "start_result_sha256": start_binding["result_sha256"],
            "startup_observations_sha256": start_binding["startup_observations_sha256"],
            "disconnect_job_id": disconnect["job_id"],
            "disconnect_operation_id": disconnect_operation["operation_id"],
            "disconnect_result_sha256": session_recovery_evidence_sha256({
                "source_result": dict(disconnect_result),
            }),
            "disconnect_worker_retirement_sha256": session_recovery_evidence_sha256({
                "worker_retirement": dict(retirement),
            }),
            "disconnect_worker_close_started_sha256": close_started_hash,
            "disconnect_worker_close_reaped_sha256": close_reaped_hash,
            "worker_instance_id": retirement["worker_instance_id"],
            "worker_epoch": retirement["worker_epoch"],
        }, None

    def _session_stop_abandonment_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        """Validate one durable current-host quiescence disposition for an abandoned stop."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        metadata, operation, result = job.get("metadata"), job.get("operation"), job.get("result")
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping) or not isinstance(operation, Mapping)
                or not isinstance(result, Mapping) or operation.get("operation") != "session.stop"
                or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") != job.get("status")
                or metadata.get("reconciled_quiescent") is not True):
            return False
        try:
            event = self.store.session_lifecycle_recovery_resolution(job_id)
            result_digest = session_recovery_evidence_sha256({"source_result": dict(result)})
        except Exception:
            return False
        if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
            return False
        proof = dict(event["metadata"])
        supplied_digest = proof.pop("evidence_sha256", None)
        if (not isinstance(supplied_digest, str) or len(supplied_digest) != 64
                or session_recovery_evidence_sha256(proof) != supplied_digest):
            return False
        required = {
            "schema_version", "source_job_id", "source_operation_id", "source_request_id",
            "source_idempotency_key", "source_request_hash", "session_recovery_operation_id",
            "session_recovery_job_id", "session_recovery_request_id", "session_recovery_idempotency_key",
            "project_id", "session_id", "runtime_id", "source_operation", "source_status",
            "source_operation_status", "source_result_sha256", "original_unknown_reason",
            "original_unknown_cause_type", "prior_start_job_id", "prior_start_operation_id",
            "prior_start_result_sha256", "startup_observations_sha256", "prior_disconnect_job_id",
            "prior_disconnect_operation_id", "prior_disconnect_result_sha256",
            "prior_disconnect_worker_retirement_sha256", "prior_disconnect_worker_close_started_sha256",
            "prior_disconnect_worker_close_reaped_sha256", "prior_disconnect_worker_instance_id",
            "prior_disconnect_worker_epoch", "session_history_job_count",
            "session_history_sha256", "endpoint", "server_process_identity", "server_pid_observation",
            "observed_at_utc", "control_daemon_identity", "process_inventory", "listener_inventory",
            "resolution_scope", "classification", "replay_performed", "new_worker_created",
            "lifecycle_transition",
        }
        if set(proof) != required:
            return False
        source_execution = result.get("execution")
        error, data = result.get("error"), result.get("data")
        project_id, session_id = metadata.get("project_id"), metadata.get("session_id")
        operation_metadata = operation.get("metadata")
        runtime_id = proof.get("runtime_id")
        pointer = metadata.get("session_lifecycle_recovery_resolution")
        transition = proof.get("lifecycle_transition")
        target = transition.get("target_lifecycle") if isinstance(transition, Mapping) else None
        try:
            target_record = validate_lifecycle_record(target) if isinstance(target, Mapping) else None
        except Exception:
            target_record = None
        identity, endpoint = proof.get("server_process_identity"), proof.get("endpoint")
        if (not isinstance(source_execution, Mapping) or not isinstance(pointer, Mapping)
                or not isinstance(error, Mapping) or not isinstance(data, Mapping)
                or not isinstance(identity, Mapping) or not isinstance(endpoint, Mapping)
                or target_record is None):
            return False
        if (any(source_execution.get(key) != operation.get(key) for key in (
                    "request_id", "operation_id", "request_hash", "idempotency_key",
                )) or source_execution.get("job_id") != job_id
                or result.get("success") is not False
                or error.get("code") != "EXECUTION_STATE_UNKNOWN"
                or error.get("execution_state_unknown") is not True
                or error.get("safe_retry") is not False
                or data.get("cause_type") != "OwnedServerError"
                or data.get("server_handle_preserved") is not True
                or data.get("server_stopped") is not False
                or data.get("session_id") != session_id
                or proof.get("schema_version") != 1
                or proof.get("source_job_id") != job_id
                or proof.get("source_operation_id") != operation_id
                or proof.get("source_request_id") != operation.get("request_id")
                or proof.get("source_idempotency_key") != operation.get("idempotency_key")
                or proof.get("source_request_hash") != operation.get("request_hash")
                or proof.get("project_id") != project_id or proof.get("session_id") != session_id
                or proof.get("source_operation") != "session.stop"
                or proof.get("source_status") != job.get("status")
                or proof.get("source_operation_status") != operation.get("status")
                or proof.get("source_status") not in {"UNKNOWN", "RECONCILING"}
                or proof.get("source_status") != proof.get("source_operation_status")
                or proof.get("source_result_sha256") != result_digest
                or proof.get("original_unknown_reason") != error.get("code")
                or proof.get("original_unknown_cause_type") != data.get("cause_type")
                or proof.get("resolution_scope") != _ABANDONED_STOP_SCOPE
                or proof.get("classification") != _ABANDONED_STOP_SCOPE
                or proof.get("replay_performed") is not False
                or proof.get("new_worker_created") is not False
                or not isinstance(proof.get("observed_at_utc"), str)
                or not proof["observed_at_utc"]
                or metadata.get("project_id") != project_id or metadata.get("session_id") != session_id
                or not isinstance(runtime_id, str) or not runtime_id
                or not isinstance(operation_metadata, Mapping)
                or operation_metadata.get("operation") != "session.stop"
                or operation_metadata.get("project_id") != project_id
                or operation_metadata.get("session_id") != session_id
                or identity.get("runtime_id") != runtime_id or identity.get("endpoint") != endpoint
                or endpoint.get("host") != "127.0.0.1"
                or type(endpoint.get("port")) is not int or not 1 <= endpoint["port"] <= 65535):
            return False
        binding = metadata.get("runtime_binding")
        if (self._session_job_contains_model_ref((metadata, operation, result))
                or (isinstance(binding, Mapping) and self._session_job_contains_model_ref(binding))):
            return False
        recovery_operation_id = proof.get("session_recovery_operation_id")
        try:
            recovery_operation = self.store.get_operation(recovery_operation_id)
            recovery_job = self.store.operation_job(recovery_operation_id)
        except Exception:
            return False
        if (not isinstance(recovery_operation, Mapping) or not isinstance(recovery_job, Mapping)
                or recovery_operation.get("operation") != "session.recover"
                or recovery_operation.get("request_id") != proof.get("session_recovery_request_id")
                or recovery_operation.get("idempotency_key") != proof.get("session_recovery_idempotency_key")
                or not isinstance(recovery_operation.get("metadata"), Mapping)
                or recovery_operation["metadata"].get("operation") != "session.recover"
                or recovery_operation["metadata"].get("project_id") != project_id
                or recovery_operation["metadata"].get("session_id") != session_id
                or recovery_job.get("job_id") != proof.get("session_recovery_job_id")
                or recovery_job.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}
                or recovery_operation.get("status") not in {"RUNNING", "RECONCILING", "SUCCEEDED"}
                or not isinstance(recovery_job.get("metadata"), Mapping)
                or recovery_job["metadata"].get("project_id") != project_id
                or recovery_job["metadata"].get("session_id") != session_id):
            return False
        try:
            history, history_digest, history_error = self._session_connect_history_before_recovery(
                project_id, session_id, proof["session_recovery_job_id"],
                allowed_operations=_ABANDONED_STOP_HISTORY_OPERATIONS,
                include_operation_identity=True,
            )
        except Exception:
            return False
        if (history_error is not None or not isinstance(history, list)
                or proof.get("session_history_job_count") != len(history)
                or proof.get("session_history_sha256") != history_digest):
            return False
        predecessors, predecessor_error = self._session_abandoned_stop_predecessors(
            history, source_job_id=job_id, project_id=project_id, session_id=session_id,
            runtime_id=runtime_id, endpoint=endpoint, process_record=identity,
        )
        if (predecessor_error is not None or not isinstance(predecessors, Mapping)
                or predecessors.get("start_job_id") != proof.get("prior_start_job_id")
                or predecessors.get("start_operation_id") != proof.get("prior_start_operation_id")
                or predecessors.get("start_result_sha256") != proof.get("prior_start_result_sha256")
                or predecessors.get("startup_observations_sha256") != proof.get("startup_observations_sha256")
                or predecessors.get("disconnect_job_id") != proof.get("prior_disconnect_job_id")
                or predecessors.get("disconnect_operation_id") != proof.get("prior_disconnect_operation_id")
                or predecessors.get("disconnect_result_sha256") != proof.get("prior_disconnect_result_sha256")
                or predecessors.get("disconnect_worker_retirement_sha256")
                   != proof.get("prior_disconnect_worker_retirement_sha256")
                or predecessors.get("disconnect_worker_close_started_sha256")
                   != proof.get("prior_disconnect_worker_close_started_sha256")
                or predecessors.get("disconnect_worker_close_reaped_sha256")
                   != proof.get("prior_disconnect_worker_close_reaped_sha256")):
            return False
        if (predecessors.get("worker_instance_id") != proof.get("prior_disconnect_worker_instance_id")
                or predecessors.get("worker_epoch") != proof.get("prior_disconnect_worker_epoch")):
            return False
        processes, listeners = proof.get("process_inventory"), proof.get("listener_inventory")
        process_keys = {
            "status", "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
            "canonical_engine_match_count", "startup_pid_count", "startup_pid_live_count",
            "startup_pid_unresolved_count",
        }
        listener_keys = {"status", "rows_scanned", "owner_query_unresolved_count",
                         "task_owned_match_count", "canonical_engine_match_count"}
        if (not isinstance(processes, Mapping) or set(processes) != process_keys
                or not isinstance(listeners, Mapping) or set(listeners) != listener_keys
                or processes.get("status") != "COMPLETE" or listeners.get("status") != "COMPLETE"
                or any(type(processes.get(key)) is not int or processes[key] < 0
                       for key in process_keys - {"status"})
                or any(type(listeners.get(key)) is not int or listeners[key] < 0
                       for key in listener_keys - {"status"})
                or any(processes.get(key) != 0 for key in (
                    "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_live_count", "startup_pid_unresolved_count",
                )) or processes.get("startup_pid_count", 0) < 1
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count", "canonical_engine_match_count",
                ))):
            return False
        pid, birth = identity.get("pid"), identity.get("birth")
        if (type(pid) is not int or pid <= 1
                or not isinstance(birth, str) or not _CONTROL_DAEMON_BIRTH_RE.fullmatch(birth)
                or proof.get("server_pid_observation") != {"state": "EXITED_EXACT", "pid": pid, "birth": birth}):
            return False
        control = proof.get("control_daemon_identity")
        if (not isinstance(control, Mapping)
                or set(control) != {"pid", "process_start_epoch_ms", "singleton_lock_held"}
                or type(control.get("pid")) is not int or control["pid"] <= 1
                or type(control.get("process_start_epoch_ms")) is not int
                or control["process_start_epoch_ms"] <= 0 or control.get("singleton_lock_held") is not True):
            return False
        transition = proof.get("lifecycle_transition")
        return bool(
            isinstance(transition, Mapping)
            and target_record.get("project_id") == project_id
            and target_record.get("session_id") == session_id
            and target_record.get("runtime_id") == runtime_id
            and target_record.get("revision") == transition.get("to_revision")
            and target_record.get("state") == "STOPPED"
            and target_record.get("client_state") == "DISCONNECTED"
            and target_record.get("server_state") == "STOPPED"
            and target_record.get("server_ownership") == "unknown"
            and target_record.get("endpoint") is None
            and target_record.get("worker_instance_id") is None
            and target_record.get("worker_epoch") is None
            and target_record.get("server_instance_id") is None
            and target_record.get("server_process_identity") is None
            and target_record.get("health") == {"status": "UNKNOWN", "observed_at": None, "source": None}
            and transition.get("from_state") == "UNKNOWN"
            and transition.get("from_client_state") == "RETIRED"
            and type(transition.get("from_revision")) is int
            and transition.get("from_revision") >= 1
            and transition.get("to_revision") == transition.get("from_revision") + 1
            and pointer.get("event_id") == event.get("id")
            and pointer.get("evidence_sha256") == supplied_digest
            and pointer.get("project_id") == project_id and pointer.get("session_id") == session_id
            and pointer.get("lifecycle_revision") == target_record.get("revision")
            and pointer.get("resolution_scope") == _ABANDONED_STOP_SCOPE
        )

    def _reconcile_interrupted_session_stop(
        self, job: Mapping[str, Any], recovery_record: Mapping[str, Any],
        lifecycle: Mapping[str, Any], *, project_id: str, session_id: str,
        worker: Any, context: SessionRuntimeContext | None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """Resolve only a retired-client UNKNOWN stop after same-host quiescence."""
        operation, metadata = job.get("operation"), job.get("metadata")
        if (not isinstance(operation, Mapping) or operation.get("operation") != "session.stop"
                or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") != job.get("status")
                or not isinstance(metadata, Mapping) or metadata.get("project_id") != project_id
                or metadata.get("session_id") != session_id
                or lifecycle.get("state") != "UNKNOWN"):
            return None, "STOP_SOURCE_BINDING_OR_SCOPE_MISMATCH", {}
        if self._session_stop_abandonment_resolution_is_valid(job):
            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
            prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
            return dict(lifecycle), "ALREADY_PROVEN", {
                "resolution_scope": prior_metadata.get("resolution_scope"),
                "evidence_sha256": prior_metadata.get("evidence_sha256"),
            }
        if self.store.session_lifecycle_recovery_resolution(job["job_id"]) is not None:
            return None, "EXISTING_LIFECYCLE_PROOF_INVALID", {}
        if self._control_singleton_lock_held is not True:
            return None, "CONTROL_SINGLETON_LOCK_NOT_HELD", {}

        key = (project_id, session_id)
        if (worker is not None or context is not None
                or key in self._session_worker_handles
                or key in self._session_worker_child_identities
                or key in self._session_server_handles
                or key in self._session_process_identities
                or key in self._session_runtime_configs):
            return None, "RETAINED_SESSION_HANDLE_OR_CONTEXT_PRESENT", {}
        if (lifecycle.get("server_ownership") != "mcp_managed"
                or lifecycle.get("server_state") != "MCP_MANAGED"
                or lifecycle.get("client_state") != "RETIRED"):
            return None, "STOP_LIFECYCLE_IS_NOT_EXACT_RETIRED_MANAGED_SERVER", {}
        runtime_id = lifecycle.get("runtime_id")
        endpoint, process_record = lifecycle.get("endpoint"), lifecycle.get("server_process_identity")
        if (not isinstance(runtime_id, str) or not runtime_id
                or not isinstance(endpoint, Mapping) or endpoint.get("host") != "127.0.0.1"
                or type(endpoint.get("port")) is not int or not 1 <= endpoint["port"] <= 65535
                or not isinstance(process_record, Mapping)
                or process_record.get("runtime_id") != runtime_id
                or process_record.get("endpoint") != endpoint):
            return None, "OWNED_SERVER_IDENTITY_UNAVAILABLE", {}
        server_pid, birth = process_record.get("pid"), process_record.get("birth")
        birth_match = re.fullmatch(r"start_epoch_ms:([1-9][0-9]{0,18})", str(birth))
        if type(server_pid) is not int or server_pid <= 1 or birth_match is None:
            return None, "OWNED_SERVER_PROCESS_IDENTITY_INVALID", {}

        source_result = job.get("result")
        error = source_result.get("error") if isinstance(source_result, Mapping) else None
        data = source_result.get("data") if isinstance(source_result, Mapping) else None
        if (not isinstance(source_result, Mapping) or source_result.get("success") is not False
                or not isinstance(error, Mapping) or error.get("code") != "EXECUTION_STATE_UNKNOWN"
                or error.get("execution_state_unknown") is not True
                or not isinstance(data, Mapping) or data.get("cause_type") != "OwnedServerError"
                or data.get("server_handle_preserved") is not True
                or data.get("server_stopped") is not False or data.get("session_id") != session_id
                or self._session_job_contains_model_ref((metadata, operation, source_result))):
            return None, "STOP_SOURCE_RESULT_IS_NOT_EXACT_UNKNOWN", {}

        recovery_job_id = recovery_record.get("job_id")
        history, history_digest, history_error = self._session_connect_history_before_recovery(
            project_id, session_id, str(recovery_job_id),
            allowed_operations=_ABANDONED_STOP_HISTORY_OPERATIONS,
            include_operation_identity=True,
        )
        if history_error is not None or not isinstance(history, list):
            return None, history_error or "SESSION_HISTORY_UNAVAILABLE", {}
        predecessors, predecessor_error = self._session_abandoned_stop_predecessors(
            history, source_job_id=str(job.get("job_id")), project_id=project_id,
            session_id=session_id, runtime_id=runtime_id, endpoint=endpoint,
            process_record=process_record,
        )
        if not isinstance(predecessors, Mapping):
            return None, predecessor_error or "STOP_PREDECESSOR_HISTORY_UNPROVEN", {}
        if (lifecycle.get("worker_instance_id") != predecessors.get("worker_instance_id")
                or lifecycle.get("worker_epoch") != predecessors.get("worker_epoch")
                or lifecycle.get("server_instance_id") is not None):
            return None, "STOP_LIFECYCLE_PREDECESSOR_IDENTITY_MISMATCH", {}

        def exact_server_pid_absence() -> tuple[dict[str, Any] | None, str | None]:
            try:
                observed = process_identity(server_pid)
            except Exception as exc:
                return None, f"OWNED_SERVER_PID_QUERY_{type(exc).__name__}"
            if not isinstance(observed, Mapping) or type(observed.get("alive")) is not bool:
                return None, "OWNED_SERVER_PID_OBSERVATION_UNRESOLVED"
            if observed["alive"] is True:
                return None, ("OWNED_SERVER_STILL_LIVE" if observed.get("start_epoch_ms") == int(birth_match.group(1))
                              else "OWNED_SERVER_PID_REUSED_OR_UNRESOLVED")
            return {"state": "EXITED_EXACT", "pid": server_pid, "birth": birth}, None

        pid_observation, pid_error = exact_server_pid_absence()
        if pid_error is not None:
            return None, pid_error, {}
        start_events = [item for item in self._session_job_events(predecessors["start_job_id"])
                        if item.get("event") == "SessionServerStartupObservation"]
        try:
            observation = self._observe_session_start_quiescence(runtime_id, project_id, session_id)
            startup_pids = self._read_startup_pid_observations(start_events)
        except Exception as exc:
            return None, f"QUIESCENCE_QUERY_{type(exc).__name__}", {}
        pid_observation_after_scan, pid_error = exact_server_pid_absence()
        if pid_error is not None:
            return None, pid_error, {}
        if pid_observation_after_scan != pid_observation:
            return None, "OWNED_SERVER_PID_OBSERVATION_CHANGED", {}
        processes = observation.get("process_inventory") if isinstance(observation, Mapping) else None
        listeners = observation.get("listener_inventory") if isinstance(observation, Mapping) else None
        if isinstance(processes, Mapping):
            processes = {**dict(processes), **startup_pids}
        process_keys = {
            "status", "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
            "canonical_engine_match_count", "startup_pid_count", "startup_pid_live_count",
            "startup_pid_unresolved_count",
        }
        listener_keys = {"status", "rows_scanned", "owner_query_unresolved_count",
                         "task_owned_match_count", "canonical_engine_match_count"}
        if (not isinstance(processes, Mapping) or set(processes) != process_keys
                or not isinstance(listeners, Mapping) or set(listeners) != listener_keys
                or processes.get("status") != "COMPLETE" or listeners.get("status") != "COMPLETE"
                or any(type(processes.get(key)) is not int or processes[key] < 0
                       for key in process_keys - {"status"})
                or any(type(listeners.get(key)) is not int or listeners[key] < 0
                       for key in listener_keys - {"status"})
                or any(processes.get(key) != 0 for key in (
                    "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_live_count", "startup_pid_unresolved_count",
                )) or processes.get("startup_pid_count", 0) < 1
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count", "canonical_engine_match_count",
                ))):
            return None, "CURRENT_HOST_QUIESCENCE_NOT_PROVEN", {
                "process_inventory": dict(processes) if isinstance(processes, Mapping) else {"status": "UNAVAILABLE"},
                "listener_inventory": dict(listeners) if isinstance(listeners, Mapping) else {"status": "UNAVAILABLE"},
            }
        observed_at = observation.get("observed_at_utc") if isinstance(observation, Mapping) else None
        if not isinstance(observed_at, str) or not observed_at:
            return None, "CURRENT_HOST_OBSERVATION_TIME_UNAVAILABLE", {}
        try:
            control_identity = process_identity(os.getpid())
        except Exception:
            control_identity = None
        if (not isinstance(control_identity, Mapping) or control_identity.get("alive") is not True
                or type(control_identity.get("start_epoch_ms")) is not int
                or control_identity["start_epoch_ms"] <= 0):
            return None, "CURRENT_CONTROL_IDENTITY_UNVERIFIED", {}
        source_operation = job.get("operation")
        recovery_operation_id = recovery_record.get("operation_id")
        recovery_job_id = recovery_record.get("job_id")
        try:
            recovery_operation = self.store.get_operation(str(recovery_operation_id))
            recovery_job = self.store.operation_job(str(recovery_operation_id))
        except Exception:
            recovery_operation = recovery_job = None
        if (not isinstance(source_operation, Mapping) or not isinstance(recovery_operation, Mapping)
                or not isinstance(recovery_job, Mapping)
                or recovery_operation.get("operation") != "session.recover"
                or recovery_job.get("job_id") != recovery_job_id
                or recovery_operation.get("status") not in {"RUNNING", "RECONCILING"}
                or recovery_job.get("status") not in {"RUNNING", "RECONCILING"}
                or recovery_operation.get("request_id") != recovery_record.get("request_id")
                or recovery_operation.get("idempotency_key") != recovery_record.get("idempotency_key")):
            return None, "RECOVERY_REQUEST_IDENTITY_UNAVAILABLE", {}
        evidence = {
            "schema_version": 1,
            "source_job_id": job["job_id"], "source_operation_id": job["operation_id"],
            "source_request_id": source_operation.get("request_id"),
            "source_idempotency_key": source_operation.get("idempotency_key"),
            "source_request_hash": source_operation.get("request_hash"),
            "session_recovery_operation_id": recovery_operation.get("operation_id"),
            "session_recovery_job_id": recovery_job.get("job_id"),
            "session_recovery_request_id": recovery_operation.get("request_id"),
            "session_recovery_idempotency_key": recovery_operation.get("idempotency_key"),
            "project_id": project_id, "session_id": session_id, "runtime_id": runtime_id,
            "source_operation": "session.stop", "source_status": job.get("status"),
            "source_operation_status": source_operation.get("status"),
            "source_result_sha256": session_recovery_evidence_sha256({"source_result": dict(source_result)}),
            "original_unknown_reason": error.get("code"),
            "original_unknown_cause_type": data.get("cause_type"),
            "prior_start_job_id": predecessors["start_job_id"],
            "prior_start_operation_id": predecessors["start_operation_id"],
            "prior_start_result_sha256": predecessors["start_result_sha256"],
            "startup_observations_sha256": predecessors["startup_observations_sha256"],
            "prior_disconnect_job_id": predecessors["disconnect_job_id"],
            "prior_disconnect_operation_id": predecessors["disconnect_operation_id"],
            "prior_disconnect_result_sha256": predecessors["disconnect_result_sha256"],
            "prior_disconnect_worker_retirement_sha256": predecessors["disconnect_worker_retirement_sha256"],
            "prior_disconnect_worker_close_started_sha256": predecessors["disconnect_worker_close_started_sha256"],
            "prior_disconnect_worker_close_reaped_sha256": predecessors["disconnect_worker_close_reaped_sha256"],
            "prior_disconnect_worker_instance_id": predecessors["worker_instance_id"],
            "prior_disconnect_worker_epoch": predecessors["worker_epoch"],
            "session_history_job_count": len(history), "session_history_sha256": history_digest,
            "endpoint": dict(endpoint), "server_process_identity": dict(process_record),
            "server_pid_observation": pid_observation, "observed_at_utc": observed_at,
            "control_daemon_identity": {
                "pid": os.getpid(), "process_start_epoch_ms": control_identity["start_epoch_ms"],
                "singleton_lock_held": True,
            },
            "process_inventory": dict(processes), "listener_inventory": dict(listeners),
            "resolution_scope": _ABANDONED_STOP_SCOPE, "classification": _ABANDONED_STOP_SCOPE,
            "replay_performed": False, "new_worker_created": False,
        }
        target = new_lifecycle_record(
            project_id=project_id, session_id=session_id, state="STOPPED", runtime_id=runtime_id,
            endpoint=None, client_state="DISCONNECTED", server_state="STOPPED", server_ownership="unknown",
        )
        target["revision"] = lifecycle["revision"] + 1
        recorded = self.store.record_session_lifecycle_recovery_resolution(
            str(job["job_id"]), str(job["operation_id"]), lifecycle["revision"], target, evidence,
        )
        if recorded.get("recorded") is True:
            source_now = self.store.job(str(job["job_id"]))
            if not source_now or not self._session_stop_abandonment_resolution_is_valid(source_now):
                return None, "RECORDED_STOP_PROOF_FAILED_VALIDATION", {}
            return recorded.get("lifecycle"), "PROVEN_AND_AUDITED", {
                "resolution_scope": _ABANDONED_STOP_SCOPE,
                "evidence_sha256": recorded.get("resolution", {}).get("metadata", {}).get("evidence_sha256"),
            }
        if recorded.get("reason") == "ALREADY_RESOLVED":
            source_now = self.store.job(str(job["job_id"]))
            if source_now and self._session_stop_abandonment_resolution_is_valid(source_now):
                prior = recorded.get("resolution") or {}
                return self.session_lifecycle.get(project_id, session_id), "ALREADY_PROVEN", {
                    "resolution_scope": prior.get("metadata", {}).get("resolution_scope"),
                    "evidence_sha256": prior.get("metadata", {}).get("evidence_sha256"),
                }
        return None, str(recorded.get("reason") or "STOP_LIFECYCLE_RESOLUTION_NOT_RECORDED"), {}

    def _session_start_probe_roots(self, runtime_id: str, project_id: str,
                                   session_id: str) -> tuple[Path, Path, Path]:
        """Resolve only the existing task-owned and canonical install roots, read-only."""
        if os.name != "nt" and sys.platform != "darwin":
            raise RuntimeError("current-host COMSOL process inventory is unsupported on this platform")
        from ._runtime_installation import inspect_installation

        row = inspect_installation(runtime_id).get("installation")
        if (not isinstance(row, Mapping) or row.get("runtime_id") != runtime_id
                or row.get("metadata_only") is not True):
            raise RuntimeError("runtime installation identity is not exact")
        installation_root = Path(row["root"]).resolve(strict=True)
        configured_java = os.environ.get("COMSOL_JAVA_HOME") or os.environ.get("JAVA_HOME")
        java_candidates: list[Path] = []
        if configured_java:
            java_candidates.append(Path(configured_java).expanduser())
        else:
            target_arch = platform.machine().lower()
            target_arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(target_arch, target_arch)
            for bundle in row.get("bundled_java", []):
                if not isinstance(bundle, Mapping):
                    continue
                arch = bundle.get("architecture", {}).get("values", []) if isinstance(bundle.get("architecture"), Mapping) else []
                if target_arch in arch and isinstance(bundle.get("home"), str):
                    java_candidates.append(Path(bundle["home"]))
        java_homes = []
        for candidate in java_candidates:
            try:
                home = candidate.resolve(strict=True)
                java_name = "java.exe" if os.name == "nt" else "java"
                if home.is_dir() and (home / "bin" / java_name).is_file():
                    java_homes.append(home)
            except OSError:
                continue
        if len(java_homes) != 1:
            raise RuntimeError("one exact local Java home could not be resolved")

        state_root = runtime_state_root(self.home, platform_name=platform.system())
        if state_root.is_symlink() or not state_root.is_dir():
            raise RuntimeError("task session-state root is missing or redirected")
        state_root = state_root.resolve(strict=True)
        session_root = session_state_directory(state_root, project_id, session_id)
        if session_root.is_symlink() or not session_root.is_dir():
            raise RuntimeError("task session directory is missing or redirected")
        session_root = session_root.resolve(strict=True)
        if not session_root.is_relative_to(state_root):
            raise RuntimeError("task session directory escapes its state root")
        owned_root = session_root / "owned-server"
        if owned_root.is_symlink() or not owned_root.is_dir():
            raise RuntimeError("task-owned Server directory is missing or redirected")
        owned_root = owned_root.resolve(strict=True)
        if not owned_root.is_relative_to(session_root):
            raise RuntimeError("task-owned Server directory escapes its session root")
        return owned_root, installation_root, java_homes[0]

    def _observe_session_start_quiescence(self, runtime_id: str, project_id: str,
                                          session_id: str) -> dict[str, Any]:
        """Read current-host processes and TCP listener owners without persisting paths."""
        task_root, installation_root, jdk_root = self._session_start_probe_roots(
            runtime_id, project_id, session_id,
        )
        if os.name != "nt" and sys.platform == "darwin":
            return _darwin_session_start_census(task_root, installation_root, jdk_root)
        configuration = base64.b64encode(json.dumps({
            "task_owned_root": str(task_root),
            "installation_root": str(installation_root),
            "jdk_root": str(jdk_root),
        }, sort_keys=True).encode("utf-8")).decode("ascii")
        script = _WINDOWS_SESSION_START_PROBE_PS.replace("__CONFIG_B64__", configuration)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True, text=True, timeout=20, check=False,
            )
        except Exception as exc:
            raise RuntimeError(type(exc).__name__) from None
        if completed.returncode != 0 or not isinstance(completed.stdout, str):
            raise RuntimeError("PROCESS_OR_LISTENER_QUERY_FAILED")
        try:
            output = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError):
            raise RuntimeError("PROCESS_OR_LISTENER_QUERY_MALFORMED") from None
        if not isinstance(output, Mapping) or output.get("probe_status") != "COMPLETE":
            raise RuntimeError("PROCESS_OR_LISTENER_QUERY_INCOMPLETE")
        process_fields = {
            "status", "candidate_count", "unresolved_candidate_count",
            "task_owned_match_count", "canonical_engine_match_count",
        }
        listener_fields = {
            "status", "rows_scanned", "owner_query_unresolved_count",
            "task_owned_match_count", "canonical_engine_match_count",
        }
        processes = output.get("process_inventory")
        listeners = output.get("listener_inventory")
        if (not isinstance(processes, Mapping) or set(processes) != process_fields
                or not isinstance(listeners, Mapping) or set(listeners) != listener_fields):
            raise RuntimeError("PROCESS_OR_LISTENER_QUERY_SCHEMA_MISMATCH")
        for mapping, field in ((processes, "candidate_count"), (processes, "unresolved_candidate_count"),
                               (processes, "task_owned_match_count"), (processes, "canonical_engine_match_count"),
                               (listeners, "rows_scanned"), (listeners, "owner_query_unresolved_count"),
                               (listeners, "task_owned_match_count"), (listeners, "canonical_engine_match_count")):
            if type(mapping.get(field)) is not int or mapping[field] < 0:
                raise RuntimeError("PROCESS_OR_LISTENER_QUERY_COUNT_INVALID")
        if processes.get("status") != "COMPLETE" or listeners.get("status") != "COMPLETE":
            raise RuntimeError("PROCESS_OR_LISTENER_QUERY_INCOMPLETE")
        return {"observed_at_utc": _utc_millis(),
                "process_inventory": dict(processes),
                "listener_inventory": dict(listeners)}

    @staticmethod
    def _read_startup_pid_observations(startup_events: list[Mapping[str, Any]]) -> dict[str, int]:
        """Recheck every recorded launcher PID/birth without treating PID reuse as ownership."""
        identities: dict[int, set[int]] = {}
        unresolved = 0
        for event in startup_events:
            metadata = event.get("metadata")
            if not isinstance(metadata, Mapping):
                unresolved += 1
                continue
            pid = metadata.get("pid")
            if pid is None:
                continue
            if type(pid) is not int or pid <= 1:
                unresolved += 1
                continue
            birth_text = metadata.get("birth")
            if isinstance(birth_text, str) and _CONTROL_DAEMON_BIRTH_RE.fullmatch(birth_text):
                identities.setdefault(pid, set()).add(int(birth_text.split(":", 1)[1]))
            else:
                identities.setdefault(pid, set())

        live = 0
        for pid, expected_births in identities.items():
            try:
                observed = process_identity(pid)
            except Exception:
                unresolved += 1
                continue
            if not isinstance(observed, Mapping) or type(observed.get("alive")) is not bool:
                unresolved += 1
                continue
            if observed["alive"] is False:
                continue
            observed_birth = observed.get("start_epoch_ms")
            if type(observed_birth) is not int or observed_birth <= 0 or not expected_births:
                unresolved += 1
            elif observed_birth in expected_births:
                live += 1
            elif sys.platform == "darwin" and os.name != "nt":
                # Do not accept a recycled startup PID as proof of absence.
                unresolved += 1
            # On Windows the all-process path inventory also checks a reused
            # PID against task, COMSOL, and JDK roots.
        return {
            "startup_pid_count": len(identities),
            "startup_pid_live_count": live,
            "startup_pid_unresolved_count": unresolved,
        }

    def _reconcile_interrupted_session_start(self, job: Mapping[str, Any], recovery_record: Mapping[str, Any],
                                             lifecycle: Mapping[str, Any], *,
                                             project_id: str, session_id: str
                                             ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """Turn one interrupted start into UNKNOWN, then CAS a proved quiescent disposition."""
        operation = job.get("operation")
        metadata = job.get("metadata")
        if (not isinstance(operation, Mapping) or operation.get("operation") != "session.start"
                or not isinstance(metadata, Mapping)
                or metadata.get("project_id") != project_id
                or metadata.get("session_id") != session_id
                or metadata.get("runtime_id") != lifecycle.get("runtime_id")):
            return None, "SOURCE_SESSION_BINDING_MISMATCH", {}
        if self._session_lifecycle_recovery_resolution_is_valid(job):
            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
            return dict(lifecycle), "ALREADY_PROVEN", {
                "evidence_sha256": (prior or {}).get("metadata", {}).get("evidence_sha256"),
                "resolution_scope": (prior or {}).get("metadata", {}).get("resolution_scope"),
            }
        if self.store.session_lifecycle_recovery_resolution(job["job_id"]) is not None:
            return None, "EXISTING_LIFECYCLE_PROOF_INVALID", {}
        if self._control_singleton_lock_held is not True:
            return None, "CONTROL_SINGLETON_LOCK_NOT_HELD", {}

        execution = {
            "request_id": operation.get("request_id"),
            "operation_id": operation.get("operation_id"),
            "request_hash": operation.get("request_hash"),
            "idempotency_key": operation.get("idempotency_key"),
            "job_id": job.get("job_id"),
        }
        unknown_result = self._error(
            "EXECUTION_STATE_UNKNOWN",
            "session.start has no durable terminal result; same-host quiescence review is required",
            data={"session_id": session_id, "state": "UNKNOWN",
                  "server_birth_observed": "UNKNOWN", "server_exit_code": "UNKNOWN",
                  "replayed": False},
            safe_retry=False, execution_state_unknown=True,
        )
        unknown_result["execution"] = execution
        marked = self.store.mark_interrupted_session_start_unknown(
            job_id=str(job.get("job_id")), operation_id=str(job.get("operation_id")),
            request_id=str(operation.get("request_id")),
            idempotency_key=str(operation.get("idempotency_key")),
            request_hash=str(operation.get("request_hash")),
            project_id=project_id, session_id=session_id,
            unknown_result=unknown_result,
        )
        source = marked.get("job") if isinstance(marked, Mapping) else None
        if not isinstance(source, Mapping):
            return None, str(marked.get("reason") or "SOURCE_START_RECONCILIATION_FAILED"), {}
        lifecycle_now = self.session_lifecycle.get(project_id, session_id)
        if not isinstance(lifecycle_now, Mapping) or lifecycle_now.get("state") != "UNKNOWN":
            return None, "SESSION_LIFECYCLE_NOT_UNKNOWN", {}
        try:
            identity = process_identity(os.getpid())
        except Exception:
            identity = {"alive": False, "start_epoch_ms": None}
        birth = identity.get("start_epoch_ms") if isinstance(identity, Mapping) else None
        if (self._control_singleton_lock_held is not True or identity.get("alive") is not True
                or type(birth) is not int or birth <= 0):
            return None, "CURRENT_CONTROL_IDENTITY_UNVERIFIED", {}
        try:
            observation = self._observe_session_start_quiescence(
                str(metadata["runtime_id"]), project_id, session_id,
            )
        except Exception as exc:
            return None, f"QUIESCENCE_QUERY_{type(exc).__name__}", {}
        processes = observation.get("process_inventory") if isinstance(observation, Mapping) else None
        listeners = observation.get("listener_inventory") if isinstance(observation, Mapping) else None
        try:
            startup_events = [item for item in self._session_job_events(str(source["job_id"]))
                              if item.get("event") == "SessionServerStartupObservation"]
            startup_pid_counts = self._read_startup_pid_observations(startup_events)
        except Exception:
            return None, "STARTUP_PID_RECHECK_UNAVAILABLE", {}
        if isinstance(processes, Mapping):
            processes = {**dict(processes), **startup_pid_counts}
        if (not isinstance(processes, Mapping) or not isinstance(listeners, Mapping)
                or processes.get("status") != "COMPLETE"
                or listeners.get("status") != "COMPLETE"
                or any(processes.get(key) != 0 for key in (
                    "unresolved_candidate_count", "task_owned_match_count", "canonical_engine_match_count",
                    "startup_pid_live_count", "startup_pid_unresolved_count",
                ))
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count", "canonical_engine_match_count",
                ))):
            return None, "CURRENT_HOST_QUIESCENCE_NOT_PROVEN", {
                "process_inventory": dict(processes) if isinstance(processes, Mapping) else {"status": "UNAVAILABLE"},
                "listener_inventory": dict(listeners) if isinstance(listeners, Mapping) else {"status": "UNAVAILABLE"},
            }

        source_result = source.get("result")
        if not isinstance(source_result, Mapping):
            return None, "SOURCE_UNKNOWN_RESULT_UNAVAILABLE", {}
        startup_digest = session_recovery_evidence_sha256({
            "startup_observations": [
                {"id": int(item["id"]), "metadata": item["metadata"]}
                for item in startup_events
            ],
        })
        error_row = source_result.get("error")
        original_reason = (error_row.get("code") if isinstance(error_row, Mapping)
                           and isinstance(error_row.get("code"), str)
                           else "SESSION_START_RESULT_UNKNOWN")
        evidence = {
            "schema_version": 1,
            "source_job_id": source["job_id"],
            "source_operation_id": source["operation_id"],
            "source_request_id": operation["request_id"],
            "source_idempotency_key": operation["idempotency_key"],
            "source_request_hash": operation["request_hash"],
            "session_recovery_operation_id": recovery_record["operation_id"],
            "session_recovery_job_id": recovery_record["job_id"],
            "session_recovery_request_id": recovery_record["request_id"],
            "session_recovery_idempotency_key": recovery_record["idempotency_key"],
            "project_id": project_id,
            "session_id": session_id,
            "runtime_id": metadata["runtime_id"],
            "source_operation": "session.start",
            "source_status": "UNKNOWN",
            "source_operation_status": "UNKNOWN",
            "source_result_sha256": session_recovery_evidence_sha256({"source_result": dict(source_result)}),
            "original_unknown_reason": original_reason,
            "startup_observations_sha256": startup_digest,
            "observed_at_utc": observation["observed_at_utc"],
            "control_daemon_identity": {
                "pid": os.getpid(), "process_start_epoch_ms": birth,
                "singleton_lock_held": True,
            },
            "process_inventory": dict(processes),
            "listener_inventory": dict(listeners),
            "resolution_scope": "ABANDONED_UNKNOWN_START_CURRENT_HOST_QUIESCENCE",
            "classification": "ABANDONED_UNKNOWN_START_CURRENT_HOST_QUIESCENCE",
            "replay_performed": False,
            "new_worker_created": False,
        }
        target = new_lifecycle_record(
            project_id=project_id, session_id=session_id, state="STOPPED",
            runtime_id=str(metadata["runtime_id"]), endpoint=None,
            client_state="DISCONNECTED", server_state="STOPPED", server_ownership="unknown",
        )
        target["revision"] = lifecycle_now["revision"] + 1
        recorded = self.store.record_session_lifecycle_recovery_resolution(
            str(source["job_id"]), str(source["operation_id"]),
            lifecycle_now["revision"], target, evidence,
        )
        if recorded.get("recorded") is True:
            source_now = self.store.job(str(source["job_id"]))
            if (not source_now
                    or not self._session_lifecycle_recovery_resolution_is_valid(source_now)):
                return None, "RECORDED_START_PROOF_FAILED_VALIDATION", {}
            return recorded.get("lifecycle"), "PROVEN_AND_AUDITED", {
                "resolution_scope": evidence["resolution_scope"],
                "evidence_sha256": (recorded.get("resolution", {}).get("metadata", {}).get("evidence_sha256")),
            }
        if recorded.get("reason") == "ALREADY_RESOLVED":
            source_now = self.store.job(str(source["job_id"]))
            if source_now and self._session_lifecycle_recovery_resolution_is_valid(source_now):
                prior = recorded.get("resolution") or {}
                prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                return self.session_lifecycle.get(project_id, session_id), "ALREADY_PROVEN", {
                    "resolution_scope": prior_metadata.get("resolution_scope"),
                    "evidence_sha256": prior_metadata.get("evidence_sha256"),
                }
        return None, str(recorded.get("reason") or "START_LIFECYCLE_RESOLUTION_NOT_RECORDED"), {}

    def _reconcile_interrupted_session_connect(self, job: Mapping[str, Any], recovery_record: Mapping[str, Any],
                                               lifecycle: Mapping[str, Any], *,
                                               project_id: str, session_id: str
                                               ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """Abandon only an exact failed connect after its started Server is quiescent."""
        operation, metadata = job.get("operation"), job.get("metadata")
        runtime_id = lifecycle.get("runtime_id")
        if (not isinstance(operation, Mapping) or operation.get("operation") != "session.connect"
                or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") != job.get("status")
                or not isinstance(metadata, Mapping) or metadata.get("project_id") != project_id
                or metadata.get("session_id") != session_id or metadata.get("runtime_id") != runtime_id
                or self._session_job_contains_model_ref((metadata, operation, job.get("result")))):
            return None, "CONNECT_SOURCE_BINDING_OR_SCOPE_MISMATCH", {}
        if self._session_lifecycle_recovery_resolution_is_valid(job):
            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
            prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
            return dict(lifecycle), "ALREADY_PROVEN", {
                "resolution_scope": prior_meta.get("resolution_scope"),
                "evidence_sha256": prior_meta.get("evidence_sha256"),
            }
        if self.store.session_lifecycle_recovery_resolution(job["job_id"]) is not None:
            return None, "EXISTING_LIFECYCLE_PROOF_INVALID", {}
        if self._control_singleton_lock_held is not True:
            return None, "CONTROL_SINGLETON_LOCK_NOT_HELD", {}

        connect_request, reason = self._session_connect_terminal_failure(job)
        if not isinstance(connect_request, Mapping):
            return None, reason or "CONNECT_TERMINAL_FAILURE_UNPROVEN", {}
        history, history_digest, history_error = self._session_connect_history_before_recovery(
            project_id, session_id, str(recovery_record.get("job_id")),
        )
        if history_error is not None or not isinstance(history, list):
            return None, history_error or "SESSION_HISTORY_UNAVAILABLE", {}
        connects = [item for item in history
                    if isinstance(item.get("operation"), Mapping)
                    and item["operation"].get("operation") == "session.connect"]
        if len(connects) != 1 or connects[0].get("job_id") != job.get("job_id"):
            return None, "CONNECT_SESSION_HISTORY_NOT_EXACT", {}
        endpoint, process_record = lifecycle.get("endpoint"), lifecycle.get("server_process_identity")
        if (lifecycle.get("server_ownership") != "mcp_managed"
                or lifecycle.get("server_state") != "MCP_MANAGED"
                or not isinstance(endpoint, Mapping) or not isinstance(process_record, Mapping)
                or process_record.get("runtime_id") != runtime_id or process_record.get("endpoint") != endpoint):
            return None, "OWNED_SERVER_IDENTITY_UNAVAILABLE", {}
        start_binding, reason = self._session_connect_start_binding(
            history, project_id=project_id, session_id=session_id, runtime_id=runtime_id,
            endpoint=endpoint, process_record=process_record,
        )
        if not isinstance(start_binding, Mapping):
            return None, reason or "PRIOR_START_NOT_PROVEN", {}

        pid, birth = process_record.get("pid"), process_record.get("birth")
        match = re.fullmatch(r"start_epoch_ms:(\d+)", str(birth))
        if type(pid) is not int or pid <= 1 or match is None:
            return None, "OWNED_SERVER_PROCESS_IDENTITY_INVALID", {}
        try:
            observed_pid = process_identity(pid)
        except Exception:
            return None, "OWNED_SERVER_PID_OBSERVATION_UNAVAILABLE", {}
        if not isinstance(observed_pid, Mapping) or type(observed_pid.get("alive")) is not bool:
            return None, "OWNED_SERVER_PID_OBSERVATION_UNRESOLVED", {}
        if observed_pid["alive"] is True:
            expected_birth = int(match.group(1))
            return None, ("OWNED_SERVER_STILL_LIVE" if observed_pid.get("start_epoch_ms") == expected_birth
                          else "OWNED_SERVER_PID_REUSED_OR_UNRESOLVED"), {}
        pid_observation = {"state": "EXITED_EXACT", "pid": pid, "birth": birth}

        try:
            observation = self._observe_session_start_quiescence(runtime_id, project_id, session_id)
            start_events = [item for item in self._session_job_events(start_binding["job_id"])
                            if item.get("event") == "SessionServerStartupObservation"]
            startup_pids = self._read_startup_pid_observations(start_events)
        except Exception as exc:
            return None, f"QUIESCENCE_QUERY_{type(exc).__name__}", {}
        processes = observation.get("process_inventory") if isinstance(observation, Mapping) else None
        listeners = observation.get("listener_inventory") if isinstance(observation, Mapping) else None
        if isinstance(processes, Mapping):
            processes = {**dict(processes), **startup_pids}
        if (not isinstance(processes, Mapping) or not isinstance(listeners, Mapping)
                or processes.get("status") != "COMPLETE" or listeners.get("status") != "COMPLETE"
                or any(processes.get(key) != 0 for key in (
                    "candidate_count", "unresolved_candidate_count", "task_owned_match_count",
                    "canonical_engine_match_count", "startup_pid_live_count", "startup_pid_unresolved_count",
                )) or processes.get("startup_pid_count", 0) < 1
                or any(listeners.get(key) != 0 for key in (
                    "owner_query_unresolved_count", "task_owned_match_count", "canonical_engine_match_count",
                ))):
            return None, "CURRENT_HOST_QUIESCENCE_NOT_PROVEN", {
                "process_inventory": dict(processes) if isinstance(processes, Mapping) else {"status": "UNAVAILABLE"},
                "listener_inventory": dict(listeners) if isinstance(listeners, Mapping) else {"status": "UNAVAILABLE"},
            }
        try:
            control_identity = process_identity(os.getpid())
        except Exception:
            control_identity = None
        if (not isinstance(control_identity, Mapping) or control_identity.get("alive") is not True
                or type(control_identity.get("start_epoch_ms")) is not int
                or control_identity["start_epoch_ms"] <= 0):
            return None, "CURRENT_CONTROL_IDENTITY_UNVERIFIED", {}
        source_result = job.get("result")
        error = source_result.get("error") if isinstance(source_result, Mapping) else None
        if not isinstance(error, Mapping):
            return None, "SOURCE_UNKNOWN_RESULT_UNAVAILABLE", {}

        recovery_op, recovery_job = recovery_record.get("operation"), recovery_record.get("job_id")
        request_observation = {
            "request_id": connect_request["request_id"], "kind": "connect",
            "source_operation_id": job["operation_id"], "status": "FAILED", "terminal": True,
            "request_id_match": True, "request_type_match": True,
            "reply_sha256": connect_request["reply_sha256"],
        }
        terminal_reply = {
            "request_id": connect_request["request_id"], "kind": "connect", "status": "FAILED",
            "worker_instance_id": connect_request["worker_binding"]["worker_instance_id"],
            "worker_epoch": connect_request["worker_binding"]["worker_epoch"],
            "failure_code": connect_request["failure_code"], "reply_sha256": connect_request["reply_sha256"],
        }
        evidence = {
            "schema_version": 1, "source_job_id": job["job_id"],
            "source_operation_id": job["operation_id"], "source_request_id": operation["request_id"],
            "source_idempotency_key": operation["idempotency_key"], "source_request_hash": operation["request_hash"],
            "session_recovery_operation_id": recovery_op.get("operation_id") if isinstance(recovery_op, Mapping) else recovery_record.get("operation_id"),
            "session_recovery_job_id": recovery_job,
            "session_recovery_request_id": recovery_op.get("request_id") if isinstance(recovery_op, Mapping) else recovery_record.get("request_id"),
            "session_recovery_idempotency_key": recovery_op.get("idempotency_key") if isinstance(recovery_op, Mapping) else recovery_record.get("idempotency_key"),
            "project_id": project_id, "session_id": session_id, "runtime_id": runtime_id,
            "source_operation": "session.connect", "source_status": job.get("status"),
            "source_operation_status": operation.get("status"),
            "source_result_sha256": session_recovery_evidence_sha256({"source_result": dict(source_result)}),
            "original_unknown_reason": error.get("code"),
            "prior_start_job_id": start_binding["job_id"],
            "prior_start_operation_id": start_binding["operation_id"],
            "prior_start_result_sha256": start_binding["result_sha256"],
            "startup_observations_sha256": start_binding["startup_observations_sha256"],
            "session_history_job_count": len(history), "session_history_sha256": history_digest,
            "endpoint": dict(endpoint), "server_process_identity": dict(process_record),
            "server_pid_observation": pid_observation, "connect_request": dict(connect_request),
            "observed_at_utc": observation["observed_at_utc"],
            "control_daemon_identity": {
                "pid": os.getpid(), "process_start_epoch_ms": control_identity["start_epoch_ms"],
                "singleton_lock_held": True,
            },
            "process_inventory": dict(processes), "listener_inventory": dict(listeners),
            "worker_observation": {"state": "NO_HOST_PROCESS_CANDIDATE", "remote_engine_health_claim": False},
            "original_worker_binding": dict(connect_request["worker_binding"]),
            "request_observations": [request_observation], "terminal_reply_identities": [terminal_reply],
            "reconnect_baseline": None, "connection_observation": None,
            "worker_close_event_sha256": None, "worker_close_reaped_event_sha256": None,
            "resolution_scope": _ABANDONED_CONNECT_SCOPE, "classification": _ABANDONED_CONNECT_SCOPE,
            "replay_performed": False, "new_worker_created": False,
        }
        target = new_lifecycle_record(
            project_id=project_id, session_id=session_id, state="STOPPED", runtime_id=str(runtime_id),
            endpoint=None, client_state="DISCONNECTED", server_state="STOPPED", server_ownership="unknown",
        )
        target["revision"] = lifecycle["revision"] + 1
        recorded = self.store.record_session_lifecycle_recovery_resolution(
            str(job["job_id"]), str(job["operation_id"]), lifecycle["revision"], target, evidence,
        )
        if recorded.get("recorded") is True:
            source_now = self.store.job(str(job["job_id"]))
            if not source_now or not self._session_lifecycle_recovery_resolution_is_valid(source_now):
                return None, "RECORDED_CONNECT_PROOF_FAILED_VALIDATION", {}
            return recorded.get("lifecycle"), "PROVEN_AND_AUDITED", {
                "resolution_scope": _ABANDONED_CONNECT_SCOPE,
                "evidence_sha256": recorded.get("resolution", {}).get("metadata", {}).get("evidence_sha256"),
            }
        if recorded.get("reason") == "ALREADY_RESOLVED":
            source_now = self.store.job(str(job["job_id"]))
            if source_now and self._session_lifecycle_recovery_resolution_is_valid(source_now):
                prior = recorded.get("resolution") or {}
                return self.session_lifecycle.get(project_id, session_id), "ALREADY_PROVEN", {
                    "resolution_scope": prior.get("metadata", {}).get("resolution_scope"),
                    "evidence_sha256": prior.get("metadata", {}).get("evidence_sha256"),
                }
        return None, str(recorded.get("reason") or "CONNECT_LIFECYCLE_RESOLUTION_NOT_RECORDED"), {}

    @staticmethod
    def _is_artifact_register_job(job: Mapping[str, Any]) -> bool:
        operation, metadata = job.get("operation"), job.get("metadata")
        if not isinstance(operation, Mapping) or not isinstance(metadata, Mapping):
            return False
        name, arguments = operation.get("operation"), metadata.get("arguments")
        return bool(name == "artifact.register" or (
            name in {"operation_call", "registry_call"} and isinstance(arguments, Mapping)
            and arguments.get("operation_id") == "artifact.register"))

    def _artifact_attestation(self, value: Mapping[str, Any]) -> str:
        digest = session_recovery_evidence_sha256(dict(value))
        return hmac.new(self._artifact_receipt_key, digest.encode("ascii"), hashlib.sha256).hexdigest()

    def _artifact_local_trace(self, job: Mapping[str, Any], *, resolution_id: int | None = None):
        """Validate this owner's exact, complete local-only registration trace."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        metadata, operation = job.get("metadata"), job.get("operation")
        if (not isinstance(job_id, str) or not isinstance(operation_id, str)
                or not isinstance(metadata, Mapping) or not isinstance(operation, Mapping)
                or job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation.get("operation_id") != operation_id):
            return None
        binding, execution = metadata.get("runtime_binding"), metadata.get("execution")
        arguments = metadata.get("arguments")
        outer = operation.get("operation")
        if (not isinstance(binding, Mapping) or binding.get("kind") != "registered_session"
                or not isinstance(execution, Mapping) or execution.get("model_ref") is not None
                or not isinstance(arguments, Mapping)
                or outer not in {"artifact.register", "operation_call", "registry_call"}
                or (outer != "artifact.register" and arguments.get("operation_id") != "artifact.register")
                or metadata.get("operation") != outer
                or execution.get("project_id") != binding.get("project_id")
                or execution.get("session_id") != binding.get("session_id")
                or not all(isinstance(binding.get(key), str) and binding.get(key)
                           for key in ("project_id", "session_id", "worker_instance_id"))
                or type(binding.get("worker_epoch")) is not int or binding["worker_epoch"] < 1):
            return None
        result = job.get("result")
        if (not isinstance(result, Mapping) or result != operation.get("result")
                or not isinstance(result.get("error"), Mapping)
                or result["error"].get("safe_retry") is not False):
            return None
        details = result["error"].get("details")
        if isinstance(details, Mapping) and details.get("cleanup_status") == "UNCONFIRMED":
            return None
        events = self.store.events(job_id, limit=1000)
        if len(events) >= 1000 or any(event.get("event") == "worker_request" for event in events):
            return None
        if resolution_id is not None:
            prefix = [event for event in events if event.get("id", 0) < resolution_id]
            if any(event.get("event") == "ArtifactRegisterLocalStage"
                   for event in events if event.get("id", 0) > resolution_id):
                return None
        else:
            prefix = events
        stages = [event.get("metadata") for event in prefix
                  if event.get("event") == "ArtifactRegisterLocalStage"]
        if (not stages or not all(isinstance(stage, Mapping) for stage in stages)
                or stages[0].get("stage") != "LOCAL_START"
                or any(stage.get("stage") == "ROOT_RELEASE_UNCONFIRMED"
                       or stage.get("project_root_release") not in ("PENDING", "CONFIRMED")
                       for stage in stages)
                or stages[-1].get("stage") != "ROOT_RELEASE_CONFIRMED"
                or stages[-1].get("project_root_release") != "CONFIRMED"
                or stages[-1].get("directory_handles") not in {"RELEASED", "NOT_ACQUIRED"}):
            return None
        previous = ""
        for sequence, stage in enumerate(stages, 1):
            unsigned = dict(stage)
            mac = unsigned.pop("receipt_mac", None)
            if (not isinstance(mac, str) or not hmac.compare_digest(mac, self._artifact_attestation(unsigned))
                    or unsigned.get("schema_version") != 1
                    or unsigned.get("sequence") != sequence or unsigned.get("previous_mac") != previous
                    or unsigned.get("attestor_epoch") != self._artifact_receipt_epoch
                    or unsigned.get("code_identity") != LOADED_CODE_IDENTITY
                    or unsigned.get("source_job_id") != job_id
                    or unsigned.get("source_operation_id") != operation_id
                    or unsigned.get("request_hash") != operation.get("request_hash")
                    or unsigned.get("outer_operation") != outer
                    or unsigned.get("logical_operation") != "artifact.register"
                    or unsigned.get("project_id") != binding.get("project_id")
                    or unsigned.get("session_id") != binding.get("session_id")
                    or unsigned.get("runtime_binding") != binding
                    or unsigned.get("worker_dispatch") != "NO_WORKER_DISPATCH"):
                return None
            previous = mac
        return {"event_count": len(prefix), "last_event_id": prefix[-1]["id"],
                "events_sha256": session_recovery_evidence_sha256({"source_events": prefix}),
                "last_receipt_mac": previous,
                "local_effects": {key: stages[-1].get(key) for key in (
                    "directory_creation", "directory_handles", "publication", "metadata_commit",
                    "project_root_release")}}

    def _artifact_local_resolution_is_valid(self, job: Mapping[str, Any]) -> bool:
        metadata = job.get("metadata")
        if not isinstance(metadata, Mapping) or metadata.get("reconciled_quiescent") is not True:
            return False
        try:
            event = self.store.session_recovery_resolution(job.get("job_id"))
            if not isinstance(event, Mapping) or not isinstance(event.get("metadata"), Mapping):
                return False
            proof = dict(event["metadata"])
            digest = proof.pop("evidence_sha256", None)
            if not isinstance(digest, str) or session_recovery_evidence_sha256(proof) != digest:
                return False
            attestation = proof.pop("attestation", None)
            trace = self._artifact_local_trace(job, resolution_id=event.get("id"))
            pointer = metadata.get("session_recovery_resolution")
            operation = job.get("operation")
            return bool(
                isinstance(attestation, str) and hmac.compare_digest(attestation, self._artifact_attestation(proof))
                and isinstance(pointer, Mapping) and pointer.get("event_id") == event.get("id")
                and pointer.get("evidence_sha256") == digest
                and proof.get("resolution_scope") == "ARTIFACT_LOCAL_WORKER_QUIESCENCE_ONLY"
                and proof.get("attestor_epoch") == self._artifact_receipt_epoch
                and proof.get("code_identity") == LOADED_CODE_IDENTITY
                and proof.get("source_job_id") == job.get("job_id")
                and proof.get("source_operation_id") == job.get("operation_id")
                and proof.get("source_status") == job.get("status")
                and proof.get("source_operation_status") == operation.get("status")
                and proof.get("source_request_hash") == operation.get("request_hash")
                and proof.get("source_result_sha256") == session_recovery_evidence_sha256({"source_result": job.get("result")})
                and proof.get("worker_binding") == metadata.get("runtime_binding") == pointer.get("worker_binding")
                and proof.get("model_ref") is None and proof.get("model_revision") == {"observed_revision": None}
                and proof.get("trace") == trace and trace is not None
                and proof.get("admission_fenced") is True
                and proof.get("replay_performed") is False and proof.get("new_worker_created") is False
                and proof.get("outcome_resolution") == "UNVERIFIED_HISTORICAL_UNKNOWN"
            )
        except Exception:
            return False

    def _resolve_artifact_local_quiescence(self, job, recovery_record, lifecycle, worker, context,
                                           runtime_metadata, project_id, session_id):
        """Record quiescence only while the exact Worker admission fence is held."""
        binding = job.get("metadata", {}).get("runtime_binding")
        if (not isinstance(binding, Mapping) or not isinstance(runtime_metadata, Mapping)
                or binding.get("project_id") != project_id or binding.get("session_id") != session_id
                or worker is None or self._session_worker_handles.get((project_id, session_id)) is not worker
                or runtime_metadata.get("instance_id") != binding.get("worker_instance_id")
                or runtime_metadata.get("generation") != binding.get("worker_epoch")
                or lifecycle.get("worker_instance_id") != binding.get("worker_instance_id")
                or lifecycle.get("worker_epoch") != binding.get("worker_epoch")
                or (context is not None and (context.worker is not worker
                    or context.worker_instance_id != binding.get("worker_instance_id")
                    or context.worker_epoch != binding.get("worker_epoch")))):
            return None, "ORIGINAL_WORKER_BINDING_MISMATCH"
        with self.lock:
            if job.get("job_id") in self.running:
                return None, "SOURCE_LOCAL_OPERATION_STILL_RUNNING"
        with self.store.lock:
            source = self.store.job(job.get("job_id"))
            if not isinstance(source, Mapping):
                return None, "SOURCE_JOB_NOT_FOUND"
            trace = self._artifact_local_trace(source)
            if trace is None:
                return None, "AUTHENTICATED_LOCAL_STAGE_EVIDENCE_UNAVAILABLE"
            if source.get("metadata", {}).get("runtime_binding") != binding:
                return None, "SOURCE_BINDING_CHANGED"
            operation = source["operation"]
            evidence = {
                "schema_version": 1, "source_job_id": source["job_id"],
                "source_operation_id": source["operation_id"],
                "session_recovery_operation_id": recovery_record["operation_id"],
                "source_status": source["status"], "source_operation_status": operation["status"],
                "source_request_hash": operation.get("request_hash"),
                "source_result_sha256": session_recovery_evidence_sha256({"source_result": source["result"]}),
                "worker_binding": dict(binding), "model_ref": None,
                "model_revision": {"observed_revision": None}, "request_observations": [],
                "original_unknown_reason": source["result"]["error"].get("code"),
                "resolution_scope": "ARTIFACT_LOCAL_WORKER_QUIESCENCE_ONLY",
                "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                "trace": trace, "attestor_epoch": self._artifact_receipt_epoch,
                "code_identity": LOADED_CODE_IDENTITY,
                "admission_fenced": True, "replay_performed": False, "new_worker_created": False,
            }
            evidence["attestation"] = self._artifact_attestation(evidence)
            recorded = self.store.record_session_recovery_resolution(
                source["job_id"], source["operation_id"], evidence,
            )
            current = self.store.job(source["job_id"])
            if current is not None and self._artifact_local_resolution_is_valid(current):
                return recorded.get("resolution"), ("PROVEN_AND_AUDITED" if recorded.get("recorded")
                                                     else "ALREADY_PROVEN")
            return None, str(recorded.get("reason") or "LOCAL_PROOF_FAILED_VALIDATION")

    def _job_quiescence_proven(self, job: Mapping[str, Any]) -> bool:
        metadata = job.get("metadata") if isinstance(job, Mapping) else None
        binding = metadata.get("runtime_binding") if isinstance(metadata, Mapping) else None
        if isinstance(job, Mapping) and self._is_artifact_register_job(job):
            return self._artifact_local_resolution_is_valid(job)
        if (isinstance(metadata, Mapping) and "session_recovery_resolution" in metadata
                and (not isinstance(binding, Mapping) or binding.get("kind") != "registered_session")):
            return False
        lifecycle_resolution = self._session_lifecycle_recovery_resolution_is_valid(job)
        if isinstance(binding, Mapping) and binding.get("kind") == "registered_session":
            # `job.reconcile` readback alone does not prove model revision or
            # original Worker epoch. Session-bound UNKNOWN jobs require the
            # stronger append-only `session.recover` event.
            return (self._session_recovery_resolution_is_valid(job)
                    or self._artifact_local_resolution_is_valid(job) or lifecycle_resolution)
        operation = job.get("operation") if isinstance(job, Mapping) else None
        if isinstance(operation, Mapping) and operation.get("operation") == "session.stop":
            # An abandoned stop has one admissible quiescence proof: the
            # dedicated current-host census resolution.  In particular, a
            # stale generic reconciled_quiescent flag must not make a damaged
            # or source-mismatched proof appear valid.
            return lifecycle_resolution
        if isinstance(operation, Mapping) and operation.get("operation") in {
            "session.connect", "session.disconnect", "session.reconnect",
        }:
            return lifecycle_resolution
        return isinstance(metadata, Mapping) and metadata.get("reconciled_quiescent") is True

    def _independent_owned_server_contexts(self, first: Any, second: Any) -> bool:
        """Prove two contexts use distinct observed MCP-owned Server births.

        Project ids, ModelRefs, Worker epochs, and descriptive server ids are
        deliberately not physical-resource evidence. Shared or unobserved
        endpoints remain conflicting.
        """
        from ._session_context import CanonicalSocket, OwnedServerProcessIdentity

        def evidence(context):
            endpoint = getattr(context, "endpoint", None)
            peer = getattr(endpoint, "observed_peer", None)
            owner = getattr(endpoint, "owned_process", None)
            if (getattr(context, "server_ownership", None) != "mcp_managed"
                    or type(peer) is not CanonicalSocket
                    or type(owner) is not OwnedServerProcessIdentity
                    or getattr(context, "process_identity", None) is not owner
                    or not owner.attests_peer(peer)):
                return None
            return peer, owner

        left, right = evidence(first), evidence(second)
        if left is None or right is None:
            return False
        left_peer, left_owner = left
        right_peer, right_owner = right
        if left_peer == right_peer:
            return False
        if (left_owner.pid, left_owner.birth) == (right_owner.pid, right_owner.birth):
            return False
        # An observed peer that is attested by the other process, or a
        # listener alias in either direction, means the endpoints may still
        # reach one physical Server despite differing requested host strings.
        if (left_owner.attests_peer(right_peer) or right_owner.attests_peer(left_peer)
                or self._endpoint_may_alias_owned_listener(
                    left_peer.address, left_peer.port, right_peer,
                )
                or self._endpoint_may_alias_owned_listener(
                    right_peer.address, right_peer.port, left_peer,
                )):
            return False
        return True

    def _unknown_job_conflicts_with_execution(
        self, job: Mapping[str, Any], execution: Mapping[str, Any],
    ) -> bool:
        """Fail closed unless the job and request have distinct physical owned Servers."""
        try:
            current = self._execution_session_context(execution)
            unresolved = self._resolve_job_runtime_context(job)
        except Exception:
            return True
        if current is None or unresolved is None:
            return True
        return not self._independent_owned_server_contexts(current, unresolved)

    def _session_job_events(self, job_id: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.store.events(job_id, offset=offset, limit=1000)
            events.extend(page)
            if len(page) < 1000:
                return events
            offset += len(page)

    def _session_job_worker_submissions(self, job: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        if not isinstance(job_id, str) or not isinstance(operation_id, str):
            return [], "SOURCE_JOB_IDENTITY_MALFORMED"
        requests: dict[str, dict[str, Any]] = {}
        for event in self._session_job_events(job_id):
            if event.get("event") != "worker_request":
                continue
            metadata = event.get("metadata")
            if not isinstance(metadata, Mapping) or metadata.get("phase") != "submitted":
                continue
            event_operation_id = metadata.get("operation_id")
            # A request id without its original daemon operation binding is
            # insufficient: otherwise a reused/corrupt event could make a
            # terminal status from another job look like this job's result.
            if event_operation_id != operation_id:
                return [], "WORKER_REQUEST_OPERATION_MISMATCH"
            request_id = metadata.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                return [], "WORKER_REQUEST_ID_MISSING"
            kind = metadata.get("kind")
            request_hash = metadata.get("request_hash")
            candidate = {"request_id": request_id, "kind": kind,
                         "request_hash": request_hash,
                         "source_operation_id": operation_id,
                         "operation_id_source": "source_job_event"}
            previous = requests.get(request_id)
            if previous is not None and previous != candidate:
                return [], "WORKER_REQUEST_DUPLICATE_CONFLICT"
            requests[request_id] = candidate
        if not requests:
            return [], "ORIGINAL_WORKER_REQUESTS_UNAVAILABLE"
        return list(requests.values()), None

    def _read_session_job_requests(self, worker: Any, job: Mapping[str, Any],
                                   recovery_record: Mapping[str, Any], *, timeout: float) -> dict[str, Any]:
        from ._java_worker import _control_reply_unresolved
        submissions, reason = self._session_job_worker_submissions(job)
        if reason is not None:
            return {"requests": [], "terminal": False, "reason": reason}
        operation_context = getattr(worker, "operation_context", None)
        scope = (operation_context(recovery_record["operation_id"],
                                  on_request_event=self._session_worker_event_callback(recovery_record))
                 if callable(operation_context) else nullcontext())
        observations = []
        terminal_replies: dict[str, dict[str, Any]] = {}
        with scope:
            for submitted in submissions:
                request_id = submitted["request_id"]
                kind = submitted.get("kind")
                check_latch = getattr(worker, "_raise_if_operation_unknown", None)
                if callable(check_latch):
                    try:
                        check_latch()
                    except Exception:
                        observations.append({"request_id": request_id, "kind": kind, "status": "UNKNOWN",
                                             "terminal": False, "reason": "PRIOR_OPERATION_LATCH"})
                        continue
                remember = getattr(worker, "_remember_submitted_request_type", None)
                if callable(remember) and not remember(request_id, kind):
                    observations.append({"request_id": request_id, "kind": kind, "status": "UNKNOWN",
                                         "terminal": False, "request_type_match": False})
                    continue
                try:
                    reply = worker.status(request_id, timeout_s=timeout)
                except Exception as exc:
                    observation = {"request_id": request_id, "kind": kind,
                                         "status": "UNKNOWN", "terminal": False,
                                         "error_type": type(exc).__name__}
                    if getattr(exc, "reply", {}).get("code") == "WORKER_RESPONSE_TYPE_MISMATCH":
                        observation["request_type_match"] = False
                    observations.append(observation)
                    continue
                if not isinstance(reply, Mapping):
                    observations.append({"request_id": request_id, "kind": submitted.get("kind"),
                                         "status": "UNKNOWN", "terminal": False,
                                         "error_type": "MALFORMED_REPLY"})
                    continue
                status = reply.get("status")
                exact_id = reply.get("request_id") == request_id
                exact_kind = isinstance(kind, str) and bool(kind) and reply.get("type") == kind
                unresolved = _control_reply_unresolved(reply, "status", request_id, kind)
                terminal = status in {"SUCCEEDED", "FAILED"} and not unresolved
                if terminal:
                    terminal_replies[request_id] = dict(reply)
                safe_reply = self._redact_session_worker_event(dict(reply))
                observations.append({
                    "request_id": request_id,
                    "kind": submitted.get("kind"),
                    "source_operation_id": submitted.get("source_operation_id"),
                    "status": status if not unresolved else "UNKNOWN",
                    "terminal": bool(terminal),
                    "request_id_match": exact_id,
                    "request_type_match": exact_kind,
                    "reply_sha256": session_recovery_evidence_sha256({"worker_reply": safe_reply}),
                    "operation_id_source": "source_job_event",
                })
        return {"requests": observations,
                "terminal": bool(observations) and all(item.get("terminal") is True for item in observations),
                "reason": None,
                "_terminal_replies": terminal_replies}

    def _session_job_observed_replies(
        self, job: Mapping[str, Any], submissions: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        """Read already-recorded Worker replies without contacting a dead child."""
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        if not isinstance(job_id, str) or not isinstance(operation_id, str):
            return {}, "SOURCE_JOB_IDENTITY_MALFORMED"
        submitted_by_id = {item["request_id"]: item for item in submissions}
        observed: dict[str, dict[str, Any]] = {}
        for event in self._session_job_events(job_id):
            if event.get("event") != "worker_request":
                continue
            metadata = event.get("metadata")
            if not isinstance(metadata, Mapping) or metadata.get("phase") != "observed":
                continue
            request_id = metadata.get("request_id")
            if metadata.get("operation_id") != operation_id or request_id not in submitted_by_id:
                return {}, "OBSERVED_WORKER_REPLY_SOURCE_MISMATCH"
            submitted = submitted_by_id[request_id]
            if (metadata.get("kind") != submitted.get("kind")
                    or (submitted.get("request_hash") is not None
                        and metadata.get("request_hash") != submitted.get("request_hash"))):
                return {}, "OBSERVED_WORKER_REPLY_BINDING_MISMATCH"
            reply = metadata.get("reply")
            if not isinstance(reply, Mapping):
                return {}, "OBSERVED_WORKER_REPLY_MISSING"
            from ._java_worker import _protocol_worker_unknown
            if (metadata.get("status") == "UNKNOWN"
                    or _protocol_worker_unknown(reply, connect_result=submitted.get("kind") == "connect")):
                return {}, "OBSERVED_WORKER_REPLY_UNRESOLVED"
            status = reply.get("status")
            if (reply.get("request_id") != request_id
                    or reply.get("type") != submitted.get("kind")
                    or status not in {"SUCCEEDED", "FAILED"}
                    or (status == "SUCCEEDED" and "result" not in reply)
                    or (status == "FAILED" and not isinstance(reply.get("failure"), Mapping))):
                return {}, "OBSERVED_WORKER_REPLY_NOT_TERMINAL_OR_MISMATCHED"
            previous = observed.get(request_id)
            candidate = dict(reply)
            if previous is not None and previous != candidate:
                return {}, "OBSERVED_WORKER_REPLY_CONFLICT"
            observed[request_id] = candidate
        return observed, None

    def _session_recovery_model_evidence(
        self, job: Mapping[str, Any], context: SessionRuntimeContext,
        lifecycle: Mapping[str, Any], worker: Any, worker_metadata: Mapping[str, Any],
        request_observations: Mapping[str, Any], recovery_record: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Build a quiescence-only proof for one exact ModelRef-bound UNKNOWN job."""
        from ._execution_contract import model_ref_from_mapping

        job_id, source_operation_id = job.get("job_id"), job.get("operation_id")
        metadata = job.get("metadata")
        binding = metadata.get("runtime_binding") if isinstance(metadata, Mapping) else None
        execution = metadata.get("execution") if isinstance(metadata, Mapping) else None
        if not isinstance(binding, Mapping) or binding.get("kind") != "registered_session":
            return None, "WORKER_BINDING_UNKNOWN"
        if not isinstance(execution, Mapping):
            return None, "MODEL_REF_BINDING_MISSING"
        if (binding.get("project_id") != context.project_id
                or binding.get("session_id") != context.session_id
                or binding.get("worker_instance_id") != context.worker_instance_id
                or binding.get("worker_epoch") != context.worker_epoch
                or lifecycle.get("worker_instance_id") != binding.get("worker_instance_id")
                or lifecycle.get("worker_epoch") != binding.get("worker_epoch")
                or worker_metadata.get("instance_id") != binding.get("worker_instance_id")
                or worker_metadata.get("generation") != binding.get("worker_epoch")):
            return None, "ORIGINAL_WORKER_EPOCH_MISMATCH"
        if (context.worker is not worker or context.backend is None
                or context.service is None or context.backend.worker is not worker
                or context.backend.service is not context.service):
            return None, "LIVE_SESSION_RUNTIME_CONTEXT_MISMATCH"
        if lifecycle.get("state") != "CONNECTED" or lifecycle.get("client_state") != "CONNECTED":
            return None, "SESSION_LIFECYCLE_NOT_CONFIRMED_CONNECTED"
        if request_observations.get("terminal") is not True:
            return None, str(request_observations.get("reason") or "ORIGINAL_WORKER_REQUEST_NOT_TERMINAL")
        if not isinstance(job_id, str) or not isinstance(source_operation_id, str):
            return None, "SOURCE_JOB_IDENTITY_MALFORMED"
        if job.get("status") not in {"UNKNOWN", "RECONCILING"}:
            return None, "SOURCE_JOB_NO_LONGER_UNRESOLVED"
        source_operation = job.get("operation")
        if (not isinstance(source_operation, Mapping)
                or source_operation.get("operation_id") != source_operation_id
                or source_operation.get("status") not in {"UNKNOWN", "RECONCILING"}):
            return None, "SOURCE_OPERATION_NO_LONGER_UNRESOLVED"
        raw_ref = execution.get("model_ref")
        expected_revision = execution.get("expected_revision")
        from ._g3_ops import execution_effect
        source_name = source_operation.get("operation")
        source_arguments = metadata.get("arguments")
        if source_name in {"operation_call", "registry_call"} and isinstance(source_arguments, Mapping):
            source_name = source_arguments.get("operation_id")
        is_read = execution_effect(source_name) == "READ"
        if not isinstance(raw_ref, Mapping):
            return None, "MODEL_REF_BINDING_MISSING"
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            return None, "EXPECTED_MODEL_REVISION_MISSING"
        try:
            model_ref = model_ref_from_mapping(dict(raw_ref))
        except Exception:
            return None, "MODEL_REF_BINDING_MALFORMED"
        if (model_ref.session_id != context.session_id
                or model_ref.server_instance_id != context.service.ledger.server_instance_id):
            return None, "MODEL_REF_SESSION_OR_SERVER_MISMATCH"

        original_result = job.get("result")
        original_execution = original_result.get("execution") if isinstance(original_result, Mapping) else None
        if (not isinstance(original_result, Mapping) or not isinstance(original_execution, Mapping)
                or original_execution.get("model_ref") != model_ref.as_dict()):
            return None, "ORIGINAL_MODEL_EXECUTION_EVIDENCE_MISSING"
        recorded_revision = original_execution.get("revision")
        recorded_dirty = original_execution.get("dirty")
        if (isinstance(recorded_revision, bool) or not isinstance(recorded_revision, int) or recorded_revision < 0
                or type(recorded_dirty) is not bool):
            return None, "ORIGINAL_MODEL_REVISION_EVIDENCE_MALFORMED"
        revision_delta = recorded_revision - expected_revision
        if not ((revision_delta == 0 and recorded_dirty is False)
                or (not is_read and revision_delta == 1 and recorded_dirty is True)
                or (is_read and revision_delta == 0)):
            return None, "MODEL_REVISION_TRANSITION_NOT_PROVEN"

        service = context.service
        try:
            state = service.ledger._state_for(model_ref)
        except Exception:
            return None, "LIVE_MODEL_REF_NOT_BOUND"
        if state.active_operation_id is not None or state.retired:
            return None, "MODEL_HAS_ACTIVE_OR_RETIRED_OPERATION"
        try:
            saved_session = self.store.get_metadata("sessions", context.session_id)
        except Exception:
            saved_session = None
        saved_identity = saved_session.get("worker_identity") if isinstance(saved_session, Mapping) else None
        saved_models = saved_session.get("models") if isinstance(saved_session, Mapping) else None
        saved_model = saved_models.get(model_ref.model_tag) if isinstance(saved_models, Mapping) else None
        if (not isinstance(saved_identity, Mapping)
                or saved_identity.get("worker_instance_id") != binding.get("worker_instance_id")
                or saved_identity.get("connection_epoch") != binding.get("worker_epoch")
                or not isinstance(saved_model, Mapping)
                or saved_model.get("ref") != model_ref.as_dict()
                or saved_model.get("revision") != recorded_revision
                or saved_model.get("dirty") is not recorded_dirty
                or saved_model.get("active_operation_id") is not None
                or saved_model.get("fingerprint") is None
                or isinstance(saved_model.get("external_event_counter"), bool)
                or not isinstance(saved_model.get("external_event_counter"), int)):
            return None, "DURABLE_MODEL_REVISION_BINDING_MISSING_OR_STALE"
        if (state.ref.as_dict() != saved_model.get("ref")
                or state.revision != saved_model.get("revision")
                or state.dirty is not saved_model.get("dirty")
                or state.active_operation_id != saved_model.get("active_operation_id")
                or state.fingerprint != saved_model.get("fingerprint")
                or state.external_event_counter != saved_model.get("external_event_counter")
                or state.observed_external_event_counter != saved_model.get("observed_external_event_counter")):
            return None, "LIVE_AND_DURABLE_MODEL_REVISION_STATE_DISAGREE"

        operation_context = getattr(worker, "operation_context", None)
        scope = (operation_context(recovery_record["operation_id"],
                                  on_request_event=self._session_worker_event_callback(recovery_record))
                 if callable(operation_context) else nullcontext())
        try:
            with scope:
                observed = service.inspect_evidence(model_ref)
        except Exception as exc:
            return None, f"MODEL_SNAPSHOT_READBACK_FAILED:{type(exc).__name__}"
        current_execution = observed.get("execution") if isinstance(observed, Mapping) else None
        snapshot = observed.get("model_snapshot") if isinstance(observed, Mapping) else None
        try:
            state_after = service.ledger._state_for(model_ref)
        except Exception:
            return None, "MODEL_REF_RETIRED_DURING_READBACK"
        if (not isinstance(current_execution, Mapping)
                or current_execution.get("model_ref") != model_ref.as_dict()
                or current_execution.get("revision") != recorded_revision
                or type(current_execution.get("dirty")) is not bool
                or not isinstance(snapshot, Mapping)
                or snapshot.get("model_tag") != model_ref.model_tag
                or snapshot.get("server_instance_id") != model_ref.server_instance_id
                or isinstance(snapshot.get("external_event_counter"), bool)
                or not isinstance(snapshot.get("external_event_counter"), int)
                or not isinstance(snapshot.get("fingerprint"), str)
                or not snapshot.get("fingerprint")):
            return None, "MODEL_SNAPSHOT_IDENTITY_OR_REVISION_MISMATCH"
        if (snapshot.get("external_event_counter") != saved_model.get("external_event_counter")
                or snapshot.get("fingerprint") != saved_model.get("fingerprint")
                or state_after.revision != recorded_revision
                or state_after.dirty is not recorded_dirty
                or state_after.external_event_counter != saved_model.get("external_event_counter")
                or state_after.fingerprint != saved_model.get("fingerprint")
                or state_after.active_operation_id is not None):
            return None, "MODEL_REVISION_OR_SNAPSHOT_CHANGED_AFTER_ORIGINAL_RESULT"

        try:
            worker_after = worker.runtime_metadata()
        except Exception as exc:
            return None, f"WORKER_IDENTITY_READBACK_FAILED:{type(exc).__name__}"
        if (not isinstance(worker_after, Mapping)
                or worker_after.get("instance_id") != binding.get("worker_instance_id")
                or worker_after.get("generation") != binding.get("worker_epoch")):
            return None, "WORKER_EPOCH_CHANGED_DURING_RECOVERY"
        # Do not persist an observed drift over the durable baseline.  Only
        # after the snapshot, local ledger and original revision all agree do
        # we refresh the existing state row, then verify that exact writeback.
        try:
            context.backend.persist()
        except Exception as exc:
            return None, f"MODEL_SNAPSHOT_PERSIST_FAILED:{type(exc).__name__}"
        try:
            persisted_session = self.store.get_metadata("sessions", context.session_id)
        except Exception:
            persisted_session = None
        persisted_identity = (persisted_session.get("worker_identity")
                              if isinstance(persisted_session, Mapping) else None)
        persisted_models = (persisted_session.get("models")
                            if isinstance(persisted_session, Mapping) else None)
        persisted_model = persisted_models.get(model_ref.model_tag) if isinstance(persisted_models, Mapping) else None
        if (not isinstance(persisted_identity, Mapping)
                or persisted_identity.get("worker_instance_id") != binding.get("worker_instance_id")
                or persisted_identity.get("connection_epoch") != binding.get("worker_epoch")
                or not isinstance(persisted_model, Mapping)
                or persisted_model.get("ref") != model_ref.as_dict()
                or persisted_model.get("revision") != recorded_revision
                or persisted_model.get("dirty") is not recorded_dirty
                or persisted_model.get("active_operation_id") is not None
                or persisted_model.get("fingerprint") != snapshot.get("fingerprint")
                or persisted_model.get("external_event_counter") != snapshot.get("external_event_counter")):
            return None, "DURABLE_MODEL_REVISION_CHANGED_DURING_RECOVERY"
        try:
            result_digest = session_recovery_evidence_sha256({
                "source_result": self._redact_session_worker_event(dict(original_result)),
            })
            snapshot_digest = session_recovery_evidence_sha256({
                "fingerprint": snapshot["fingerprint"],
                "external_event_counter": snapshot["external_event_counter"],
            })
        except Exception:
            return None, "RECOVERY_EVIDENCE_HASH_FAILED"
        error = original_result.get("error") if isinstance(original_result.get("error"), Mapping) else {}
        evidence = {
            "schema_version": 1,
            "resolution_scope": "WORKER_REQUEST_QUIESCENCE_ONLY",
            "session_recovery_operation_id": recovery_record["operation_id"],
            "source_job_id": job_id,
            "source_operation_id": source_operation_id,
            "source_status": job.get("status"),
            "source_operation_status": source_operation.get("status"),
            "source_result_sha256": result_digest,
            "original_unknown_reason": {
                "code": error.get("code") if isinstance(error.get("code"), str) else "UNKNOWN",
                "safe_retry": error.get("safe_retry") if type(error.get("safe_retry")) is bool else False,
            },
            "worker_binding": {key: binding.get(key) for key in (
                "kind", "project_id", "session_id", "worker_instance_id", "worker_epoch",
            )},
            "request_observations": list(request_observations.get("requests", [])),
            "model_ref": model_ref.as_dict(),
            "model_revision": {
                "expected_revision": expected_revision,
                "recorded_result_revision": recorded_revision,
                "observed_revision": current_execution.get("revision"),
                "dirty": current_execution.get("dirty"),
                "external_event_counter": snapshot.get("external_event_counter"),
                "snapshot_sha256": snapshot_digest,
                "snapshot_coverage": snapshot.get("coverage"),
                "cas_guarantee": snapshot.get("cas_guarantee"),
            },
            "admission_fence": "HELD_WITH_ZERO_ACCEPTED_TASKS",
            "worker_identity_rechecked_after_snapshot": True,
            "replay_performed": False,
            "new_worker_created": False,
            "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
        }
        return evidence, None

    def _bind_session_job_to_worker(self, record, *, project_id: str, session_id: str,
                                    worker_instance_id: Any, worker_epoch: Any) -> None:
        if (not isinstance(worker_instance_id, str) or not worker_instance_id
                or type(worker_epoch) is not int or worker_epoch < 1):
            return
        self.store.update_job(record["job_id"], "RUNNING", {
            "operation": record.get("operation"),
            "project_id": project_id,
            "session_id": session_id,
            "runtime_binding": {
                "kind": "registered_session",
                "project_id": project_id,
                "session_id": session_id,
                "worker_instance_id": worker_instance_id,
                "worker_epoch": worker_epoch,
            },
        })

    @staticmethod
    def _updated_session_lifecycle(prior: Mapping[str, Any], *, state: str,
                                   client_state: str, worker_instance_id: str | None = None,
                                   worker_epoch: int | None = None,
                                   server_instance_id: str | None = None,
                                   health: Mapping[str, Any] | None = None,
                                   server_state: str | None = None,
                                   server_ownership: str | None = None,
                                   server_process_identity: Any = _PRESERVE_SERVER_PROCESS_IDENTITY):
        process_identity_value = (
            prior["server_process_identity"]
            if server_process_identity is _PRESERVE_SERVER_PROCESS_IDENTITY
            else server_process_identity
        )
        return new_lifecycle_record(
            project_id=prior["project_id"],
            session_id=prior["session_id"],
            state=state,
            runtime_id=prior["runtime_id"],
            endpoint=prior["endpoint"],
            client_state=client_state,
            server_state=server_state if server_state is not None else prior["server_state"],
            server_ownership=server_ownership if server_ownership is not None else prior["server_ownership"],
            worker_instance_id=worker_instance_id if worker_instance_id is not None else prior["worker_instance_id"],
            worker_epoch=worker_epoch,
            server_instance_id=server_instance_id,
            server_process_identity=process_identity_value,
            health=health or {"status": "UNKNOWN", "observed_at": None, "source": None},
        )

    def _session_worker_event_callback(self, record):
        return lambda event: self.store.add_event(
            record["job_id"], "worker_request", self._redact_session_worker_event(event),
        )

    @staticmethod
    def _session_server_state(record: Mapping[str, Any]) -> str:
        return str(record.get("server_state") or "UNKNOWN")

    def _remember_session_worker_child(self, key: tuple[str, str], worker: Any) -> None:
        """Remember a live, exact child handle and birth after a verified attach."""
        process = getattr(worker, "_process", None)
        pid = getattr(process, "pid", None)
        if (process is None or type(pid) is not int or pid <= 1
                or not callable(getattr(process, "poll", None))):
            return
        try:
            if process.poll() is not None:
                return
            identity = process_identity(pid)
        except Exception:
            return
        birth = identity.get("start_epoch_ms") if isinstance(identity, Mapping) else None
        if (not isinstance(identity, Mapping) or identity.get("alive") is not True
                or type(birth) is not int or birth <= 0):
            return
        self._session_worker_child_identities[key] = {
            "worker": worker,
            "process": process,
            "pid": pid,
            "start_epoch_ms": birth,
        }

    def _session_worker_process_observation(
        self, key: tuple[str, str], worker: Any, runtime_metadata: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any], Any | None]:
        """Classify only the retained Worker handle; never attach, wait, or terminate it."""
        if worker is None:
            return {"state": "MISSING_OR_UNVERIFIABLE"}, None
        saved = self._session_worker_child_identities.get(key)
        if not isinstance(saved, Mapping) or saved.get("worker") is not worker:
            if isinstance(runtime_metadata, Mapping) and isinstance(runtime_metadata.get("instance_id"), str):
                return {
                    "state": "LIVE_WORKER_HEALTH_ONLY",
                    "instance_id": runtime_metadata.get("instance_id"),
                    "generation": runtime_metadata.get("generation"),
                    "remote_engine_health_claim": False,
                    "process_birth": "UNAVAILABLE",
                }, None
            return {"state": "MISSING_OR_UNVERIFIABLE"}, None
        process, pid, birth = saved.get("process"), saved.get("pid"), saved.get("start_epoch_ms")
        if (process is None or type(pid) is not int or pid <= 1
                or type(birth) is not int or birth <= 0
                or getattr(process, "pid", None) != pid
                or not callable(getattr(process, "poll", None))
                or not callable(getattr(process, "wait", None))):
            return {"state": "MISSING_OR_UNVERIFIABLE"}, None
        if getattr(worker, "_process", None) not in (None, process):
            return {"state": "MISSING_OR_UNVERIFIABLE", "reason": "WORKER_POPEN_HANDLE_CHANGED"}, process
        try:
            returncode = process.poll()
        except Exception as exc:
            return {"state": "MISSING_OR_UNVERIFIABLE",
                    "process_error_type": type(exc).__name__}, process
        if returncode is None:
            if getattr(worker, "_process", None) is not process:
                return {"state": "MISSING_OR_UNVERIFIABLE", "reason": "LIVE_POPEN_NOT_RETAINED"}, process
            try:
                identity = process_identity(pid)
            except Exception as exc:
                identity = {"alive": True, "start_epoch_ms": None,
                            "error_type": type(exc).__name__}
            birth_matches = (
                isinstance(identity, Mapping) and identity.get("alive") is True
                and identity.get("start_epoch_ms") == birth
            )
            metadata_matches = (
                isinstance(runtime_metadata, Mapping)
                and type(runtime_metadata.get("pid")) is int
                and runtime_metadata["pid"] > 1
                and runtime_metadata["pid"] == pid
            )
            return {
                "state": "LIVE_EXACT" if birth_matches and metadata_matches else "LIVE_IDENTITY_UNCONFIRMED",
                "pid": pid, "start_epoch_ms": birth,
                "runtime_pid_matches": metadata_matches,
                "process_birth_matches": birth_matches,
                "instance_id": (runtime_metadata.get("instance_id")
                                if isinstance(runtime_metadata, Mapping) else None),
                "generation": (runtime_metadata.get("generation")
                               if isinstance(runtime_metadata, Mapping) else None),
                "connected": (runtime_metadata.get("connected")
                              if isinstance(runtime_metadata, Mapping) else None),
                "remote_engine_health_claim": False,
            }, process
        return {
            "state": "EXITED_EXACT_UNREAPED",
            "pid": pid, "start_epoch_ms": birth,
            "exit_code": returncode, "poll_returncode": returncode,
            "wait_confirmed": False,
            "remote_engine_health_claim": False,
        }, process

    def _session_worker_close_started(self, job: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        if not isinstance(job_id, str) or not isinstance(operation_id, str):
            return None, "SOURCE_JOB_IDENTITY_MALFORMED"
        matches = []
        for event in self._session_job_events(job_id):
            if event.get("event") != "WorkerCloseStarted":
                continue
            metadata = event.get("metadata")
            if not isinstance(metadata, Mapping):
                return None, "WORKER_CLOSE_EVENT_MALFORMED"
            if metadata.get("operation_id") != operation_id:
                return None, "WORKER_CLOSE_EVENT_OPERATION_MISMATCH"
            matches.append(dict(metadata))
        if len(matches) > 1:
            return None, "WORKER_CLOSE_EVENT_DUPLICATE"
        return (matches[0], None) if matches else (None, "WORKER_CLOSE_START_NOT_RECORDED")

    def _session_worker_close_reaped(self, job: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        job_id, operation_id = job.get("job_id"), job.get("operation_id")
        if not isinstance(job_id, str) or not isinstance(operation_id, str):
            return None, "SOURCE_JOB_IDENTITY_MALFORMED"
        matches = []
        for event in self._session_job_events(job_id):
            if event.get("event") != "WorkerCloseReaped":
                continue
            metadata = event.get("metadata")
            if not isinstance(metadata, Mapping):
                return None, "WORKER_CLOSE_REAP_EVENT_MALFORMED"
            if metadata.get("operation_id") != operation_id:
                return None, "WORKER_CLOSE_REAP_EVENT_OPERATION_MISMATCH"
            matches.append(dict(metadata))
        if len(matches) > 1:
            return None, "WORKER_CLOSE_REAP_EVENT_DUPLICATE"
        return (matches[0], None) if matches else (None, "WORKER_CLOSE_REAP_EVIDENCE_NOT_RECORDED")

    def _session_lifecycle_request_readback(
        self, worker: Any, job: Mapping[str, Any], recovery_record: Mapping[str, Any],
        *, timeout: float, process_exited: bool,
    ) -> dict[str, Any]:
        """Read only the exact lifecycle request, using saved terminal events if the child exited."""
        submissions, reason = self._session_job_worker_submissions(job)
        if reason is not None:
            return {"requests": [], "terminal": False, "reason": reason, "_terminal_replies": {}}
        if process_exited:
            replies, reason = self._session_job_observed_replies(job, submissions)
            if reason is not None:
                return {"requests": [], "terminal": False, "reason": reason, "_terminal_replies": {}}
            observations = []
            for submitted in submissions:
                reply = replies.get(submitted["request_id"])
                terminal = bool(
                    isinstance(reply, Mapping)
                    and reply.get("request_id") == submitted["request_id"]
                    and reply.get("type") == submitted.get("kind")
                    and reply.get("status") in {"SUCCEEDED", "FAILED"}
                    and ((reply.get("status") == "SUCCEEDED" and "result" in reply)
                         or (reply.get("status") == "FAILED" and isinstance(reply.get("failure"), Mapping)))
                )
                safe_reply = self._redact_session_worker_event(dict(reply)) if isinstance(reply, Mapping) else {}
                observations.append({
                    "request_id": submitted["request_id"],
                    "kind": submitted.get("kind"),
                    "source_operation_id": submitted.get("source_operation_id"),
                    "status": reply.get("status") if isinstance(reply, Mapping) else "UNKNOWN",
                    "terminal": terminal,
                    "request_id_match": bool(isinstance(reply, Mapping)
                                             and reply.get("request_id") == submitted["request_id"]),
                    "request_type_match": bool(isinstance(reply, Mapping)
                                               and reply.get("type") == submitted.get("kind")),
                    "reply_sha256": session_recovery_evidence_sha256({"worker_reply": safe_reply}),
                    "operation_id_source": "source_job_event",
                    "reply_source": "persisted_worker_observed_event",
                })
            return {
                "requests": observations,
                "terminal": bool(observations) and all(item["terminal"] for item in observations),
                "reason": None,
                "_terminal_replies": replies,
            }
        return self._read_session_job_requests(worker, job, recovery_record, timeout=timeout)

    @staticmethod
    def _session_lifecycle_original_binding(job: Mapping[str, Any]) -> dict[str, Any] | None:
        metadata = job.get("metadata")
        binding = metadata.get("runtime_binding") if isinstance(metadata, Mapping) else None
        if (not isinstance(binding, Mapping)
                or binding.get("kind") != "registered_session"
                or not isinstance(binding.get("project_id"), str)
                or not isinstance(binding.get("session_id"), str)
                or not isinstance(binding.get("worker_instance_id"), str)
                or type(binding.get("worker_epoch")) is not int
                or binding.get("worker_epoch") < 1):
            return None
        return {key: binding.get(key) for key in (
            "kind", "project_id", "session_id", "worker_instance_id", "worker_epoch",
        )}

    def _session_lifecycle_recovery_candidate(
        self, *, job: Mapping[str, Any], recovery_record: Mapping[str, Any],
        lifecycle: Mapping[str, Any], worker: Any, context: SessionRuntimeContext | None,
        runtime_metadata: Mapping[str, Any] | None,
        process_observation: Mapping[str, Any], timeout: float,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str, dict[str, Any]]:
        """Build a source-bound lifecycle proof without replaying or retiring anything."""
        job_id, source_operation_id = job.get("job_id"), job.get("operation_id")
        operation_row = job.get("operation")
        metadata = job.get("metadata")
        if (not isinstance(job_id, str) or not isinstance(source_operation_id, str)
                or not isinstance(operation_row, Mapping) or not isinstance(metadata, Mapping)):
            return None, None, "SOURCE_JOB_IDENTITY_MALFORMED", {}
        operation = operation_row.get("operation")
        if operation not in {"session.connect", "session.disconnect", "session.reconnect"}:
            return None, None, "NOT_A_SUPPORTED_LIFECYCLE_OPERATION", {}
        if (job.get("status") not in {"UNKNOWN", "RECONCILING"}
                or operation_row.get("status") not in {"UNKNOWN", "RECONCILING"}
                or lifecycle.get("state") != "UNKNOWN"):
            return None, None, "SOURCE_OR_SESSION_IS_NOT_UNKNOWN", {}
        original_binding = self._session_lifecycle_original_binding(job)
        project_id, session_id = metadata.get("project_id"), metadata.get("session_id")
        if (original_binding is None or original_binding.get("project_id") != project_id
                or original_binding.get("session_id") != session_id
                or project_id != lifecycle.get("project_id")
                or session_id != lifecycle.get("session_id")
                or worker is None):
            return None, None, "ORIGINAL_WORKER_BINDING_OR_HANDLE_UNAVAILABLE", {}
        if self._session_worker_handles.get((project_id, session_id)) is not worker:
            return None, None, "ORIGINAL_WORKER_HANDLE_MISMATCH", {}

        process_state = process_observation.get("state")
        worker_observation = {
            key: process_observation.get(key) for key in (
                "state", "pid", "start_epoch_ms", "exit_code", "poll_returncode",
                "wait_returncode", "wait_confirmed", "runtime_pid_matches",
                "process_birth_matches", "process_birth", "instance_id", "generation",
                "connected", "remote_engine_health_claim",
            ) if key in process_observation
        }
        worker_observation["remote_engine_health_claim"] = False
        if isinstance(runtime_metadata, Mapping):
            worker_observation.update({key: runtime_metadata.get(key) for key in (
                "instance_id", "generation", "connected", "server",
            )})
            worker_observation["worker_health_scope"] = "CURRENT_WORKER_IDENTITY_ONLY"
        else:
            worker_observation["worker_health_scope"] = "UNAVAILABLE"

        arguments = metadata.get("arguments") if isinstance(metadata.get("arguments"), Mapping) else {}
        retire_requested = operation == "session.disconnect" and arguments.get("retire_worker") is True
        close_event = None
        request_readback: dict[str, Any] = {"requests": [], "terminal": False, "reason": None,
                                            "_terminal_replies": {}}
        close_event_digest = None
        classification = ""
        resolution_scope = "SESSION_LIFECYCLE_RPC_TERMINAL_QUIESCENCE"
        target_state = "UNKNOWN"
        target_client_state = "UNKNOWN"
        target_worker_id = original_binding["worker_instance_id"]
        target_worker_epoch: int | None = original_binding["worker_epoch"]
        target_server_id: str | None = None
        connection_observation: dict[str, Any] | None = None
        reconnect_baseline: dict[str, Any] | None = None
        terminal_reply_identities: list[dict[str, Any]] = []
        close_reaped_event_digest = None

        if retire_requested:
            close_event, close_error = self._session_worker_close_started(job)
            if close_error is not None or not isinstance(close_event, Mapping):
                return None, None, close_error or "WORKER_CLOSE_EVENT_UNAVAILABLE", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            if (close_event.get("operation_id") != source_operation_id
                    or close_event.get("project_id") != project_id
                    or close_event.get("session_id") != session_id
                    or close_event.get("worker_close_started") is not True
                    or close_event.get("pre_close_client_state") != "DISCONNECTED"
                    or close_event.get("pre_close_worker_epoch") != close_event.get("worker_epoch")
                    or close_event.get("worker_instance_id") != original_binding.get("worker_instance_id")):
                return None, None, "WORKER_CLOSE_EVENT_BINDING_MISMATCH", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            if (worker_observation.get("pid") != close_event.get("pid")
                    or worker_observation.get("start_epoch_ms") != close_event.get("start_epoch_ms")):
                return None, None, "WORKER_CLOSE_EVENT_POPEN_BIRTH_MISMATCH", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            reaped_event, reaped_error = self._session_worker_close_reaped(job)
            if reaped_error is not None or not isinstance(reaped_event, Mapping):
                return None, None, reaped_error or "WORKER_CLOSE_REAP_EVIDENCE_UNAVAILABLE", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            close_started_hash = session_recovery_evidence_sha256({
                "worker_close_started": close_event,
            })
            if (reaped_event.get("operation_id") != source_operation_id
                    or reaped_event.get("project_id") != project_id
                    or reaped_event.get("session_id") != session_id
                    or reaped_event.get("worker_instance_id") != close_event.get("worker_instance_id")
                    or reaped_event.get("worker_epoch") != close_event.get("worker_epoch")
                    or reaped_event.get("pid") != close_event.get("pid")
                    or reaped_event.get("start_epoch_ms") != close_event.get("start_epoch_ms")
                    or reaped_event.get("worker_close_started_sha256") != close_started_hash
                    or reaped_event.get("wait_confirmed") is not True
                    or reaped_event.get("exact_popen_handle") is not True
                    or type(reaped_event.get("exit_code")) is not int
                    or reaped_event.get("wait_returncode") != reaped_event.get("exit_code")):
                return None, None, "WORKER_CLOSE_REAP_EVENT_BINDING_OR_WAIT_MISMATCH", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            process_observation, process = self._session_worker_process_observation(
                (project_id, session_id), worker, runtime_metadata,
            )
            worker_observation = {
                key: process_observation.get(key) for key in (
                    "state", "pid", "start_epoch_ms", "poll_returncode", "runtime_pid_matches",
                    "process_birth_matches", "instance_id", "generation", "connected",
                    "remote_engine_health_claim",
                ) if key in process_observation
            }
            worker_observation["remote_engine_health_claim"] = False
            if (process is None or process_observation.get("state") != "EXITED_EXACT_UNREAPED"
                    or process_observation.get("pid") != close_event.get("pid")
                    or process_observation.get("start_epoch_ms") != close_event.get("start_epoch_ms")
                    or process_observation.get("exit_code") != reaped_event.get("exit_code")
                    or getattr(process, "pid", None) != reaped_event.get("pid")
                    or (getattr(worker, "_process", None) is not None
                        and getattr(worker, "_process", None) is not process)
                    or type(close_event.get("worker_epoch")) is not int
                    or close_event.get("worker_epoch") < 1):
                return None, None, "EXACT_WORKER_CLOSE_EXIT_AND_REAP_NOT_CONFIRMED", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            worker_observation.update({
                "state": "EXITED_EXACT",
                "exit_code": reaped_event["exit_code"],
                "wait_returncode": reaped_event["wait_returncode"],
                "wait_confirmed": True,
                "exact_popen_handle": True,
                "wait_evidence_source": "persisted_worker_close_reaped_event",
            })
            submissions, submit_error = self._session_job_worker_submissions(job)
            if close_event.get("disconnect_rpc_dispatched") is True:
                request_readback = self._session_lifecycle_request_readback(
                    worker, job, recovery_record, timeout=timeout, process_exited=True,
                )
                replies = request_readback.get("_terminal_replies", {})
                if (submit_error is not None or len(submissions) != 1
                        or submissions[0].get("kind") != "disconnect"
                        or not request_readback.get("terminal") is True):
                    return None, None, request_readback.get("reason") or "DISCONNECT_TERMINAL_REPLY_REQUIRED_FOR_RETIREMENT", {
                        "classification": "RETIREMENT_NOT_PROVEN",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                request_id = submissions[0]["request_id"]
                wrapper = replies.get(request_id)
                reply = wrapper.get("result") if isinstance(wrapper, Mapping) else None
                if (not isinstance(wrapper, Mapping) or wrapper.get("status") != "SUCCEEDED"
                        or not isinstance(reply, Mapping)
                        or reply.get("connected") is not False
                        or reply.get("instance_id") != close_event.get("worker_instance_id")
                        or reply.get("generation") != close_event.get("worker_epoch")
                        or close_event.get("disconnect_request_id") != request_id
                        or session_recovery_evidence_sha256({"disconnect_reply": dict(reply)})
                           != close_event.get("disconnect_reply_sha256")):
                    return None, None, "DISCONNECT_REPLY_CLOSE_EVENT_BINDING_MISMATCH", {
                        "classification": "RETIREMENT_NOT_PROVEN",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                terminal_reply_identities = [{
                    "request_id": request_id,
                    "kind": "disconnect",
                    "status": "SUCCEEDED",
                    "connected": False,
                    "worker_instance_id": reply.get("instance_id"),
                    "worker_epoch": reply.get("generation"),
                    "reply_sha256": session_recovery_evidence_sha256({
                        "disconnect_reply": self._redact_session_worker_event(dict(reply)),
                    }),
                }]
            elif close_event.get("disconnect_rpc_dispatched") is False:
                # A normal disconnect followed by a separate Worker retirement
                # has no RPC submitted by this retirement operation. The
                # submission reader represents that exact zero-event case with
                # ORIGINAL_WORKER_REQUESTS_UNAVAILABLE; every other reader error
                # and every submitted event remains a hard binding failure.
                if (submissions
                        or submit_error != "ORIGINAL_WORKER_REQUESTS_UNAVAILABLE"):
                    return None, None, "UNEXPECTED_WORKER_RPC_FOR_PREDETACHED_RETIREMENT", {
                        "classification": "RETIREMENT_NOT_PROVEN",
                        "worker_observation": worker_observation,
                    }
                if close_event.get("disconnect_request_id") is not None or close_event.get("disconnect_reply_sha256") is not None:
                    return None, None, "PREDISCONNECTED_RETIREMENT_HAS_RPC_BINDING", {
                        "classification": "RETIREMENT_NOT_PROVEN",
                        "worker_observation": worker_observation,
                    }
            else:
                return None, None, "WORKER_CLOSE_EVENT_DISPATCH_FLAG_INVALID", {
                    "classification": "RETIREMENT_NOT_PROVEN",
                    "worker_observation": worker_observation,
                }
            target_state, target_client_state = "DISCONNECTED", "RETIRED"
            target_worker_epoch = close_event["worker_epoch"]
            classification = "EXACT_WORKER_RETIRED"
            resolution_scope = "SESSION_WORKER_RETIRED_EXACT"
            close_event_digest = session_recovery_evidence_sha256({"worker_close_started": close_event})
            close_reaped_event_digest = session_recovery_evidence_sha256({
                "worker_close_reaped": reaped_event,
            })
        else:
            process_exited = str(process_state or "").startswith("EXITED_")
            if (not process_exited and process_state != "LIVE_EXACT"):
                return None, None, "LIVE_WORKER_POPEN_PID_AND_BIRTH_NOT_EXACT", {
                    "classification": "WORKER_PROCESS_IDENTITY_UNCONFIRMED",
                    "worker_observation": worker_observation,
                }
            if process_exited and operation in {"session.connect", "session.reconnect"}:
                return None, None, "CONNECT_OR_RECONNECT_WORKER_EXITED_WITHOUT_LIVE_IDENTITY_PROOF", {
                    "classification": "WORKER_EXITED_DURING_LIFECYCLE_RECOVERY",
                    "worker_observation": worker_observation,
                }
            if operation == "session.reconnect":
                baseline_events = [event for event in self._session_job_events(job_id)
                                   if event.get("event") == "SessionReconnectBaseline"]
                if len(baseline_events) != 1 or not isinstance(baseline_events[0].get("metadata"), Mapping):
                    return None, None, "RECONNECT_BASELINE_MISSING_OR_DUPLICATE", {
                        "classification": "RECONNECT_BASELINE_INVALID",
                        "worker_observation": worker_observation,
                    }
                reconnect_baseline = dict(baseline_events[0]["metadata"])
                event_rows = self._session_job_events(job_id)
                baseline_id = baseline_events[0].get("id")
                if any(event.get("event") == "worker_request"
                       and isinstance(event.get("metadata"), Mapping)
                       and event["metadata"].get("phase") == "submitted"
                       and event.get("id", 0) < baseline_id for event in event_rows):
                    return None, None, "RECONNECT_BASELINE_WAS_NOT_PRE_RPC", {
                        "classification": "RECONNECT_BASELINE_INVALID",
                        "worker_observation": worker_observation,
                    }
                if (reconnect_baseline.get("operation_id") != source_operation_id
                        or reconnect_baseline.get("project_id") != project_id
                        or reconnect_baseline.get("session_id") != session_id
                        or reconnect_baseline.get("worker_instance_id") != original_binding["worker_instance_id"]
                        or reconnect_baseline.get("worker_epoch") != original_binding["worker_epoch"]
                        or not isinstance(reconnect_baseline.get("observed_peer"), Mapping)
                        or reconnect_baseline.get("endpoint") != lifecycle.get("endpoint")
                        or type(reconnect_baseline.get("detach_required")) is not bool):
                    return None, None, "RECONNECT_BASELINE_SOURCE_OR_PEER_MISMATCH", {
                        "classification": "RECONNECT_BASELINE_INVALID",
                        "worker_observation": worker_observation,
                    }
            expected_kinds = {
                "session.connect": ["connect"],
                "session.disconnect": ["disconnect"],
                "session.reconnect": (["disconnect", "connect"]
                                       if (isinstance(reconnect_baseline, Mapping)
                                           and reconnect_baseline.get("detach_required")) else ["connect"]),
            }[operation]
            request_readback = self._session_lifecycle_request_readback(
                worker, job, recovery_record, timeout=timeout, process_exited=process_exited,
            )
            if not request_readback.get("terminal"):
                return None, None, request_readback.get("reason") or "ORIGINAL_LIFECYCLE_REQUEST_NOT_TERMINAL", {
                    "classification": "LIFECYCLE_REQUEST_UNRESOLVED",
                    "request_observations": request_readback.get("requests", []),
                    "worker_observation": worker_observation,
                }
            if not process_exited:
                try:
                    post_readback_metadata = worker.runtime_metadata()
                except Exception as exc:
                    return None, None, f"WORKER_IDENTITY_READBACK_FAILED:{type(exc).__name__}", {
                        "classification": "WORKER_IDENTITY_CHANGED_DURING_LIFECYCLE_RECOVERY",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                post_process_observation, _post_process = self._session_worker_process_observation(
                    (project_id, session_id), worker, post_readback_metadata,
                )
                if (not isinstance(post_readback_metadata, Mapping)
                        or post_process_observation.get("state") != "LIVE_EXACT"
                        or not isinstance(runtime_metadata, Mapping)
                        or post_readback_metadata.get("instance_id") != runtime_metadata.get("instance_id")
                        or post_readback_metadata.get("generation") != runtime_metadata.get("generation")):
                    return None, None, "WORKER_POPEN_OR_EPOCH_CHANGED_DURING_LIFECYCLE_READBACK", {
                        "classification": "WORKER_IDENTITY_CHANGED_DURING_LIFECYCLE_RECOVERY",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": post_process_observation,
                    }
                worker_observation.update({key: post_process_observation.get(key) for key in (
                    "state", "pid", "start_epoch_ms", "runtime_pid_matches",
                    "process_birth_matches", "instance_id", "generation", "connected",
                ) if key in post_process_observation})
            submissions, submit_error = self._session_job_worker_submissions(job)
            if (submit_error is not None or [item.get("kind") for item in submissions] != expected_kinds):
                return None, None, submit_error or "LIFECYCLE_REQUEST_SEQUENCE_MISMATCH", {
                    "classification": "LIFECYCLE_REQUEST_SEQUENCE_INVALID",
                    "request_observations": request_readback.get("requests", []),
                    "worker_observation": worker_observation,
                }
            replies = request_readback.get("_terminal_replies", {})
            request_ids = [item["request_id"] for item in submissions]
            decoded: list[dict[str, Any]] = []
            for index, (submitted, expected_kind) in enumerate(zip(submissions, expected_kinds)):
                wrapper = replies.get(submitted["request_id"])
                result = wrapper.get("result") if isinstance(wrapper, Mapping) else None
                if (not isinstance(wrapper, Mapping) or wrapper.get("request_id") != submitted["request_id"]
                        or wrapper.get("type") != expected_kind or wrapper.get("status") != "SUCCEEDED"
                        or not isinstance(result, Mapping)):
                    return None, None, "ORIGINAL_LIFECYCLE_REPLY_NOT_EXACT_SUCCESS", {
                        "classification": "LIFECYCLE_REQUEST_REPLY_INVALID",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                decoded.append(dict(result))
            terminal_reply_identities = []
            for submitted, expected_kind, reply_result in zip(submissions, expected_kinds, decoded):
                identity = {
                    "request_id": submitted["request_id"],
                    "kind": expected_kind,
                    "status": "SUCCEEDED",
                    "connected": reply_result.get("connected"),
                    "worker_instance_id": reply_result.get("instance_id"),
                    "worker_epoch": reply_result.get("generation"),
                    "reply_sha256": session_recovery_evidence_sha256({
                        f"{expected_kind}_reply": self._redact_session_worker_event(reply_result),
                    }),
                }
                for field in ("server", "engine_version", "engine_build"):
                    if field in reply_result:
                        identity[field] = reply_result.get(field)
                terminal_reply_identities.append(identity)

            if operation == "session.disconnect":
                reply = decoded[0]
                if (reply.get("connected") is not False
                        or reply.get("instance_id") != original_binding["worker_instance_id"]
                        or type(reply.get("generation")) is not int
                        or reply.get("generation") <= original_binding["worker_epoch"]):
                    return None, None, "DISCONNECT_REPLY_IDENTITY_OR_EPOCH_MISMATCH", {
                        "classification": "DISCONNECT_NOT_CONFIRMED",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                if process_exited:
                    classification = "DISCONNECT_TERMINAL_WORKER_EXITED_NO_RETIREMENT_PROOF"
                    target_state, target_client_state = "UNKNOWN", "UNKNOWN"
                    target_worker_epoch = reply["generation"]
                    target_server_id = None
                else:
                    if (not isinstance(runtime_metadata, Mapping)
                            or runtime_metadata.get("instance_id") != reply.get("instance_id")
                            or runtime_metadata.get("generation") != reply.get("generation")
                            or runtime_metadata.get("connected") is not False):
                        return None, None, "CURRENT_WORKER_DOES_NOT_CONFIRM_DISCONNECTED_EPOCH", {
                            "classification": "DISCONNECT_CURRENT_WORKER_MISMATCH",
                            "request_observations": request_readback.get("requests", []),
                            "worker_observation": worker_observation,
                        }
                    if context is not None and context.worker is worker and context.client_connected is True:
                        return None, None, "STALE_CONNECTED_CONTEXT_CONFLICTS_WITH_DISCONNECT", {
                            "classification": "DISCONNECT_CONTEXT_CONFLICT",
                            "request_observations": request_readback.get("requests", []),
                            "worker_observation": worker_observation,
                        }
                    classification = "DISCONNECTED_EXACT_WORKER_EPOCH"
                    target_state, target_client_state = "DISCONNECTED", "DISCONNECTED"
                    target_worker_epoch = reply["generation"]
                    target_server_id = None
            else:
                expected_endpoint = metadata.get("endpoint")
                if operation == "session.reconnect":
                    baseline = reconnect_baseline
                    expected_endpoint = baseline.get("endpoint")
                    if baseline.get("detach_required"):
                        detach_reply, connect_reply = decoded
                        if (detach_reply.get("connected") is not False
                                or detach_reply.get("instance_id") != original_binding["worker_instance_id"]
                                or type(detach_reply.get("generation")) is not int
                                or detach_reply.get("generation") <= original_binding["worker_epoch"]
                                or connect_reply.get("connected") is not True
                                or connect_reply.get("instance_id") != original_binding["worker_instance_id"]
                                or type(connect_reply.get("generation")) is not int
                                or connect_reply.get("generation") <= detach_reply["generation"]):
                            return None, None, "RECONNECT_REPLY_EPOCH_SEQUENCE_MISMATCH", {
                                "classification": "RECONNECT_SEQUENCE_INVALID",
                                "request_observations": request_readback.get("requests", []),
                                "worker_observation": worker_observation,
                            }
                        connect_reply_selected = connect_reply
                        detached_epoch = detach_reply["generation"]
                    else:
                        connect_reply_selected = decoded[0]
                        if (connect_reply_selected.get("connected") is not True
                                or connect_reply_selected.get("instance_id") != original_binding["worker_instance_id"]
                                or type(connect_reply_selected.get("generation")) is not int
                                or connect_reply_selected.get("generation") <= original_binding["worker_epoch"]):
                            return None, None, "RECONNECT_REPLY_EPOCH_SEQUENCE_MISMATCH", {
                                "classification": "RECONNECT_SEQUENCE_INVALID",
                                "request_observations": request_readback.get("requests", []),
                                "worker_observation": worker_observation,
                            }
                    prior_peer = baseline.get("observed_peer")
                    prior_version = baseline.get("remote_engine_version")
                    prior_build = baseline.get("remote_engine_build")
                else:
                    if not isinstance(expected_endpoint, Mapping):
                        expected_endpoint = metadata.get("arguments", {}).get("endpoint") if isinstance(metadata.get("arguments"), Mapping) else None
                    connect_reply_selected = decoded[0]
                    prior_peer = None
                    prior_version = None
                    prior_build = None

                reply = connect_reply_selected
                endpoint = expected_endpoint
                if (not isinstance(endpoint, Mapping)
                        or not isinstance(endpoint.get("host"), str)
                        or type(endpoint.get("port")) is not int
                        or not 1 <= endpoint["port"] <= 65535
                        or reply.get("connected") is not True
                        or reply.get("server") != f"{endpoint['host']}:{endpoint['port']}"
                        or reply.get("instance_id") != original_binding["worker_instance_id"]
                        or type(reply.get("generation")) is not int
                        or not isinstance(reply.get("engine_version"), str)
                        or not reply.get("engine_version")):
                    return None, None, "CONNECT_REPLY_REMOTE_IDENTITY_INCOMPLETE", {
                        "classification": "ATTACHED_BUT_CONTEXT_UNAVAILABLE",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                if operation == "session.connect" and reply.get("generation") != original_binding["worker_epoch"]:
                    return None, None, "CONNECT_REPLY_DOES_NOT_MATCH_BOUND_WORKER_EPOCH", {
                        "classification": "ATTACHED_BUT_CONTEXT_UNAVAILABLE",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                if (not isinstance(runtime_metadata, Mapping)
                        or runtime_metadata.get("instance_id") != reply.get("instance_id")
                        or runtime_metadata.get("generation") != reply.get("generation")
                        or runtime_metadata.get("connected") is not True
                        or runtime_metadata.get("server") != reply.get("server")):
                    return None, None, "CURRENT_WORKER_DOES_NOT_CONFIRM_CONNECT_EPOCH", {
                        "classification": "ATTACHED_BUT_CONTEXT_UNAVAILABLE",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                if (context is None or context.worker is not worker
                        or context.worker_instance_id != reply.get("instance_id")
                        or context.worker_epoch != reply.get("generation")
                        or context.client_connected is not True
                        or context.connected_host != endpoint.get("host")
                        or context.connected_port != endpoint.get("port")
                        or context.endpoint.host != endpoint.get("host")
                        or context.endpoint.port != endpoint.get("port")
                        or not isinstance(context.endpoint.observed_peer, CanonicalSocket)):
                    return None, None, "ATTACHED_BUT_CONTEXT_UNAVAILABLE", {
                        "classification": "ATTACHED_BUT_CONTEXT_UNAVAILABLE",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                peer = context.endpoint.observed_peer
                if (peer.port != endpoint["port"]
                        or (isinstance(prior_peer, Mapping)
                            and (peer.address != prior_peer.get("address")
                                 or peer.port != prior_peer.get("port")))
                        or (isinstance(prior_version, str)
                            and reply.get("engine_version") != prior_version)
                        or (isinstance(prior_build, str) and prior_build.strip()
                            and reply.get("engine_build") != prior_build)):
                    return None, None, "REMOTE_PEER_OR_VERSION_CHANGED_SINCE_BASELINE", {
                        "classification": "REMOTE_CONNECTION_IDENTITY_MISMATCH",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                backend_identity = getattr(context.backend, "worker_identity", None)
                try:
                    from ._managed_backend import ManagedBackend
                    computed_server_id = ManagedBackend._session_server_instance_id(peer, reply)
                except Exception:
                    computed_server_id = None
                remote_build = reply.get("engine_build")
                remote_build = remote_build.strip() if isinstance(remote_build, str) and remote_build.strip() else None
                if (not isinstance(backend_identity, Mapping)
                        or backend_identity.get("worker_instance_id") != reply.get("instance_id")
                        or backend_identity.get("connection_epoch") != reply.get("generation")
                        or backend_identity.get("server_instance_id") != computed_server_id
                        or backend_identity.get("remote_engine_version") != reply.get("engine_version")
                        or backend_identity.get("remote_engine_build") != remote_build
                        or backend_identity.get("remote_engine_build_source") != (
                            "remote-connect-reply" if remote_build is not None else "NOT_REPORTED")):
                    return None, None, "REMOTE_CONNECT_IDENTITY_NOT_BOUND_TO_CONTEXT_BACKEND", {
                        "classification": "ATTACHED_BUT_CONTEXT_UNAVAILABLE",
                        "request_observations": request_readback.get("requests", []),
                        "worker_observation": worker_observation,
                    }
                connection_observation = {
                    "endpoint": dict(endpoint),
                    "observed_peer": {"address": peer.address, "port": peer.port},
                    "worker_instance_id": reply["instance_id"],
                    "worker_epoch": reply["generation"],
                    "remote_engine_version": reply["engine_version"],
                    "remote_engine_build": remote_build,
                    "remote_engine_build_source": "remote-connect-reply" if remote_build is not None else "NOT_REPORTED",
                    "connect_reply_sha256": terminal_reply_identities[-1]["reply_sha256"],
                    "reconnect_detach_required": (
                        reconnect_baseline.get("detach_required")
                        if isinstance(reconnect_baseline, Mapping) else None
                    ),
                    "server_instance_id": computed_server_id,
                    "remote_health_claim": False,
                }
                target_state, target_client_state = "CONNECTED", "CONNECTED"
                target_worker_epoch = reply["generation"]
                target_server_id = computed_server_id
                classification = "CONNECTED_EXACT_REPLY_WORKER_AND_PEER"

        result = job.get("result")
        source_result = dict(result) if isinstance(result, Mapping) else None
        if source_result is None:
            return None, None, "SOURCE_UNKNOWN_RESULT_UNAVAILABLE", {
                "classification": classification or "LIFECYCLE_REQUEST_UNRESOLVED",
                "request_observations": request_readback.get("requests", []),
                "worker_observation": worker_observation,
            }
        error = source_result.get("error") if isinstance(source_result.get("error"), Mapping) else {}
        safe_retry = error.get("safe_retry") if type(error.get("safe_retry")) is bool else False
        target = self._updated_session_lifecycle(
            lifecycle, state=target_state, client_state=target_client_state,
            worker_instance_id=target_worker_id, worker_epoch=target_worker_epoch,
            server_instance_id=target_server_id,
            health={"status": "UNKNOWN", "observed_at": None, "source": None},
        )
        target["revision"] = lifecycle["revision"] + 1
        evidence = {
            "schema_version": 1,
            "source_job_id": job_id,
            "source_operation_id": source_operation_id,
            "session_recovery_operation_id": recovery_record["operation_id"],
            "project_id": project_id,
            "session_id": session_id,
            "source_operation": operation,
            "source_status": job.get("status"),
            "source_operation_status": operation_row.get("status"),
            "source_result_sha256": session_recovery_evidence_sha256({"source_result": source_result}),
            "original_unknown_reason": {
                "code": error.get("code") if isinstance(error.get("code"), str) else "UNKNOWN",
                "safe_retry": safe_retry,
                "cause_type": ((source_result.get("data") or {}).get("cause_type")
                               if isinstance(source_result.get("data"), Mapping)
                               and isinstance(source_result["data"].get("cause_type"), str) else None),
            },
            "original_worker_binding": original_binding,
            "reconnect_baseline": reconnect_baseline,
            "worker_observation": worker_observation,
            "request_observations": list(request_readback.get("requests", [])),
            "terminal_reply_identities": terminal_reply_identities,
            "resolution_scope": resolution_scope,
            "classification": classification,
            "connection_observation": connection_observation,
            "worker_close_event_sha256": close_event_digest,
            "worker_close_reaped_event_sha256": close_reaped_event_digest,
            "replay_performed": False,
            "new_worker_created": False,
            "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
        }
        return evidence, target, "", {
            "classification": classification,
            "request_observations": request_readback.get("requests", []),
            "worker_observation": worker_observation,
            "resolution_scope": resolution_scope,
        }

    @contextmanager
    def _session_worker_recovery_admission_guard(self, worker: Any, epochs: set[int]):
        """Fence every known epoch for one retained Worker while recovery reads history."""
        if worker is None or not epochs:
            yield {"admission_fenced": False, "accepted_task_count": None}
            return
        with ExitStack() as stack:
            admissions = [
                stack.enter_context(self.session_scheduler.worker_recovery_admission_guard(worker, epoch))
                for epoch in sorted(epochs)
            ]
            yield {
                "admission_fenced": bool(admissions)
                    and all(item.get("admission_fenced") is True for item in admissions),
                "accepted_task_count": sum(item.get("accepted_task_count", 0) for item in admissions),
                "guarded_epochs": sorted(epochs),
            }

    def _session_worker_retirement_proof(self, key: tuple[str, str], worker: Any,
                                         lifecycle: Mapping[str, Any], *, connected: bool
                                         ) -> dict[str, Any] | None:
        """Preflight one exact Worker Popen/birth and connected epoch."""
        saved = self._session_worker_child_identities.get(key)
        if not isinstance(saved, Mapping) or saved.get("worker") is not worker:
            return None
        process = saved.get("process")
        pid = saved.get("pid")
        birth = saved.get("start_epoch_ms")
        if (process is None or type(pid) is not int or pid <= 1
                or type(birth) is not int or birth <= 0
                or getattr(worker, "_process", None) is not process
                or getattr(process, "pid", None) != pid
                or not callable(getattr(process, "poll", None))):
            return None
        try:
            if process.poll() is not None:
                return None
            current = process_identity(pid)
            metadata = worker.runtime_metadata()
        except Exception:
            return None
        if (not isinstance(current, Mapping) or current.get("alive") is not True
                or current.get("start_epoch_ms") != birth
                or not isinstance(metadata, Mapping)
                or metadata.get("instance_id") != lifecycle.get("worker_instance_id")
                or metadata.get("generation") != lifecycle.get("worker_epoch")
                or metadata.get("connected") is not connected):
            return None
        return {"process": process, "pid": pid, "start_epoch_ms": birth,
                "worker_instance_id": lifecycle.get("worker_instance_id"),
                "worker_epoch": lifecycle.get("worker_epoch")}

    def _retire_disconnected_session_worker(self, record: Mapping[str, Any],
                                            lifecycle: Mapping[str, Any], worker: Any,
                                            proof: Mapping[str, Any], *,
                                            disconnect_rpc_dispatched: bool,
                                            disconnect_reply: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Close/wait one proven disconnected Worker, retaining UNKNOWN on doubt."""
        project_id, session_id = lifecycle["project_id"], lifecycle["session_id"]
        key = (project_id, session_id)
        process = proof["process"]
        pid, birth = proof["pid"], proof["start_epoch_ms"]
        cleanup_started = False
        try:
            current = self._session_worker_retirement_proof(key, worker, lifecycle, connected=False)
            if current is None or current["process"] is not process or current["start_epoch_ms"] != birth:
                raise RuntimeError("exact disconnected Worker identity changed before retirement")
            if disconnect_rpc_dispatched and not isinstance(disconnect_reply, Mapping):
                raise RuntimeError("disconnect RPC reply is unavailable for Worker retirement audit")
            close_started = {
                "operation_id": record.get("operation_id"),
                "project_id": project_id,
                "session_id": session_id,
                "worker_instance_id": proof["worker_instance_id"],
                "worker_epoch": proof["worker_epoch"],
                "pid": pid,
                "start_epoch_ms": birth,
                "disconnect_rpc_dispatched": disconnect_rpc_dispatched,
                "disconnect_request_id": (
                    f"{record['operation_id']}:disconnect" if disconnect_rpc_dispatched else None
                ),
                "disconnect_reply_sha256": (
                    session_recovery_evidence_sha256({"disconnect_reply": dict(disconnect_reply)})
                    if disconnect_rpc_dispatched else None
                ),
                "pre_close_client_state": "DISCONNECTED",
                "pre_close_worker_epoch": proof["worker_epoch"],
                "worker_close_started": True,
            }
            # This immutable event precedes the only close call. Recovery may
            # verify an already-exited exact child from it, but never retries
            # close or treats a missing event as evidence that close began.
            self.store.add_event(record["job_id"], "WorkerCloseStarted", close_started)
            cleanup_started = True
            worker.close()
            # close() owns graceful/forced termination policy; this adapter
            # independently waits on the saved Popen object and verifies that
            # exact child, rather than trusting a return from close().
            waited = process.wait(timeout=5.0)
            polled = process.poll()
            if type(polled) is not int:
                raise RuntimeError("exact Worker child remained live after close/wait")
            if type(waited) is not int or waited != polled:
                raise RuntimeError("exact Worker child wait and poll exit codes disagree")
            if getattr(worker, "_process", None) is not None and getattr(worker, "_process", None) is not process:
                raise RuntimeError("Worker handle changed to a different child during retirement")
            close_reaped = {
                "operation_id": record.get("operation_id"),
                "project_id": project_id,
                "session_id": session_id,
                "worker_instance_id": proof["worker_instance_id"],
                "worker_epoch": proof["worker_epoch"],
                "pid": pid,
                "start_epoch_ms": birth,
                "worker_close_started_sha256": session_recovery_evidence_sha256({
                    "worker_close_started": close_started,
                }),
                "exit_code": polled,
                "wait_returncode": waited,
                "wait_confirmed": True,
                "exact_popen_handle": True,
            }
            # Persist the original close path's successful exact wait before
            # the lifecycle CAS. Recovery is read-only and may only consume
            # this evidence; it never calls wait() to manufacture it later.
            self.store.add_event(record["job_id"], "WorkerCloseReaped", close_reaped)
        except Exception as exc:
            try:
                unknown = self._updated_session_lifecycle(
                    lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                    worker_instance_id=lifecycle.get("worker_instance_id"),
                    worker_epoch=lifecycle.get("worker_epoch"),
                    server_instance_id=lifecycle.get("server_instance_id"),
                )
                self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
            except Exception:
                pass
            return self._finish(record, self._error(
                "EXECUTION_STATE_UNKNOWN", "Worker retirement outcome is unknown; exact handle retained",
                data={"project_id": project_id, "session_id": session_id,
                      "state": "UNKNOWN",
                      "engine_dispatched": disconnect_rpc_dispatched,
                      "disconnect_rpc_dispatched": disconnect_rpc_dispatched,
                      "worker_handle_preserved": True,
                      "worker_close_started": cleanup_started,
                      "cause_type": type(exc).__name__},
                safe_retry=False, execution_state_unknown=True,
            ), "UNKNOWN")

        try:
            retired = self._updated_session_lifecycle(
                lifecycle, state="DISCONNECTED", client_state="RETIRED",
                worker_instance_id=lifecycle.get("worker_instance_id"),
                worker_epoch=lifecycle.get("worker_epoch"),
                server_instance_id=None,
                health={"status": "UNKNOWN", "observed_at": None, "source": None},
            )
            self.session_lifecycle.save(retired, expected_revision=lifecycle["revision"])
        except Exception as exc:
            # The child is gone, but without a durable RETIRED transition the
            # session cannot safely be reconnected or reported as complete.
            try:
                unknown = self._updated_session_lifecycle(
                    lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                    worker_instance_id=lifecycle.get("worker_instance_id"),
                    worker_epoch=lifecycle.get("worker_epoch"),
                    server_instance_id=None,
                )
                self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
            except Exception:
                pass
            return self._finish(record, self._error(
                "EXECUTION_STATE_UNKNOWN", "Worker exited but retirement could not be durably recorded",
                data={"project_id": project_id, "session_id": session_id,
                      "state": "UNKNOWN",
                      "engine_dispatched": disconnect_rpc_dispatched,
                      "disconnect_rpc_dispatched": disconnect_rpc_dispatched,
                      "worker_handle_preserved": True,
                      "worker_close_started": True,
                      "worker_exit_confirmed": True,
                      "cause_type": type(exc).__name__},
                safe_retry=False, execution_state_unknown=True,
            ), "UNKNOWN")

        self._session_worker_handles.pop(key, None)
        self._session_worker_child_identities.pop(key, None)
        return self._finish(record, {"success": True, "data": {
            "project_id": project_id, "session_id": session_id,
            "state": "DISCONNECTED", "client_state": "RETIRED",
            "server_stopped": False, "worker_handle_preserved": False,
            "worker_retirement": {
                "status": "RETIRED",
                "worker_instance_id": proof["worker_instance_id"],
                "worker_epoch": proof["worker_epoch"],
                "process_identity": {"pid": pid, "start_epoch_ms": birth},
                "exact_popen_handle": True,
                "birth_identity_matched_before_close": True,
                "child_exit_confirmed": True, "child_reaped": True,
                "admission_fence": "RETIRED",
                "disconnect_rpc_dispatched": disconnect_rpc_dispatched,
                "worker_close_started": True,
            },
            "engine_dispatched": disconnect_rpc_dispatched,
            "disconnect_rpc_dispatched": disconnect_rpc_dispatched,
        }}, "SUCCEEDED")

    def _remove_session_context(self, project_id: str, session_id: str,
                                expected: SessionRuntimeContext | None = None) -> None:
        try:
            current = self.session_registry.get(project_id, session_id)
        except SessionContextMissing:
            return
        if expected is None or current is expected:
            self.session_registry.remove(project_id, session_id, expected=current)

    def _dispatch_session_disconnect(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        project_id, session_id = routed["project_id"], routed["session_id"]
        self.project_authority.authorize_operation(project_id, "project_write")
        record, reused = self._begin_session_mutation("session.disconnect", routed, execution)
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(record, session_id=session_id)
        self._start_session_mutation_record(record, operation="session.disconnect", session_id=session_id)
        with self._session_connect_lock:
            try:
                lifecycle = self.session_lifecycle.get(project_id, session_id)
            except SessionLifecycleProjectConflict as exc:
                return self._finish(record, self._error("PROJECT_IDENTITY_MISMATCH", str(exc)), "FAILED")
            if lifecycle is None:
                return self._finish(record, self._error("SESSION_NOT_FOUND", "session lifecycle record not found"), "FAILED")
            retire_worker = routed.get("retire_worker", False) is True
            if retire_worker:
                native_cleanup = self._retire_retained_native_worker(record, lifecycle, (project_id, session_id))
                if native_cleanup is not None:
                    return native_cleanup
            if lifecycle["state"] == "DISCONNECTED":
                if not retire_worker:
                    return self._finish(record, {"success": True, "data": {
                        "project_id": project_id, "session_id": session_id,
                        "state": "DISCONNECTED", "already_disconnected": True,
                        "server_stopped": False,
                    }}, "SUCCEEDED")
                if lifecycle.get("client_state") == "RETIRED":
                    return self._finish(record, {"success": True, "data": {
                        "project_id": project_id, "session_id": session_id,
                        "state": "DISCONNECTED", "client_state": "RETIRED",
                        "already_retired": True, "server_stopped": False,
                        "worker_handle_preserved": False,
                    }}, "SUCCEEDED")
                key = (project_id, session_id)
                worker = self._session_worker_handles.get(key)
                if worker is None:
                    unknown = self._updated_session_lifecycle(
                        lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                        worker_instance_id=lifecycle["worker_instance_id"],
                        worker_epoch=lifecycle["worker_epoch"],
                        server_instance_id=lifecycle["server_instance_id"],
                    )
                    try:
                        self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
                    except Exception:
                        pass
                    return self._finish(record, self._error(
                        "WORKER_BINDING_UNKNOWN", "disconnected lifecycle has no exact retained Worker handle",
                        data={"session_id": session_id, "state": "UNKNOWN",
                              "worker_handle_preserved": False},
                        safe_retry=False, execution_state_unknown=True,
                    ), "UNKNOWN")
                proof = self._session_worker_retirement_proof(
                    key, worker, lifecycle, connected=False,
                )
                if proof is None:
                    return self._finish(record, self._error(
                        "WORKER_RETIREMENT_UNAVAILABLE",
                        "exact Worker Popen, birth, detached epoch, or liveness could not be verified",
                        data={"project_id": project_id, "session_id": session_id,
                              "state": "DISCONNECTED", "engine_dispatched": False,
                              "worker_handle_preserved": True},
                        safe_retry=False,
                    ), "FAILED")
                self._bind_session_job_to_worker(
                    record, project_id=project_id, session_id=session_id,
                    worker_instance_id=lifecycle["worker_instance_id"],
                    worker_epoch=lifecycle["worker_epoch"],
                )
                unresolved = [job for job in self._session_jobs_for_project(project_id)
                              if job.get("operation_id") != record["operation_id"]
                              and self._job_belongs_to_session(job, project_id, session_id)
                              and job.get("status") not in TERMINAL
                              and not self._job_quiescence_proven(job)]
                if unresolved:
                    return self._finish(record, self._error(
                        "SESSION_BUSY", "active or UNKNOWN operations block Worker retirement",
                        data={"session_id": session_id, "engine_dispatched": False,
                              "blocking_job_ids": [item["job_id"] for item in unresolved]},
                        safe_retry=True,
                    ), "FAILED")
                return self._retire_disconnected_session_worker(
                    record, lifecycle, worker, proof,
                    disconnect_rpc_dispatched=False,
                )
            if lifecycle["state"] == "UNKNOWN":
                result = self._error("EXECUTION_STATE_UNKNOWN", "session is UNKNOWN; recover the original Worker before disconnecting",
                                     data={"session_id": session_id, "state": "UNKNOWN", "safe_retry": False},
                                     safe_retry=False, execution_state_unknown=True)
                return self._finish(record, result, "UNKNOWN")
            if lifecycle["state"] != "CONNECTED":
                return self._finish(record, self._error(
                    "INVALID_STATE_TRANSITION", f"cannot disconnect session in state {lifecycle['state']}",
                    data={"session_id": session_id, "state": lifecycle["state"], "engine_dispatched": False},
                    safe_retry=False,
                ), "FAILED")
            try:
                context = self.session_registry.get(project_id, session_id)
            except SessionContextMissing:
                result = self._error("EXECUTION_STATE_UNKNOWN", "durable session is connected but its exact runtime context is missing",
                                     data={"session_id": session_id, "state": "UNKNOWN", "safe_retry": False},
                                     safe_retry=False, execution_state_unknown=True)
                self.session_lifecycle.save(self._updated_session_lifecycle(
                    lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                    worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                    server_instance_id=lifecycle["server_instance_id"],
                ), expected_revision=lifecycle["revision"])
                return self._finish(record, result, "UNKNOWN")
            worker = self._session_worker_handles.get((project_id, session_id))
            if worker is None or context.worker is not worker or context.worker_instance_id != lifecycle["worker_instance_id"]:
                self._quarantine_session_context(project_id, session_id, context)
                result = self._error("WORKER_BINDING_UNKNOWN", "disconnect requires the exact retained session Worker handle",
                                     data={"session_id": session_id, "state": "UNKNOWN", "safe_retry": False},
                                     safe_retry=False, execution_state_unknown=True)
                self.session_lifecycle.save(self._updated_session_lifecycle(
                    lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                    worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                    server_instance_id=lifecycle["server_instance_id"],
                ), expected_revision=lifecycle["revision"])
                return self._finish(record, result, "UNKNOWN")
            retirement_proof = None
            if retire_worker:
                retirement_proof = self._session_worker_retirement_proof(
                    (project_id, session_id), worker, lifecycle, connected=True,
                )
                if retirement_proof is None:
                    return self._finish(record, self._error(
                        "WORKER_RETIREMENT_UNAVAILABLE",
                        "exact Worker Popen, birth, connected epoch, or liveness could not be verified",
                        data={"project_id": project_id, "session_id": session_id,
                              "state": "CONNECTED", "engine_dispatched": False,
                              "worker_handle_preserved": True},
                        safe_retry=False,
                    ), "FAILED")
            self._bind_session_job_to_worker(
                record, project_id=project_id, session_id=session_id,
                worker_instance_id=lifecycle["worker_instance_id"],
                worker_epoch=lifecycle["worker_epoch"],
            )
            unresolved = self._session_has_unresolved_jobs(
                project_id, session_id, excluding_operation_id=record["operation_id"],
            )
            if unresolved:
                return self._finish(record, self._error(
                    "SESSION_BUSY", "active or UNKNOWN operations block client disconnect",
                    data={"session_id": session_id, "engine_dispatched": False,
                          "blocking_job_ids": [item["job_id"] for item in unresolved]},
                    safe_retry=True,
                ), "FAILED")
            try:
                self.session_scheduler.fence_session_binding(context)
            except SessionBindingBusy as exc:
                return self._finish(record, self._error(
                    "SESSION_BUSY", str(exc), data={"session_id": session_id, "engine_dispatched": False},
                    safe_retry=True,
                ), "FAILED")
            except SessionSchedulerClosed as exc:
                if not self._shutdown_tasks_drained:
                    return self._finish(record, self._error(
                        "WORKER_BINDING_UNKNOWN", "session scheduler closed before shutdown quiescence was confirmed",
                        data={"session_id": session_id, "engine_dispatched": False,
                              "cause_type": type(exc).__name__}, safe_retry=False,
                    ), "FAILED")
                # close() has globally fenced admission and waited every
                # accepted scheduler Future. This is a shutdown-only exact
                # quiescence proof; ordinary requests cannot use it.
            except Exception as exc:
                return self._finish(record, self._error(
                    "WORKER_BINDING_UNKNOWN", "session Worker admission could not be fenced",
                    data={"session_id": session_id, "engine_dispatched": False,
                          "cause_type": type(exc).__name__}, safe_retry=False,
                ), "FAILED")

            timeout = self._timeouts(execution)["rpc_timeout_s"]
            worker_request_id = f"{record['operation_id']}:disconnect"
            dispatched = False
            preflight_confirmed = False
            lifecycle_transition_started = False
            try:
                before = worker.runtime_metadata()
                if (not isinstance(before, Mapping)
                        or before.get("instance_id") != lifecycle["worker_instance_id"]
                        or before.get("generation") != lifecycle["worker_epoch"]):
                    raise RuntimeError("retained Worker metadata does not match the connected lifecycle epoch")
                if before.get("connected") is True:
                    preflight_confirmed = True
                    operation_context = getattr(worker, "operation_context", None)
                    scope = (operation_context(record["operation_id"], on_request_event=self._session_worker_event_callback(record))
                             if callable(operation_context) else nullcontext())
                    with scope:
                        dispatched = True
                        reply = worker.client().disconnect(request_id=worker_request_id, rpc_timeout_s=timeout)
                    if not isinstance(reply, Mapping):
                        raise RuntimeError("Worker disconnect reply is malformed")
                    if (reply.get("connected") is not False
                            or reply.get("instance_id") != lifecycle["worker_instance_id"]
                            or type(reply.get("generation")) is not int
                            or reply["generation"] <= lifecycle["worker_epoch"]):
                        raise RuntimeError("Worker disconnect reply does not prove a new detached epoch")
                    after = worker.runtime_metadata()
                    if (not isinstance(after, Mapping)
                            or after.get("instance_id") != lifecycle["worker_instance_id"]
                            or after.get("generation") != reply["generation"]
                            or after.get("connected") is not False):
                        raise RuntimeError("Worker health does not confirm the disconnect reply")
                else:
                    raise RuntimeError("Worker connection state differs from the exact connected lifecycle epoch")

                lifecycle_transition_started = True
                context.client_connected = False
                context.client_retired = True
                self._remove_session_context(project_id, session_id, expected=context)
                updated = self._updated_session_lifecycle(
                    lifecycle, state="DISCONNECTED", client_state="DISCONNECTED",
                    worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=reply["generation"],
                    server_instance_id=None,
                    health={"status": "UNKNOWN", "observed_at": None, "source": None},
                )
                lifecycle = self.session_lifecycle.save(updated, expected_revision=lifecycle["revision"])
                if retire_worker:
                    retirement_proof = self._session_worker_retirement_proof(
                        (project_id, session_id), worker, lifecycle, connected=False,
                    )
                    if retirement_proof is None:
                        unknown = self._updated_session_lifecycle(
                            lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                            worker_instance_id=lifecycle["worker_instance_id"],
                            worker_epoch=lifecycle["worker_epoch"],
                            server_instance_id=None,
                        )
                        try:
                            self.session_lifecycle.save(
                                unknown, expected_revision=lifecycle["revision"],
                            )
                        except Exception:
                            pass
                        return self._finish(record, self._error(
                            "EXECUTION_STATE_UNKNOWN",
                            "Worker detached but exact retirement identity no longer verifies",
                            data={"project_id": project_id, "session_id": session_id,
                                  "state": "UNKNOWN", "engine_dispatched": dispatched,
                                  "worker_handle_preserved": True},
                            safe_retry=False, execution_state_unknown=True,
                        ), "UNKNOWN")
                    return self._retire_disconnected_session_worker(
                        record, lifecycle, worker, retirement_proof,
                        disconnect_rpc_dispatched=dispatched,
                        disconnect_reply=reply,
                    )
                result = {"success": True, "data": {
                    "project_id": project_id, "session_id": session_id,
                    "state": "DISCONNECTED", "client_connected": False,
                    "server_stopped": False, "server_ownership": lifecycle["server_ownership"],
                    "worker_instance_id": reply["instance_id"], "worker_epoch": reply["generation"],
                    "worker_handle_preserved": True,
                    "engine_dispatched": dispatched,
                }}
                return self._finish(record, result, "SUCCEEDED")
            except Exception as exc:
                # Once a lifecycle fence is installed, retain it unless we can
                # prove no Worker request was dispatched. An unknown disconnect
                # never closes the Worker or drops its handle.
                if not dispatched and preflight_confirmed and not lifecycle_transition_started:
                    self.session_scheduler.release_session_binding(context)
                    result = self._error("ENGINE_UNRESPONSIVE", "Worker refused disconnect before an RPC was dispatched",
                                         data={"session_id": session_id, "engine_dispatched": False,
                                               "cause_type": type(exc).__name__}, safe_retry=True)
                    return self._finish(record, result, "FAILED")
                self._remove_session_context(project_id, session_id, expected=context)
                try:
                    unknown_record = self._updated_session_lifecycle(
                        lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                        worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                        server_instance_id=lifecycle["server_instance_id"],
                    )
                    self.session_lifecycle.save(unknown_record, expected_revision=lifecycle["revision"])
                except Exception:
                    pass
                result = self._error("EXECUTION_STATE_UNKNOWN", "Worker disconnect outcome is unknown; original handle retained",
                                     data={"project_id": project_id, "session_id": session_id,
                                           "state": "UNKNOWN", "engine_dispatched": dispatched,
                                           "worker_handle_preserved": True, "cause_type": type(exc).__name__},
                                     safe_retry=False, execution_state_unknown=True)
                return self._finish(record, result, "UNKNOWN")

    def _dispatch_session_reconnect(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        project_id, session_id = routed["project_id"], routed["session_id"]
        if self._windows_t037_profile is not None:
            self._require_t037_policy("session.reconnect")
            factory = self._session_t037_process_factories.get((project_id, session_id))
            if factory is None:
                raise ExecutionContractError(
                    "T037_POLICY_UNVERIFIED",
                    "T037 reconnect has no retained same-session Server/Worker Job binding",
                    stage="validation", details={"dispatch_performed": False},
                )
            factory.preflight()
        self.project_authority.authorize_operation(project_id, "project_write")
        record, reused = self._begin_session_mutation("session.reconnect", routed, execution)
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(record, session_id=session_id)
        self._start_session_mutation_record(record, operation="session.reconnect", session_id=session_id)
        with self._session_connect_lock:
            try:
                lifecycle = self.session_lifecycle.get(project_id, session_id)
            except SessionLifecycleProjectConflict as exc:
                return self._finish(record, self._error("PROJECT_IDENTITY_MISMATCH", str(exc)), "FAILED")
            if lifecycle is None:
                return self._finish(record, self._error("SESSION_NOT_FOUND", "session lifecycle record not found"), "FAILED")
            if lifecycle["state"] == "UNKNOWN":
                result = self._error("EXECUTION_STATE_UNKNOWN", "session is UNKNOWN; reconcile its original Worker before reconnecting",
                                     data={"session_id": session_id, "state": "UNKNOWN", "safe_retry": False},
                                     safe_retry=False, execution_state_unknown=True)
                return self._finish(record, result, "UNKNOWN")
            if lifecycle["state"] not in {"CONNECTED", "DISCONNECTED"}:
                return self._finish(record, self._error(
                    "INVALID_STATE_TRANSITION", f"cannot reconnect session in state {lifecycle['state']}",
                    data={"session_id": session_id, "state": lifecycle["state"], "engine_dispatched": False},
                    safe_retry=False,
                ), "FAILED")

            key = (project_id, session_id)
            worker = self._session_worker_handles.get(key)
            runtime = self._session_runtime_configs.get(key)
            backend = self._session_backends.get(key)
            owned_server_handle = None
            owned_process = None
            if lifecycle.get("server_ownership") == "mcp_managed":
                try:
                    owned_server_handle, owned_process = self._owned_server_handle(
                        project_id, session_id, lifecycle,
                    )
                except OwnedServerError as exc:
                    try:
                        unknown = self._updated_session_lifecycle(
                            lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                            worker_instance_id=lifecycle.get("worker_instance_id"),
                            worker_epoch=lifecycle.get("worker_epoch"),
                            server_instance_id=lifecycle.get("server_instance_id"),
                        )
                        self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
                    except Exception:
                        pass
                    return self._finish(record, self._error(
                        "SERVER_OWNERSHIP_UNKNOWN", str(exc),
                        data={"project_id": project_id, "session_id": session_id,
                              "state": "UNKNOWN", "worker_handle_preserved": worker is not None,
                              "engine_dispatched": False}, execution_state_unknown=True,
                    ), "UNKNOWN")
            if lifecycle.get("client_state") == "RETIRED":
                return self._finish(record, self._error(
                    "WORKER_RETIRED", "session Worker was explicitly retired; reconnect cannot create a replacement Worker",
                    data={"project_id": project_id, "session_id": session_id,
                          "state": "DISCONNECTED", "client_state": "RETIRED",
                          "engine_dispatched": False, "new_worker_created": False},
                    safe_retry=False,
                ), "FAILED")
            if worker is None or runtime is None or backend is None:
                try:
                    stale_context = self.session_registry.get(project_id, session_id)
                except SessionContextMissing:
                    stale_context = None
                self._quarantine_session_context(project_id, session_id, stale_context)
                result = self._error("WORKER_BINDING_UNKNOWN", "reconnect requires the exact retained Worker and trusted local runtime configuration",
                                     data={"session_id": session_id, "state": "UNKNOWN",
                                           "worker_handle_preserved": worker is not None},
                                     safe_retry=False, execution_state_unknown=True)
                self.session_lifecycle.save(self._updated_session_lifecycle(
                    lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                    worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                    server_instance_id=lifecycle["server_instance_id"],
                ), expected_revision=lifecycle["revision"])
                return self._finish(record, result, "UNKNOWN")
            self._bind_session_job_to_worker(
                record, project_id=project_id, session_id=session_id,
                worker_instance_id=lifecycle["worker_instance_id"],
                worker_epoch=lifecycle["worker_epoch"],
            )
            context = None
            try:
                context = self.session_registry.get(project_id, session_id)
            except SessionContextMissing:
                if lifecycle["state"] == "CONNECTED":
                    result = self._error("WORKER_BINDING_UNKNOWN", "connected lifecycle has no exact live session context",
                                         data={"session_id": session_id, "state": "UNKNOWN"},
                                         safe_retry=False, execution_state_unknown=True)
                    self.session_lifecycle.save(self._updated_session_lifecycle(
                        lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                        worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                        server_instance_id=lifecycle["server_instance_id"],
                    ), expected_revision=lifecycle["revision"])
                    return self._finish(record, result, "UNKNOWN")
            if context is not None and (
                context.worker is not worker or context.worker_epoch != lifecycle["worker_epoch"]
                or context.worker_instance_id != lifecycle["worker_instance_id"]
                or context.server_ownership != lifecycle["server_ownership"]
                or (lifecycle["server_ownership"] == "mcp_managed"
                    and context.process_identity != owned_process)
            ):
                self._quarantine_session_context(project_id, session_id, context)
                try:
                    self.session_lifecycle.save(self._updated_session_lifecycle(
                        lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                        worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                        server_instance_id=lifecycle["server_instance_id"],
                    ), expected_revision=lifecycle["revision"])
                except Exception:
                    pass
                return self._finish(record, self._error(
                    "WORKER_BINDING_MISMATCH", "live context differs from the durable Worker epoch",
                    data={"session_id": session_id, "state": "UNKNOWN", "worker_handle_preserved": True},
                    safe_retry=False, execution_state_unknown=True,
                ), "UNKNOWN")
            unresolved = self._session_has_unresolved_jobs(
                project_id, session_id, excluding_operation_id=record["operation_id"],
            )
            if unresolved:
                return self._finish(record, self._error(
                    "SESSION_BUSY", "active or UNKNOWN operations block reconnect",
                    data={"session_id": session_id, "engine_dispatched": False,
                          "blocking_job_ids": [item["job_id"] for item in unresolved]},
                    safe_retry=True,
                ), "FAILED")
            credentials_ref = self._session_credentials_refs.get(key)
            try:
                # Resolve before installing a retirement fence or sending the
                # old Worker a disconnect. A missing/expired local secret
                # reference must leave the current binding intact.
                credentials = self._resolve_session_credentials(credentials_ref)
            except ExecutionContractError as exc:
                return self._finish(record, self._error(
                    exc.code, str(exc),
                    data={"project_id": project_id, "session_id": session_id,
                          "state": lifecycle["state"], "engine_dispatched": False,
                          "worker_handle_preserved": True},
                    safe_retry=True,
                ), "FAILED")
            if context is not None:
                try:
                    self.session_scheduler.fence_session_binding(context)
                except SessionBindingBusy as exc:
                    return self._finish(record, self._error(
                        "SESSION_BUSY", str(exc), data={"session_id": session_id, "engine_dispatched": False},
                        safe_retry=True,
                    ), "FAILED")
                except Exception as exc:
                    return self._finish(record, self._error(
                        "WORKER_BINDING_UNKNOWN", "session Worker admission could not be fenced",
                        data={"session_id": session_id, "engine_dispatched": False,
                              "cause_type": type(exc).__name__}, safe_retry=False,
                    ), "FAILED")

            project_record = self.project_authority.get_project(project_id)
            project_root = Path(project_record["workspace"]).resolve(strict=True)
            endpoint = lifecycle["endpoint"]
            host, port = endpoint["host"], endpoint["port"]
            old_backend_identity = dict(getattr(backend, "worker_identity", {}) or {})
            old_cached = dict(getattr(backend, "cached", {}) or {})
            old_peer = context.endpoint.observed_peer if context is not None else None
            if old_peer is None:
                raw_peer = old_cached.get("observed_peer")
                if isinstance(raw_peer, Mapping):
                    try:
                        old_peer = CanonicalSocket(raw_peer.get("address"), raw_peer.get("port"))
                    except Exception:
                        old_peer = None
            old_version = old_backend_identity.get("remote_engine_version") or old_cached.get("remote_engine_version")
            old_build = old_backend_identity.get("remote_engine_build")
            if not isinstance(old_build, str) or not old_build.strip():
                old_build = old_cached.get("remote_engine_build")
            child_identity = self._session_worker_child_identities.get(key)
            baseline = {
                "operation_id": record["operation_id"],
                "project_id": project_id,
                "session_id": session_id,
                "worker_instance_id": lifecycle.get("worker_instance_id"),
                "worker_epoch": lifecycle.get("worker_epoch"),
                "server_instance_id": lifecycle.get("server_instance_id"),
                "server_ownership": lifecycle.get("server_ownership"),
                "prior_lifecycle_state": lifecycle.get("state"),
                "detach_required": lifecycle.get("state") == "CONNECTED",
                "endpoint": {"host": host, "port": port},
                "observed_peer": ({"address": old_peer.address, "port": old_peer.port}
                                  if isinstance(old_peer, CanonicalSocket) else None),
                "remote_engine_version": old_version if isinstance(old_version, str) else None,
                "remote_engine_build": old_build if isinstance(old_build, str) and old_build.strip() else None,
                "remote_engine_build_source": old_backend_identity.get(
                    "remote_engine_build_source", old_cached.get("remote_engine_build_source", "NOT_REPORTED")
                ),
                "worker_process_identity": ({
                    "pid": child_identity.get("pid"),
                    "start_epoch_ms": child_identity.get("start_epoch_ms"),
                } if isinstance(child_identity, Mapping) and child_identity.get("worker") is worker else None),
                "baseline_recorded_before_worker_rpc": True,
            }
            # Recovery may later need to compare a reconnect's peer and remote
            # version with the detached connection. Persist only opaque worker
            # identity and observed endpoint facts, never credentials.
            self.store.add_event(record["job_id"], "SessionReconnectBaseline", baseline)
            detached = False
            preflight_confirmed = False
            attached = None
            worker_request_id = f"{record['operation_id']}:disconnect"
            try:
                metadata = worker.runtime_metadata()
                if (not isinstance(metadata, Mapping)
                        or metadata.get("instance_id") != lifecycle["worker_instance_id"]):
                    raise RuntimeError("retained Worker instance identity cannot be confirmed")
                if context is not None:
                    if metadata.get("generation") != lifecycle["worker_epoch"]:
                        raise RuntimeError("retained Worker generation differs from the connected lifecycle")
                    if metadata.get("connected") is not True:
                        raise RuntimeError("connected lifecycle conflicts with retained Worker health")
                    preflight_confirmed = True
                    operation_context = getattr(worker, "operation_context", None)
                    scope = (operation_context(record["operation_id"], on_request_event=self._session_worker_event_callback(record))
                             if callable(operation_context) else nullcontext())
                    with scope:
                        detached = True
                        detach_reply = worker.client().disconnect(request_id=worker_request_id,
                                                                  rpc_timeout_s=self._timeouts(execution)["rpc_timeout_s"])
                    if (not isinstance(detach_reply, Mapping)
                            or detach_reply.get("connected") is not False
                            or detach_reply.get("instance_id") != lifecycle["worker_instance_id"]
                            or type(detach_reply.get("generation")) is not int
                            or detach_reply["generation"] <= lifecycle["worker_epoch"]):
                        raise RuntimeError("Worker disconnect reply is not an exact newer detached epoch")
                    metadata = worker.runtime_metadata()
                    if (not isinstance(metadata, Mapping)
                            or metadata.get("instance_id") != lifecycle["worker_instance_id"]
                            or metadata.get("generation") != detach_reply["generation"]
                            or metadata.get("connected") is not False):
                        raise RuntimeError("Worker health did not confirm detached state")
                    context.client_connected = False
                    context.client_retired = True
                    self._remove_session_context(project_id, session_id, expected=context)
                    detached = True
                    lifecycle = self.session_lifecycle.save(self._updated_session_lifecycle(
                        lifecycle, state="DISCONNECTED", client_state="DISCONNECTED",
                        worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=metadata["generation"],
                        server_instance_id=None,
                        health={"status": "UNKNOWN", "observed_at": None, "source": None},
                    ), expected_revision=lifecycle["revision"])
                else:
                    if (metadata.get("connected") is not False
                            or type(metadata.get("generation")) is not int
                            or metadata.get("generation") != lifecycle["worker_epoch"]):
                        raise RuntimeError("disconnected lifecycle conflicts with retained Worker epoch/health")
                    preflight_confirmed = True

                attached = backend.connect_session(
                    runtime=runtime, project_id=project_id, session_id=session_id,
                    host=host, port=port, operation_id=record["operation_id"],
                    request_id=f"{record['operation_id']}:connect",
                    event_callback=self._session_worker_event_callback(record),
                    credentials=credentials, rpc_timeout_s=self._timeouts(execution)["rpc_timeout_s"],
                    project_permissions=project_record.get("policy", {}).get("permissions", []),
                    existing_worker=worker, server_ownership=lifecycle["server_ownership"],
                    owned_process=owned_process,
                    owned_server_handle=owned_server_handle,
                    worker_process_factory=self._session_t037_process_factories.get((project_id, session_id)),
                )
                reply, peer = attached["reply"], attached["peer"]
                if (reply["instance_id"] != lifecycle["worker_instance_id"]
                        or reply["generation"] <= (lifecycle["worker_epoch"] or 0)
                        or (old_peer is not None and peer != old_peer)
                        or (isinstance(old_version, str) and reply.get("engine_version") != old_version)
                        or attached["worker_identity"].get("remote_engine_build") != old_build):
                    raise RuntimeError("reconnect attached to a different or unverified endpoint/runtime identity")
                process_identity = owned_process
                ownership = lifecycle["server_ownership"]
                if ownership == "mcp_managed" and process_identity is None:
                    raise RuntimeError("MCP-owned reconnect lacks the exact retained server process/listener identity")
                endpoint_identity = SessionEndpointIdentity(
                    host, port, reply["generation"], observed_peer=peer,
                    owned_process=process_identity,
                )
                context = SessionRuntimeContext(
                    project_id=project_id, session_id=session_id, project_root=project_root,
                    runtime=runtime, endpoint=endpoint_identity, backend=backend,
                    worker_instance_id=reply["instance_id"], worker=worker,
                    service=backend.service, client=worker.client(),
                    server_handle=owned_server_handle.process if owned_server_handle is not None else None,
                    remote_client_factory=worker.client,
                    server_ownership=ownership, process_identity=process_identity,
                    client_connected=True, connected_host=host, connected_port=port,
                    server_started_by_mcp=ownership == "mcp_managed",
                    health_snapshot={"status": "HEALTHY", "source": "worker-connect-reply+observed-peer"},
                )
                self.session_registry.register(context)
                now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                connected_record = self._updated_session_lifecycle(
                    lifecycle, state="CONNECTED", client_state="CONNECTED",
                    worker_instance_id=reply["instance_id"], worker_epoch=reply["generation"],
                    server_instance_id=attached["server_instance_id"],
                    health={"status": "HEALTHY", "observed_at": now,
                            "source": "worker-connect-reply+observed-peer"},
                )
                lifecycle = self.session_lifecycle.save(connected_record, expected_revision=lifecycle["revision"])
                self._remember_session_worker_child(key, worker)
                result = {"success": True, "data": {
                    "project_id": project_id, "session_id": session_id,
                    "state": "CONNECTED", "runtime_id": runtime.runtime_id,
                    "endpoint": {"host": host, "port": port},
                    "observed_peer": {"address": peer.address, "port": peer.port},
                    "worker_instance_id": reply["instance_id"], "worker_epoch": reply["generation"],
                    "server_instance_id": attached["server_instance_id"],
                    "remote_engine_version": reply["engine_version"],
                    "remote_engine_build": attached["worker_identity"]["remote_engine_build"],
                    "remote_engine_build_source": attached["worker_identity"]["remote_engine_build_source"],
                    "server_ownership": ownership, "old_handles_invalidated": True,
                    "worker_reused": True,
                }}
                return self._finish(record, result, "SUCCEEDED")
            except Exception as exc:
                if context is not None:
                    self._remove_session_context(project_id, session_id, expected=context)
                if (isinstance(exc, SessionConnectFailure) and not exc.uncertain
                        and not exc.dispatched and (detached or (preflight_confirmed and context is None))):
                    try:
                        disconnected = self._updated_session_lifecycle(
                            lifecycle, state="DISCONNECTED", client_state="DISCONNECTED",
                            worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                            server_instance_id=None,
                            health={"status": "UNKNOWN", "observed_at": None, "source": None},
                        )
                        self.session_lifecycle.save(disconnected, expected_revision=lifecycle["revision"])
                    except Exception:
                        pass
                    result = self._error(exc.code, str(exc), data={
                        "project_id": project_id, "session_id": session_id,
                        "state": "DISCONNECTED", "engine_dispatched": False,
                        "worker_handle_preserved": True, "safe_retry": exc.safe_retry,
                    }, safe_retry=exc.safe_retry)
                    return self._finish(record, result, "FAILED")
                if (context is not None or detached or attached is not None or not preflight_confirmed
                        or (isinstance(exc, SessionConnectFailure) and (exc.dispatched or exc.uncertain))):
                    try:
                        unknown = self._updated_session_lifecycle(
                            lifecycle, state="UNKNOWN", client_state="UNKNOWN",
                            worker_instance_id=lifecycle["worker_instance_id"],
                            worker_epoch=lifecycle["worker_epoch"],
                            server_instance_id=lifecycle["server_instance_id"],
                        )
                        self.session_lifecycle.save(unknown, expected_revision=lifecycle["revision"])
                    except Exception:
                        pass
                    result = self._error("EXECUTION_STATE_UNKNOWN", "reconnect outcome is uncertain; original Worker retained and no replacement was created",
                                         data={"project_id": project_id, "session_id": session_id,
                                               "state": "UNKNOWN", "worker_handle_preserved": True,
                                               "cause_type": type(exc).__name__},
                                         safe_retry=False, execution_state_unknown=True)
                    return self._finish(record, result, "UNKNOWN")
                result = self._error("ENGINE_UNRESPONSIVE", "reconnect health preflight failed before any connect dispatch",
                                     data={"project_id": project_id, "session_id": session_id,
                                           "engine_dispatched": False, "cause_type": type(exc).__name__},
                                     safe_retry=True)
                return self._finish(record, result, "FAILED")

    def _dispatch_session_recover(self, routed: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        project_id, session_id = routed["project_id"], routed["session_id"]
        self.project_authority.authorize_operation(project_id, "project_write")
        record, reused = self._begin_session_mutation("session.recover", routed, execution)
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(record, session_id=session_id)
        self._start_session_mutation_record(record, operation="session.recover", session_id=session_id)
        try:
            with self._session_connect_lock:
                lifecycle = self.session_lifecycle.get(project_id, session_id)
                if lifecycle is None:
                    return self._finish(record, self._error(
                        "SESSION_NOT_FOUND", "session lifecycle record not found",
                    ), "FAILED")
                worker = self._session_worker_handles.get((project_id, session_id))
                try:
                    context = self.session_registry.get(project_id, session_id)
                except SessionContextMissing:
                    context = None
                # Recovery must report prior proofs for still-historical UNKNOWN
                # rows, even though the ordinary admission gate correctly treats
                # those rows as quiescent.  Include unresolved rows plus UNKNOWN
                # rows with an existing proof so repeated read-only recovery is
                # observable and idempotent without querying the Worker again.
                unresolved = [
                    job for job in self._session_jobs_for_project(project_id)
                    if job.get("operation_id") != record["operation_id"]
                    and self._job_belongs_to_session(job, project_id, session_id)
                    and (
                        job.get("status") not in TERMINAL
                        or (job.get("status") == "UNKNOWN"
                            and (self._session_recovery_resolution_is_valid(job)
                                 or self._session_lifecycle_recovery_resolution_is_valid(job)))
                    )
                ]
                unresolved_items: list[dict[str, Any]] = []
                resolved_jobs: list[dict[str, Any]] = []
                observations: list[dict[str, Any]] = []
                remaining_unresolved: list[dict[str, Any]] = []
                for job in unresolved:
                    source_operation = job.get("operation")
                    source_name = (source_operation.get("operation")
                                   if isinstance(source_operation, Mapping) else None)
                    if source_name == "session.stop":
                        if self._session_stop_abandonment_resolution_is_valid(job):
                            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                            prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                            target_lifecycle, disposition, details = lifecycle, "ALREADY_PROVEN", {
                                "resolution_scope": prior_metadata.get("resolution_scope"),
                                "evidence_sha256": prior_metadata.get("evidence_sha256"),
                            }
                        elif worker is None and context is None:
                            target_lifecycle, disposition, details = self._reconcile_interrupted_session_stop(
                                job, record, lifecycle, project_id=project_id, session_id=session_id,
                                worker=worker, context=context,
                            )
                        else:
                            target_lifecycle, disposition, details = (
                                None, "RETAINED_SESSION_HANDLE_OR_CONTEXT_PRESENT", {},
                            )
                        observations.append({
                            "job_id": job.get("job_id"), "operation_id": job.get("operation_id"),
                            "historical_status": job.get("status"), "classification": disposition,
                            "process_inventory": details.get("process_inventory"),
                            "listener_inventory": details.get("listener_inventory"),
                            "resolution_scope": details.get("resolution_scope"),
                        })
                        if target_lifecycle is not None:
                            lifecycle = target_lifecycle
                            source_now = self.store.job(job["job_id"])
                            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                            prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                            resolved_jobs.append({
                                "job_id": job["job_id"], "historical_status": job.get("status"),
                                "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                "quiescence_resolution": ("ALREADY_PROVEN" if disposition == "ALREADY_PROVEN"
                                                           else "PROVEN_AND_AUDITED"),
                                "resolution_scope": prior_metadata.get("resolution_scope"),
                                "classification": prior_metadata.get("classification"),
                                "evidence_sha256": prior_metadata.get("evidence_sha256"),
                                "lifecycle_state_after": lifecycle.get("state"),
                                "historical_unknown_preserved": True,
                                "source_result_preserved": bool(source_now and source_now.get("result")),
                                "replayed": False,
                            })
                        else:
                            unresolved_items.append({
                                "kind": "UNKNOWN_JOB", "job_id": job.get("job_id"),
                                "historical_status": job.get("status"), "reason": disposition,
                            })
                        continue
                    if source_name == "session.connect" and worker is None and context is None:
                        if self._session_lifecycle_recovery_resolution_is_valid(job):
                            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                            prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                            resolved_jobs.append({
                                "job_id": job["job_id"], "historical_status": job.get("status"),
                                "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                "quiescence_resolution": "ALREADY_PROVEN",
                                "resolution_scope": prior_metadata.get("resolution_scope"),
                                "classification": prior_metadata.get("classification"),
                                "evidence_sha256": prior_metadata.get("evidence_sha256"),
                                "replayed": False,
                            })
                            continue
                        target_lifecycle, disposition, details = self._reconcile_interrupted_session_connect(
                            job, record, lifecycle, project_id=project_id, session_id=session_id,
                        )
                        observations.append({
                            "job_id": job.get("job_id"), "operation_id": job.get("operation_id"),
                            "historical_status": job.get("status"), "classification": disposition,
                            "process_inventory": details.get("process_inventory"),
                            "listener_inventory": details.get("listener_inventory"),
                            "resolution_scope": details.get("resolution_scope"),
                        })
                        if target_lifecycle is not None:
                            lifecycle = target_lifecycle
                            source_now = self.store.job(job["job_id"])
                            prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                            prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                            resolved_jobs.append({
                                "job_id": job["job_id"], "historical_status": job.get("status"),
                                "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                "quiescence_resolution": ("ALREADY_PROVEN" if disposition == "ALREADY_PROVEN"
                                                           else "PROVEN_AND_AUDITED"),
                                "resolution_scope": prior_metadata.get("resolution_scope"),
                                "classification": prior_metadata.get("classification"),
                                "evidence_sha256": prior_metadata.get("evidence_sha256"),
                                "lifecycle_state_after": lifecycle.get("state"),
                                "historical_unknown_preserved": True,
                                "source_result_preserved": bool(source_now and source_now.get("result")),
                                "replayed": False,
                            })
                        else:
                            unresolved_items.append({
                                "kind": "UNKNOWN_JOB", "job_id": job.get("job_id"),
                                "historical_status": job.get("status"), "reason": disposition,
                            })
                        continue
                    if source_name != "session.start":
                        remaining_unresolved.append(job)
                        continue
                    if self._session_lifecycle_recovery_resolution_is_valid(job):
                        prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                        prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                        resolved_jobs.append({
                            "job_id": job["job_id"],
                            "historical_status": job.get("status"),
                            "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                            "quiescence_resolution": "ALREADY_PROVEN",
                            "resolution_scope": prior_metadata.get("resolution_scope"),
                            "classification": prior_metadata.get("classification"),
                            "evidence_sha256": prior_metadata.get("evidence_sha256"),
                            "replayed": False,
                        })
                        continue
                    target_lifecycle, disposition, details = self._reconcile_interrupted_session_start(
                        job, record, lifecycle, project_id=project_id, session_id=session_id,
                    )
                    observations.append({
                        "job_id": job.get("job_id"),
                        "operation_id": job.get("operation_id"),
                        "historical_status": job.get("status"),
                        "classification": disposition,
                        "process_inventory": details.get("process_inventory"),
                        "listener_inventory": details.get("listener_inventory"),
                        "resolution_scope": details.get("resolution_scope"),
                    })
                    if target_lifecycle is not None:
                        lifecycle = target_lifecycle
                        source_now = self.store.job(job["job_id"])
                        prior = self.store.session_lifecycle_recovery_resolution(job["job_id"])
                        prior_metadata = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                        resolved_jobs.append({
                            "job_id": job["job_id"],
                            "historical_status": job.get("status"),
                            "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                            "quiescence_resolution": ("ALREADY_PROVEN" if disposition == "ALREADY_PROVEN"
                                                       else "PROVEN_AND_AUDITED"),
                            "resolution_scope": prior_metadata.get("resolution_scope"),
                            "classification": prior_metadata.get("classification"),
                            "evidence_sha256": prior_metadata.get("evidence_sha256"),
                            "lifecycle_state_after": lifecycle.get("state"),
                            "historical_unknown_preserved": True,
                            "source_result_preserved": bool(source_now and source_now.get("result")),
                            "replayed": False,
                        })
                    else:
                        unresolved_items.append({
                            "kind": "UNKNOWN_JOB", "job_id": job.get("job_id"),
                            "historical_status": job.get("status"),
                            "reason": disposition,
                        })
                unresolved = remaining_unresolved
                runtime_metadata = None
                runtime_error = None
                process_observation: dict[str, Any] = {"state": "MISSING_OR_UNVERIFIABLE"}
                guard_epochs: set[int] = set()
                if context is not None and context.worker is worker and type(context.worker_epoch) is int:
                    guard_epochs.add(context.worker_epoch)
                if type(lifecycle.get("worker_epoch")) is int and lifecycle["worker_epoch"] > 0:
                    guard_epochs.add(lifecycle["worker_epoch"])
                for job in unresolved:
                    binding = (job.get("metadata", {}).get("runtime_binding")
                               if isinstance(job.get("metadata"), Mapping) else None)
                    epoch = binding.get("worker_epoch") if isinstance(binding, Mapping) else None
                    if type(epoch) is int and epoch > 0:
                        guard_epochs.add(epoch)
                if worker is not None and not guard_epochs:
                    unresolved_items.append({
                        "kind": "SESSION_WORKER", "status": "UNKNOWN",
                        "reason": "ORIGINAL_WORKER_EPOCH_UNAVAILABLE",
                    })
                guard_context = self._session_worker_recovery_admission_guard(worker, guard_epochs)
                admission_fenced = False
                exact_instance = False

                try:
                    with guard_context as admission:
                        admission_fenced = bool(
                            worker is not None and guard_epochs
                            and isinstance(admission, Mapping)
                            and admission.get("admission_fenced") is True
                        )
                        if admission_fenced:
                            # No health/status RPC runs until all known Worker
                            # epochs have been fenced against accepted work.
                            try:
                                runtime_metadata = worker.runtime_metadata()
                            except Exception as exc:
                                runtime_error = type(exc).__name__
                            process_observation, _process = self._session_worker_process_observation(
                                (project_id, session_id), worker, runtime_metadata,
                            )
                            expected_instances = {
                                lifecycle.get("worker_instance_id"),
                                *(binding.get("worker_instance_id") for job in unresolved
                                  if isinstance((binding := (job.get("metadata", {}).get("runtime_binding")
                                                              if isinstance(job.get("metadata"), Mapping) else None)), Mapping)),
                            }
                            expected_instances.discard(None)
                            exact_instance = bool(
                                isinstance(runtime_metadata, Mapping)
                                and runtime_metadata.get("instance_id") in expected_instances
                            )
                            stable_generation = (runtime_metadata.get("generation")
                                                 if isinstance(runtime_metadata, Mapping) else None)
                            if worker is None:
                                unresolved_items.append({
                                    "kind": "SESSION_WORKER", "status": "UNKNOWN",
                                    "reason": "ORIGINAL_WORKER_HANDLE_UNAVAILABLE",
                                })
                            elif not exact_instance and process_observation.get("state") not in {
                                "EXITED_EXACT_UNREAPED", "EXITED_EXACT",
                            }:
                                unresolved_items.append({
                                    "kind": "SESSION_WORKER", "status": "UNKNOWN",
                                    "reason": "ORIGINAL_WORKER_IDENTITY_UNCONFIRMED",
                                    "runtime_readback_error": runtime_error,
                                })
                            for job in unresolved:
                                job_id = job.get("job_id")
                                job_meta = job.get("metadata")
                                job_binding = job_meta.get("runtime_binding") if isinstance(job_meta, Mapping) else None
                                job_execution = job_meta.get("execution") if isinstance(job_meta, Mapping) else None
                                source_model_ref = job_execution.get("model_ref") if isinstance(job_execution, Mapping) else None
                                source_operation_row = job.get("operation")
                                source_operation_name = (source_operation_row.get("operation")
                                                         if isinstance(source_operation_row, Mapping) else None)
                                if self._session_lifecycle_recovery_resolution_is_valid(job):
                                    prior = self.store.session_lifecycle_recovery_resolution(job_id)
                                    prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                    resolved_jobs.append({
                                        "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                        "quiescence_resolution": "ALREADY_PROVEN",
                                        "resolution_scope": prior_meta.get("resolution_scope"),
                                        "classification": prior_meta.get("classification"),
                                        "evidence_sha256": prior_meta.get("evidence_sha256"),
                                        "replayed": False,
                                    })
                                    continue
                                if source_operation_name in {
                                    "session.connect", "session.disconnect", "session.reconnect",
                                }:
                                    if self.store.session_lifecycle_recovery_resolution(job_id) is not None:
                                        unresolved_items.append({
                                            "kind": "UNKNOWN_JOB", "job_id": job_id,
                                            "historical_status": job.get("status"),
                                            "reason": "EXISTING_LIFECYCLE_PROOF_INVALID",
                                        })
                                        continue
                                    evidence, target_lifecycle, reason, diagnostic = (
                                        self._session_lifecycle_recovery_candidate(
                                            job=job, recovery_record=record, lifecycle=lifecycle,
                                            worker=worker, context=context,
                                            runtime_metadata=(runtime_metadata if isinstance(runtime_metadata, Mapping) else None),
                                            process_observation=process_observation,
                                            timeout=self._timeouts(execution)["rpc_timeout_s"],
                                        )
                                    )
                                    observations.append({
                                        "job_id": job_id,
                                        "operation_id": job.get("operation_id"),
                                        "historical_status": job.get("status"),
                                        "classification": diagnostic.get("classification"),
                                        "worker_observation": diagnostic.get("worker_observation"),
                                        "worker_requests": diagnostic.get("request_observations", []),
                                        "resolution_scope": diagnostic.get("resolution_scope"),
                                        "reason": reason or None,
                                    })
                                    if isinstance(diagnostic.get("worker_observation"), Mapping):
                                        process_observation = dict(diagnostic["worker_observation"])
                                    if evidence is not None and target_lifecycle is not None:
                                        recorded = self.store.record_session_lifecycle_recovery_resolution(
                                            job_id, job["operation_id"], lifecycle["revision"],
                                            target_lifecycle, evidence,
                                        )
                                        if recorded.get("recorded") is True:
                                            source_now = self.store.job(job_id)
                                            if source_now and self._session_lifecycle_recovery_resolution_is_valid(source_now):
                                                lifecycle = target_lifecycle
                                                prior = recorded.get("resolution") or {}
                                                prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                                resolved_jobs.append({
                                                    "job_id": job_id,
                                                    "historical_status": job.get("status"),
                                                    "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                                    "quiescence_resolution": "PROVEN_AND_AUDITED",
                                                    "resolution_scope": prior_meta.get("resolution_scope"),
                                                    "classification": prior_meta.get("classification"),
                                                    "evidence_sha256": prior_meta.get("evidence_sha256"),
                                                    "lifecycle_state_after": target_lifecycle.get("state"),
                                                    "historical_unknown_preserved": True,
                                                    "replayed": False,
                                                })
                                                if prior_meta.get("resolution_scope") == "SESSION_WORKER_RETIRED_EXACT":
                                                    self._session_worker_handles.pop((project_id, session_id), None)
                                                    self._session_worker_child_identities.pop((project_id, session_id), None)
                                            else:
                                                reason = "RECORDED_LIFECYCLE_PROOF_FAILED_VALIDATION"
                                        elif recorded.get("reason") == "ALREADY_RESOLVED":
                                            source_now = self.store.job(job_id)
                                            if source_now and self._session_lifecycle_recovery_resolution_is_valid(source_now):
                                                prior = recorded.get("resolution") or {}
                                                prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                                resolved_jobs.append({
                                                    "job_id": job_id,
                                                    "historical_status": job.get("status"),
                                                    "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                                    "quiescence_resolution": "ALREADY_PROVEN",
                                                    "resolution_scope": prior_meta.get("resolution_scope"),
                                                    "classification": prior_meta.get("classification"),
                                                    "evidence_sha256": prior_meta.get("evidence_sha256"),
                                                    "replayed": False,
                                                })
                                            else:
                                                reason = "EXISTING_LIFECYCLE_PROOF_INVALID"
                                        else:
                                            reason = recorded.get("reason") or "LIFECYCLE_RESOLUTION_NOT_RECORDED"
                                    if not any(item.get("job_id") == job_id for item in resolved_jobs):
                                        unresolved_items.append({
                                            "kind": "UNKNOWN_JOB", "job_id": job_id,
                                            "historical_status": job.get("status"),
                                            "reason": reason or "LIFECYCLE_EVIDENCE_INCOMPLETE",
                                            "classification": diagnostic.get("classification"),
                                        })
                                    continue
                                if self._is_artifact_register_job(job):
                                    if self._artifact_local_resolution_is_valid(job):
                                        prior = self.store.session_recovery_resolution(job_id)
                                        disposition = "ALREADY_PROVEN"
                                    elif self.store.session_recovery_resolution(job_id) is not None:
                                        prior, disposition = None, "EXISTING_RECOVERY_PROOF_INVALID"
                                    elif not exact_instance:
                                        prior, disposition = None, "ORIGINAL_WORKER_IDENTITY_UNCONFIRMED"
                                    else:
                                        prior, disposition = self._resolve_artifact_local_quiescence(
                                            job, record, lifecycle, worker, context, runtime_metadata,
                                            project_id, session_id,
                                        )
                                    if prior is not None:
                                        resolved_jobs.append({
                                            "job_id": job_id, "historical_status": job.get("status"),
                                            "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                            "quiescence_resolution": disposition,
                                            "resolution_scope": "ARTIFACT_LOCAL_WORKER_QUIESCENCE_ONLY",
                                            "evidence_sha256": prior.get("metadata", {}).get("evidence_sha256"),
                                            "replayed": False,
                                        })
                                    else:
                                        unresolved_items.append({
                                            "kind": "UNKNOWN_JOB", "job_id": job_id,
                                            "historical_status": job.get("status"), "reason": disposition,
                                        })
                                    continue
                                if not exact_instance:
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": "ORIGINAL_WORKER_IDENTITY_UNCONFIRMED",
                                    })
                                    continue
                                if self._session_recovery_resolution_is_valid(job):
                                    prior = self.store.session_recovery_resolution(job_id)
                                    prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                    resolved_jobs.append({
                                        "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                        "quiescence_resolution": "ALREADY_PROVEN",
                                        "evidence_sha256": prior_meta.get("evidence_sha256"),
                                        "replayed": False,
                                    })
                                    continue
                                if self.store.session_recovery_resolution(job_id) is not None:
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": "EXISTING_RECOVERY_PROOF_INVALID",
                                    })
                                    continue
                                if not isinstance(job_binding, Mapping):
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": "ORIGINAL_WORKER_BINDING_MISSING",
                                    })
                                    continue
                                if (job_binding.get("project_id") != project_id
                                        or job_binding.get("session_id") != session_id
                                        or job_binding.get("worker_instance_id") != runtime_metadata.get("instance_id")):
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": "ORIGINAL_WORKER_BINDING_MISMATCH",
                                    })
                                    continue
                                if isinstance(source_model_ref, Mapping) and (
                                    context is None or context.worker is not worker
                                    or context.worker_epoch != stable_generation
                                    or lifecycle.get("state") != "CONNECTED"
                                    or lifecycle.get("client_state") != "CONNECTED"
                                    or job_binding.get("worker_epoch") != stable_generation
                                ):
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": "EXACT_CONNECTED_SESSION_CONTEXT_AND_WORKER_EPOCH_REQUIRED",
                                    })
                                    continue
                                readback = self._read_session_job_requests(
                                    worker, job, record,
                                    timeout=self._timeouts(execution)["rpc_timeout_s"],
                                )
                                after_requests = worker.runtime_metadata()
                                if (not isinstance(after_requests, Mapping)
                                        or after_requests.get("instance_id") != runtime_metadata.get("instance_id")
                                        or after_requests.get("generation") != stable_generation):
                                    readback["terminal"] = False
                                    readback["reason"] = "WORKER_EPOCH_CHANGED_DURING_REQUEST_READBACK"
                                observation = {
                                    "job_id": job_id,
                                    "operation_id": job.get("operation_id"),
                                    "historical_status": job.get("status"),
                                    "worker_binding": {
                                        "instance_id": job_binding.get("worker_instance_id"),
                                        "epoch": job_binding.get("worker_epoch"),
                                        "current_epoch_matches": job_binding.get("worker_epoch") == stable_generation,
                                    },
                                    "worker_requests": readback.get("requests", []),
                                    "terminal_requests": readback.get("terminal") is True,
                                    "reason": readback.get("reason"),
                                }
                                observations.append(observation)

                                if isinstance(source_model_ref, Mapping):
                                    if (context is None or context.worker is not worker
                                            or context.worker_epoch != stable_generation
                                            or lifecycle.get("state") != "CONNECTED"
                                            or lifecycle.get("client_state") != "CONNECTED"):
                                        reason = "EXACT_CONNECTED_SESSION_CONTEXT_REQUIRED"
                                    elif job_binding.get("worker_epoch") != stable_generation:
                                        reason = "ORIGINAL_WORKER_EPOCH_MISMATCH"
                                    else:
                                        evidence, reason = self._session_recovery_model_evidence(
                                            job, context, lifecycle, worker, runtime_metadata,
                                            readback, record,
                                        )
                                        if evidence is not None:
                                            recorded = self.store.record_session_recovery_resolution(
                                                job_id, job["operation_id"], evidence,
                                            )
                                            if recorded.get("recorded") is True:
                                                resolved_jobs.append({
                                                    "job_id": job_id,
                                                    "historical_status": job.get("status"),
                                                    "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                                    "quiescence_resolution": "PROVEN_AND_AUDITED",
                                                    "evidence_sha256": recorded["resolution"]["metadata"]["evidence_sha256"],
                                                    "model_ref": dict(evidence["model_ref"]),
                                                    "model_revision": dict(evidence["model_revision"]),
                                                    "replayed": False,
                                                })
                                            elif recorded.get("reason") == "ALREADY_RESOLVED":
                                                source_now = self.store.job(job_id)
                                                if source_now and self._session_recovery_resolution_is_valid(source_now):
                                                    prior = recorded.get("resolution") or {}
                                                    prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                                    resolved_jobs.append({
                                                        "job_id": job_id,
                                                        "historical_status": job.get("status"),
                                                        "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                                        "quiescence_resolution": "ALREADY_PROVEN",
                                                        "evidence_sha256": prior_meta.get("evidence_sha256"),
                                                        "replayed": False,
                                                    })
                                                else:
                                                    reason = "EXISTING_RECOVERY_PROOF_INVALID"
                                            else:
                                                reason = recorded.get("reason") or "RECOVERY_RESOLUTION_NOT_RECORDED"
                                else:
                                    reason = (
                                        "NO_MODELREF_REVISION_PROOF_FOR_LIFECYCLE_OPERATION"
                                        if readback.get("terminal") is True
                                        else readback.get("reason") or "ORIGINAL_LIFECYCLE_REQUEST_NOT_TERMINAL"
                                    )
                                    # This readback is diagnostic only. Lifecycle
                                    # transitions without a bound ModelRef and
                                    # revision remain explicitly PARTIAL here.
                                    self.store.add_event(job_id, "SessionRecoveryReadback", {
                                        "session_recovery_operation_id": record["operation_id"],
                                        "worker_binding": observation["worker_binding"],
                                        "request_observations": observation["worker_requests"],
                                        "resolution": "UNRESOLVED_NO_MODELREV_SCOPE",
                                        "replay_performed": False,
                                    })
                                if not any(item.get("job_id") == job_id for item in resolved_jobs):
                                    unresolved_items.append({
                                        "kind": "UNKNOWN_JOB", "job_id": job_id,
                                        "historical_status": job.get("status"),
                                        "reason": reason or "RECOVERY_EVIDENCE_INCOMPLETE",
                                    })
                        else:
                            for job in unresolved:
                                if (self._session_recovery_resolution_is_valid(job)
                                        or self._artifact_local_resolution_is_valid(job)):
                                    prior = self.store.session_recovery_resolution(job.get("job_id"))
                                    prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                    resolved_jobs.append({
                                        "job_id": job.get("job_id"),
                                        "historical_status": job.get("status"),
                                        "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                        "quiescence_resolution": "ALREADY_PROVEN",
                                        "evidence_sha256": prior_meta.get("evidence_sha256"),
                                        "replayed": False,
                                    })
                                    continue
                                if self._session_lifecycle_recovery_resolution_is_valid(job):
                                    prior = self.store.session_lifecycle_recovery_resolution(job.get("job_id"))
                                    prior_meta = prior.get("metadata", {}) if isinstance(prior, Mapping) else {}
                                    resolved_jobs.append({
                                        "job_id": job.get("job_id"),
                                        "historical_status": job.get("status"),
                                        "outcome_resolution": "UNVERIFIED_HISTORICAL_UNKNOWN",
                                        "quiescence_resolution": "ALREADY_PROVEN",
                                        "resolution_scope": prior_meta.get("resolution_scope"),
                                        "classification": prior_meta.get("classification"),
                                        "evidence_sha256": prior_meta.get("evidence_sha256"),
                                        "replayed": False,
                                    })
                                    continue
                                unresolved_items.append({
                                    "kind": "UNKNOWN_JOB", "job_id": job.get("job_id"),
                                    "historical_status": job.get("status"),
                                    "reason": "SESSION_WORKER_ADMISSION_NOT_FENCED",
                                })
                except SessionBindingBusy as exc:
                    unresolved_items.append({
                        "kind": "SESSION_ADMISSION", "status": "BUSY",
                        "reason": "ACCEPTED_WORK_BLOCKS_RECOVERY",
                        "detail": str(exc),
                    })
                except (SessionSchedulerClosed, SessionContextMissing) as exc:
                    unresolved_items.append({
                        "kind": "SESSION_ADMISSION", "status": "UNKNOWN",
                        "reason": "SESSION_ADMISSION_FENCE_UNAVAILABLE",
                        "cause_type": type(exc).__name__,
                    })

                if lifecycle.get("state") == "UNKNOWN":
                    unresolved_items.append({
                        "kind": "SESSION_LIFECYCLE", "historical_status": "UNKNOWN",
                        "reason": "LIFECYCLE_STATE_REMAINS_UNKNOWN",
                    })
                if (worker is not None and exact_instance
                        and isinstance(runtime_metadata, Mapping)
                        and runtime_metadata.get("generation") != lifecycle.get("worker_epoch")):
                    unresolved_items.append({
                        "kind": "SESSION_LIFECYCLE", "historical_status": lifecycle.get("state"),
                        "reason": "CURRENT_WORKER_EPOCH_DIFFERS_FROM_LIFECYCLE_EPOCH",
                    })

                # A job may already have been resolved on a previous call; do
                # not report it again as an unresolved blocker.
                unresolved_items = [item for item in unresolved_items
                                    if item.get("job_id") not in {row.get("job_id") for row in resolved_jobs}]
                status = (
                    "PARTIAL_HISTORICAL_UNKNOWN_RETAINED" if resolved_jobs
                    else "PARTIAL_UNRESOLVED" if unresolved_items
                    else "NO_UNRESOLVED_WORK"
                )
                data = {
                    "project_id": project_id,
                    "session_id": session_id,
                    "lifecycle_state": lifecycle["state"],
                    "worker_readback": ({key: runtime_metadata.get(key) for key in (
                        "instance_id", "generation", "connected", "server",
                    )} if isinstance(runtime_metadata, Mapping) else "UNAVAILABLE"),
                    "worker_process_observation": dict(process_observation),
                    "admission_fence": ("HELD_DURING_READBACK" if admission_fenced else "UNAVAILABLE"),
                    "request_observations": observations,
                    "resolved_jobs": resolved_jobs,
                    "unresolved_items": unresolved_items,
                    "replayed_requests": 0,
                    "new_worker_created": False,
                    "historical_unknown_preserved": True,
                    "recovery_status": status,
                }
                return self._finish(record, {"success": True, "data": data}, "SUCCEEDED")
        except SessionLifecycleProjectConflict as exc:
            return self._finish(record, self._error("PROJECT_IDENTITY_MISMATCH", str(exc)), "FAILED")
        except Exception as exc:
            return self._finish(record, self._error(
                "EXECUTION_STATE_UNKNOWN", "session recovery evidence could not be durably established",
                data={"project_id": project_id, "session_id": session_id,
                      "recovery_status": "PARTIAL_UNRESOLVED",
                      "cause_type": type(exc).__name__,
                      "replayed_requests": 0, "new_worker_created": False,
                      "historical_unknown_preserved": True},
                safe_retry=False, execution_state_unknown=True,
            ), "UNKNOWN")

    def _dispatch_session_control(self, operation: str, arguments: dict[str, Any], execution: dict[str, Any]) -> dict[str, Any]:
        """Handle session lifecycle routes and cached snapshots.

        Lifecycle reads are deliberately control-plane only: they cannot wait
        behind a solve or turn cached evidence into a live-health claim.
        """
        from . import _g2_registry

        if operation not in SESSION_OPERATIONS:
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"session operation is not supported: {operation}")
        routed = dict(arguments)
        schema = _g2_registry.BY_ID.get(operation)
        properties = set(schema.input_schema.get("properties", {})) if schema is not None else set()
        for field in ("project_id", "session_id", "request_id", "idempotency_key", "authorization_ref"):
            if field not in properties or field not in execution:
                continue
            if field in routed and routed[field] != execution[field]:
                code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "INVALID_REQUEST"
                raise ExecutionContractError(code, f"session {field} differs from the execution envelope")
            routed.setdefault(field, execution[field])
        _g2_registry.validate_call(operation, routed)
        project_id = routed.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("INVALID_REQUEST", "session action requires project_id")
        if execution.get("project_id") not in (None, project_id):
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "session project_id differs from the execution envelope")
        if operation == "session.connect":
            return self._dispatch_session_connect(routed, execution)
        if operation == "session.start":
            return self._dispatch_session_start(routed, execution)
        if operation == "session.disconnect":
            return self._dispatch_session_disconnect(routed, execution)
        if operation == "session.reconnect":
            return self._dispatch_session_reconnect(routed, execution)
        if operation == "session.recover":
            return self._dispatch_session_recover(routed, execution)
        if operation == "session.stop":
            return self._dispatch_session_stop(routed, execution)
        if operation not in {"session.list", "session.inspect", "session.health"}:
            # validate_call above gives a truthful UNSUPPORTED_OPERATION for
            # cataloged lifecycle mutations that do not yet have process-safe
            # production adapters.
            raise ExecutionContractError("UNSUPPORTED_OPERATION", f"session lifecycle adapter is not available: {operation}")
        if operation == "session.list":
            filters = routed.get("filter", {})
            if not isinstance(filters, Mapping) or filters:
                raise ExecutionContractError("INVALID_REQUEST", "session.list currently accepts only an empty filter object")
        self.project_authority.authorize_operation(project_id, "inspect")
        if operation == "session.list":
            records = self.session_lifecycle.list_for_project(project_id)
            live = {context.session_id for context in self.session_registry.list_for_project(project_id)}
            return {"success": True, "data": {
                "project_id": project_id,
                "sessions": [
                    {"lifecycle": row, "runtime_live": row["session_id"] in live}
                    for row in records
                ],
                "count": len(records),
                "inventory_scope": "durable-project-lifecycle-records",
                "unattributed_legacy_rows": "EXCLUDED",
            }}

        session_id = routed["session_id"]
        try:
            record = self.session_lifecycle.get(project_id, session_id)
        except SessionLifecycleProjectConflict as exc:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "session belongs to another project") from exc
        if record is None:
            raise ExecutionContractError("SESSION_NOT_FOUND", "no project-attributed lifecycle record exists for this session")
        try:
            context = self.session_registry.get(project_id, session_id)
        except SessionContextMissing:
            context = None
        if operation == "session.inspect":
            return {"success": True, "data": {
                "lifecycle": record,
                "runtime_live": context is not None,
                "worker_binding": (
                    {"worker_instance_id": context.worker_instance_id,
                     "worker_epoch": context.worker_epoch,
                     "server_lane": "owned" if context.endpoint.owned_process is not None else "unknown_or_shared"}
                    if context is not None else None
                ),
            }}
        health = dict(record["health"])
        return {"success": True, "data": {
            "project_id": project_id,
            "session_id": session_id,
            "session_state": record["state"],
            "health": health,
            "freshness": "CACHED" if health.get("status") in {"HEALTHY", "UNHEALTHY"} else "UNKNOWN",
            "live_context": context is not None,
            "worker_rpc_performed": False,
        }}

    def _execution_session_context(self, execution: Mapping[str, Any]):
        """Resolve a frozen project/session binding, preserving legacy default."""
        project_id = execution.get("project_id")
        session_id = execution.get("session_id")
        if session_id is None:
            return None
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "session-bound work requires execution.project_id")
        try:
            context = self.session_registry.get(project_id, session_id)
        except SessionContextMissing:
            service = self._default_backend.service
            legacy_session = getattr(getattr(service, "ledger", None), "session_id", None)
            if session_id == legacy_session:
                return None
            raise ExecutionContractError(
                "SESSION_NOT_FOUND", "execution.session_id has no live project-bound runtime context",
            ) from None
        if context.project_id != project_id or context.session_id != session_id:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "session runtime binding differs from the execution envelope")
        return context

    def _runtime_binding_for_request(self, context, execution: Mapping[str, Any]) -> dict[str, Any] | None:
        """Capture the exact Worker epoch that accepted a durable engine job."""
        if context is not None:
            return {
                "kind": "registered_session",
                "project_id": context.project_id,
                "session_id": context.session_id,
                "worker_epoch": context.worker_epoch,
                "worker_instance_id": context.worker_instance_id,
            }
        backend = self._default_backend
        service = getattr(backend, "service", None)
        ledger = getattr(service, "ledger", None)
        session_id = getattr(ledger, "session_id", None)
        identity = getattr(backend, "worker_identity", None)
        if (not isinstance(session_id, str) or not session_id
                or not isinstance(identity, Mapping)
                or type(identity.get("connection_epoch")) is not int
                or identity["connection_epoch"] < 1
                or not isinstance(identity.get("worker_instance_id"), str)
                or not identity["worker_instance_id"]):
            return None
        requested_session = execution.get("session_id")
        if requested_session is not None and requested_session != session_id:
            raise ExecutionContractError("SESSION_IDENTITY_MISMATCH", "execution.session_id differs from the active default Worker")
        return {
            "kind": "default_backend",
            "project_id": execution.get("project_id") if isinstance(execution.get("project_id"), str) else None,
            "session_id": session_id,
            "worker_epoch": identity["connection_epoch"],
            "worker_instance_id": identity["worker_instance_id"],
            "endpoint": identity.get("endpoint"),
        }

    def _resolve_job_runtime_context(self, job: Mapping[str, Any], execution: Mapping[str, Any] | None = None):
        """Resolve only the durable Worker binding recorded when this job was accepted."""
        metadata = job.get("metadata") if isinstance(job, Mapping) else None
        binding = metadata.get("runtime_binding") if isinstance(metadata, Mapping) else None
        if not isinstance(binding, Mapping):
            raise ExecutionContractError(
                "WORKER_BINDING_UNKNOWN",
                "job has no durable project/session/Worker-epoch binding; Worker access is refused",
            )
        kind = binding.get("kind")
        project_id, session_id = binding.get("project_id"), binding.get("session_id")
        epoch, instance_id = binding.get("worker_epoch"), binding.get("worker_instance_id")
        if (not isinstance(session_id, str) or not session_id
                or type(epoch) is not int or epoch < 1
                or not isinstance(instance_id, str) or not instance_id):
            raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "durable Worker binding is incomplete")
        if project_id is not None and (not isinstance(project_id, str) or not project_id):
            raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "durable project binding is malformed")
        request_execution = execution if isinstance(execution, Mapping) else {}
        job_execution = metadata.get("execution") if isinstance(metadata, Mapping) else None
        if not isinstance(job_execution, Mapping):
            job_execution = {}
        for observed in (job_execution, request_execution):
            for field, expected in (("project_id", project_id), ("session_id", session_id)):
                supplied = observed.get(field)
                if supplied is not None and supplied != expected:
                    raise ExecutionContractError("WORKER_BINDING_MISMATCH", f"job {field} differs from its durable Worker binding")
        if kind == "registered_session":
            if not isinstance(project_id, str) or not project_id:
                raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "registered Worker binding lacks project identity")
            try:
                context = self.session_registry.get(project_id, session_id)
            except SessionContextMissing:
                raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "the job's registered Worker context is no longer live") from None
            if (context.worker_epoch != epoch or context.worker_instance_id != instance_id):
                raise ExecutionContractError("WORKER_BINDING_MISMATCH", "the job belongs to a different Worker epoch")
            return context
        if kind == "default_backend":
            backend = self._default_backend
            service = getattr(backend, "service", None)
            ledger = getattr(service, "ledger", None)
            identity = getattr(backend, "worker_identity", None)
            if (getattr(ledger, "session_id", None) != session_id
                    or not isinstance(identity, Mapping)
                    or identity.get("connection_epoch") != epoch
                    or identity.get("worker_instance_id") != instance_id):
                raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "the job's default Worker epoch is no longer live")
            return None
        raise ExecutionContractError("WORKER_BINDING_UNKNOWN", "job names an unsupported Worker binding kind")

    def _dispatch_job_reconcile(self, arguments: Mapping[str, Any], *, execution: Mapping[str, Any]) -> dict[str, Any]:
        job_id = arguments.get("job_id") if isinstance(arguments, Mapping) else None
        if not isinstance(job_id, str) or not job_id:
            return self._error("INVALID_REQUEST", "job_id must be a non-empty string")
        project_id = execution.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "job.reconcile requires outer execution.project_id")
        self.project_authority.authorize_operation(project_id, "project_write")
        # Check the two durable project claims before reading any job content;
        # keep the job and event reads in the same SQLite snapshot.
        events = []
        evidence_bytes = 0

        class EvidenceLimitExceeded(Exception):
            pass

        def retain_worker_event(event):
            nonlocal evidence_bytes
            from ._java_worker import _protocol_worker_unknown
            if event["event"] != "worker_request":
                return
            metadata = event["metadata"]
            retained = {"event": "worker_request", "metadata": {
                key: metadata[key] for key in ("request_id", "phase", "status", "kind") if key in metadata
            }}
            reply = metadata.get("reply")
            if isinstance(reply, Mapping):
                projection = {key: reply[key] for key in ("ok", "request_id", "type", "status",
                              "execution_state_unknown") if key in reply}
                if "result" in reply:
                    result = reply["result"]
                    projection["result"] = ({key: result[key] for key in
                        ("connected", "server", "generation", "instance_id", "engine_version") if key in result}
                        if metadata.get("kind") == "connect" and isinstance(result, Mapping) else None)
                failure = reply.get("failure")
                if isinstance(failure, Mapping):
                    projection["failure"] = {key: failure[key] for key in ("code", "execution_state_unknown")
                                             if key in failure}
                if _protocol_worker_unknown(reply, connect_result=metadata.get("kind") == "connect"):
                    projection["execution_state_unknown"] = True
                retained["metadata"]["reply"] = projection
            evidence_bytes += len(json.dumps(retained, ensure_ascii=True, allow_nan=False).encode("ascii"))
            if evidence_bytes > _JOB_RECONCILIATION_EVIDENCE_MAX_BYTES:
                raise EvidenceLimitExceeded
            events.append(retained)

        try:
            with self.store.project_job_read_snapshot(job_id, project_id) as bound:
                job = self.store.job_for_status_wait(
                    job_id, max_inline_result_bytes=_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
                ) if bound else None
                if job and job.get("status") in {"UNKNOWN", "RECONCILING"}:
                    snapshot = self.store.fold_job_event_prefix(
                        job_id, snapshot_count=None, snapshot_last_id=None,
                        max_row_bytes=JOB_EVENT_MAX_ROW_BYTES, visitor=retain_worker_event,
                        _join_read_snapshot=True,
                    )
        except EvidenceLimitExceeded:
            return self._error("EXECUTION_STATE_UNKNOWN", "job reconciliation evidence exceeds its memory budget", safe_retry=False)
        if not job:
            return self._error("NODE_NOT_FOUND", "job not found")
        if job.get("status") not in {"UNKNOWN", "RECONCILING"}:
            return {"success": True, "data": job}
        if not snapshot["complete"]:
            return self._error("EXECUTION_STATE_UNKNOWN", "job reconciliation event snapshot is incomplete", safe_retry=False)
        event_count = snapshot["expected_event_count"]
        last_event_id = snapshot["snapshot_last_id"] or None
        # The completed fold above already carries the canonical digest of
        # this frozen prefix; carry it to the write-back so an in-place edit
        # of an existing event (identical count/max) is still detected.
        events_sha256 = snapshot["events_sha256"]
        # A fully observed request set can be reconciled from durable event
        # evidence alone. This path does not consult any Worker and also
        # applies to project-bound records without a durable Worker binding.
        submitted_ids, _kinds, completed, _damaged, malformed = self._reconciliation_worker_evidence(events)
        if malformed:
            # The lost identity cannot be queried or repaired by observing the
            # other requests. Record that uncertainty without contacting a Worker.
            return self._reconcile(job, events=events, project_id=project_id,
                                   event_count=event_count, last_event_id=last_event_id,
                                   events_sha256=events_sha256)
        if submitted_ids and all(identifier in completed for identifier in submitted_ids):
            return self._reconcile(job, events=events, project_id=project_id,
                                   event_count=event_count, last_event_id=last_event_id,
                                   events_sha256=events_sha256)
        try:
            context = self._resolve_job_runtime_context(job, execution)
        except ExecutionContractError as exc:
            return self._exception(exc)
        try:
            with self._worker_observation_admission():
                # Worker status/reconciliation is an existing control-channel
                # RPC, not ordinary model API work. Bind it to the durable
                # Worker directly so a busy solve on that lane cannot hide
                # its own recovery/status path behind the solve queue.
                from contextlib import nullcontext
                scope = use_session_context(context) if context is not None else nullcontext()
                with scope:
                    return self._reconcile(job, events=events, project_id=project_id,
                                           event_count=event_count, last_event_id=last_event_id,
                                           events_sha256=events_sha256)
        except ExecutionContractError as exc:
            return self._exception(exc)
        except Exception as exc:
            self._log_exception()
            return self._error("EXECUTION_STATE_UNKNOWN", "job reconciliation could not establish Worker state", type=type(exc).__name__)

    def _dispatch_job_cancel(self, arguments: Mapping[str, Any], *, execution: Mapping[str, Any]) -> dict[str, Any]:
        """Route force-stop only inside the Worker context durably bound to its job."""
        if arguments.get("force_stop") is not True:
            # Ordinary cancellation records a durable intent and never touches
            # a Worker or service handle, so it does not select a backend.
            return self._control_read("job_cancel", dict(arguments))
        server_scope = arguments.get("server_scope")
        if not isinstance(server_scope, dict):
            return self._error(
                "UNAUTHORIZED_FORCE_STOP",
                "force_stop requires explicit server_scope authorization with verified ownership",
                data={"job_id": arguments.get("job_id"), "cancel_accepted": False,
                      "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
            )
        if "authorized" not in server_scope or type(server_scope["authorized"]) is not bool:
            return self._error("INVALID_REQUEST", "server_scope.authorized must be a boolean", safe_retry=False)
        if not server_scope["authorized"]:
            return self._error(
                "UNAUTHORIZED_FORCE_STOP",
                "force_stop requires explicit server_scope authorization with verified ownership",
                data={"job_id": arguments.get("job_id"), "cancel_accepted": False,
                      "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
            )
        project_id = execution.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "force-stop requires outer execution.project_id")
        self.project_authority.authorize_operation(project_id, "host_control")
        job_id = arguments.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return self._error("INVALID_REQUEST", "job_id must be a non-empty string")
        with self.store.project_job_read_snapshot(job_id, project_id) as bound:
            job = self.store.job(job_id) if bound else None
        if not job:
            return self._error("NODE_NOT_FOUND", "job not found")
        try:
            context = self._resolve_job_runtime_context(job, execution)
        except ExecutionContractError as exc:
            return self._exception(exc)
        try:
            with self._worker_observation_admission():
                if context is None:
                    raise ExecutionContractError(
                        "WORKER_BINDING_UNKNOWN",
                        "force-stop requires a registered session with exact owned-process evidence",
                    )
                with use_session_context(context):
                    return self._cancel_job(dict(arguments), scoped_project_id=project_id)
        except ExecutionContractError as exc:
            return self._exception(exc)
        except Exception as exc:
            self._log_exception()
            return self._error("EXECUTION_STATE_UNKNOWN", "force-stop could not establish the job's bound Worker state", type=type(exc).__name__)

    def _dispatch_catalog_job_control_impl(self, inner_operation: str, inner_arguments: dict[str, Any], *, execution: dict[str, Any]) -> dict[str, Any]:
        """Validate and execute a canonical job action using the cached store."""
        from . import _g2_registry
        entry = _g2_registry.validate_call(inner_operation, inner_arguments)
        forbidden_identity = {"session_id", "model_ref", "expected_revision", "idempotency_key", "request_id"}
        present_identity = sorted(forbidden_identity.intersection(inner_arguments))
        if present_identity:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"{inner_operation} identity belongs in the outer execution envelope: {', '.join(present_identity)}",
            )
        if entry.operation_id == "solver.log_read":
            project_id = execution.get("project_id")
            if not isinstance(project_id, str) or not project_id:
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "solver.log_read requires outer execution.project_id")
            self.project_authority.authorize_operation(project_id, "inspect")
            if inner_arguments.get("project_id") != project_id:
                raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "solver.log_read project_id differs from the execution envelope")
            from ._g3_solver_ops import solver_log_read
            body = {key: value for key, value in inner_arguments.items() if key != "project_id"}
            return {"success": True, "data": solver_log_read(self.store, project_id, body)}
        if "project_id" in inner_arguments and inner_operation != "job.list":
            raise ExecutionContractError("INVALID_REQUEST", f"project_id is not an argument for {inner_operation}")

        scoped_project_id = (
            _authorize_cached_job_read(self.project_authority, execution)
            if entry.operation_id in _SCOPED_CACHED_JOB_READS else None
        )
        mapped = dict(inner_arguments)
        if entry.operation_id == "job.list":
            if "cursor" in mapped and "offset" in mapped:
                raise ExecutionContractError("INVALID_REQUEST", "job.list accepts either cursor or offset, not both")
            cursor = mapped.pop("cursor", None)
            if cursor is not None:
                mapped["offset"] = self._page_cursor_offset(cursor, "job.list cursor")
            filters = mapped.pop("filter", None)
            if filters is not None:
                if not isinstance(filters, dict):
                    raise ExecutionContractError("INVALID_REQUEST", "job.list filter must be an object")
                unknown_filters = sorted(set(filters) - {"status", "project_id"})
                if unknown_filters:
                    raise ExecutionContractError("INVALID_REQUEST", f"job.list has unsupported filter fields: {', '.join(unknown_filters)}")
                for name, value in filters.items():
                    if name in mapped:
                        raise ExecutionContractError("INVALID_REQUEST", f"job.list {name} cannot be set both directly and in filter")
                    mapped[name] = value
            response = self._control_read("job_list", mapped, scoped_project_id=scoped_project_id)
            if response.get("success") and isinstance(response.get("data"), dict):
                data = response["data"]
                data["next_cursor"] = str(data["offset"] + len(data["jobs"])) if data.get("has_more") else None
            return response

        if entry.operation_id == "job.log":
            cursor = mapped.pop("cursor", None)
            offset = self._page_cursor_offset(cursor, "job.log cursor") if cursor is not None else 0
            mapped["offset"] = offset
            response = self._control_read("job_log", mapped, scoped_project_id=scoped_project_id)
            if response.get("success") and isinstance(response.get("data"), dict):
                response["data"]["next_cursor"] = str(response["data"].get("next_offset", offset))
            return response

        if entry.operation_id == "job.cleanup":
            job_ids = mapped.get("job_ids")
            if not isinstance(job_ids, list) or not job_ids or any(not isinstance(job_id, str) or not job_id for job_id in job_ids):
                raise ExecutionContractError("INVALID_REQUEST", "job.cleanup requires an explicit non-empty job_ids array")
            if len(set(job_ids)) != len(job_ids):
                raise ExecutionContractError("INVALID_REQUEST", "job.cleanup job_ids must not contain duplicates")
            policy = mapped.get("policy", {})
            if not isinstance(policy, dict):
                raise ExecutionContractError("INVALID_REQUEST", "job.cleanup policy must be an object")
            unknown_policy = sorted(set(policy) - {"metadata_only"})
            if unknown_policy:
                raise ExecutionContractError("INVALID_REQUEST", f"job.cleanup has unsupported policy fields: {', '.join(unknown_policy)}")
            metadata_only = policy.get("metadata_only", True)
            if type(metadata_only) is not bool or not metadata_only:
                raise ExecutionContractError("INVALID_REQUEST", "job.cleanup policy.metadata_only must be true")
            project_id = execution.get("project_id")
            if not isinstance(project_id, str) or not project_id:
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "job.cleanup requires outer execution.project_id")
            self.project_authority.authorize_operation(project_id, "host_control")
            try:
                cleaned_ids = self.store.compact_terminal_job_metadata(job_ids, project_id=project_id)
            except JobCleanupError as exc:
                return self._error(exc.code, str(exc), safe_retry=False)
            return {"success": True, "data": {"cleaned_job_ids": cleaned_ids, "cleaned_count": len(cleaned_ids)}}

        operation_map = {
            "job.status": "job_status",
            "job.log.event.read": "job_log_event_read",
            "job.result": "job_result",
            "job.result.read": "job_result_read",
            "job.reconcile": "job_reconcile",
            "job.wait": "job_wait",
            "job.cancel": "job_cancel",
        }
        if entry.operation_id == "job.reconcile":
            return self._dispatch_job_reconcile(mapped, execution=execution)
        if entry.operation_id == "job.cancel" and mapped.get("force_stop") is True:
            return self._dispatch_job_cancel(mapped, execution=execution)
        if entry.operation_id == "job.cancel":
            # Canonical and nested (registry_call/operation_call) ordinary
            # cancel share this gate: the outer envelope project is the only
            # authority (a project_id in domain arguments was already refused
            # above for this operation), the 'host_control' grant for the
            # catalog HOST_CONTROL cancel effect is checked before any job
            # content is read or written, and the same authorized scope is
            # then carried down as the durable store binding check.
            cancel_project_id = execution.get("project_id")
            if not isinstance(cancel_project_id, str) or not cancel_project_id:
                raise ExecutionContractError(
                    "PROJECT_IDENTITY_REQUIRED",
                    "ordinary job.cancel requires outer execution.project_id",
                )
            self.project_authority.authorize_operation(cancel_project_id, "host_control")
            return self._control_read("job_cancel", mapped, scoped_project_id=cancel_project_id)
        if scoped_project_id is not None:
            return self._control_read(operation_map[entry.operation_id], mapped, scoped_project_id=scoped_project_id)
        return self._control_read(operation_map[entry.operation_id], mapped)

    def _dispatch_project_control(self, operation: str, arguments: dict[str, Any], execution: dict[str, Any], timeouts: dict[str, Any]) -> dict[str, Any]:
        """Run project CRUD on the durable store without entering the engine queue."""
        from . import _g2_registry

        if not self.backend.project_root_explicit:
            raise ExecutionContractError(
                "RUNTIME_CONFIGURATION_REQUIRED",
                "project actions require an explicit project_root or COMSOL_PROJECT_ROOT",
            )

        body = dict(arguments)
        outer = dict(execution)
        # Keep transport identity in the durable outer execution envelope.
        # Only project.create/contract_set/policy_set have a domain-level
        # idempotency_key in their accepted ProjectAuthority shapes; injecting
        # it into read-only project.inspect (or permissions/state_export)
        # turns a valid envelope into an unsupported domain argument.
        envelope_fields = ["project_id", "request_id"]
        if operation in {"project.create", "project.contract_set", "project.policy_set"}:
            envelope_fields.append("idempotency_key")
        if operation == "project.policy_set":
            envelope_fields.append("authorization_ref")
        for field in envelope_fields:
            if field not in outer:
                continue
            if field in body and body[field] != outer[field]:
                code = "IDEMPOTENCY_CONFLICT" if field == "idempotency_key" else "INVALID_REQUEST"
                raise ExecutionContractError(code, f"project {field} differs from the execution envelope")
            body.setdefault(field, outer[field])
        _g2_registry.validate_call(operation, body, allow_unbound_identity=True)
        request_id = outer.get("request_id") or body.get("request_id") or str(uuid4())
        key = outer.get("idempotency_key") or body.get("idempotency_key")
        if key is None:
            if operation in {"project.create", "project.contract_set", "project.policy_set"}:
                raise ExecutionContractError("INVALID_REQUEST", f"{operation} requires idempotency_key")
            key = str(uuid4())
        if not isinstance(request_id, str) or not request_id or not isinstance(key, str) or not key:
            raise ExecutionContractError("INVALID_REQUEST", "project request identifiers must be nonempty strings")
        if len(key) > 256:
            raise ExecutionContractError("INVALID_REQUEST", "idempotency_key exceeds the supported size")
        request_execution = {**outer, "request_id": request_id, "idempotency_key": key}
        digest = canonical_request_hash(
            operation, arguments, request_execution.get("model_ref"), request_execution.get("expected_revision"),
            session_id=request_execution.get("session_id"),
            **({"project_id": body["project_id"]} if isinstance(body.get("project_id"), str) else {}),
            queue_timeout_s=timeouts.get("queue_timeout_s"),
            execution_timeout_s=timeouts.get("execution_timeout_s"),
            no_progress_warning_s=timeouts.get("no_progress_warning_s"),
        )
        persisted_arguments = dict(arguments)
        persisted_execution = dict(request_execution)
        authorization_hashes = []
        for location, mapping in (("arguments", persisted_arguments), ("execution", persisted_execution)):
            raw_ref = mapping.pop("authorization_ref", None)
            mapping.pop("authorization_ref_sha256", None)
            if raw_ref is not None:
                if (not isinstance(raw_ref, str) or not raw_ref.strip() or len(raw_ref) > 512
                        or any(ord(char) < 32 for char in raw_ref)):
                    raise ExecutionContractError("AUTHORIZATION_REQUIRED", "project policy update requires a valid authorization reference")
                value = hashlib.sha256(raw_ref.encode("utf-8")).hexdigest()
                mapping["authorization_ref_sha256"] = value
                authorization_hashes.append((location, value))
        if authorization_hashes:
            auth_identity = "\0".join(f"{where}:{value}" for where, value in authorization_hashes)
            digest = hashlib.sha256(f"{digest}\0authorization_refs:{auth_identity}".encode("utf-8")).hexdigest()
            persisted_execution["authorization_ref_sha256"] = hashlib.sha256(
                "\0".join(value for _where, value in authorization_hashes).encode("ascii")
            ).hexdigest()
        persisted_execution.pop("authorization_ref", None)
        record, reused = self.store.begin(
            request_id=request_id,
            idempotency_key=key,
            request_hash=digest,
            operation=operation,
            metadata={"operation": operation, "arguments": persisted_arguments, "execution": persisted_execution},
            timeouts=timeouts,
        )
        if reused:
            return record["result"] if record["result"] is not None else self._pending(record)
        job_id = record["job_id"]
        self.store.update_job(job_id, "RUNNING", {"control_plane": True, "engine_dispatched": False})
        self.store.add_event(job_id, "RUNNING", {"operation_id": record["operation_id"], "engine_dispatched": False})
        try:
            result = self.project_authority.dispatch(operation, body)
            status = "SUCCEEDED" if result.get("success") is True else "FAILED"
        except ExecutionContractError as exc:
            result = self._exception(exc)
            status = "FAILED"
        except Exception as exc:
            self._log_exception()
            result = self._error("EXECUTION_STATE_UNKNOWN", "project request state could not be established", type=type(exc).__name__)
            status = "UNKNOWN"
        return self._finish(record, result, status)

    #: Project grants for the legacy effect spellings the daemon itself
    #: produces (``model.inspect`` refresh, legacy tool table).  Catalogue
    #: effects never use this table; they resolve through the trusted tables.
    _DAEMON_LEGACY_EFFECTS: dict[str, str] = {
        "INSPECT": "inspect", "PROJECT_WRITE": "project_write",
        "COMPUTE": "compute", "TRUSTED_CODE": "trusted_code",
        "HOST_CONTROL": "host_control",
    }

    @staticmethod
    def _permission_for_effect(effect: Any) -> str | None:
        """Project grant required for a server-classified effect.

        Every effect string reaching here was decided server-side: the action
        catalogue (``_g2_registry``/``_g3_ops.EFFECTS``), the reviewed
        public-API capability table, the legacy tool table, or this daemon's
        own ``model.inspect`` branch.  Catalogue effects are derived from
        ``_execution_contract._G3_CATALOG_EFFECTS`` — the same trusted table
        the ManagedBackend resolves for its own write ticket (its ``DYNAMIC``
        entry is the write class, so a dynamic G3 operation can never be
        admitted on an inspection-only grant) — and flattened to the project
        vocabulary by ``EFFECT_PERMISSIONS``.  A caller-declared lowercase
        ``dynamic`` marker stays unmapped exactly like
        ``permission_for_effect`` refuses it, and any effect absent from both
        tables still returns ``None`` so the caller refuses the request with
        ``PROJECT_SCOPE_UNSUPPORTED`` before any dispatch.
        """
        from ._execution_contract import EFFECT_PERMISSIONS, _G3_CATALOG_EFFECTS
        name = str(effect)
        if name == "dynamic":
            return None
        permission = EFFECT_PERMISSIONS.get(name)
        if permission is not None:
            return permission
        legacy = _G3_CATALOG_EFFECTS.get(name.upper())
        if legacy is not None:
            return EFFECT_PERMISSIONS.get(legacy)
        return ControlDaemon._DAEMON_LEGACY_EFFECTS.get(name.upper())

    def _require_t037_policy(self, operation: str, *, runtime_id: str | None = None) -> None:
        """Reject T037-bound work unless fresh native policy is fully verified."""
        profile = self._windows_t037_profile
        if profile is None:
            return
        from ._windows_t037 import (
            ERROR_POLICY_UNVERIFIED, PROFILE_SCHEMA_V2, PROFILE_SCHEMA_V3,
            PROFILE_SCHEMA_V4, WindowsT037Observer, WindowsT037ProfileV2,
        )
        profile_schema = getattr(profile, "wrapper_schema", None)
        if type(profile) is WindowsT037ProfileV2 and profile_schema == PROFILE_SCHEMA_V4:
            from ._windows_t037_qualification_run import require_live_c
            require_live_c(self, runtime_id=runtime_id, live=True)
            return
        from ._windows_policy_owner import new_policy_owner
        # One independent policy owner, never rebound to a launch/session.
        with self._session_connect_lock:
            held = self._t037_policy_observation_owner
            if held is not None:
                raise ExecutionContractError(ERROR_POLICY_UNVERIFIED,
                    "prior native policy observation still owns unresolved resources",
                    details={"policy_state":"UNVERIFIED", "reason_codes":["NATIVE_POLICY_OWNER_RECOVERY_REQUIRED"],
                             "dispatch_performed":False}, safe_retry=False)
            owner = None
            scope = None
            reasons = []
            state = "UNVERIFIED"
            try:
                observer = WindowsT037Observer()
                owner = new_policy_owner(self, observer)
                self._t037_policy_observation_owner = owner
                scope = owner.registry.scope()
                assessment = observer.assess_profile(profile, workspace_root=profile.workspace_root)
                reasons = list(assessment.reasons)
                state = assessment.state
            except ExecutionContractError as exc:
                reasons = [exc.code]
                state = "UNVERIFIED"
            except Exception as exc:
                reasons = [type(exc).__name__]
                state = "UNVERIFIED"
            finally:
                if owner is not None:
                    if scope is not None:
                        owner.registry.drain(scope)
                    if owner.registry.unresolved():
                        state = "UNVERIFIED"
                        reasons = [*reasons, "NATIVE_POLICY_OWNER_RECOVERY_REQUIRED"]
                    else:
                        owner.released = True
                        self._t037_policy_observation_owner = None
        if (type(profile) is not WindowsT037ProfileV2
                or profile_schema not in (PROFILE_SCHEMA_V2, PROFILE_SCHEMA_V3)):
            state = "UNVERIFIED"
            if not reasons:
                reasons = ["T037_PROFILE_SCHEMA_UNVERIFIED"]
        if state != "VERIFIED" or reasons:
            raise ExecutionContractError(
                ERROR_POLICY_UNVERIFIED,
                f"{operation} is refused because Windows T037 policy is not verified",
                stage="validation",
                details={"policy_state": "UNVERIFIED", "reason_codes": reasons[:32],
                         "dispatch_performed": False},
            )

    def _record_retained_native_child(self, record, key, owner):
        from ._windows_t037 import is_native_retained_child
        process = getattr(owner, "process", None) or getattr(owner, "_process", None)
        if not is_native_retained_child(process) or process._owner is not owner:
            return None
        metadata = {**process.ownership_observation(), "project_id": key[0], "session_id": key[1],
                    "operation_id": record["operation_id"], "job_id": record["job_id"]}
        self.store.add_event(record["job_id"], "NativeChildOwnershipUnknown", metadata)
        return metadata

    def _retire_retained_native_worker(self, record, lifecycle, key):
        from ._windows_t037 import is_native_suspended_child
        worker = self._session_worker_handles.get(key)
        process = getattr(worker, "_process", None)
        if not is_native_suspended_child(process) or process._owner is not worker:
            return None
        # A private never-resumed capability has never acquired an engine
        # endpoint/epoch. Its original HANDLE is the only cleanup authority.
        try:
            self._record_retained_native_child(record, key, worker)
            self.store.add_event(record["job_id"], "NativeChildCleanupIntent", {
                "project_id": key[0], "session_id": key[1], "pid": process.pid,
                "birth_filetime_100ns": process.birth_filetime_100ns,
                "never_resumed": True, "retire_worker": True})
            worker.close()
            if not process._closed or type(process.returncode) is not int:
                raise RuntimeError("native Worker terminal HANDLE observation unavailable")
            evidence = process.ownership_observation()
            self.store.add_event(record["job_id"], "NativeChildExitConfirmed", evidence)
            # A Server can share the factory Job; leave it to its own exact
            # owner if still retained, never close that Job through this child.
            if key not in self._session_server_handles:
                self._close_t037_session_factory(key)
            updated = self._updated_session_lifecycle(lifecycle, state="DISCONNECTED", client_state="RETIRED",
                worker_instance_id=lifecycle["worker_instance_id"], worker_epoch=lifecycle["worker_epoch"],
                server_instance_id=lifecycle["server_instance_id"])
            process._pending_resource_release_jobs.add(record["job_id"])
            resource_observation = {}
            result = self._finish(record, {"success": True, "data": {
                "project_id": key[0], "session_id": key[1], "state": "DISCONNECTED",
                "client_state": "RETIRED", "server_stopped": False,
                "native_child_exit_evidence": evidence}}, "SUCCEEDED",
                _native_lifecycle_transition=(updated, lifecycle["revision"]),
                _native_resource_release_observation=resource_observation)
            if not self._native_terminal_resources_complete(process, record["job_id"], resource_observation):
                worker._process = process
                return result
            self._session_worker_handles.pop(key, None)
            self._session_worker_child_identities.pop(key, None)
            return result
        except Exception as exc:
            # close may have confirmed exit before event/CAS delivery failed.
            # Retain the same live sealed wrapper for explicit terminal retry.
            if getattr(worker, "_process", None) is None:
                worker._process = process
            return self._finish(record, self._error("EXECUTION_STATE_UNKNOWN",
                "native Worker cleanup or durable delivery is incomplete",
                data={"session_id": key[1], "worker_handle_preserved": self._session_worker_handles.get(key) is worker,
                      "child_effect_possible": True, "engine_dispatched": False},
                execution_state_unknown=True, safe_retry=False, cause_type=type(exc).__name__), "UNKNOWN")

    def _stop_retained_native_server(self, record, lifecycle, key, handle, authorization_digest):
        from ._windows_t037 import is_native_suspended_child
        process = getattr(handle, "process", None)
        if (not is_native_suspended_child(process) or process._owner is not handle
                or getattr(handle, "suspended_launch_recovery", None) is not process
                or handle.runtime_id != lifecycle.get("runtime_id")):
            return None
        if key in self._session_worker_handles:
            return self._finish(record, self._error("WORKER_BINDING_UNKNOWN", "retained Worker must be resolved before native Server cleanup",
                data={"server_stopped": False}, safe_retry=False), "FAILED")
        try:
            self._record_retained_native_child(record, key, handle)
            self.store.add_event(record["job_id"], "NativeChildCleanupIntent", {
                "project_id": key[0], "session_id": key[1], "pid": process.pid,
                "birth_filetime_100ns": process.birth_filetime_100ns,
                "authorization_ref_sha256": authorization_digest, "never_resumed": True})
            if handle.retired and process._closed and type(process.returncode) is int:
                # Reuse only the live sealed wrapper's previously observed
                # terminal result after a durable event/CAS write failed.
                stopped = {"pid": process.pid, "birth_filetime_100ns": process.birth_filetime_100ns,
                           "never_resumed_native_child": True, "exit_confirmed": True,
                           "child_reaped": True, "returncode": process.returncode, "server_stopped": True}
            else:
                stopped = self.session_server_launcher.stop(handle)
            if (stopped.get("never_resumed_native_child") is not True or stopped.get("exit_confirmed") is not True
                    or stopped.get("child_reaped") is not True or stopped.get("pid") != process.pid):
                raise RuntimeError("native cleanup returned incomplete actual-handle exit evidence")
            self.store.add_event(record["job_id"], "NativeChildExitConfirmed", dict(stopped))
            self._close_t037_session_factory(key)
            updated = self._updated_session_lifecycle(lifecycle, state="STOPPED", client_state="DISCONNECTED",
                server_state="STOPPED", server_ownership="unknown", server_process_identity=None,
                worker_instance_id=None, worker_epoch=None, server_instance_id=None)
            process._pending_resource_release_jobs.add(record["job_id"])
            resource_observation = {}
            result = self._finish(record, {"success": True, "data": {"project_id": key[0], "session_id": key[1],
                "state": "STOPPED", "server_stopped": True, "native_child_exit_evidence": stopped}}, "SUCCEEDED",
                _native_lifecycle_transition=(updated, lifecycle["revision"]),
                _native_resource_release_observation=resource_observation)
            if not self._native_terminal_resources_complete(process, record["job_id"], resource_observation):
                return result
            self._session_server_handles.pop(key, None)
            return result
        except Exception as exc:
            return self._finish(record, self._error("EXECUTION_STATE_UNKNOWN", "native Server cleanup or durable state delivery is incomplete",
                data={"server_stopped": process._closed and type(process.returncode) is int,
                      "server_handle_preserved": key in self._session_server_handles,
                      "job_retained": key in self._session_t037_process_factories,
                      "native_cleanup_state": "EXIT_CONFIRMED" if process._closed and type(process.returncode) is int else "UNKNOWN"},
                execution_state_unknown=True, safe_retry=False, cause_type=type(exc).__name__), "UNKNOWN")

    def _retain_t037_scm_runtime(self, runtime):
        """Retain the actual ServiceMain object after listener RUNNING only."""
        from ._windows_t037_admission import _bind_daemon_runtime
        _bind_daemon_runtime(self, runtime)

    def _new_t037_session_factory(self, project_id: str, session_id: str):
        if self._windows_t037_profile is None:
            return None
        from ._windows_t037 import T037SessionProcessFactory
        key = (project_id, session_id)
        factory = self._session_t037_process_factories.get(key)
        if factory is None:
            factory = T037SessionProcessFactory(self._windows_t037_profile, session_id)
            # Register the original object before any native preflight. This
            # owner survives refusal, failed Store admission and caller GC.
            self._session_t037_process_factories[key] = factory
        if (getattr(self, "_windows_t037_scm_binding", None) is not None
                and getattr(factory, "_scm_binding", None) is None):
            from ._windows_t037_admission import _bind_session_factory
            _bind_session_factory(self, factory, key)
        return factory

    def _discard_empty_t037_session_factory(self, key: tuple[str, str]) -> None:
        """Unregister only a proven empty prebirth temporary owner, without retry."""
        from ._windows_t037 import T037SessionProcessFactory
        from ._windows_owned_resources import registry_for
        factory = self._session_t037_process_factories.get(key)
        if type(factory) is not T037SessionProcessFactory or factory._job is not None:
            return
        if registry_for(factory).unresolved():
            return
        api = factory._api
        if api is not None:
            if registry_for(api).unresolved() or any(getattr(api, field, None) for field in (
                "_retained_launch_cleanup", "_retained_parent_bindings",
                "_unclassified_create_handles", "_retained_children",
            )):
                return
        # With no Job/child/resource there is no native release to retry.
        factory.close()
        if self._session_t037_process_factories.get(key) is factory:
            self._session_t037_process_factories.pop(key)


    def _close_t037_session_factory(self, key: tuple[str, str]) -> None:
        factory = self._session_t037_process_factories.get(key)
        if factory is None:
            return
        close = getattr(factory, "close", None)
        if not callable(close):
            raise ExecutionContractError("T037_POLICY_UNVERIFIED", "T037 session factory has no exact Job close operation")
        close()
        self._session_t037_process_factories.pop(key, None)

    def _authorize_project_execution(self, operation: str, arguments: dict[str, Any], execution: dict[str, Any]) -> None:
        """Apply project policy to project-tagged work and exact ModelRefs."""
        from . import _g2_registry

        scoped_operation = operation
        if operation in {"registry_call", "operation_call"}:
            candidate = arguments.get("operation_id")
            if isinstance(candidate, str):
                scoped_operation = candidate
        project_id = execution.get("project_id")
        ref = execution.get("model_ref")
        if ref is not None and not isinstance(ref, Mapping):
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "execution.model_ref must be an object")
        binding = self.backend.model_project_binding(ref) if isinstance(ref, Mapping) else None
        if binding and binding["attribution"] == "PROJECT_BOUND":
            if project_id is None:
                raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "project-bound ModelRef requires execution.project_id")
            if project_id != binding["project_id"]:
                raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "execution.project_id differs from the ModelRef project binding")
        elif binding and project_id is not None and scoped_operation not in {"model.adopt", "model_adopt"}:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "UNATTRIBUTED ModelRef cannot be assigned by an operation")
        entry = _g2_registry.BY_ID.get(scoped_operation)
        effect = entry.effect if entry is not None else None
        if effect is None:
            try:
                from ._g3_ops import EFFECTS as g3_effects
                effect = g3_effects.get(scoped_operation)
            except Exception:
                effect = None
        if effect is None:
            effect = _g2_registry.LEGACY_TOOL_EFFECTS.get(scoped_operation)
        if scoped_operation in {"model_inspect", "model.inspect"}:
            scoped_arguments = (
                arguments.get("arguments", {})
                if operation in {"registry_call", "operation_call"}
                and isinstance(arguments.get("arguments"), Mapping)
                else arguments
            )
            refresh = scoped_arguments.get("refresh", False)
            if type(refresh) is not bool:
                raise ExecutionContractError("INVALID_REQUEST", "model_inspect refresh must be a boolean")
            # A normal bound-model inspection is read-only.  Refresh asks the
            # backend to reconcile its revision ledger against the live model,
            # so the project write grant must be checked before dispatch.
            effect = "project_write" if refresh else "inspect"
        if scoped_operation in {"api.invoke", "api_invoke"}:
            from ._g2_public_api import routed_arguments, provisional_effect
            effect = provisional_effect(routed_arguments(operation, arguments))
        # The catalogue marks these two manage operations DYNAMIC because
        # their top-level action selects read versus mutation. Resolve only
        # the exact operation and effective body here; registry wrappers keep
        # the body nested under ``arguments``. Missing or malformed bodies
        # retain the catalogue's fail-closed DYNAMIC effect.
        g3_aliases = {
            "material_group_manage": "material.group_manage",
            "physics_multiphysics_manage": "physics.multiphysics_manage",
        }
        g3_operation = g3_aliases.get(scoped_operation, scoped_operation)
        if g3_operation in {"material.group_manage", "physics.multiphysics_manage"}:
            effect_arguments = arguments
            if operation in {"registry_call", "operation_call"}:
                nested = arguments.get("arguments")
                effect_arguments = nested if isinstance(nested, Mapping) else {}
            try:
                from ._g3_ops import execution_effect
                effect = execution_effect(g3_operation, effect_arguments) or "DYNAMIC"
            except Exception:
                effect = "DYNAMIC"
        permission = self._permission_for_effect(effect)
        if permission == "trusted_code":
            self._require_t037_policy(scoped_operation)
        if project_id is None:
            return
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("INVALID_REQUEST", "execution.project_id must be a nonempty string")
        if scoped_operation in {"api.probe", "api_probe"}:
            from ._g2_checkpoint_ops import inner_permission
            probe_body = arguments["arguments"] if operation in {"registry_call", "operation_call"} else arguments
            self.project_authority.authorize_operation(project_id, inner_permission(probe_body))
        if permission is None:
            raise ExecutionContractError("PROJECT_SCOPE_UNSUPPORTED", "project-scoped operation has no enforced effect mapping")
        self.project_authority.authorize_operation(project_id, permission)

    def _validate_model_inspect_refresh_binding(
        self, operation: str, arguments: Mapping[str, Any], execution: Mapping[str, Any],
    ) -> None:
        """Reject refresh without a live, exact managed model binding before queue admission."""
        refresh = arguments.get("refresh", False)
        if type(refresh) is not bool:
            raise ExecutionContractError("INVALID_REQUEST", "model.inspect refresh must be a boolean")
        nested_identity = {"project_id", "session_id", "model_ref", "expected_revision",
                          "idempotency_key", "request_id"}
        if nested_identity.intersection(arguments):
            raise ExecutionContractError(
                "INVALID_REQUEST", "model.inspect identity belongs in the outer execution envelope",
            )
        if not refresh:
            return
        project_id = execution.get("project_id")
        session_id = execution.get("session_id")
        raw_ref = execution.get("model_ref")
        revision = execution.get("expected_revision")
        if not isinstance(project_id, str) or not project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_REQUIRED", "model.inspect refresh requires execution.project_id")
        if not isinstance(session_id, str) or not session_id:
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "model.inspect refresh requires execution.session_id")
        if not isinstance(raw_ref, dict):
            raise ExecutionContractError("MODEL_IDENTITY_REQUIRED", "model.inspect refresh requires an exact outer ModelRef")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ExecutionContractError("REVISION_CONFLICT", "model.inspect refresh requires a non-negative execution.expected_revision")
        from ._execution_contract import model_ref_from_mapping
        try:
            ref = model_ref_from_mapping(raw_ref)
        except (ExecutionContractError, TypeError, ValueError) as exc:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model.inspect refresh ModelRef is malformed") from exc
        if ref.session_id != session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model.inspect refresh ModelRef session differs from execution.session_id")
        context = self._execution_session_context(execution)
        if context is None:
            raise ExecutionContractError(
                "WORKER_BINDING_UNKNOWN", "model.inspect refresh requires the exact registered managed session; default Server fallback is refused",
            )
        if (context.project_id != project_id or context.session_id != session_id
                or context.backend is None or context.worker is None or context.service is None
                or context.backend.worker is not context.worker or context.backend.service is not context.service
                or context.worker_epoch != context.endpoint.worker_epoch
                or context.client_connected is not True or context.client_retired is not False):
            raise ExecutionContractError("WORKER_BINDING_MISMATCH", "model.inspect refresh session/Worker epoch binding is incomplete or stale")
        lifecycle = self.session_lifecycle.get(project_id, session_id)
        if (not isinstance(lifecycle, Mapping) or lifecycle.get("state") != "CONNECTED"
                or lifecycle.get("client_state") != "CONNECTED"
                or lifecycle.get("worker_instance_id") != context.worker_instance_id
                or lifecycle.get("worker_epoch") != context.worker_epoch):
            raise ExecutionContractError("WORKER_BINDING_MISMATCH", "model.inspect refresh lifecycle does not confirm this active Worker epoch")
        if context.service.ledger.session_id != session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "model.inspect refresh ledger session differs from execution.session_id")
        state = context.service.ledger._state_for(ref)
        if state.revision != revision:
            raise ExecutionContractError("REVISION_CONFLICT", "model.inspect refresh expected_revision is stale")
        binding = context.backend.model_project_binding(ref.as_dict())
        if binding.get("attribution") != "PROJECT_BOUND" or binding.get("project_id") != project_id:
            raise ExecutionContractError("PROJECT_IDENTITY_MISMATCH", "model.inspect refresh ModelRef is not bound to execution.project_id")

    def _dispatch_catalog_job_resume(self, inner_arguments: dict[str, Any], *, execution: dict[str, Any], timeouts: dict[str, Any]) -> dict[str, Any]:
        source_id = inner_arguments.get("job_id") if isinstance(inner_arguments, Mapping) else None
        source = self.store.job(source_id) if isinstance(source_id, str) else None
        if source is None:
            return self._dispatch_catalog_job_resume_impl(
                inner_arguments, execution=execution, timeouts=timeouts, session_context=None,
            )
        source_operation = self.store.get_operation(source.get("operation_id", ""))
        if source.get("status") != "FAILED" or not source_operation or source_operation.get("status") != "FAILED":
            # This rejection is fully decided by durable job state and must
            # remain responsive even if there is no Worker binding to resolve.
            return self._dispatch_catalog_job_resume_impl(
                inner_arguments, execution=execution, timeouts=timeouts, session_context=None,
            )
        try:
            session_context = self._resolve_job_runtime_context(source, execution)
            request_context = self._execution_session_context(execution)
            if request_context is not session_context:
                raise ExecutionContractError("WORKER_BINDING_MISMATCH", "resume execution does not select the source job's exact Worker context")
            from contextlib import nullcontext
            scope = use_session_context(session_context) if session_context is not None else nullcontext()
            with self._worker_observation_admission(), scope:
                return self._dispatch_catalog_job_resume_impl(
                    inner_arguments, execution=execution, timeouts=timeouts,
                    session_context=session_context,
                )
        except ExecutionContractError as exc:
            return self._exception(exc)

    def _dispatch_catalog_job_resume_impl(self, inner_arguments: dict[str, Any], *, execution: dict[str, Any], timeouts: dict[str, Any], session_context=None) -> dict[str, Any]:
        """Atomically claim and queue one trusted pre-run snapshot restart."""
        from . import _g2_registry
        from ._execution_contract import canonical_project_path, model_ref_from_mapping

        _g2_registry.validate_call("job.resume", inner_arguments)
        forbidden = {"session_id", "model_ref", "expected_revision", "idempotency_key", "request_id", "project_id"}
        present = sorted(forbidden.intersection(inner_arguments))
        if present:
            raise ExecutionContractError("INVALID_REQUEST", "job.resume identity belongs in execution: " + ", ".join(present))
        key = execution.get("idempotency_key")
        request_id = execution.get("request_id") or str(uuid4())
        if not isinstance(key, str) or not key:
            raise ExecutionContractError("INVALID_REQUEST", "job.resume requires execution.idempotency_key")

        source_id = inner_arguments["job_id"]
        source = self.store.job(source_id)
        if not source:
            raise ExecutionContractError("NODE_NOT_FOUND", "source job not found")
        source_operation = self.store.get_operation(source.get("operation_id", ""))
        if source.get("status") != "FAILED" or not source_operation or source_operation.get("status") != "FAILED":
            raise ExecutionContractError("RESUME_SOURCE_NOT_FAILED", "job.resume requires terminal FAILED job and operation states")
        contract = source.get("metadata", {}).get("resume_contract")
        required = {"schema_version", "source_job_id", "source_operation_id", "source_outer_operation",
                    "source_outer_request_hash", "source_model_ref", "source_revision", "source_fingerprint",
                    "source_external_event_counter", "source_model_readback", "original_arguments", "run_arguments", "checkpoint_id",
                    "checkpoint_sha256", "checkpoint_path", "checkpoint_restore_scope", "source_solution_tags", "file_resource_tags"}
        if not isinstance(contract, dict) or not required.issubset(contract):
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "source job has no complete backend-created reentry contract")
        source_op = source_operation or {}
        if (contract.get("schema_version") != 1 or contract.get("source_job_id") != source_id
                or contract.get("source_operation_id") != source.get("operation_id")
                or contract.get("source_outer_operation") != source_op.get("operation")
                or contract.get("source_outer_request_hash") != source_op.get("request_hash")):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "source job/operation does not match the trusted reentry contract")
        source_args = (source_op.get("metadata") or {}).get("arguments")
        if source_op.get("operation") in {"registry_call", "operation_call"} and isinstance(source_args, dict):
            if source_args.get("operation_id") != "study.run" or not isinstance(source_args.get("arguments"), dict):
                raise ExecutionContractError("RESUME_NOT_SUPPORTED", "source fallback request did not call study.run")
            source_args = source_args["arguments"]
        elif source_op.get("operation") != "study.run":
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "only direct or registry study.run jobs are reentrant")
        if source_args != contract.get("original_arguments"):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "source run arguments differ from the trusted contract")
        if source_args.get("recovery_policy") != {"mode": "restart_from_checkpoint"}:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "source study.run did not opt in to snapshot restart")
        replay_args = {name: value for name, value in source_args.items() if name != "recovery_policy"}
        if replay_args != contract.get("run_arguments"):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "replay arguments differ from the source request")
        source_readback = contract.get("source_model_readback")
        if (not isinstance(source_readback, dict) or not isinstance(source_readback.get("signature"), str)
                or len(source_readback["signature"]) != 64 or not isinstance(source_readback.get("state"), dict)):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "source model readback signature is malformed")
        if contract.get("source_solution_tags") != [] or contract.get("file_resource_tags") != []:
            raise ExecutionContractError("RESUME_NOT_SUPPORTED", "source model is outside the no-prior-solutions/no-file-resources allowlist")

        ref_value = execution.get("model_ref")
        if not isinstance(ref_value, dict):
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "job.resume requires execution.model_ref")
        ref = model_ref_from_mapping(ref_value)
        if ref.as_dict() != contract.get("source_model_ref") or execution.get("session_id") != ref.session_id:
            raise ExecutionContractError("MODEL_IDENTITY_MISMATCH", "resume session/ModelRef does not match the source job")
        if self.service is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "managed session is unavailable for resume")
        if not {"compute", "project_write"}.issubset(self.service.ledger.permissions):
            raise ExecutionContractError("PERMISSION_DENIED", "job.resume requires compute and project_write")
        state = self.service.ledger._state_for(ref)
        revision = execution.get("expected_revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision != state.revision:
            raise ExecutionContractError("REVISION_CONFLICT", "job.resume requires the current source model revision")
        authorization_ref = inner_arguments.get("authorization_ref")
        needs_auth = bool(state.dirty or state.revision != contract.get("source_revision")
                          or state.external_event_counter != state.observed_external_event_counter
                          or state.external_event_counter != contract.get("source_external_event_counter"))
        if needs_auth and (not isinstance(authorization_ref, str) or not authorization_ref.strip()):
            raise ExecutionContractError("REVISION_CONFLICT", "dirty or advanced source state requires authorization_ref")

        checkpoint_id = contract.get("checkpoint_id")
        if inner_arguments.get("checkpoint_id") not in (None, checkpoint_id):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "requested checkpoint is not bound to the source job")
        checkpoint = next((row for row in self.store.list_metadata("checkpoints")
                           if row.get("checkpoint_id") == checkpoint_id), None)
        binding = checkpoint.get("source_binding") if isinstance(checkpoint, dict) else None
        if (not isinstance(checkpoint, dict) or not isinstance(binding, dict)
                or checkpoint.get("sha256") != contract.get("checkpoint_sha256")
                or checkpoint.get("path") != contract.get("checkpoint_path")
                or checkpoint.get("resume_source_job_id") != source_id
                or checkpoint.get("resume_source_operation_id") != contract.get("source_operation_id")
                or checkpoint.get("resume_source_readback_signature") != source_readback.get("signature")
                or binding.get("model_ref") != ref.as_dict()
                or binding.get("revision") != contract.get("source_revision")
                or binding.get("fingerprint") != contract.get("source_fingerprint")
                or binding.get("external_event_counter") != contract.get("source_external_event_counter")
                or checkpoint.get("restore_scope") != contract.get("checkpoint_restore_scope")
                or checkpoint.get("restore_scope", {}).get("solution") != "included_by_COMSOL_save_unverified"):
            raise ExecutionContractError("CHECKPOINT_BINDING_MISMATCH", "checkpoint metadata is not the source job's trusted pre-run save")
        path = canonical_project_path(self.backend.project_root, checkpoint["path"])
        if not path.is_file():
            raise ExecutionContractError("ARTIFACT_MISSING", "trusted pre-run checkpoint file is unavailable")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != contract.get("checkpoint_sha256"):
            raise ExecutionContractError("ARTIFACT_MISSING", "trusted pre-run checkpoint SHA-256 mismatch")

        events = []
        while True:
            page = self.store.events(source_id, offset=len(events), limit=1000)
            events.extend(page)
            if len(page) < 1000:
                break
        request_ids = list(dict.fromkeys(row.get("metadata", {}).get("request_id") for row in events
            if row.get("event") == "worker_request" and row.get("metadata", {}).get("phase") == "submitted"
            and row.get("metadata", {}).get("request_id")))
        observed = {row.get("metadata", {}).get("request_id"): row.get("metadata", {}).get("status")
            for row in events if row.get("event") == "worker_request"
            and row.get("metadata", {}).get("phase") == "observed"
            and row.get("metadata", {}).get("status") in {"SUCCEEDED", "FAILED"}}
        if not request_ids:
            raise ExecutionContractError("JOB_NOT_QUIESCENT", "source job has no durable Worker request history")
        if self.worker is None:
            raise ExecutionContractError("ENGINE_UNRESPONSIVE", "connect to the existing Worker before resume")
        observations = []
        for identifier in request_ids:
            status = observed.get(identifier)
            if status is None:
                try:
                    reply = self.session_scheduler.submit(
                        session_context, lambda request_id: self.worker.status(request_id), identifier,
                    ).result()
                    status = reply.get("status") if isinstance(reply, dict) else None
                except Exception:
                    status = None
                self.store.add_event(source_id, "ResumeQuiescenceObserved", {
                    "request_id": identifier, "status": status if isinstance(status, str) else "UNKNOWN",
                    "source": "worker_status_readback",
                })
            observations.append({"request_id": identifier, "status": status})
        if any(row["status"] not in {"SUCCEEDED", "FAILED"} for row in observations):
            raise ExecutionContractError("JOB_NOT_QUIESCENT", "source job has RUNNING, QUEUED or unobserved Worker requests")

        request_hash = canonical_request_hash("job.resume", inner_arguments, ref, revision,
            session_id=execution.get("session_id"), project_id=execution.get("project_id"))
        child_execution = {"session_id": ref.session_id, "model_ref": ref.as_dict(),
                           "expected_revision": revision, "idempotency_key": key, "request_id": request_id}
        if isinstance(execution.get("project_id"), str):
            child_execution["project_id"] = execution["project_id"]
        authorization_hash = hashlib.sha256(authorization_ref.encode("utf-8")).hexdigest() \
            if isinstance(authorization_ref, str) and authorization_ref else None
        metadata = {"operation": "study.run", "arguments": replay_args, "execution": child_execution,
                    "resume": {"source_job_id": source_id, "checkpoint_id": checkpoint_id,
                               "restart_mode": "restart_from_checkpoint",
                               "authorization_ref_present": authorization_hash is not None,
                               "authorization_ref_sha256": authorization_hash}}
        runtime_binding = self._runtime_binding_for_request(session_context, child_execution)
        if runtime_binding is not None:
            metadata["runtime_binding"] = runtime_binding
        resume_metadata = {"source_job_id": source_id, "source_operation_id": source.get("operation_id"),
                           "resume_contract": contract,
                           "authorization_ref_present": bool(isinstance(authorization_ref, str) and authorization_ref.strip()),
                           "authorization_ref_sha256": authorization_hash}
        record, reused = self.store.begin_resume(source_job_id=source_id, request_id=request_id,
            idempotency_key=key, request_hash=request_hash, metadata=metadata, timeouts=timeouts)
        if reused:
            return record["result"] if record.get("result") is not None else self._pending(
                record, source_job_id=source_id, restart_mode="restart_from_checkpoint")
        self.store.add_event(record["job_id"], "ResumeContinuationQueued", {
            "source_job_id": source_id, "checkpoint_id": checkpoint_id,
            "restart_mode": "restart_from_checkpoint"})
        submitted = time.monotonic()
        try:
            future = self.session_scheduler.submit(
                session_context, self._execute, record, "study.run", replay_args,
                child_execution, timeouts, submitted, resume_context=resume_metadata,
            )
        except Exception as exc:
            result = self._error("RESUME_QUEUE_FAILED", "resume continuation could not enter the serial Worker queue",
                data={"source_job_id": source_id, "engine_dispatched": False}, cause_type=type(exc).__name__)
            return self._finish(record, result, "FAILED")
        try:
            return future.result(timeout=timeouts["rpc_timeout_s"])
        except FutureTimeout:
            return self._pending(record, rpc_wait_expired=True, source_job_id=source_id,
                                 restart_mode="restart_from_checkpoint")

    @staticmethod
    def _page_cursor_offset(cursor: Any, label: str) -> int:
        """Decode the documented decimal, zero-based page cursor."""
        if not isinstance(cursor, str) or re.fullmatch(r"(?:0|[1-9][0-9]*)", cursor) is None:
            raise ExecutionContractError("INVALID_REQUEST", f"{label} must be a decimal non-negative offset string")
        return int(cursor)

    def _attach_confirmed_project_id(self, result, request_execution):
        """Fill a missing reply project id only from the exact stored ModelRef binding.

        Some legacy-backed operations return the managed ExecutionService metadata,
        which contains a ModelRef but does not know the enclosing project scope.
        Preserve explicit reply claims and unscoped legacy behavior; this only adds
        the request project id when the exact returned ref is already bound to it.
        """
        if result.get("success") is not True:
            return
        requested_project = request_execution.get("project_id")
        requested_session = request_execution.get("session_id")
        reply_execution = result.get("execution")
        if (not isinstance(requested_project, str) or not requested_project
                or not isinstance(requested_session, str) or not requested_session
                or not isinstance(reply_execution, Mapping)
                or "project_id" in reply_execution):
            return
        raw_ref = reply_execution.get("model_ref")
        if not isinstance(raw_ref, Mapping) or reply_execution.get("session_id") != requested_session:
            return
        try:
            from ._execution_contract import model_ref_from_mapping

            reply_ref = model_ref_from_mapping(dict(raw_ref)).as_dict()
            if reply_ref["session_id"] != requested_session:
                return
            requested_ref = request_execution.get("model_ref")
            if requested_ref is not None:
                if not isinstance(requested_ref, Mapping):
                    return
                if model_ref_from_mapping(dict(requested_ref)).as_dict() != reply_ref:
                    return
            binding = self.backend.model_project_binding(reply_ref)
        except (ExecutionContractError, KeyError, TypeError, ValueError):
            return
        if (isinstance(binding, Mapping)
                and binding.get("attribution") == "PROJECT_BOUND"
                and binding.get("project_id") == requested_project):
            result["execution"] = {**reply_execution, "project_id": requested_project}

    def _execute(self, record, operation, arguments, execution, timeouts, submitted, *, resume_context=None):
        job_id, operation_id = record["job_id"], record["operation_id"]
        current_job = self.store.job(job_id)
        if current_job and current_job["status"] == "CANCELLED":
            return current_job.get("result") or self._error(
                "OPERATION_CANCELLED",
                "request was cancelled while queued",
                data={"status": "CANCELLED", "engine_dispatched": False},
                safe_retry=True,
            )
        now = time.monotonic()
        if timeouts["queue_timeout_s"] is not None and now - submitted > timeouts["queue_timeout_s"]:
            return self._finish(record, self._error("QUEUE_TIMEOUT", "request expired before engine dispatch", data={"status": "NOT_EXECUTED"}, safe_retry=True), "EXPIRED")
        unresolved = [job for job in self.store.unresolved_jobs()
                      if job["job_id"] != job_id
                      and job["status"] in {"UNKNOWN", "RECONCILING"}
                      and not self._job_quiescence_proven(job)]
        conflicting = [job for job in unresolved
                       if self._unknown_job_conflicts_with_execution(job, execution)]
        if conflicting:
            return self._finish(record, self._error("EXECUTION_STATE_UNKNOWN", "reconcile unfinished engine work before new operations"), "FAILED")
        disk_admission_required = False
        memory_admission_required = False
        resource_reservation_attempted = False
        pre_dispatch_resource_reserved = False
        disk_coordinator = self._disk_resource_coordinator
        memory_coordinator = self._memory_resource_coordinator
        disk_operation = operation
        if operation in {"registry_call", "operation_call"}:
            candidate = arguments.get("operation_id")
            if isinstance(candidate, str):
                disk_operation = candidate
        if disk_coordinator is not None or memory_coordinator is not None:
            try:
                if disk_coordinator is not None:
                    disk_admission_required = disk_coordinator.requires_reservation(
                        project_id=execution.get("project_id"), operation_id=disk_operation,
                    )
                if memory_coordinator is not None:
                    memory_admission_required = memory_coordinator.requires_reservation(
                        project_id=execution.get("project_id"), operation_id=disk_operation,
                    )
                if disk_admission_required or memory_admission_required:
                    # Recheck mutable project permission immediately before
                    # the durable reservations, still before RUNNING/Worker.send.
                    self._authorize_project_execution(operation, arguments, execution)
                memory_prepared = (memory_coordinator.prepare_queued_job(job_id)
                                   if memory_admission_required else None)
                disk_admission = None
                memory_admission = None
                if disk_admission_required:
                    callback = None
                    if memory_admission_required:
                        callback = lambda: memory_coordinator.reserve_prepared_in_transaction(
                            job_id, memory_prepared,
                        )
                    resource_reservation_attempted = True
                    disk_admission = disk_coordinator.reserve_queued_job(
                        job_id, transactional_admission=callback,
                    )
                    pre_dispatch_resource_reserved = True
                    memory_admission = disk_admission.pop("additional_admission", None)
                elif memory_admission_required:
                    resource_reservation_attempted = True
                    memory_admission = memory_coordinator.reserve_queued_job(
                        job_id, prepared=memory_prepared,
                    )
                    pre_dispatch_resource_reserved = True
                if disk_admission_required:
                    self.store.add_event(job_id, "W26DiskAdmission", {
                        "status": "RESERVED",
                        "operation_id": disk_admission["operation_id"],
                        "reservation_id": disk_admission["reservation_id"],
                        "requested_bytes": disk_admission["requested_bytes"],
                        "trusted_estimate_bytes": disk_admission["trusted_estimate_bytes"],
                        "disk_resource_profile_id": disk_admission["disk_resource_profile_id"],
                        "profile_sha256": disk_admission["disk_resource_profile_sha256"],
                        "host_id": disk_admission["host_id"], "storage_id": disk_admission["storage_id"],
                        "enforcement": disk_admission["enforcement"],
                        "evidence_classification": disk_admission["evidence_classification"],
                        "engine_dispatched": False,
                    })
                if memory_admission_required:
                    self.store.add_event(job_id, "W26MemoryAdmission", {
                        "status": "RESERVED",
                        "operation_id": memory_admission["operation_id"],
                        "reservation_id": memory_admission["reservation_id"],
                        "requested_bytes": memory_admission["requested_bytes"],
                        "trusted_estimate_bytes": memory_admission["trusted_estimate_bytes"],
                        "memory_resource_profile_id": memory_admission["memory_resource_profile_id"],
                        "profile_sha256": memory_admission["memory_resource_profile_sha256"],
                        "host_id": memory_admission["host_id"], "boot_id": memory_admission["boot_id"],
                        "available_bytes": memory_admission["available_bytes"],
                        "evidence_classification": memory_admission["evidence_classification"],
                        "hard_cap_state": memory_admission["hard_cap_state"],
                        "engine_dispatched": False,
                    })
            except ExecutionContractError as exc:
                if (resource_reservation_attempted and not pre_dispatch_resource_reserved
                        and getattr(exc, "resource_reservation_outcome", None)
                        is not ResourceReservationOutcome.NOT_COMMITTED):
                    return self._finish(record, self._error(
                        "RESOURCE_ADMISSION_STATE_UNKNOWN",
                        "resource reservation state could not be established before engine dispatch",
                        data={"engine_dispatched": False, "resource_admission": "UNKNOWN",
                              "cause_type": type(exc).__name__},
                        execution_state_unknown=True, safe_retry=False,
                    ), "UNKNOWN")
                refusal = self._exception(exc)
                refusal.setdefault("data", {}).update({
                    "engine_dispatched": False,
                    "resource_admission": "REFUSED",
                })
                return self._finish(record, refusal, "FAILED",
                                    _pre_dispatch_resource_reserved=pre_dispatch_resource_reserved)
            except Exception as exc:
                try:
                    self._log_exception()
                except Exception:
                    pass
                return self._finish(record, self._error(
                    "RESOURCE_ADMISSION_STATE_UNKNOWN",
                    "resource reservation state could not be established before engine dispatch",
                    data={"engine_dispatched": False, "resource_admission": "UNKNOWN",
                          "cause_type": type(exc).__name__},
                    execution_state_unknown=True, safe_retry=False,
                ), "UNKNOWN",
                    _pre_dispatch_resource_reserved=pre_dispatch_resource_reserved)

        resource_admission_required = disk_admission_required or memory_admission_required

        running_metadata = {"queue_wait_s": now - submitted, "engine_started_at": time.time()}
        if resource_admission_required:
            try:
                transitioned, current_status, current_job = self.store.transition_status(
                    job_id, expected_statuses="QUEUED", new_status="RUNNING",
                    metadata=running_metadata, event_name="RUNNING",
                    event_meta={"operation_id": operation_id, "at": time.time(),
                                "disk_reservation_precedes_worker": disk_admission_required,
                                "memory_reservation_precedes_worker": memory_admission_required},
                )
            except Exception as exc:
                # This transaction is before backend.invoke and includes the
                # RUNNING trace row. Only _finish may establish a terminal
                # result; a competing cancel remains authoritative.
                return self._finish(record, self._error(
                    "PRE_DISPATCH_STATE_WRITE_FAILED",
                    "RUNNING state/trace persistence failed before engine dispatch",
                    data={"failed_step": "running_status_and_event_transition",
                          "engine_dispatched": False, "cause_type": type(exc).__name__},
                    safe_retry=False,
                ), "FAILED",
                    _pre_dispatch_resource_reserved=pre_dispatch_resource_reserved)
            if not transitioned:
                if current_status in {"CANCELLED", "FAILED", "EXPIRED", "LOST", "SUCCEEDED"}:
                    self._release_terminal_resource_reservations(job_id)
                    return ((current_job or {}).get("result") or self._error(
                        "OPERATION_CANCELLED", "request reached a terminal state before disk-admitted dispatch",
                        data={"status": current_status, "engine_dispatched": False}, safe_retry=True,
                    ))
                return self._finish(record, self._error(
                    "RESOURCE_ADMISSION_STATE_UNKNOWN",
                    "queued disk-admitted job changed before the RUNNING fence",
                    data={"observed_status": current_status, "engine_dispatched": False},
                    execution_state_unknown=True, safe_retry=False,
                ), "UNKNOWN",
                    _pre_dispatch_resource_reserved=pre_dispatch_resource_reserved)
        else:
            try:
                self.store.update_job(job_id, "RUNNING", running_metadata)
            except Exception as exc:
                return self._finish(record, self._error(
                    "PRE_DISPATCH_STATE_WRITE_FAILED",
                    "RUNNING state could not be persisted before engine dispatch",
                    data={"failed_step": "running_status_write", "engine_dispatched": False,
                          "cause_type": type(exc).__name__},
                    safe_retry=False,
                ), "FAILED")
        current_job = self.store.job(job_id)
        if current_job and current_job["status"] == "CANCELLED":
            if resource_admission_required:
                self._release_terminal_resource_reservations(job_id)
            return current_job.get("result") or self._error(
                "OPERATION_CANCELLED",
                "request was cancelled before engine execution",
                data={"status": "CANCELLED", "engine_dispatched": False},
                safe_retry=True,
            )
        if not resource_admission_required:
            try:
                self.store.add_event(job_id, "RUNNING", {"operation_id": operation_id, "at": time.time()})
            except Exception as exc:
                # backend.invoke has not started, so this trace failure is a
                # known pre-dispatch control-plane failure. Keep retry disabled.
                return self._finish(record, self._error(
                    "PRE_DISPATCH_TRACE_WRITE_FAILED",
                    "RUNNING trace event could not be persisted before engine dispatch",
                    data={"event": "RUNNING", "engine_dispatched": False,
                          "cause_type": type(exc).__name__},
                    safe_retry=False,
                ), "FAILED")
        with self.lock:
            self.running[job_id] = {"started": now, "last_event": now, "timeouts": timeouts, "execution_warned": False, "progress_warned": False}
        worker_event_phases = {
            "binding_refused", "submitted", "unknown", "unresponsive", "observed", "status_observed",
        }
        artifact_receipt_sequence = 0
        artifact_receipt_previous = ""
        artifact_release_unconfirmed = False
        def worker_event(event):
            # Synchronous submission events commit before a Java request is sent.
            nonlocal artifact_receipt_sequence, artifact_receipt_previous, artifact_release_unconfirmed
            from ._managed_backend import _ArtifactLocalStage
            if type(event) is _ArtifactLocalStage and disk_operation == "artifact.register":
                try:
                    source = self.store.job(job_id)
                    metadata = source.get("metadata", {}) if isinstance(source, Mapping) else {}
                    receipt = {
                        "schema_version": 1, "source_job_id": job_id,
                        "source_operation_id": operation_id, "request_hash": record["request_hash"],
                        "outer_operation": operation,
                        "logical_operation": "artifact.register", "project_id": execution.get("project_id"),
                        "session_id": execution.get("session_id"),
                        "runtime_binding": metadata.get("runtime_binding"),
                        "code_identity": LOADED_CODE_IDENTITY,
                        "attestor_epoch": self._artifact_receipt_epoch,
                        "sequence": artifact_receipt_sequence + 1,
                        "previous_mac": artifact_receipt_previous,
                        "stage": event.stage, **event.facts,
                    }
                    receipt["receipt_mac"] = self._artifact_attestation(receipt)
                    self.store.add_event(job_id, "ArtifactRegisterLocalStage", receipt)
                    artifact_receipt_sequence += 1
                    artifact_receipt_previous = receipt["receipt_mac"]
                    if event.stage == "ROOT_RELEASE_UNCONFIRMED":
                        artifact_release_unconfirmed = True
                except Exception:
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN", "artifact local-stage trace write failed",
                        safe_retry=False, details={"failure_class": "TRACE_WRITE_FAILURE"},
                    ) from None
                return
            safe_phase = "unrecognized"
            try:
                safe_event = dict(event) if isinstance(event, Mapping) else {}
                phase = safe_event.get("phase")
                safe_phase = (phase if type(phase) is str and phase in worker_event_phases
                              else "unrecognized")
                safe_event["phase"] = safe_phase
                self.store.add_event(job_id, "worker_request", safe_event)
            except Exception:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "worker request trace write failed; operation state remains UNKNOWN",
                    safe_retry=False,
                    details={"failure_class": "TRACE_WRITE_FAILURE",
                             "cause_code": "WORKER_TRACE_WRITE_FAILED",
                             "event": "worker_request", "phase": safe_phase},
                ) from None
            with self.lock:
                if job_id in self.running:
                    self.running[job_id]["last_event"] = time.monotonic()
        try:
            project_id = execution.get("project_id")
            if project_id is not None:
                # Project policy is control-plane state and may be narrowed
                # while this job is waiting in the serial engine queue. Check
                # again at the dispatch boundary so queued work cannot rely on
                # an admission-time grant that has since been revoked.
                self._authorize_project_execution(operation, arguments, execution)
                timeouts = self.project_authority.apply_timeout_caps(project_id, timeouts)
                project_record = self.project_authority.get_project(project_id)
                workspace_binding = self.project_authority.bind_project_workspace(project_record)
                project_scope = self.backend.project_root_scope(workspace_binding, project_id=project_id)
            else:
                from contextlib import nullcontext
                project_scope = nullcontext()
            with project_scope:
                self._desktop_before_model_dispatch(operation, execution, arguments)
                if resume_context is None:
                    result = self.backend.invoke(operation, arguments, execution, operation_id, worker_event)
                else:
                    result = self.backend.resume_study_run(
                        resume_context, arguments, execution, operation_id, worker_event,
                    )
            if not isinstance(result, dict) or type(result.get("success")) is not bool:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "backend returned an invalid execution envelope")
            self._attach_confirmed_project_id(result, execution)
            detail = result.get("data") if isinstance(result.get("data"), dict) else {}
            error = result.get("error") if isinstance(result.get("error"), dict) else {}
            unknown = bool(
                result.get("execution_state_unknown")
                or result.get("cleanup_failed")
                or detail.get("execution_state_unknown")
                or detail.get("cleanup_failed")
                or error.get("code") in {"EXECUTION_STATE_UNKNOWN", "UNKNOWN"}
            )
            status = "UNKNOWN" if unknown else ("SUCCEEDED" if result["success"] else "FAILED")
            if unknown:
                # Some typed domain adapters report ambiguity in their
                # `data.execution_state_unknown` receipt while supplying a
                # concise error without the retry bit. Once the durable outer
                # job is UNKNOWN, make the public retry contract explicit
                # without replacing the domain's primary code or message.
                # A declared safe_retry=True must not survive onto this outer
                # UNKNOWN envelope either: pin the retry bit on a copy of the
                # published error mapping so the adapter's own mapping and any
                # nested diagnostic records stay untouched.
                result["execution_state_unknown"] = True
                published_error = result.get("error")
                if isinstance(published_error, dict) and published_error.get("safe_retry") is not False:
                    pinned_error = dict(published_error)
                    pinned_error["safe_retry"] = False
                    result["error"] = pinned_error
            if result.get("execution", {}).get("dirty"):
                # A completed callback with a dirty model is a failed operation;
                # explicit model reconciliation is still required for next writes.
                result.setdefault("data", {})["requires_model_reconciliation"] = True
        except ExecutionContractError as exc:
            result = self._exception(exc)
            from ._execution_service import exception_execution_evidence
            bound_execution = exception_execution_evidence(exc, self.backend.service, execution.get("model_ref"))
            if bound_execution is not None:
                result["execution"] = bound_execution
            if exc.code == "EXECUTION_STATE_UNKNOWN":
                status = "UNKNOWN"
                if exc.details.get("failure_class") == "TRACE_WRITE_FAILURE":
                    result["execution_state_unknown"] = True
                # The exception object keeps its own declared safe_retry claim
                # as evidence, but once this job is decided UNKNOWN the outer
                # published error must not advertise retry. Pin it on a copy
                # so the freshly published as_dict() mapping's nested details
                # are not overwritten.
                published_error = result.get("error")
                if isinstance(published_error, dict) and published_error.get("safe_retry") is not False:
                    pinned_error = dict(published_error)
                    pinned_error["safe_retry"] = False
                    result["error"] = pinned_error
            elif (exc.code == "SAVED_STATE_UNKNOWN"
                  and exc.stage == "post_dispatch"
                  and exc.safe_retry is False):
                status = "UNKNOWN"
                result["execution_state_unknown"] = True
            elif exc.code == "ENGINE_UNRESPONSIVE":
                # A transport failure before the callback was dispatched leaves no
                # engine work to reconcile: report it as a retryable failure
                # instead of an unknown job that blocks every later operation.
                status = "FAILED" if exc.safe_retry else "UNKNOWN"
            else:
                status = "FAILED"
        except Exception as exc:
            result = self._error("EXECUTION_STATE_UNKNOWN", "backend execution failed; inspect worker evidence", type=type(exc).__name__)
            try:
                self._log_exception()
            except Exception as log_exc:
                # A second fault while logging the backend failure must not
                # mask the UNKNOWN verdict or leak past _finish.  Only the
                # logger exception type is recorded; durability of the log
                # write is NOT confirmed either way.
                result["data"]["diagnostics"] = {
                    "log_attempt": "FAILED",
                    "cause_type": type(log_exc).__name__,
                    "diagnostic_durable": False,
                }
            status = "UNKNOWN"
        except BaseException as exc:
            if artifact_release_unconfirmed:
                # Retain the conservative job and recovery gates before the
                # original interruption leaves this dispatch path.
                unknown = ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", "artifact registration project-root release is unconfirmed",
                    details={"engine_dispatched": False, "cleanup_status": "UNCONFIRMED"},
                    stage="post_dispatch",
                )
                try:
                    self._finish(record, self._exception(unknown), "UNKNOWN")
                except BaseException as finish_exc:
                    if hasattr(exc, "add_note"):
                        exc.add_note(f"Could not record interrupted job state: {type(finish_exc).__name__}")
            raise
        finally:
            with self.lock:
                self.running.pop(job_id, None)
        return self._finish(record, result, status)

    def _finish(self, record, result, status, *, _native_lifecycle_transition=None,
                _native_resource_release_observation=None,
                _pre_dispatch_resource_reserved=False):
        execution = result.setdefault("execution", {})
        identity_keys = ("request_id", "operation_id", "request_hash", "idempotency_key", "job_id")
        execution.update({key: record[key] for key in identity_keys})

        def execution_identity():
            return {key: record[key] for key in identity_keys}

        def read_authoritative_terminal(expected_status=None):
            try:
                with self.store.lock:
                    if self.store.db.in_transaction:
                        return None, None, "transaction_open", None, None
                    operation = self.store.get_operation(record["operation_id"])
                    job = self.store.job(record["job_id"])
            except Exception as read_exc:
                log_error_type = None
                try:
                    self._log_exception()
                except Exception as log_exc:
                    log_error_type = type(log_exc).__name__
                return None, None, "readback_failed", type(read_exc).__name__, log_error_type

            if (not isinstance(operation, dict) or not isinstance(job, dict)
                    or operation.get("operation_id") != record["operation_id"]
                    or job.get("job_id") != record["job_id"]
                    or job.get("operation_id") != record["operation_id"]
                    or not isinstance(job.get("operation"), dict)
                    or job["operation"].get("operation_id") != record["operation_id"]
                    or any(operation.get(key) != record[key]
                           for key in ("request_id", "operation_id", "request_hash", "idempotency_key"))):
                return None, None, "identity_mismatch", None, None

            authoritative_status = operation.get("status")
            if (authoritative_status not in TERMINAL
                    or job.get("status") != authoritative_status
                    or (expected_status is not None and authoritative_status != expected_status)):
                return None, authoritative_status, "status_unresolved", None, None

            authoritative_result = operation.get("result")
            if not isinstance(authoritative_result, dict):
                return None, authoritative_status, "result_unavailable", None, None
            stored_execution = authoritative_result.get("execution")
            if (job.get("result") != authoritative_result
                    or not isinstance(stored_execution, dict)
                    or any(stored_execution.get(key) != record[key]
                           for key in ("operation_id", "job_id"))
                    or any(key in stored_execution and stored_execution[key] != record[key]
                           for key in ("request_id", "request_hash", "idempotency_key"))):
                return None, authoritative_status, "result_identity_mismatch", None, None
            return authoritative_result, authoritative_status, None, None, None

        def add_response_warning(target, *, failed_steps, authoritative_status,
                                 store_error_type=None, readback_error_type=None,
                                 log_error_types=(), event_error_type=None,
                                 warning_code="LATE_RESULT_TRACE_WRITE_FAILED"):
            target.setdefault("execution", {}).update(execution_identity())
            warning = {
                "code": warning_code,
                "failed_steps": failed_steps,
                "diagnostic_durable": False,
                "durability_scope": "response_only",
                "authoritative_status": authoritative_status,
                "log_attempt": "FAILED" if log_error_types else "SUCCEEDED",
            }
            if store_error_type is not None:
                warning["store_error_type"] = store_error_type
            if readback_error_type is not None:
                warning["readback_error_type"] = readback_error_type
            if event_error_type is not None:
                warning["event_error_type"] = event_error_type
            if log_error_types:
                warning["log_error_type"] = log_error_types[-1]
            target["execution"]["late_result_warning"] = warning
            return target

        def pre_dispatch_resource_release(issue, stored_status):
            if not _pre_dispatch_resource_reserved:
                return None
            if issue in (None, "result_unavailable") and stored_status in TERMINAL:
                observation = self._release_terminal_resource_reservations(record["job_id"])
            else:
                observation = {"state": "NOT_ATTEMPTED",
                               "reservation_state": "UNCONFIRMED"}
            return {"durability_scope": "response_only", **observation}

        def attach_pre_dispatch_resource_release(target, observation):
            if observation is not None:
                target.setdefault("execution", {})[
                    "pre_dispatch_resource_release_observation"
                ] = observation
            return target

        if _native_lifecycle_transition is None:
            try:
                accepted, authoritative_status = self.store.finish(
                    record["operation_id"], status=status, result=result)
            except sqlite3.Error as finish_exc:
                log_error_types = []
                try:
                    self._log_exception()
                except Exception as log_exc:
                    log_error_types.append(type(log_exc).__name__)
                authoritative_result, stored_status, issue, read_error_type, read_log_error_type = (
                    read_authoritative_terminal())
                if read_log_error_type is not None:
                    log_error_types.append(read_log_error_type)
                failed_steps = ["operation_store_finish"]
                if issue not in (None, "result_unavailable"):
                    failed_steps.append("authoritative_readback")
                if log_error_types:
                    failed_steps.append("control_errors_log_write")
                if issue == "result_unavailable":
                    response = self._error(
                        "AUTHORITATIVE_RESULT_UNAVAILABLE",
                        "terminal operation has no persisted result; the rejected late result was not returned",
                        data={"status": stored_status, "authoritative_result_available": False},
                    )
                elif issue is None:
                    response = authoritative_result
                else:
                    response = self._error(
                        "EXECUTION_STATE_UNKNOWN",
                        "finish storage failed and the committed operation/job terminal result could not be verified",
                        safe_retry=False,
                        data={"status": "UNKNOWN", "observed_operation_status": stored_status,
                              "authoritative_result_available": False},
                    )
                resource_observation = pre_dispatch_resource_release(issue, stored_status)
                return add_response_warning(
                    attach_pre_dispatch_resource_release(response, resource_observation),
                    failed_steps=failed_steps,
                    authoritative_status=(stored_status if issue in (None, "result_unavailable")
                                           else "UNKNOWN"),
                    store_error_type=type(finish_exc).__name__,
                    readback_error_type=read_error_type,
                    log_error_types=log_error_types,
                    warning_code="LATE_RESULT_FINISH_STORAGE_FAILED",
                )
        else:
            proposed, revision = _native_lifecycle_transition
            accepted, authoritative_status = self.session_lifecycle.save(proposed, expected_revision=revision,
                _finish_operation=(record["operation_id"], status, result))
        if not accepted:
            # D03 rejects the candidate. Re-read both rows after the transaction
            # closes; a job result alone does not prove the operation/job binding.
            authoritative_result, stored_status, issue, read_error_type, read_log_error_type = (
                read_authoritative_terminal(expected_status=authoritative_status))
            resource_observation = pre_dispatch_resource_release(issue, stored_status)
            if issue == "result_unavailable":
                authoritative_result = self._error(
                    "AUTHORITATIVE_RESULT_UNAVAILABLE",
                    "terminal operation has no persisted result; the rejected late result was not returned",
                    data={"status": stored_status, "authoritative_result_available": False},
                )
                authoritative_result["execution"] = execution_identity()
            elif issue is not None:
                response = self._error(
                    "EXECUTION_STATE_UNKNOWN",
                    "the committed operation/job terminal result could not be verified",
                    safe_retry=False,
                    data={"status": "UNKNOWN", "observed_operation_status": stored_status,
                          "authoritative_result_available": False},
                )
                if issue == "readback_failed":
                    failed_steps = ["authoritative_readback"]
                    log_error_types = [read_log_error_type] if read_log_error_type else []
                    if log_error_types:
                        failed_steps.append("control_errors_log_write")
                    return attach_pre_dispatch_resource_release(add_response_warning(
                        response,
                        failed_steps=failed_steps,
                        authoritative_status="UNKNOWN",
                        readback_error_type=read_error_type,
                        log_error_types=log_error_types,
                        warning_code="LATE_RESULT_READBACK_FAILED",
                    ), resource_observation)
                return attach_pre_dispatch_resource_release(response, resource_observation)
            try:
                self.store.add_event(record["job_id"], "LateResultRecorded", {
                    "operation_id": record["operation_id"],
                    "rejected_status": status,
                    "authoritative_status": authoritative_status,
                    "at": time.time(),
                })
            except Exception as event_exc:
                failed_steps = ["late_result_event_write"]
                log_error_types = []
                try:
                    self._log_exception()
                except Exception as log_exc:
                    failed_steps.append("control_errors_log_write")
                    log_error_types.append(type(log_exc).__name__)
                return attach_pre_dispatch_resource_release(add_response_warning(
                    authoritative_result,
                    failed_steps=failed_steps,
                    authoritative_status=stored_status,
                    event_error_type=type(event_exc).__name__,
                    log_error_types=log_error_types,
                ), resource_observation)
            return attach_pre_dispatch_resource_release(authoritative_result, resource_observation)
        terminal = authoritative_status in {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "LOST"}
        post_commit_failures = []
        post_commit_failure_types = {}
        release_observation = None

        def log_post_commit_fault(failed_step: str, failure: Exception) -> None:
            post_commit_failures.append(failed_step)
            post_commit_failure_types[failed_step] = type(failure).__name__
            try:
                self._log_exception()
            except Exception as log_exc:
                if "control_errors_log_write" not in post_commit_failures:
                    post_commit_failures.append("control_errors_log_write")
                    post_commit_failure_types["control_errors_log_write"] = type(log_exc).__name__

        try:
            try:
                self.store.update_job(record["job_id"], authoritative_status,
                                     {"finished_observed_at": time.time()})
            except Exception as metadata_exc:
                if not terminal:
                    raise
                # finish() already committed the result/status; this metadata
                # observation is secondary and cannot change the caller result.
                log_post_commit_fault("job_metadata_write", metadata_exc)
            try:
                self.store.add_event(record["job_id"], authoritative_status, {
                    "operation_id": record["operation_id"], "at": time.time(),
                })
            except Exception as event_exc:
                if not terminal:
                    raise
                # A missing terminal event is a trace fault, not an engine
                # failure to return to the caller.
                log_post_commit_fault("terminal_event_write", event_exc)
        finally:
            if terminal:
                released = self._release_terminal_resource_reservations(record["job_id"])
                release_observation = released
                if _native_resource_release_observation is not None:
                    _native_resource_release_observation.update(released)
        if post_commit_failures:
            # finish() already serialized the durable result. This warning is
            # response-only, so a same-key retry can return the stored result
            # without this transient diagnostic.
            result["execution"]["post_commit_warning"] = {
                "code": "POST_COMMIT_WRITE_FAILURE",
                "failed_steps": post_commit_failures,
                "failure_types": dict(post_commit_failure_types),
                "diagnostic_durable": False,
                "durability_scope": "response_only",
                "resource_release_observation": release_observation,
            }
        return result

    def _release_terminal_accounting(self, job_id, coordinator, kind):
        """Return exact release/held/diagnostic durability; ordinary finish stays compatible.

        Fault diagnostics separate the failed stage: 'coordinator' when the
        coordinator raised before returning any outcome (observed_status
        None, nothing observed) versus 'release_audit' when an outcome was
        returned but its audit write or payload failed (observed_status is
        that returned status).  Neither case may assert retention, so
        reservation_retained is an explicit None (unknown), and no logging
        fault promotes a state to COMPLETE.  The real release may already
        have occurred; no release-state guarantee is implied.
        """
        if coordinator is None:
            return {"state": "COMPLETE", "reservation_state": "NOT_CONFIGURED", "diagnostic_durable": True}

        def fault_diagnostic(exc, failure_stage, observed_status):
            durable = False
            try:
                self.store.add_event(job_id, f"W26{kind}ReservationReleaseDeferred", {
                    "cause_type": type(exc).__name__, "code": getattr(exc, "code", None),
                    "reservation_retained": None, "failure_stage": failure_stage,
                    "observed_status": observed_status})
                durable = True
            except Exception:
                pass
            return {"state": "DEFERRED" if durable else "UNKNOWN", "diagnostic_durable": durable,
                    "cause_type": type(exc).__name__}

        try:
            outcome = coordinator.release_terminal_if_reserved(job_id)
        except Exception as exc:
            # Raised before any return: no confirmed release or retention
            # evidence exists, and the coordinator is never called again.
            return fault_diagnostic(exc, "coordinator", None)
        if outcome is None:
            return {"state": "COMPLETE", "reservation_state": "ABSENT_AFTER_DURABLE_QUERY", "diagnostic_durable": True}
        observed_status = None
        try:
            observed_status = outcome.get("status")
            complete = observed_status in {"RELEASED", "RELEASED_AFTER_QUIESCENCE"}
            self.store.add_event(job_id, f"W26{kind}ReservationReleased" if complete
                                 else f"W26{kind}ReservationReleaseNotConfirmed", {
                "status": observed_status, "reservation_id": outcome.get("reservation_id"),
                "idempotent": outcome.get("idempotent") is True,
                "evidence_classification": outcome.get("evidence_classification", "SOFTWARE_ONLY")})
        except Exception as exc:
            # The coordinator returned this outcome; only the audit write or
            # its payload failed.
            return fault_diagnostic(exc, "release_audit", observed_status)
        if complete:
            return {"state": "COMPLETE", "reservation_state": observed_status, "diagnostic_durable": True}
        # HELD only for an observed HELD-family status; anything else is an
        # unrecognized outcome, not a proven hold.
        return {"state": "HELD" if str(observed_status).startswith("HELD") else "UNKNOWN",
                "reservation_state": observed_status, "diagnostic_durable": True}

    def _release_terminal_disk_reservation(self, job_id):
        return self._release_terminal_accounting(job_id, self._disk_resource_coordinator, "Disk")

    def _release_terminal_resource_reservations(self, job_id):
        """Required reservations stay held on any incomplete terminal observation."""
        disk = self._release_terminal_disk_reservation(job_id)
        memory = self._release_terminal_accounting(job_id, self._memory_resource_coordinator, "Memory")
        states = {disk["state"], memory["state"]}
        state = ("COMPLETE" if states == {"COMPLETE"} else "UNKNOWN" if "UNKNOWN" in states
                 else "DEFERRED" if "DEFERRED" in states else "HELD")
        return {"state": state, "disk": disk, "memory": memory}

    def _native_terminal_resources_complete(self, process, job_id, current):
        # Only an already validated original child capability reaches here.
        # Job IDs were captured from actual accepted operations, never used to
        # manufacture cleanup authority from persisted metadata.
        for pending_job in tuple(process._pending_resource_release_jobs):
            observation = (current if pending_job == job_id and current
                           else self._release_terminal_resource_reservations(pending_job))
            process._terminal_resource_release_observations[pending_job] = observation
            if observation.get("state") == "COMPLETE":
                process._pending_resource_release_jobs.remove(pending_job)
        return not process._pending_resource_release_jobs

    def _pending(self, record, **extra):
        job_id = record.get("job_id")
        if not job_id:
            job = self.store.operation_job(record["operation_id"])
            job_id = job["job_id"]
        job = self.store.job(job_id)
        if job and job.get("result") is not None:
            return job["result"]
        return {"success": True, "data": {"job_id": job_id, "status": job["status"] if job else "UNKNOWN", **extra},
                "execution": {**{k: record[k] for k in ("request_id", "operation_id", "request_hash", "idempotency_key")}, "job_id": job_id}}

    def _control_read(self, operation, arguments, *, scoped_project_id=None):
        def job_snapshot(job_id):
            if scoped_project_id is None:
                return nullcontext(True)
            if not isinstance(job_id, str):
                return nullcontext(False)
            return self.store.project_job_read_snapshot(job_id, scoped_project_id)

        if operation in {"registry_list", "registry_describe", "registry_search", "registry_manifest", "operation_describe"}:
            from . import _g2_registry
            try:
                if operation == "registry_list":
                    data = _g2_registry.registry_list(domain=arguments.get("domain"), cursor=arguments.get("cursor"), limit=arguments.get("limit", 100))
                elif operation == "registry_describe":
                    data = _g2_registry.registry_describe(arguments.get("operation_id", ""))
                elif operation == "operation_describe":
                    data = _g2_registry.operation_describe(arguments.get("operation_id", ""))
                elif operation == "registry_search":
                    data = _g2_registry.registry_search(arguments.get("query", ""), domain=arguments.get("domain"))
                else:
                    data = _g2_registry.registry_manifest(arguments.get("profile"))
                return {"success": True, "data": data}
            except ExecutionContractError as exc:
                return self._exception(exc)
        if operation in {"docs_search", "docs_get", "docs_examples", "docs_error_search"}:
            try:
                index = self.backend.docs_index
                if operation == "docs_search":
                    data = index.search(query=arguments.get("query", ""), version=arguments.get("version", ""), product=arguments.get("product"), limit=arguments.get("limit", 10))
                elif operation == "docs_get":
                    data = index.get(document_ref=arguments.get("document_ref", ""), section=arguments.get("section"), offset=arguments.get("offset", 0), length=arguments.get("length", 6000))
                else:
                    query = arguments.get("query", arguments.get("error", ""))
                    data = index.search(query=query, version=arguments.get("version", ""), product=arguments.get("node_type"), limit=arguments.get("limit", 10))
                return {"success": True, "data": data}
            except ExecutionContractError as exc:
                return self._exception(exc)
            except Exception as exc:
                return self._error("UNAVAILABLE", "offline documentation index is unavailable", type=type(exc).__name__)
        if operation in {"checkpoint_list", "checkpoint_inspect"}:
            try:
                rows = self.store.list_metadata("checkpoints")
                if operation == "checkpoint_list":
                    return {"success": True, "data": {"checkpoints": rows}}
                checkpoint_id = arguments.get("checkpoint_id") or arguments.get("left")
                if operation == "checkpoint_inspect":
                    value = next((row for row in rows if row.get("checkpoint_id") == checkpoint_id or row.get("sha256") == checkpoint_id), None)
                    return {"success": bool(value), "data": value or {}, "error": None if value else {"code": "NODE_NOT_FOUND", "message": "checkpoint not found", "safe_retry": False}}
            except Exception as exc:
                return self._error("UNAVAILABLE", "checkpoint metadata is unavailable", type=type(exc).__name__)
        if operation in {"session_health", "server_info"}:
            with self.lock:
                active = list(self.running)
            return {"success": True, "data": {"status": "READY", "control_pid": os.getpid(),
                "code_identity": LOADED_CODE_IDENTITY,
                "control_start_epoch_ms": getattr(self, "_control_start_epoch_ms", None),
                "worker_connected": self.backend.cached.get("connected", False),
                "worker": dict(self.worker_health), "session": dict(self.backend.cached), "active_jobs": active,
                "cancellation_capabilities": {
                    "native_cooperative_cancel": "UNSUPPORTED",
                    "queued_cancel": "VERIFIED",
                    "owned_process_termination": "VERIFIED",
                }},
                "execution": {"session_id": self.backend.cached.get("session_id")}}
        if operation in {"job_list", "job.list"}:
            offset = arguments.get("offset", 0)
            limit = arguments.get("limit", 50)
            status = arguments.get("status")
            project_id = arguments.get("project_id")
            if type(offset) is not int or offset < 0:
                return self._error("INVALID_REQUEST", "offset must be a non-negative integer")
            if type(limit) is not int or not 1 <= limit <= 1000:
                return self._error("INVALID_REQUEST", "limit must be an integer between 1 and 1000")
            if status is not None and not isinstance(status, str):
                return self._error("INVALID_REQUEST", "status filter must be a string")
            if project_id is not None and not isinstance(project_id, str):
                return self._error("INVALID_REQUEST", "project_id filter must be a string")
            if scoped_project_id is not None:
                if project_id is not None and project_id != scoped_project_id:
                    return self._error("PROJECT_IDENTITY_MISMATCH", "job.list filter differs from the execution envelope")
                jobs = self.store.list_jobs(
                    offset=offset, limit=limit, status=status, project_id=scoped_project_id,
                    enforce_project_binding=True,
                )
            else:
                jobs = self.store.list_jobs(offset=offset, limit=limit, status=status, project_id=project_id)
            return {
                "success": True,
                "data": {
                    "jobs": list(jobs),
                    "total": getattr(jobs, "total", len(jobs)),
                    "offset": offset,
                    "limit": limit,
                    "has_more": getattr(jobs, "has_more", False),
                },
            }
        if operation in {"job_wait", "job.wait"}:
            job_id = arguments.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                return self._error("INVALID_REQUEST", "job_id must be a non-empty string")
            with job_snapshot(job_id) as authorized:
                job = self.store.job_for_status_wait(
                    job_id,
                    max_inline_result_bytes=_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
                ) if authorized else None
            if not job:
                return self._error("NODE_NOT_FOUND", "job not found")
            timeout_s = arguments.get("timeout_s", 30.0)
            poll_interval_s = arguments.get("poll_interval_s", 0.05)
            if timeout_s is not None and (type(timeout_s) not in (int, float) or timeout_s < 0 or not math.isfinite(timeout_s)):
                return self._error("INVALID_REQUEST", "timeout_s must be a non-negative finite number or null")
            if type(poll_interval_s) not in (int, float) or poll_interval_s <= 0 or not math.isfinite(poll_interval_s):
                poll_interval_s = 0.05
            poll_interval_s = max(0.01, min(poll_interval_s, 1.0))

            start_wait = time.monotonic()
            while True:
                with job_snapshot(job_id) as authorized:
                    job = self.store.job_for_status_wait(
                        job_id,
                        max_inline_result_bytes=_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
                    ) if authorized else None
                if not job:
                    return self._error("NODE_NOT_FOUND", "job not found")
                if job["status"] in TERMINAL:
                    return {"success": True, "data": job}
                if timeout_s is not None and time.monotonic() - start_wait >= timeout_s:
                    return {"success": True, "data": {**job, "wait_expired": True}}
                time.sleep(poll_interval_s)
        if operation in {"job_cancel", "job.cancel"}:
            if arguments.get("force_stop") is True:
                return self._error(
                    "WORKER_BINDING_UNKNOWN",
                    "force-stop requires routing through the durable job Worker binding",
                    safe_retry=False,
                )
            # Every ordinary route reached from _dispatch_admitted passes its
            # authorized outer project here; the default None keeps existing
            # unscoped private callers on the legacy path.
            return self._cancel_job(arguments, scoped_project_id=scoped_project_id)

        norm_op = operation.replace(".", "_")
        job_id = arguments.get("job_id")
        if norm_op == "job_log_event_read":
            if not isinstance(job_id, str):
                return self._error("NODE_NOT_FOUND", "job not found")
            transaction_open = False
            try:
                with job_snapshot(job_id) as authorized:
                    transaction_open = True
                    if not authorized:
                        return self._error("NODE_NOT_FOUND", "job not found")
                    event_id = arguments.get("event_id")
                    field = arguments.get("field")
                    offset = arguments.get("offset", 0)
                    limit = arguments.get("limit", JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES)
                    expected_sha256 = arguments.get("field_sha256")
                    if type(event_id) is not int or event_id <= 0:
                        return self._error("INVALID_REQUEST", "event_id must be a positive integer")
                    if not isinstance(field, str) or field not in {"event", "metadata", "created_at"}:
                        return self._error("INVALID_REQUEST", "field must be event, metadata, or created_at")
                    if type(offset) is not int or offset < 0:
                        return self._error("INVALID_REQUEST", "offset must be a non-negative integer")
                    if type(limit) is not int or not 1 <= limit <= JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES:
                        return self._error("INVALID_REQUEST", f"limit must be between 1 and {JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES}")
                    if expected_sha256 is not None and (
                            not isinstance(expected_sha256, str)
                            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
                        return self._error("INVALID_REQUEST", "field_sha256 must be a lowercase SHA-256 hex digest")
                    if offset > 0 and expected_sha256 is None:
                        return self._error("INVALID_REQUEST", "field_sha256 is required when offset is greater than zero")
                    page = self.store.job_event_field_page_bounded(
                        job_id, event_id, field, offset, limit,
                        expected_sha256=expected_sha256,
                    )
                    if page is None:
                        return self._error("EVENT_NOT_FOUND", "event not found for this job")
                    data = {key: value for key, value in page.items() if key != "chunk"}
                    data["chunk_base64"] = base64.b64encode(page["chunk"]).decode("ascii")
                    return {"success": True, "data": data}
            except JobEventFieldReadError as exc:
                if not transaction_open:
                    raise
                return self._error(exc.code, str(exc), safe_retry=False)
            except ValueError as exc:
                if not transaction_open:
                    raise
                return self._error("INVALID_REQUEST", str(exc), safe_retry=False)
            except Exception:
                if not transaction_open:
                    raise
                return self._error(
                    "EVENT_READ_INDETERMINATE",
                    "raw event field page could not be read in one SQLite snapshot",
                    safe_retry=False,
                )
        if norm_op == "job_result_read":
            if not isinstance(job_id, str):
                return self._error("NODE_NOT_FOUND", "job not found")
            transaction_open = False
            try:
                with job_snapshot(job_id) as authorized:
                    transaction_open = True
                    if not authorized:
                        return self._error("NODE_NOT_FOUND", "job not found")
                    offset = arguments.get("offset", 0)
                    limit = arguments.get("limit", JOB_RESULT_READ_MAX_PAGE_BYTES)
                    expected_sha256 = arguments.get("result_sha256")
                    if type(offset) is not int or offset < 0:
                        return self._error("INVALID_REQUEST", "offset must be a non-negative integer")
                    if type(limit) is not int or not 1 <= limit <= JOB_RESULT_READ_MAX_PAGE_BYTES:
                        return self._error(
                            "INVALID_REQUEST",
                            f"limit must be between 1 and {JOB_RESULT_READ_MAX_PAGE_BYTES}",
                        )
                    if expected_sha256 is not None and (
                            not isinstance(expected_sha256, str)
                            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
                        return self._error("INVALID_REQUEST", "result_sha256 must be a lowercase SHA-256 hex digest")
                    if offset > 0 and expected_sha256 is None:
                        return self._error("INVALID_REQUEST", "result_sha256 is required when offset is greater than zero")
                    page = self.store.job_result_page_bounded(
                        job_id, offset, limit, expected_sha256=expected_sha256,
                    )
                    if page is None:
                        return self._error("NODE_NOT_FOUND", "job not found")
                    data = {key: value for key, value in page.items() if key != "chunk"}
                    data["chunk_base64"] = base64.b64encode(page["chunk"]).decode("ascii")
                    return {"success": True, "data": data}
            except JobResultReadError as exc:
                if not transaction_open:
                    raise
                return self._error(exc.code, str(exc), safe_retry=False)
            except ValueError as exc:
                if not transaction_open:
                    raise
                return self._error("RESULT_READ_INDETERMINATE", "job result page could not be read in one SQLite snapshot", safe_retry=False)
            except Exception:
                if not transaction_open:
                    raise
                return self._error("RESULT_READ_INDETERMINATE", "job result page could not be read in one SQLite snapshot", safe_retry=False)
        if norm_op == "job_log":
            # Dedicated bounded path placed before the generic job() load
            # so a log page never pulls the stored result. A non-string
            # job_id keeps the existing NODE_NOT_FOUND. The snapshot
            # binding/existence check runs before offset/limit validation
            # so a cross-project probe stays a plain NODE_NOT_FOUND and
            # cannot infer inputs through INVALID_REQUEST. A ValueError
            # raised by parameter validation at snapshot entry (empty or
            # invalid scoped_project_id) keeps its primitive exception
            # type. Once the transaction opens, any failure — page fetch,
            # budget overflow, corruption, SQL error, or the transaction
            # exit itself — fails closed with a static
            # EXECUTION_STATE_UNKNOWN response describing this read, never
            # claiming the job itself is UNKNOWN, and never falling back
            # to the unbounded job()/events() path.
            if not isinstance(job_id, str):
                return self._error("NODE_NOT_FOUND", "job not found")
            transaction_open = False
            try:
                with self.store.job_log_read_snapshot(
                    job_id, scoped_project_id,
                    max_binding_bytes=_JOB_LOG_ADMISSION_MAX_BINDING_BYTES,
                ) as authorized:
                    transaction_open = True
                    if not authorized:
                        return self._error("NODE_NOT_FOUND", "job not found")
                    offset, limit = arguments.get("offset", 0), arguments.get("limit", 100)
                    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 1000:
                        return self._error("INVALID_REQUEST", "invalid log offset/limit")
                    events = self.store.job_log_page_bounded(
                        job_id, offset, limit,
                        max_response_bytes=_JOB_LOG_ADMISSION_MAX_RESPONSE_BYTES,
                    )
                    page_response = {
                        "success": True,
                        "data": {
                            "job_id": job_id,
                            "events": events,
                            "next_offset": offset + len(events),
                        },
                    }
                return page_response
            except ValueError:
                if not transaction_open:
                    raise
                return {
                    "success": False,
                    "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "job log page read state is indeterminate", "safe_retry": False},
                    "data": {},
                }
            except Exception:
                return {
                    "success": False,
                    "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "job log page read state is indeterminate", "safe_retry": False},
                    "data": {},
                }
        oversized_result_response = None
        with job_snapshot(job_id) as authorized:
            if authorized and isinstance(job_id, str) and norm_op == "job_status":
                job = self.store.job_for_status_wait(
                    job_id,
                    max_inline_result_bytes=_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
                )
            elif authorized and isinstance(job_id, str) and norm_op == "job_result":
                result_meta = self.store.job_result_metadata(job_id)
                if result_meta is None:
                    job = None
                else:
                    result_type = result_meta["result_type"]
                    result_bytes = result_meta["result_size_bytes"]
                    if (result_type in {"text", "blob"} and type(result_bytes) is int
                            and result_bytes > _JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES):
                        if result_type == "text" and result_meta.get("database_encoding") != "UTF-8":
                            oversized_result_response = self._error(
                                "RESULT_ENCODING_UNSUPPORTED",
                                "large stored result is not in a UTF-8 SQLite database and cannot be read as exact UTF-8 pages",
                                data={"job_id": job_id, "result_size_bytes": result_bytes},
                            )
                        else:
                            message = (
                                "result exceeds the inline limit; retrieve it with job.result.read starting at offset 0"
                            )
                            if (result_meta["job_status"] not in TERMINAL
                                    or result_meta["operation_status"] != result_meta["job_status"]):
                                message = (
                                    "result exceeds the inline limit and is not in a consistent terminal state; "
                                    "check job.status and use job.result.read after the result is terminal"
                                )
                            oversized_result_response = self._error(
                                "RESULT_TOO_LARGE",
                                message,
                                data={
                                    "job_id": job_id,
                                    "status": result_meta["job_status"],
                                    "result_size_bytes": result_bytes,
                                    "result_available_via": "job.result.read",
                                },
                            )
                        job = None
                    else:
                        # Small, absent, and legacy empty results keep the
                        # original object projection and success semantics.
                        job = self.store.job(job_id)
            else:
                job = self.store.job(job_id) if authorized and isinstance(job_id, str) else None
        if oversized_result_response is not None:
            return oversized_result_response
        if not job:
            return self._error("NODE_NOT_FOUND", "job not found")
        if norm_op == "job_reconcile" and job["status"] in {"UNKNOWN", "RECONCILING"}:
            return self._error(
                "WORKER_BINDING_UNKNOWN",
                "reconciliation requires routing through the durable job Worker binding",
                safe_retry=False,
            )
        success = not (norm_op == "job_result" and job.get("result") is not None and not job["result"].get("success"))
        return {"success": success, "data": job}

    def _cancel_job(self, arguments: dict[str, Any], *, scoped_project_id: str | None = None) -> dict[str, Any]:
        job_id = arguments.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return self._error("INVALID_REQUEST", "job_id must be a non-empty string")
        if scoped_project_id is not None:
            # Ordinary cancel arrived through an authorized outer route: the
            # durable project binding is verified inside one store read
            # snapshot before any job content is materialized, and a missing
            # or mismatched job yields a refusal that discloses no content.
            # The write transaction below only opens after this snapshot
            # exits, so the same connection never nests BEGIN.
            with self.store.project_job_read_snapshot(job_id, scoped_project_id) as bound:
                job = self.store.job(job_id) if bound else None
            if not job:
                return self._error("NODE_NOT_FOUND", "job not found")
        else:
            job = self.store.job(job_id)
            if not job:
                return self._error("NODE_NOT_FOUND", "job not found")

        reason = str(arguments.get("reason", "cancelled by user"))
        status = job["status"]

        # D02: Parameter and authorization validation MUST happen BEFORE changing any state
        if "force_stop" in arguments:
            raw_fs = arguments["force_stop"]
            if type(raw_fs) is not bool:
                return self._error("INVALID_REQUEST", f"force_stop must be a boolean, got {type(raw_fs).__name__}", safe_retry=False)
            force_stop = raw_fs
        else:
            force_stop = False

        if force_stop:
            server_scope = arguments.get("server_scope")
            if not isinstance(server_scope, dict):
                return self._error(
                    "UNAUTHORIZED_FORCE_STOP",
                    "force_stop requires explicit server_scope authorization with verified ownership",
                    data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
                )
            if "authorized" not in server_scope or type(server_scope["authorized"]) is not bool:
                return self._error("INVALID_REQUEST", "server_scope.authorized must be a boolean", safe_retry=False)
            if not server_scope["authorized"]:
                return self._error(
                    "UNAUTHORIZED_FORCE_STOP",
                    "force_stop requires explicit server_scope authorization with verified ownership",
                    data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
                )

        if status in TERMINAL:
            return {
                "success": True,
                "data": {
                    "job_id": job_id,
                    "status": status,
                    "cancel_accepted": False,
                    "reason": f"job already in terminal state {status}",
                    "engine_stopped": False,
                    "mode": "TERMINAL_NOOP",
                },
            }

        if status == "QUEUED":
            strict_binding = scoped_project_id is not None
            if strict_binding:
                # Same-transaction project binding: the store re-validates
                # the durable job/operation project consistency and QUEUED
                # status inside its own write transaction.
                success, code, updated_job = self.store.cancel_queued(
                    job_id,
                    reason=reason,
                    project_id=scoped_project_id,
                    enforce_project_binding=True,
                )
            else:
                success, code, updated_job = self.store.cancel_queued(job_id, reason=reason)
            if not success and code == "STATE_MISMATCH":
                return self._error(
                    "EXECUTION_STATE_UNKNOWN",
                    "queued cancel was refused by an inconsistent durable job state; the cancellation is not confirmed",
                    safe_retry=False,
                )
            if success:
                if code == "ALREADY_CANCELLED":
                    # The store validated the durable project binding (when
                    # strict) and its own status inside the write transaction
                    # before emitting this success code: another actor already
                    # completed the QUEUED->CANCELLED transition between this
                    # request's read snapshot and its write transaction.  The
                    # honest response is the same terminal no-op shape used
                    # above -- this request accepted nothing new and dispatches
                    # no engine work.
                    already_status = (
                        updated_job["status"]
                        if updated_job is not None
                        else "CANCELLED"
                    )
                    return {
                        "success": True,
                        "data": {
                            "job_id": job_id,
                            "status": already_status,
                            "cancel_accepted": False,
                            "reason": f"job transitioned to {already_status} during cancel",
                            "engine_stopped": False,
                            "mode": "TERMINAL_NOOP",
                        },
                    }
                return {
                    "success": True,
                    "data": {
                        "job_id": job_id,
                        "status": "CANCELLED",
                        "cancel_accepted": True,
                        "engine_dispatched": False,
                        "engine_stopped": False,
                        "mode": "QUEUED_ABORT",
                    },
                }
            if strict_binding:
                # A strict-binding refusal never falls back to an unscoped
                # read or write.  Only the job record the store validated
                # inside its own transaction may drive further branching;
                # without such a record the state is not confirmable.
                if code in {"NOT_FOUND", "PROJECT_BINDING_UNKNOWN", "PROJECT_SCOPE_MISMATCH"}:
                    return self._error("NODE_NOT_FOUND", "job not found")
                if updated_job is None:
                    return self._error(
                        "EXECUTION_STATE_UNKNOWN",
                        "queued cancel was refused without a transaction-validated job record; the cancellation is not confirmed",
                        safe_retry=False,
                    )
                job = updated_job
            else:
                job = self.store.job(job_id) or job
            status = job["status"]
            if status in TERMINAL:
                return {
                    "success": True,
                    "data": {
                        "job_id": job_id,
                        "status": status,
                        "cancel_accepted": False,
                        "reason": f"job transitioned to {status} during cancel",
                        "engine_stopped": False,
                        "mode": "TERMINAL_NOOP",
                    },
                }

        if force_stop:
            server_scope = arguments.get("server_scope")
            return self._scoped_force_stop(job, reason=reason, server_scope=server_scope,
                                           scoped_project_id=scoped_project_id)

        if scoped_project_id is not None:
            # Scoped ordinary (non-force-stop) cancel: one atomic store-side
            # intent write that re-checks the durable project binding and the
            # observed status inside its own transaction.  No outcome ever
            # falls back to the legacy unscoped add_event/update_job pair,
            # and a legitimate RUNNING intent is not blocked by this gate.
            success, code = self.store.record_cancel_intent(
                job_id,
                project_id=scoped_project_id,
                expected_status=status,
                reason=reason,
            )
            if not success:
                if code in {"NOT_FOUND", "PROJECT_BINDING_UNKNOWN", "PROJECT_SCOPE_MISMATCH"}:
                    return self._error("NODE_NOT_FOUND", "job not found")
                # STATE_MISMATCH, STATUS_CHANGED, or any unexpected refusal:
                # fail closed without claiming an invisible or unchanged state.
                return self._error(
                    "EXECUTION_STATE_UNKNOWN",
                    "the cancel intent could not be confirmed against the durable job state; the cancellation is not confirmed",
                    safe_retry=False,
                )
        else:
            # D02 FIX: For non-force_stop cancellation, record cancel intent
            self.store.add_event(job_id, "CancelRequested", {
                "reason": reason,
                "mode": "UNSUPPORTED_NATIVE_CANCEL",
                "cancel_accepted": True,
                "engine_stopped": False,
                "at": time.time(),
            })

            # D02: If status is UNKNOWN or RECONCILING, keep observed status! Never write back RUNNING!
            self.store.update_job(job_id, status, {
                "cancel_requested": True,
                "cancel_reason": reason,
            })
        target_status = status
        return {
            "success": True,
            "data": {
                "job_id": job_id,
                "status": target_status,
                "cancel_accepted": True,
                "engine_stopped": False,
                "cancel_requested": True,
                "mode": "UNSUPPORTED_NATIVE_CANCEL",
                "message": f"native cooperative solver cancel is unsupported by current live solver adapter; cancel request recorded (status={target_status})",
                "cancellation_routes": {
                    "native_cooperative_cancel": "UNSUPPORTED",
                    "queued_cancel": "VERIFIED",
                    "owned_process_termination": "VERIFIED",
                },
            },
        }

    def _scoped_force_stop(self, job: dict[str, Any], *, reason: str, server_scope: Any,
                           scoped_project_id: str | None) -> dict[str, Any]:
        job_id = job["job_id"]
        if not isinstance(server_scope, dict):
            return self._error(
                "UNAUTHORIZED_FORCE_STOP",
                "force_stop requires explicit server_scope authorization with verified ownership",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
            )
        if "authorized" not in server_scope or type(server_scope["authorized"]) is not bool:
            return self._error("INVALID_REQUEST", "server_scope.authorized must be a boolean", safe_retry=False)
        if not server_scope["authorized"]:
            return self._error(
                "UNAUTHORIZED_FORCE_STOP",
                "force_stop requires explicit server_scope authorization with verified ownership",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
            )

        service = self.service
        if service is None or getattr(service, "is_shared", True):
            return self._error(
                "CANNOT_TERMINATE_SHARED_SERVER",
                "force-stop is strictly forbidden on shared, external, or unverified servers",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
            )

        context = active_session_context()
        owned_process = getattr(getattr(context, "endpoint", None), "owned_process", None)
        observed_peer = getattr(getattr(context, "endpoint", None), "observed_peer", None)
        if (context is None or context.server_ownership != "mcp_managed"
                or owned_process is None or observed_peer is None
                or not owned_process.attests_peer(observed_peer)
                or context.process_identity != owned_process):
            return self._error(
                "PROCESS_IDENTITY_UNKNOWN",
                "force-stop requires the job's registered, observed MCP-owned process identity",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "IDENTITY_REJECTED"},
            )

        # D04: Validate backend ServerLease / RuntimeOwnership if present
        backend_lease = getattr(service, "lease", None) or getattr(service, "server_lease", None) or getattr(service, "runtime_ownership", None)
        if backend_lease is not None:
            req_lease_id = server_scope.get("lease_id")
            expected_lease_id = getattr(backend_lease, "lease_id", None) or (backend_lease.get("lease_id") if isinstance(backend_lease, dict) else None)
            if expected_lease_id and req_lease_id != expected_lease_id:
                return self._error(
                    "UNAUTHORIZED_FORCE_STOP",
                    f"server_scope lease_id {req_lease_id} does not match backend authorized lease {expected_lease_id}",
                    data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "FORCE_STOP_REJECTED"},
                )

        managed_pid = getattr(service, "server_pid", None) or getattr(service, "pid", None)
        target_pid = server_scope.get("pid")
        if (not managed_pid or managed_pid != owned_process.pid
                or target_pid != owned_process.pid):
            return self._error(
                "PROCESS_IDENTITY_MISMATCH",
                "server_scope PID does not match the job's exact owned-process binding",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "IDENTITY_REJECTED"},
            )

        ident = process_identity(managed_pid)
        scope_start = server_scope.get("process_start_epoch_ms")
        live_start = ident.get("start_epoch_ms")
        stored_start = owned_process.start_epoch_ms
        if (ident.get("alive") is not True
                or type(live_start) is not int or live_start <= 0
                or type(scope_start) is not int or scope_start <= 0
                or type(stored_start) is not int or stored_start <= 0):
            return self._error(
                "PROCESS_IDENTITY_UNKNOWN",
                "stored, live, and authorized process birth identities must all be available",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "IDENTITY_REJECTED"},
            )
        if not (stored_start == live_start == scope_start):
            return self._error(
                "PROCESS_IDENTITY_MISMATCH",
                "live and authorized process birth do not match the backend-owned process identity",
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False, "mode": "IDENTITY_REJECTED"},
            )

        if not isinstance(scoped_project_id, str) or not scoped_project_id:
            return self._error("PROJECT_IDENTITY_REQUIRED", "force-stop requires outer execution.project_id")
        self.project_authority.authorize_operation(scoped_project_id, "host_control")
        with self.store.project_job_read_snapshot(job_id, scoped_project_id) as bound:
            current = self.store.job(job_id) if bound else None
        if not current:
            return self._error("NODE_NOT_FOUND", "job not found")
        if (current["operation_id"] != job["operation_id"] or current["status"] != job["status"]
                or current["metadata"].get("runtime_binding") != job["metadata"].get("runtime_binding")
                or current["metadata"].get("execution") != job["metadata"].get("execution")):
            return self._error("EXECUTION_STATE_UNKNOWN", "job changed before force-stop", safe_retry=False)

        try:
            self.session_scheduler.fence_owned_server_lane(context)
        except Exception as exc:
            return self._error(
                "PROCESS_IDENTITY_UNKNOWN",
                "owned server lane could not be fenced before termination",
                safe_retry=False,
                data={"job_id": job_id, "cancel_accepted": False, "engine_stopped": False,
                      "mode": "IDENTITY_REJECTED", "cause_type": type(exc).__name__},
            )

        # D04: Replace raw os.kill(pid, 9) with platform terminate_process_tree and wait for exit
        stopped = terminate_process_tree(managed_pid, timeout_s=5.0)
        if not stopped:
            recorded = self.store.record_force_stop_scoped(job, scoped_project_id, "UNKNOWN", {
                "cancel_requested": True,
                "engine_stopped": False,
                "mode": "TERMINATION_UNCONFIRMED",
                "reason": reason,
            })
            if not recorded:
                return self._error("EXECUTION_STATE_UNKNOWN", "force-stop was attempted but its job state could not be recorded", safe_retry=False)
            return self._error(
                "TERMINATION_FAILED",
                f"process {managed_pid} could not be confirmed dead within timeout; retaining UNKNOWN status",
                safe_retry=False,
                data={"job_id": job_id, "cancel_accepted": True, "engine_stopped": False, "status": "UNKNOWN"},
            )

        # Invalidate runtime / worker handles if service supports it
        if hasattr(service, "invalidate_runtime"):
            try: service.invalidate_runtime()
            except Exception: pass
        elif hasattr(service, "worker") and hasattr(service.worker, "close"):
            try: service.worker.close()
            except Exception: pass

        # D03 & D04: Update job and operations with synchronized CANCELLED result
        cancel_result = {
            "success": False,
            "data": {
                "status": "CANCELLED",
                "job_id": job_id,
                "engine_stopped": True,
                "mode": "SCOPED_PROCESS_TERMINATION",
            },
            "error": {
                "code": "OPERATION_CANCELLED",
                "message": f"job was force-stopped: {reason}",
                "safe_retry": False,
                "engine_stopped": True,
            },
            "execution": {"job_id": job_id, "operation_id": job.get("operation_id")},
        }
        recorded = self.store.record_force_stop_scoped(
            job, scoped_project_id, "CANCELLED",
            {"engine_stopped": True, "mode": "SCOPED_PROCESS_TERMINATION", "reason": reason},
            result=cancel_result,
            event={"engine_stopped": True, "mode": "SCOPED_PROCESS_TERMINATION", "reason": reason},
        )
        if not recorded:
            return self._error("EXECUTION_STATE_UNKNOWN", "force-stop was attempted but its job state could not be recorded", safe_retry=False)
        return {
            "success": True,
            "data": {
                "job_id": job_id,
                "status": "CANCELLED",
                "cancel_accepted": True,
                "engine_stopped": True,
                "mode": "SCOPED_PROCESS_TERMINATION",
            },
        }

    @staticmethod
    def _reconciliation_worker_evidence(events):
        from ._java_worker import _control_reply_unresolved, _task_reply_unresolved
        kinds = {}
        conflicts = set()
        malformed = 0
        for event in events:
            metadata = event.get("metadata", {})
            if event.get("event") != "worker_request" or metadata.get("phase") != "submitted":
                continue
            identifier, kind = metadata.get("request_id"), metadata.get("kind")
            if not isinstance(identifier, str) or not identifier:
                malformed += 1
                continue
            if identifier in kinds and kinds[identifier] != kind:
                conflicts.add(identifier)
            else:
                kinds[identifier] = kind
        for identifier in conflicts:
            kinds[identifier] = ""  # Never recover a conflicting durable kind from the cache.
        completed, damaged = {}, set(conflicts)
        for event in events:
            metadata = event.get("metadata", {})
            identifier, status = metadata.get("request_id"), metadata.get("status")
            if (event.get("event") != "worker_request" or metadata.get("phase") != "observed"
                    or not isinstance(identifier, str) or identifier not in kinds):
                continue
            kind, reply = kinds[identifier], metadata.get("reply")
            if status in ("QUEUED", "RUNNING"):
                if (identifier in completed or metadata.get("kind") != kind
                        or _control_reply_unresolved(reply, "status", identifier, kind)
                        or reply.get("status") != status):
                    completed.pop(identifier, None)
                    damaged.add(identifier)
                continue
            if status not in ("SUCCEEDED", "FAILED"):
                completed.pop(identifier, None)
                damaged.add(identifier)
                continue
            valid = (identifier not in conflicts and isinstance(kind, str) and bool(kind)
                     and metadata.get("kind") == kind and isinstance(reply, Mapping)
                     and reply.get("status") == status
                     and not _task_reply_unresolved(reply, identifier, kind))
            if valid:
                completed[identifier] = status
                damaged.discard(identifier)
            else:
                completed.pop(identifier, None)
                damaged.add(identifier)
        return list(kinds), kinds, completed, damaged, malformed

    def _reconcile(self, job, *, events, project_id, event_count, last_event_id,
                   events_sha256):
        # Query existing Java request ids only. Never submit the lost callback.
        from ._java_worker import _control_reply_unresolved
        ids, kinds, completed, damaged, malformed = self._reconciliation_worker_evidence(events)
        pending_ids = [identifier for identifier in ids if identifier not in completed]
        worker = self.worker if pending_ids and not malformed else None
        if pending_ids and not malformed and worker is None:
            return {"success": False, "data": job, "error": {
                "code": "EXECUTION_STATE_UNKNOWN",
                "message": "the job's bound Worker is unavailable for reconciliation",
                "safe_retry": False,
            }}
        observed = []
        prior_unknown = False
        with ExitStack() as observation_scope:
            operation_context = getattr(worker, "operation_context", None)
            current_context = getattr(getattr(worker, "_operation_context", None), "value", None)
            if callable(operation_context) and current_context is None:
                operation_id = f"reconcile:{uuid4().hex}"
                # The generated id belongs only to this observation pass. Do
                # not retain its latch after the per-call scope has ended.
                def forget_reconciliation_latch():
                    unknowns = getattr(worker, "_unknown_operations", None)
                    if isinstance(unknowns, dict):
                        unknowns.pop(operation_id, None)
                observation_scope.callback(forget_reconciliation_latch)
                observation_scope.enter_context(operation_context(operation_id))
            for identifier in ids:
                if identifier in completed:
                    # A replacement Worker cannot know the old request IDs. The
                    # committed completion observation remains valid evidence that
                    # this particular API call returned before the old Worker died.
                    observed.append({"request_id": identifier, "status": completed[identifier], "source": "durable_worker_observation"})
                elif malformed:
                    observed.append({"request_id": identifier, "status": "UNKNOWN",
                                     "reason": "MALFORMED_SUBMITTED_REQUEST_ID"})
                elif prior_unknown:
                    observed.append({"request_id": identifier, "status": "UNKNOWN",
                                     "reason": "PRIOR_OPERATION_LATCH"})
                else:
                    try:
                        check_latch = getattr(worker, "_raise_if_operation_unknown", None)
                        if callable(check_latch):
                            try:
                                check_latch()
                            except Exception:
                                prior_unknown = True
                                observed.append({"request_id": identifier, "status": "UNKNOWN",
                                                 "reason": "PRIOR_OPERATION_LATCH"})
                                continue
                        kind = kinds.get(identifier)
                        known = getattr(worker, "_known_requests", {}).get(identifier)
                        known_type = getattr(worker, "_known_request_type", None)
                        if kind is None:
                            kind = known_type(identifier) if callable(known_type) else (
                                known.get("type") if isinstance(known, Mapping) else None)
                        remember = getattr(worker, "_remember_submitted_request_type", None)
                        if callable(remember) and not remember(identifier, kind):
                            raise ValueError("submitted request type is unavailable or conflicts")
                        reply = worker.status(identifier)
                        if _control_reply_unresolved(reply, "status", identifier, kind):
                            prior_unknown = True
                            observed.append({"request_id": identifier, "status": "UNKNOWN",
                                             "message": "worker request status is unresolved"})
                        else:
                            observed.append(reply)
                            if reply.get("status") in {"SUCCEEDED", "FAILED"}:
                                damaged.discard(identifier)
                    except Exception:
                        prior_unknown = True
                        observed.append({"request_id": identifier, "status": "UNKNOWN", "message": "worker request status unavailable"})
        observed.extend({"status": "UNKNOWN", "reason": "MALFORMED_SUBMITTED_REQUEST_ID",
                         "source": "durable_worker_submission"} for _ in range(malformed))
        active = any(item.get("status") in {"QUEUED", "RUNNING"} for item in observed)
        uncertain = bool(damaged or malformed) or any(item.get("status") not in {"QUEUED", "RUNNING", "SUCCEEDED", "FAILED"}
                        for item in observed)
        quiescent = not damaged and not malformed and bool(ids) and len(observed) == len(ids) and all(item.get("status") in {"SUCCEEDED", "FAILED"} for item in observed)
        status = "RECONCILING" if active and not uncertain else "UNKNOWN"
        self.project_authority.authorize_operation(project_id, "project_write")
        outcome, updated = self.store.update_reconciliation_scoped(
            job, project_id, status,
            {"reconciliation": observed, "reconciled_quiescent": quiescent,
             "replay_performed": False, "callback_completion_unknown": True},
            event_count=event_count, last_event_id=last_event_id,
            events_sha256=events_sha256,
            max_inline_result_bytes=_JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
        )
        if outcome == "NOT_FOUND":
            return self._error("NODE_NOT_FOUND", "job not found")
        if outcome != "UPDATED":
            return self._error("EXECUTION_STATE_UNKNOWN", "job changed during reconciliation", safe_retry=False)
        return {"success": True, "data": updated}

    def _monitor(self):
        health_at = 0.0
        while not self.closed.wait(0.05):
            now = time.monotonic()
            with self.lock:
                for job_id, state in list(self.running.items()):
                    duration = state["timeouts"]["execution_timeout_s"]
                    warning = state["timeouts"]["no_progress_warning_s"]
                    if duration is not None and not state["execution_warned"] and now - state["started"] >= duration:
                        state["execution_warned"] = True
                        self.store.add_event(job_id, "ExecutionDeadlineExceeded", {"safe_retry": False, "engine_stopped": False})
                        self.store.update_job(job_id, "RUNNING", {"execution_deadline_exceeded": True, "safe_retry": False})
                    if warning is not None and not state["progress_warned"] and now - state["last_event"] >= warning:
                        state["progress_warned"] = True
                        self.store.add_event(job_id, "NoProgressWarning", {"progress_percentage": None, "engine_stopped": False})
            if (self.worker is not None and callable(getattr(self.worker, "health", None))
                    and now - health_at >= 0.5):
                health_at = now
                with self._admission_lock:
                    may_observe = self._worker_retirement_state == "OPEN" and not self.closed.is_set()
                    if may_observe:
                        self._worker_admission_inflight += 1
                if may_observe:
                    try:
                        self.worker_health = {**self.worker.health(timeout_s=0.2), "observed_at": time.time()}
                    except Exception:
                        self.worker_health = {"status": "UNKNOWN", "observed_at": time.time()}
                    finally:
                        with self._admission_lock:
                            self._worker_admission_inflight -= 1
                            self._dispatch_condition.notify_all()

    @staticmethod
    def _timeouts(execution):
        out = {}
        for name in ("rpc_timeout_s", "queue_timeout_s", "execution_timeout_s", "no_progress_warning_s"):
            value = execution.get(name, 30.0 if name == "rpc_timeout_s" else None)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
                raise ExecutionContractError("INVALID_REQUEST", f"{name} must be a non-negative finite number or null")
            out[name] = value
        if out["rpc_timeout_s"] is None:
            out["rpc_timeout_s"] = 30.0
        return out

    @staticmethod
    def _error(code, message, *, data=None, **details):
        return {"success": False, "data": data or {}, "error": {"code": code, "message": message, "safe_retry": False, **details}}

    @classmethod
    def _exception(cls, exc):
        if isinstance(exc, ExecutionContractError):
            return {"success": False, "data": {}, "error": exc.as_dict()}
        return cls._error("IDEMPOTENCY_CONFLICT", str(exc))

    def _log_exception(self):
        with (self.home / "control-errors.log").open("a") as stream:
            traceback.print_exc(file=stream)

    def _retire_owned_session_workers_for_close(self) -> None:
        """Run the public exact Worker retirement path before daemon teardown.

        Only children for which this daemon retained both a Popen object and
        exact process-birth readback are considered. Uncertain, busy, unknown,
        or remotely attached Workers remain untouched.
        """
        with self._session_connect_lock:
            for key in list(self._session_worker_handles):
                if key not in self._session_worker_child_identities:
                    continue
                project_id, session_id = key
                try:
                    lifecycle = self.session_lifecycle.get(project_id, session_id)
                    if (lifecycle is None or lifecycle.get("state") not in {"CONNECTED", "DISCONNECTED"}
                            or lifecycle.get("client_state") == "RETIRED"):
                        continue
                    operation_id = f"daemon-close:{uuid4().hex}"
                    arguments = {
                        "project_id": project_id,
                        "session_id": session_id,
                        "idempotency_key": operation_id,
                        "retire_worker": True,
                    }
                    execution = {
                        "project_id": project_id,
                        "request_id": operation_id,
                        "idempotency_key": operation_id,
                    }
                    # This enters the same catalog validation, authorization,
                    # quiescence fence, disconnect, exact close/wait, and
                    # durable lifecycle route exposed to callers.
                    self._dispatch_session_control("session.disconnect", arguments, execution)
                except Exception:
                    # Shutdown remains fail-closed. A cleanup refusal never
                    # falls back to PID signalling or drops an uncertain handle.
                    continue

    def _stop_owned_servers_for_close(self) -> None:
        """Stop only exact daemon-started Servers after Worker/scheduler drain."""
        with self._session_connect_lock:
            for key, handle in list(self._session_server_handles.items()):
                project_id, session_id = key
                if key in self._session_worker_handles:
                    continue
                lifecycle = None
                close_resolution_started = False
                try:
                    lifecycle = self.session_lifecycle.get(project_id, session_id)
                    if (lifecycle is None or lifecycle.get("state") != "DISCONNECTED"
                            or lifecycle.get("client_state") not in {"DISCONNECTED", "RETIRED"}
                            or lifecycle.get("server_ownership") != "mcp_managed"):
                        continue
                    if self._session_has_unresolved_jobs(project_id, session_id):
                        continue
                    close_resolution_started = True
                    exact_handle, identity = self._owned_server_handle(project_id, session_id, lifecycle)
                    if exact_handle is not handle:
                        continue
                    other_binding = self._other_session_binding_uses_owned_server(key, identity)
                    if other_binding is not False:
                        self._mark_owned_server_unknown_for_close(lifecycle)
                        continue
                    evidence = self.session_server_launcher.stop(handle)
                    if (not isinstance(evidence, Mapping) or evidence.get("server_stopped") is not True
                            or evidence.get("child_reaped") is not True
                            or evidence.get("listener_absent") is not True
                            or evidence.get("pid") != identity.pid
                            or evidence.get("birth") != identity.birth):
                        raise OwnedServerError(
                            "owned Server stop adapter returned incomplete exact-exit evidence",
                            handle=handle, uncertain=True,
                        )
                    self._close_t037_session_factory(key)
                    stopped = self._updated_session_lifecycle(
                        lifecycle, state="STOPPED", client_state=lifecycle["client_state"],
                        worker_instance_id=lifecycle.get("worker_instance_id"),
                        worker_epoch=lifecycle.get("worker_epoch"), server_instance_id=None,
                        server_state="STOPPED", server_ownership="unknown",
                        server_process_identity=None,
                    )
                    self.session_lifecycle.save(stopped, expected_revision=lifecycle["revision"])
                    self._session_server_handles.pop(key, None)
                    self._session_runtime_configs.pop(key, None)
                    self._session_process_identities.pop(key, None)
                except Exception:
                    if lifecycle is not None and close_resolution_started:
                        # close() cannot report an uncertain stop to a caller.
                        # Persist UNKNOWN so a later daemon never reads the old
                        # DISCONNECTED row as proof that the Server is healthy.
                        self._mark_owned_server_unknown_for_close(lifecycle)
                    # Unknown/busy/missing-birth processes are deliberately
                    # retained. Daemon shutdown never falls back to PID kill.
                    continue

    def close(self):
        with self._dispatch_condition:
            if self._close_complete:
                return
            if self._close_started:
                while not self._close_complete:
                    self._dispatch_condition.wait()
                return
            self._close_started = True
            # This shares the public dispatch admission lock, so there is no
            # check-then-block window in which a request can create a child
            # after close observed and retired the existing handle set.
            self._closing = True
            self._worker_retirement_state = "CLOSED"
            while self._control_dispatch_inflight or self._worker_admission_inflight:
                self._dispatch_condition.wait()
        try:
            self._retire_owned_session_workers_for_close()
        except Exception:
            # Retain exact handles and proceed with daemon teardown only after
            # the scheduler has drained accepted work below.
            pass
        with self._admission_lock:
            self.closed.set()
        try:
            self.session_scheduler.close()
            self.queue.shutdown(wait=True)
            # The first exact cleanup pass refuses busy work. Once every
            # accepted lane has drained, retry only through the same public
            # disconnect/retirement path; durable UNKNOWN work still blocks.
            self._shutdown_tasks_drained = True
            try:
                self._retire_owned_session_workers_for_close()
            except Exception:
                pass
            try:
                self._stop_owned_servers_for_close()
            except Exception:
                pass
            self.monitor.join(timeout=2)
            if hasattr(self, "backend") and hasattr(self.backend, "close"):
                try:
                    self.backend.close()
                except Exception:
                    pass
        finally:
            try:
                self.store.close()
            finally:
                if self._owns_scoped_host_provider:
                    close_provider = getattr(self._scoped_host_provider, "close", None)
                    if callable(close_provider):
                        try:
                            close_provider()
                        except Exception:
                            pass
                with self._dispatch_condition:
                    self._close_complete = True
                    self._dispatch_condition.notify_all()


def serve(home, *, host_provider_config=None, disk_resource_config=None, memory_resource_config=None,
          windows_t037_profile=None, _scm_runtime=None, _scm_bootstrap_request=None,
          _scm_profile_source_sha256=None, _owner_observer=None):
    if _scm_bootstrap_request is not None and _scm_runtime is None:
        from ._windows_t037_broker import WindowsScmError
        raise WindowsScmError("SCM_BOOTSTRAP_SERVICE_REQUIRED", "bootstrap requests require the explicit SCM entrypoint")
    home = Path(home)
    scm_publisher = None
    if _scm_runtime is not None:
        from ._windows_scm_publisher import prepare_home
        scm_publisher = prepare_home(home, _scm_runtime)
        singleton = scm_publisher._lock
    else:
        from . import _control_privacy
        if _control_privacy._is_windows():
            home = _control_privacy.prepare_home(home, create=True)
        else:
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(home, 0o700)
        singleton = ProcessLock(home / "control.lock")
    try:
        from ._state_backup import assert_no_pending_restore
        assert_no_pending_restore(home)
    except Exception:
        if scm_publisher is not None:
            scm_publisher.abort_before_publication()
        else:
            singleton.close()
        raise
    token = (scm_publisher.transport_secret() if scm_publisher is not None
             else secrets.token_urlsafe(32))
    selected_provider_config = (host_provider_config if host_provider_config is not None
                                else os.environ.get("COMSOL_MCP_HOST_PROVIDER_CONFIG"))
    selected_disk_config = (disk_resource_config if disk_resource_config is not None
                            else os.environ.get("COMSOL_MCP_DISK_RESOURCE_CONFIG"))
    selected_memory_config = (memory_resource_config if memory_resource_config is not None
                              else os.environ.get("COMSOL_MCP_MEMORY_RESOURCE_CONFIG"))
    selected_t037_profile = (windows_t037_profile if windows_t037_profile is not None
                             else os.environ.get("COMSOL_MCP_WINDOWS_T037_PROFILE"))
    daemon_options = {}
    if selected_provider_config is not None:
        daemon_options["host_provider_config"] = selected_provider_config
    if selected_disk_config is not None:
        daemon_options["disk_resource_config"] = selected_disk_config
    if selected_memory_config is not None:
        daemon_options["memory_resource_config"] = selected_memory_config
    if selected_t037_profile is not None:
        daemon_options["windows_t037_profile"] = selected_t037_profile
    try:
        daemon = ControlDaemon(home, **daemon_options)
    except Exception:
        if scm_publisher is not None:
            scm_publisher.abort_before_publication()
        else:
            singleton.close()
        raise
    try:
        if scm_publisher is not None:
            scm_publisher.bind_original(daemon, _scm_profile_source_sha256)
        if _owner_observer is not None:
            _owner_observer(daemon)
        return _serve_control_listener(home, daemon, token, _scm_runtime,
                                       _scm_bootstrap_request, _scm_profile_source_sha256, scm_publisher)
    except Exception as error:
        from ._control_privacy import ControlPrivacyError, retain_operation
        if _scm_runtime is None and isinstance(error, ControlPrivacyError):
            retain_operation(error, daemon, singleton, home)
        raise
    finally:
        # Existing close drains accepted execution lanes and preserves UNKNOWN
        # ownership. SCM STOP is not a solver cancellation or a host RESTORE.
        if _scm_runtime is not None:
            try:
                daemon.close()
                # The accepted operation may finish only while close drains its
                # serial lane, after the listener monitor has stopped.
                accepted = getattr(daemon, "_scm_bootstrap_future", None)
                if accepted is not None:
                    from ._windows_t037_broker import WindowsScmError
                    if not accepted.done():
                        raise WindowsScmError("SCM_BOOTSTRAP_DRAIN_UNKNOWN",
                                              "accepted bootstrap is still pending after daemon drain")
                    accepted.result()  # Preserve the actual late exception.
            finally:
                scm_publisher.finish_after_daemon()


def _serve_control_listener(home, daemon, token, _scm_runtime, bootstrap_path, profile_source_sha256,
                            scm_publisher=None):
    if _scm_runtime is not None:
        from ._windows_t037 import WindowsT037ProfileV2
        from ._windows_t037_broker import ScmServiceRuntime, WindowsScmError
        from ._windows_scm_publisher import _Publisher
        if (type(scm_publisher) is not _Publisher
                or scm_publisher._runtime is not _scm_runtime
                or scm_publisher._daemon is not daemon or scm_publisher._pyhome != home
                or not secrets.compare_digest(token, scm_publisher.transport_secret())):
            raise WindowsScmError("SCM_ORIGINAL_PUBLISHER_REQUIRED",
                                  "SCM listener requires its original source publisher")
        profile = daemon._windows_t037_profile
        if (type(_scm_runtime) is not ScmServiceRuntime
                or type(profile) is not WindowsT037ProfileV2
                or _scm_runtime.service_name != profile.service_name
                or profile.source_sha256 != profile_source_sha256):
            raise WindowsScmError("SCM_DAEMON_PROFILE_MISMATCH",
                                  "SCM service does not bind the daemon's trusted v2 startup profile")
    daemon._control_singleton_lock_held = True
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/rpc" or not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                self.send_error(403); return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8 * 1024 * 1024:
                    self.send_error(413); return
                result = daemon.dispatch(json.loads(self.rfile.read(length)))
                body = json.dumps(result, allow_nan=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The durable job keeps running when its caller disappears.
            except Exception:
                try:
                    daemon._log_exception()
                except Exception:
                    # Diagnostics are best-effort; they must not replace the
                    # stable transport response or cause request replay.
                    pass
                self.send_error(500, "internal control error")
        def log_message(self, *_): pass
    server = (scm_publisher.listener(Handler) if scm_publisher is not None
              else ThreadingHTTPServer(("127.0.0.1", 0), Handler))
    try:
        server.daemon_threads = True
        temporary = home / "control.json.tmp"
        start_epoch_ms = (scm_publisher._namespace.birth if scm_publisher is not None
                          else process_identity(os.getpid())["start_epoch_ms"])
        if type(start_epoch_ms) is not int or not 1 <= start_epoch_ms <= 2**53 - 1:
            if scm_publisher is None:
                server.server_close()
            raise RuntimeError("control process birth is unavailable; endpoint was not published")
        endpoint = {"port": server.server_port, "token": token, "pid": os.getpid(),
                    "process_start_epoch_ms": start_epoch_ms}
        daemon._control_start_epoch_ms = start_epoch_ms
        daemon_identity = {
            "schema": _CONTROL_DAEMON_IDENTITY_SCHEMA,
            "event": "DAEMON_READY",
            "observed_at_utc": _utc_millis(),
            "pid": os.getpid(),
            "birth": f"start_epoch_ms:{start_epoch_ms}" if isinstance(start_epoch_ms, int) and start_epoch_ms > 0 else None,
            "exit_code": None,
            "exception_type": None,
            "errno": None,
            "winerror": None,
            "error_category": None,
        }
        # This fixed-schema file is credential-free and diagnostic only. The
        # authenticated endpoint/token remains exclusively in control.json.
        _write_control_daemon_identity(home, daemon_identity)
        if scm_publisher is None:
            from . import _control_privacy
            if _control_privacy._is_windows():
                try:
                    _control_privacy.publish_endpoint(home, endpoint)
                except _control_privacy.ControlPrivacyError as error:
                    _control_privacy.retain_operation(error, server, daemon, home)
                    raise
            else:
                temporary.write_text(json.dumps(endpoint))
                os.chmod(temporary, 0o600)
                temporary.replace(home / "control.json")
        else:
            scm_publisher.publish(server)
        stop_monitor = None
        monitor_done = threading.Event()
        bootstrap_failure = []
        try:
            if _scm_runtime is not None:
                # SCM readiness follows actual daemon and endpoint initialization.
                # This does not attest child isolation or native policy readiness.
                scm_publisher.before_running()
                _scm_runtime.mark_running()
                daemon._windows_t037_host_control_issuer(_scm_runtime)
                daemon._retain_t037_scm_runtime(_scm_runtime)
                bootstrap_future = None
                if bootstrap_path is not None:
                    from ._windows_t037_bootstrap import submit_bootstrap
                    bootstrap_future = submit_bootstrap(daemon, _scm_runtime, bootstrap_path)
                    # Retain the actual accepted handle throughout shutdown.
                    # Polling bounds observation only; it does not cancel the
                    # serial lane or infer that a host effect did not happen.
                    daemon._scm_bootstrap_future = bootstrap_future

                def stop_service_listener():
                    while not monitor_done.is_set():
                        if bootstrap_future is not None and bootstrap_future.done():
                            try:
                                bootstrap_future.result()
                            except BaseException as exc:
                                bootstrap_failure.append(exc)
                                server.shutdown()
                                return
                        if _scm_runtime.wait_for_stop(timeout=0.2):
                            server.shutdown()
                            return

                stop_monitor = threading.Thread(target=stop_service_listener,
                                                name="windows-scm-stop", daemon=True)
                stop_monitor.start()
            server.serve_forever()
            if bootstrap_failure:
                raise bootstrap_failure[0]
        except BaseException as exc:
            exception_type = type(exc).__name__
            if not _CONTROL_DAEMON_SAFE_TYPE_RE.fullmatch(exception_type):
                exception_type = "UnclassifiedError"
            errno_value = getattr(exc, "errno", None)
            winerror_value = getattr(exc, "winerror", None)
            serve_observation = {
                **daemon_identity,
                "event": "DAEMON_SERVE_FAILED",
                "observed_at_utc": _utc_millis(),
                "exit_code": None,
                "exception_type": exception_type,
                "errno": errno_value if type(errno_value) is int else None,
                "winerror": winerror_value if type(winerror_value) is int else None,
                "error_category": "DAEMON_SERVE_LOOP_RAISED",
            }
            try:
                _write_control_daemon_identity(home, serve_observation)
            except Exception:
                pass
            raise
        else:
            _write_control_daemon_identity(home, {
                **daemon_identity,
                "event": "DAEMON_SERVE_RETURNED",
                "observed_at_utc": _utc_millis(),
                "exit_code": None,
                "error_category": "DAEMON_SERVE_LOOP_RETURNED",
            })
        finally:
            monitor_done.set()
            if stop_monitor is not None:
                stop_monitor.join(timeout=1)
    finally:
        if _scm_runtime is not None:
            scm_publisher.close_listener_and_withdraw()


def serve_windows_scm_service(home, *, service_name, windows_t037_profile,
                              host_provider_config=None, disk_resource_config=None,
                              memory_resource_config=None, bootstrap_request=None):
    """Explicit own-process SCM entrypoint; no console or vendor fallback."""
    from ._windows_t037 import WindowsT037ProfileV2, load_trusted_profile
    from ._windows_t037_broker import WindowsScmError, WindowsScmServiceBroker

    selected_profile = (windows_t037_profile if windows_t037_profile is not None
                        else os.environ.get("COMSOL_MCP_WINDOWS_T037_PROFILE"))
    if selected_profile is None:
        raise WindowsScmError("SCM_PROFILE_REQUIRED", "SCM startup requires a pinned trusted T037 v2 profile")
    profile = load_trusted_profile(selected_profile)
    if type(profile) is not WindowsT037ProfileV2 or profile.service_name != service_name:
        raise WindowsScmError("SCM_PROFILE_SERVICE_MISMATCH",
                              "SCM entrypoint service name differs from the trusted v2 profile")

    def service_main(runtime):
        return serve(home, host_provider_config=host_provider_config,
                     disk_resource_config=disk_resource_config,
                     memory_resource_config=memory_resource_config,
                     windows_t037_profile=selected_profile, _scm_runtime=runtime,
                     _scm_bootstrap_request=bootstrap_request,
                     _scm_profile_source_sha256=profile.source_sha256)

    return WindowsScmServiceBroker(service_name, service_main).run()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--host-provider-config", default=None,
                        help="host-only scoped grant/destination JSON file; may also use COMSOL_MCP_HOST_PROVIDER_CONFIG")
    parser.add_argument("--disk-resource-config", default=None,
                        help="trusted host disk admission JSON file; may also use COMSOL_MCP_DISK_RESOURCE_CONFIG")
    parser.add_argument("--memory-resource-config", default=None,
                        help="trusted host memory admission JSON file; may also use COMSOL_MCP_MEMORY_RESOURCE_CONFIG")
    parser.add_argument("--windows-t037-profile", default=None,
                        help="trusted Windows T037 startup profile; may also use COMSOL_MCP_WINDOWS_T037_PROFILE")
    parser.add_argument("--windows-scm-service-name", default=None,
                        help="explicit own-process SCM entrypoint; must match the trusted v2 profile")
    parser.add_argument("--windows-scm-bootstrap-request", default=None,
                        help="one explicitly configured pinned private request; SCM entrypoint only")
    arguments = parser.parse_args(argv)
    if arguments.windows_scm_bootstrap_request is not None and arguments.windows_scm_service_name is None:
        parser.error("--windows-scm-bootstrap-request requires --windows-scm-service-name")
    if arguments.windows_scm_service_name is not None:
        return serve_windows_scm_service(
            arguments.home, service_name=arguments.windows_scm_service_name,
            host_provider_config=arguments.host_provider_config,
            disk_resource_config=arguments.disk_resource_config,
            memory_resource_config=arguments.memory_resource_config,
            windows_t037_profile=arguments.windows_t037_profile,
            bootstrap_request=arguments.windows_scm_bootstrap_request)
    return serve(arguments.home, host_provider_config=arguments.host_provider_config,
                 disk_resource_config=arguments.disk_resource_config,
                 memory_resource_config=arguments.memory_resource_config,
                 windows_t037_profile=arguments.windows_t037_profile)


if __name__ == "__main__":
    main()
