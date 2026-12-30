"""Process-local affinity for the unified MCP frontend."""
from __future__ import annotations

import re
from threading import Lock
from urllib.parse import unquote

_HOSTS = {"mac64", "win64", "win2027"}
_IDS = ("project_id", "session_id", "job_id")
_DANGEROUS = {"stop", "shutdown", "terminate", "kill", "cancel", "disconnect",
              "delete", "remove", "close", "prune", "clear", "purge", "reset",
              "destroy", "restart", "unload"}


class RouteError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _identities(obj):
    for key in _IDS:
        if obj.get(key) is not None:
            yield key, obj[key]
    ref = obj.get("model_ref")
    if isinstance(ref, dict):
        for key in ("session_id", "project_id"):
            if ref.get(key) is not None:
                yield key, ref[key]


def _receipt_parts(payload):
    yield payload
    for key in ("execution", "data"):
        part = payload.get(key)
        if isinstance(part, dict):
            yield part
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    for key in ("project", "session", "job", "metadata", "operation", "isolation_proof"):
        part = data.get(key)
        if isinstance(part, dict):
            yield part
    for key in ("projects", "sessions", "jobs"):
        rows = data.get(key)
        if isinstance(rows, list):
            yield from (row for row in rows if isinstance(row, dict))


def _check_runtime(runtime: str, target: str):
    # Only recognize platform markers and conventional installation names.
    path = unquote(runtime.removeprefix("comsol-install:")).lower().replace("\\", "/")
    windows = re.match(r"^(?:[a-z]:/|//|windows[-/]|win(?:32|64|2027)\b)", path)
    mac = path.startswith(("/applications/", "macos", "darwin", "mac64"))
    version = re.search(r"(?:^|[/_-])comsolv?(2027|\d\.\d|\d\d)(?=$|[/_-])", path)
    if ((windows and target == "mac64") or (mac and target != "mac64")
            or (version and version[1].replace(".", "") != target[3:])
            or (path.startswith("win2027") and target != "win2027")
            or (path.startswith("win64") and target != "win64")):
        raise RouteError("RUNTIME_MISMATCH", "runtime_id conflicts with compute_target")


class Router:
    def __init__(self, targets: tuple[str, ...], default: str):
        if default not in targets or not _HOSTS.issuperset(targets):
            raise RouteError("INVALID_TARGET", "Invalid targets or default compute_target")
        self._targets = targets
        self._default = default
        self._owners: dict[tuple[str, str], set[str]] = {}
        self._lock = Lock()

    def _validate(self, target):
        if not isinstance(target, str) or target not in self._targets:
            raise RouteError("INVALID_TARGET", "Unknown compute_target")

    def select(self, name: str, args: dict) -> str:
        explicit = "compute_target" in args
        target = args.get("compute_target")
        if explicit:
            self._validate(target)
        ids = set()
        runtimes = []
        for part in (args, args.get("arguments"), args.get("execution")):
            if not isinstance(part, dict):
                continue
            ref = part.get("model_ref")
            if ((part is not args and "compute_target" in part)
                    or (isinstance(ref, dict) and "compute_target" in ref)):
                raise RouteError("NESTED_TARGET", "compute_target must be top-level")
            for key, value in _identities(part):
                if not isinstance(value, str) or not value.strip():
                    raise RouteError("INVALID_ID", f"Invalid {key}")
                ids.add((key, value))
            runtime = part.get("runtime_id")
            if runtime is not None:
                if not isinstance(runtime, str) or not runtime.strip():
                    raise RouteError("INVALID_ID", "Invalid runtime_id")
                runtimes.append(runtime)

        operation = args.get("operation_id") if name in ("operation_call", "registry_call") else name
        if not explicit and _DANGEROUS.intersection(re.split(r"[^a-z]+", str(operation).lower())):
            raise RouteError("TARGET_REQUIRED", "Destructive operation requires compute_target")

        with self._lock:
            for identity in ids:
                owners = self._owners.get(identity)
                if not explicit and (not owners or len(owners) != 1):
                    raise RouteError("TARGET_REQUIRED", "Unknown or ambiguous ID requires compute_target")
                if owners:
                    if target is not None and target not in owners:
                        raise RouteError("TARGET_CONFLICT", "IDs or compute_target disagree")
                    target = target or next(iter(owners))
            target = target or self._default
            for runtime in runtimes:
                owners = self._owners.get(("runtime_id", runtime))
                if owners and target not in owners:
                    raise RouteError("RUNTIME_MISMATCH", "Known runtime_id conflicts with compute_target")
        for runtime in runtimes:
            _check_runtime(runtime, target)
        return target

    def record(self, target: str, payload: dict) -> None:
        self._validate(target)
        if payload.get("success") is not True:
            return
        ids = {(key, value) for part in _receipt_parts(payload)
               for key, value in _identities(part) if isinstance(value, str) and value.strip()}
        # Discovery lists may include other installations on the same machine.
        # Bind only the active runtime reported by the backend.
        for part in (payload, payload.get("data"), payload.get("execution")):
            if isinstance(part, dict):
                runtime = part.get("runtime_id")
                if isinstance(runtime, str) and runtime.strip():
                    ids.add(("runtime_id", runtime))
        with self._lock:
            for identity in ids:
                self._owners.setdefault(identity, set()).add(target)
